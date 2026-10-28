"""Operator-only encrypted PostgreSQL backup and isolated restore.

No application settings, .env files or cloud credentials are loaded here.
The caller supplies a DSN and a separately protected 32-byte key file.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import struct
import subprocess
import tempfile
import threading
from datetime import UTC, datetime
from pathlib import Path

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict

MAGIC = b"CHENXI-PG-BACKUP-1\n"
CHUNK = 1024 * 1024
MAX_BYTES = 8 * 1024**3
REQUIRED_TABLES = {
    "fund_resources", "fund_resource_access", "fund_runs", "fund_audit_heads", "fund_audit_events",
    "checkpoint_migrations", "checkpoints", "checkpoint_blobs", "checkpoint_writes",
}
PG_ENV = {
    "host": "PGHOST", "hostaddr": "PGHOSTADDR", "port": "PGPORT", "dbname": "PGDATABASE",
    "user": "PGUSER", "password": "PGPASSWORD", "sslmode": "PGSSLMODE", "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT", "sslkey": "PGSSLKEY", "connect_timeout": "PGCONNECT_TIMEOUT",
    "options": "PGOPTIONS", "channel_binding": "PGCHANNELBINDING", "sslcrl": "PGSSLCRL",
    "sslcrldir": "PGSSLCRLDIR", "target_session_attrs": "PGTARGETSESSIONATTRS",
    "application_name": "PGAPPNAME", "gssencmode": "PGGSSENCMODE",
}


class BackupError(RuntimeError):
    """A safe machine-readable error; never includes DSNs, SQL values or stderr."""


def canonical(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def normalize_dsn(dsn: str) -> str:
    if dsn.startswith("postgresql+psycopg://"):
        dsn = "postgresql://" + dsn.split("://", 1)[1]
    if not dsn.startswith(("postgresql://", "postgres://")):
        raise BackupError("POSTGRESQL_URL_REQUIRED")
    return dsn


def connection_environment(dsn: str) -> dict[str, str]:
    try:
        values = conninfo_to_dict(normalize_dsn(dsn))
    except (psycopg.Error, ValueError, BackupError):
        raise BackupError("INVALID_DATABASE_URL") from None
    if not values.get("dbname") or not values.get("host") or set(values) - set(PG_ENV):
        raise BackupError("EXPLICIT_SUPPORTED_CONNECTION_PARAMETERS_REQUIRED")
    env = {key: value for key, value in os.environ.items() if not key.startswith("PG")}
    env.update({PG_ENV[key]: str(value) for key, value in values.items()})
    env["PGAPPNAME"] = "chenxi-backup-operator"
    env.setdefault("PGCONNECT_TIMEOUT", "15")
    return env


def create_key(path: Path) -> None:
    path = Path(path)
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
        stream.write(secrets.token_bytes(32))
        stream.flush()
        os.fsync(stream.fileno())


def load_key(path: Path) -> bytes:
    path = Path(path)
    if path.is_symlink() or not path.is_file() or path.stat().st_size != 32:
        raise BackupError("INVALID_KEY_FILE")
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise BackupError("KEY_FILE_PERMISSIONS_TOO_BROAD")
    return path.read_bytes()


def _keys(key: bytes, salt: bytes) -> tuple[bytes, bytes]:
    if len(key) != 32 or len(salt) != 32:
        raise BackupError("INVALID_ENCRYPTION_KEY")
    material = HKDF(algorithm=hashes.SHA256(), length=64, salt=salt,
                    info=b"chenxi-pg-backup-v1").derive(key)
    return material[:32], material[32:]


def _file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def encrypt_stream(source, destination, key: bytes, *, max_bytes: int = MAX_BYTES) -> dict:
    salt, nonce = secrets.token_bytes(32), secrets.token_bytes(12)
    encryption_key, _ = _keys(key, salt)
    header = MAGIC + salt + nonce
    cipher = Cipher(algorithms.AES(encryption_key), modes.GCM(nonce)).encryptor()
    cipher.authenticate_additional_data(header)
    destination.write(header)
    digest, size = hashlib.sha256(), 0
    while chunk := source.read(CHUNK):
        size += len(chunk)
        if size > max_bytes or size > MAX_BYTES:
            raise BackupError("BACKUP_SIZE_LIMIT")
        digest.update(chunk)
        destination.write(cipher.update(chunk))
    destination.write(cipher.finalize())
    destination.write(cipher.tag)
    return {"plaintext_sha256": digest.hexdigest(), "plaintext_bytes": size,
            "salt": salt.hex(), "encryption": "AES-256-GCM/HKDF-SHA256"}


def sign_manifest(manifest: dict, key: bytes) -> dict:
    _, signing_key = _keys(key, bytes.fromhex(manifest["salt"]))
    return {"manifest": manifest, "hmac_sha256": hmac.new(signing_key, canonical(manifest),
                                                         hashlib.sha256).hexdigest()}


def verify_manifest(path: Path, key: bytes) -> dict:
    if path.stat().st_size > 8 * 1024 * 1024:
        raise BackupError("MANIFEST_SIZE_LIMIT")
    try:
        envelope = json.loads(path.read_text(encoding="utf-8"))
        manifest = envelope["manifest"]
        expected = sign_manifest(manifest, key)["hmac_sha256"]
        if manifest["format_version"] != 1 or not hmac.compare_digest(expected, envelope["hmac_sha256"]):
            raise ValueError
        return manifest
    except (ValueError, KeyError, TypeError, BackupError):
        raise BackupError("MANIFEST_AUTHENTICATION_FAILED") from None


def decrypt_verified(backup: Path, manifest: dict, key: bytes, destination) -> None:
    if backup.stat().st_size != manifest["encrypted_bytes"] or _file_hash(backup) != manifest["sha256"]:
        raise BackupError("BACKUP_CHECKSUM_MISMATCH")
    header_size = len(MAGIC) + 32 + 12
    length = backup.stat().st_size - header_size - 16
    if not 0 <= length <= MAX_BYTES or length != manifest["plaintext_bytes"]:
        raise BackupError("INVALID_BACKUP_LENGTH")
    with backup.open("rb") as stream:
        header = stream.read(header_size)
        if header[:len(MAGIC)] != MAGIC:
            raise BackupError("INVALID_BACKUP_FORMAT")
        salt, nonce = header[len(MAGIC):len(MAGIC) + 32], header[-12:]
        if salt.hex() != manifest["salt"]:
            raise BackupError("BACKUP_HEADER_MISMATCH")
        encryption_key, _ = _keys(key, salt)
        stream.seek(-16, os.SEEK_END)
        tag = stream.read(16)
        cipher = Cipher(algorithms.AES(encryption_key), modes.GCM(nonce, tag)).decryptor()
        cipher.authenticate_additional_data(header)
        stream.seek(header_size)
        digest, remaining = hashlib.sha256(), length
        try:
            while remaining:
                chunk = stream.read(min(CHUNK, remaining))
                if not chunk:
                    raise BackupError("TRUNCATED_BACKUP")
                remaining -= len(chunk)
                plain = cipher.update(chunk)
                digest.update(plain)
                destination.write(plain)
            destination.write(cipher.finalize())
        except InvalidTag:
            raise BackupError("BACKUP_AUTHENTICATION_FAILED") from None
    if digest.hexdigest() != manifest["plaintext_sha256"]:
        raise BackupError("PLAINTEXT_CHECKSUM_MISMATCH")


class PgTools:
    def __init__(self, dump: str = "pg_dump", restore: str = "pg_restore"):
        self.dump, self.restore = dump, restore

    def spawn(self, command: list[str], env: dict, **kwargs):
        return subprocess.Popen(command, env=env, shell=False, **kwargs)

    def export(self, dsn: str, snapshot: str, destination, key: bytes) -> dict:
        command = [self.dump, "--format=custom", "--no-owner", "--no-privileges",
                   "--quote-all-identifiers", "--snapshot=" + snapshot, "--no-password"]
        # stderr may contain private object names; keep it off terminal and logs.
        with tempfile.TemporaryFile() as errors:
            process = self.spawn(command, connection_environment(dsn), stdout=subprocess.PIPE,
                                 stderr=errors, stdin=subprocess.DEVNULL)
            watchdog = threading.Timer(1800, process.kill)
            watchdog.daemon = True
            watchdog.start()
            try:
                result = encrypt_stream(process.stdout, destination, key)
                if process.wait(timeout=1800) != 0:
                    raise BackupError("PG_DUMP_FAILED")
                return result
            finally:
                watchdog.cancel()
                if process.poll() is None:
                    process.kill()
                    process.wait()
                process.stdout.close()

    def import_dump(self, dsn: str, plaintext: Path) -> None:
        command = [self.restore, "--dbname=" + connection_environment(dsn)["PGDATABASE"],
                   "--single-transaction", "--exit-on-error", "--no-owner", "--no-privileges",
                   "--no-password"]
        with plaintext.open("rb") as stream, tempfile.TemporaryFile() as errors:
            process = self.spawn(command, connection_environment(dsn), stdin=stream,
                                 stdout=subprocess.DEVNULL, stderr=errors)
            try:
                if process.wait(timeout=1800) != 0:
                    raise BackupError("PG_RESTORE_FAILED")
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait()


class DockerPgTools(PgTools):
    """Official transient client container; only PG environment NAMES enter argv.

    No credential files or host directories are mounted. WSLENV explicitly
    forwards those variables from Windows to the named WSL distribution.
    """

    def __init__(self, image: str = "postgres:17-alpine", wsl_distribution: str | None = None):
        super().__init__()
        if not re.fullmatch(r"postgres:[0-9]+(?:\.[0-9]+)?(?:-alpine)?", image):
            raise BackupError("OFFICIAL_VERSIONED_POSTGRES_CLIENT_REQUIRED")
        self.image, self.wsl_distribution = image, wsl_distribution

    def spawn(self, command: list[str], env: dict, **kwargs):
        names = [name for name in env if name in PG_ENV.values()]
        env = dict(env)
        prefix = []
        if self.wsl_distribution:
            prefix = ["wsl.exe", "-d", self.wsl_distribution, "-u", "root", "--"]
            env["WSLENV"] = ":".join(name + "/u" for name in names)
        arguments = prefix + ["docker", "run", "--rm", "-i", "--read-only"]
        for name in names:
            arguments += ["--env", name]
        return subprocess.Popen(arguments + [self.image] + command, env=env, shell=False, **kwargs)


def _user_tables(connection) -> list[tuple[str, str]]:
    return connection.execute("""SELECT n.nspname,c.relname FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace WHERE c.relkind IN ('r','p','m')
        AND n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema'
        ORDER BY n.nspname,c.relname""").fetchall()


def validate_application(connection) -> dict:
    tables = set(_user_tables(connection))
    if not {( "public", name) for name in REQUIRED_TABLES}.issubset(tables):
        raise BackupError("APPLICATION_OR_CHECKPOINT_TABLES_MISSING")
    orphan_count = connection.execute("""SELECT count(*) FROM fund_resource_access a
        LEFT JOIN fund_resources r ON r.id=a.resource_id AND r.tenant=a.tenant
        WHERE r.id IS NULL OR a.access <> 'owner'""").fetchone()[0]
    missing_owner = connection.execute("""SELECT count(*) FROM fund_resources r
        WHERE NOT EXISTS(SELECT 1 FROM fund_resource_access a
        WHERE a.resource_id=r.id AND a.tenant=r.tenant AND a.access='owner')""").fetchone()[0]
    if orphan_count or missing_owner:
        raise BackupError("RESOURCE_OWNER_INTEGRITY_FAILED")
    heads = {row[0]: (row[1], row[2]) for row in connection.execute(
        "SELECT tenant,sequence,event_hash FROM fund_audit_heads").fetchall()}
    states = {tenant: (0, "0" * 64) for tenant in heads}
    with connection.cursor(name="backup_audit_verify") as cursor:
        cursor.execute("SELECT row_to_json(e) FROM fund_audit_events e ORDER BY tenant,sequence")
        for (record,) in cursor:
            actual = record.pop("event_hash")
            prior_sequence, prior_hash = states.get(record["tenant"], (-1, ""))
            if (record["sequence"] != prior_sequence + 1 or record["previous_hash"] != prior_hash
                    or hashlib.sha256(canonical(record)).hexdigest() != actual):
                raise BackupError("AUDIT_CHAIN_INVALID")
            states[record["tenant"]] = record["sequence"], actual
    if states != heads:
        raise BackupError("AUDIT_HEAD_MISMATCH")
    invalid_checkpoints = connection.execute("""SELECT count(*) FROM checkpoints
        WHERE thread_id IS NULL OR thread_id='' OR checkpoint_id IS NULL OR checkpoint_id=''""").fetchone()[0]
    if invalid_checkpoints:
        raise BackupError("CHECKPOINT_IDENTITY_INVALID")
    return {"resource_owners": "verified", "audit_chain": "verified",
            "checkpoint_identity": "verified", "audit_tenants": len(heads)}


def inventory(connection) -> dict:
    # Stable text representations across operator sessions; the restore also
    # requires the same server major version. C ordering ignores locale.
    connection.execute("SET LOCAL TIME ZONE 'UTC'")
    connection.execute("SET LOCAL DateStyle='ISO, YMD'")
    connection.execute("SET LOCAL extra_float_digits=3")
    connection.execute("SET LOCAL bytea_output='hex'")
    validation = validate_application(connection)
    result = {}
    for index, (schema, table) in enumerate(_user_tables(connection)):
        digest, count = hashlib.sha256(), 0
        statement = sql.SQL('SELECT row_to_json(t.*)::text FROM {}.{} t '
                            'ORDER BY row_to_json(t.*)::text COLLATE "C"').format(
            sql.Identifier(schema), sql.Identifier(table))
        with connection.cursor(name=f"backup_table_{index}") as cursor:
            cursor.execute(statement)
            for (row,) in cursor:
                data = row.encode("utf-8")
                digest.update(struct.pack(">Q", len(data)))
                digest.update(data)
                count += 1
        result[f"{schema}.{table}"] = {"rows": count, "sha256": digest.hexdigest()}
    return {"tables": result, "application_validation": validation}


def _connect(dsn: str):
    connection_environment(dsn)
    return psycopg.connect(normalize_dsn(dsn), connect_timeout=15,
                           application_name="chenxi-backup-operator")


def backup_database(dsn: str, key_file: Path, output_dir: Path, *, confirm_database: str,
                    tools: PgTools | None = None) -> tuple[Path, Path]:
    key, tools = load_key(key_file), tools or PgTools()
    output_dir = Path(output_dir)
    if not output_dir.is_dir() or output_dir.is_symlink():
        raise BackupError("EXISTING_PRIVATE_OUTPUT_DIRECTORY_REQUIRED")
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(6)
    target = output_dir / ("chenxi-" + stamp + ".pgc.enc")
    manifest_path = target.with_suffix(target.suffix + ".manifest.json")
    target_created = manifest_created = False
    try:
        with _connect(dsn) as connection:
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
            connection.execute("SET LOCAL search_path=public,pg_catalog")
            database, version = connection.execute(
                "SELECT current_database(),current_setting('server_version_num')").fetchone()
            if confirm_database != database:
                raise BackupError("DEDICATED_DATABASE_CONFIRMATION_MISMATCH")
            if connection.execute("SELECT count(*) FROM pg_foreign_table").fetchone()[0]:
                raise BackupError("FOREIGN_TABLE_DATA_NOT_SUPPORTED")
            for schema, table in _user_tables(connection):
                connection.execute(sql.SQL("LOCK TABLE {}.{} IN ACCESS SHARE MODE").format(
                    sql.Identifier(schema), sql.Identifier(table)))
            snapshot = connection.execute("SELECT pg_export_snapshot()").fetchone()[0]
            contents = inventory(connection)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            target_created = True
            with os.fdopen(fd, "wb") as destination:
                encryption = tools.export(dsn, snapshot, destination, key)
                destination.flush()
                os.fsync(destination.fileno())
            info = conninfo_to_dict(normalize_dsn(dsn))
            endpoint = {name: info.get(name, "") for name in ("host", "port", "dbname")}
            manifest = {"format_version": 1, "created_at": datetime.now(UTC).isoformat(),
                        "database_name": database, "server_version_num": int(version),
                        "source_endpoint_fingerprint": hmac.new(key, canonical(endpoint),
                                                                 hashlib.sha256).hexdigest(),
                        "sha256": _file_hash(target), "encrypted_bytes": target.stat().st_size,
                        **encryption, **contents}
            manifest_fd = os.open(manifest_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            manifest_created = True
            with os.fdopen(manifest_fd, "wb") as stream:
                stream.write(canonical(sign_manifest(manifest, key)))
                stream.flush()
                os.fsync(stream.fileno())
        return target, manifest_path
    except BaseException:
        # These unique files were created by this call; never touch existing backups.
        if target_created:
            target.unlink(missing_ok=True)
        if manifest_created:
            manifest_path.unlink(missing_ok=True)
        raise


def assert_empty_target(connection, expected: str, manifest: dict, dsn: str, key: bytes) -> None:
    actual = connection.execute("SELECT current_database()").fetchone()[0]
    if (actual != expected or not re.fullmatch(r"chenxi_restore_[a-z0-9_]{8,64}", actual)
            or actual == manifest["database_name"]):
        raise BackupError("ISOLATED_RESTORE_DATABASE_REQUIRED")
    info = conninfo_to_dict(normalize_dsn(dsn))
    endpoint = {name: info.get(name, "") for name in ("host", "port", "dbname")}
    fingerprint = hmac.new(key, canonical(endpoint), hashlib.sha256).hexdigest()
    if hmac.compare_digest(fingerprint, manifest["source_endpoint_fingerprint"]):
        raise BackupError("SOURCE_DATABASE_IS_NOT_A_RESTORE_TARGET")
    if "server_version_num" in manifest:
        version = int(connection.execute("SELECT current_setting('server_version_num')").fetchone()[0])
        if version // 10000 != manifest["server_version_num"] // 10000:
            raise BackupError("SAME_POSTGRESQL_MAJOR_VERSION_REQUIRED")
    count = connection.execute("""SELECT
        (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
         WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema') +
        (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
         WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema') +
        (SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace
         WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema') +
        (SELECT count(*) FROM pg_namespace WHERE nspname NOT LIKE 'pg_%'
         AND nspname NOT IN ('public','information_schema')) +
        (SELECT count(*) FROM pg_extension WHERE extname <> 'plpgsql')""").fetchone()[0]
    if count:
        raise BackupError("RESTORE_TARGET_NOT_EMPTY")
    if connection.execute("""SELECT count(*) FROM pg_stat_activity
        WHERE datname=current_database() AND pid<>pg_backend_pid()""").fetchone()[0]:
        raise BackupError("RESTORE_TARGET_HAS_OTHER_SESSIONS")


def restore_database(dsn: str, backup: Path, manifest_file: Path, key_file: Path, *,
                     confirm_empty_target: str, scratch_dir: Path,
                     tools: PgTools | None = None) -> dict:
    key, tools = load_key(key_file), tools or PgTools()
    manifest = verify_manifest(Path(manifest_file), key)
    scratch_dir = Path(scratch_dir)
    if not scratch_dir.is_dir() or scratch_dir.is_symlink():
        raise BackupError("PRIVATE_SCRATCH_DIRECTORY_REQUIRED")
    # A complete GCM tag and hash verification finishes BEFORE any database restore.
    with tempfile.TemporaryDirectory(prefix="chenxi-restore-", dir=scratch_dir) as private_dir:
        plaintext = Path(private_dir) / "verified.dump"
        with os.fdopen(os.open(plaintext, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as stream:
            decrypt_verified(Path(backup), manifest, key, stream)
        with _connect(dsn) as guard:
            guard.autocommit = True
            if not guard.execute("SELECT pg_try_advisory_lock(782416013)").fetchone()[0]:
                raise BackupError("RESTORE_ALREADY_RUNNING")
            try:
                assert_empty_target(guard, confirm_empty_target, manifest, dsn, key)
                tools.import_dump(dsn, plaintext)
                with _connect(dsn) as verified:
                    verified.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                    verified.execute("SET LOCAL search_path=public,pg_catalog")
                    actual = inventory(verified)
                if actual["tables"] != manifest["tables"]:
                    raise BackupError("RESTORED_TABLE_INTEGRITY_MISMATCH_QUARANTINE_TARGET")
                if actual["application_validation"] != manifest["application_validation"]:
                    raise BackupError("RESTORED_APPLICATION_INTEGRITY_MISMATCH_QUARANTINE_TARGET")
                return {"status": "verified", "tables": len(actual["tables"]),
                        "application_validation": actual["application_validation"]}
            finally:
                guard.execute("SELECT pg_advisory_unlock(782416013)")
