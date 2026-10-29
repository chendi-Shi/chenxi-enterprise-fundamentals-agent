import json
from dataclasses import replace

import pytest

from fundamentals.config import Settings
from fundamentals.storage import (
    Database,
    canonical_work_key,
    normalize_database_url,
    postgres_connection_string,
)

SUFFIX = "user:p%40ss%2Fword@db.example:5432/research?sslmode=require&options=-csearch_path%3Dprivate"


@pytest.mark.parametrize("prefix", ["postgres://", "postgresql://", "postgresql+psycopg://"])
def test_database_schemes_keep_encoded_credentials_ssl_and_options(prefix):
    expected = "postgresql+psycopg://" + SUFFIX
    assert normalize_database_url(prefix + SUFFIX) == expected
    assert normalize_database_url(expected) == expected
    assert postgres_connection_string(prefix + SUFFIX) == "postgresql://" + SUFFIX
    settings = Settings(database_url=prefix + SUFFIX)
    assert settings.database_url == expected
    database = Database(prefix + SUFFIX)
    try:
        assert database.engine.dialect.driver == "psycopg"
        assert database.engine.url.password == "p@ss/word"
        assert database.engine.url.query["sslmode"] == "require"
        assert database.engine.url.query["options"] == "-csearch_path=private"
    finally:
        database.close()


def test_sqlite_url_is_unchanged():
    assert normalize_database_url("sqlite:///./data/fundamentals.db") == "sqlite:///./data/fundamentals.db"
    with pytest.raises(ValueError, match="PostgreSQL"):
        postgres_connection_string("sqlite://")


@pytest.fixture
def production_environment(monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgres://user:password@host/database?sslmode=require")
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("SERVICE_SECRET", "test-only-service-secret-" * 2)
    monkeypatch.setenv("MODEL_BASE_URL", "https://gateway.example/v1")
    monkeypatch.setenv("MODEL_NAME", "test-model")
    monkeypatch.setenv(
        "PRINCIPALS_JSON",
        json.dumps([{"subject": "alice", "tenant": "test-team", "permissions": ["research:read"]}]),
    )
    monkeypatch.delenv("MODEL_API_KEY", raising=False)
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("ALLOW_REAL_DATA", raising=False)
    monkeypatch.delenv("REAL_DATA_POLICY", raising=False)
    monkeypatch.delenv("INLINE_WORKER", raising=False)


@pytest.mark.parametrize(
    "model_key,openai_key,expected",
    [
        (None, "test-openai-key", "test-openai-key"),
        ("", "test-openai-key", "test-openai-key"),
        ("test-model-key", "test-openai-key", "test-model-key"),
        ("test-model-key", None, "test-model-key"),
    ],
)
def test_model_key_alias_and_precedence(production_environment, monkeypatch, model_key, openai_key, expected):
    if model_key is not None:
        monkeypatch.setenv("MODEL_API_KEY", model_key)
    if openai_key is not None:
        monkeypatch.setenv("OPENAI_API_KEY", openai_key)
    settings = Settings.from_env()
    assert settings.model_api_key == expected
    assert settings.model_configured
    assert settings.database_url == "postgresql+psycopg://user:password@host/database?sslmode=require"


def test_production_still_rejects_missing_model_key(production_environment):
    with pytest.raises(ValueError, match="model gateway"):
        Settings.from_env()


def test_deepseek_production_never_uses_openai_key_alias(production_environment, monkeypatch):
    monkeypatch.setenv("MODEL_BASE_URL", "https://api.deepseek.com")
    monkeypatch.setenv("MODEL_NAME", "deepseek-flash")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-test-only-must-not-be-used")
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    with pytest.raises(ValueError, match="model gateway"):
        Settings.from_env()
    monkeypatch.setenv("DEEPSEEK_API_KEY", "deepseek-test-only")
    assert Settings.from_env().model_api_key == "deepseek-test-only"
    monkeypatch.setenv("MODEL_API_KEY", "explicit-test-only")
    assert Settings.from_env().model_api_key == "explicit-test-only"


def test_real_data_is_closed_by_default_and_changes_execution_scope(production_environment, monkeypatch):
    monkeypatch.setenv("MODEL_API_KEY", "test-only")
    closed = Settings.from_env()
    assert closed.allow_real_data is False
    assert closed.real_data_policy == "synthetic_only"
    assert closed.execution_policy["data_policy"] == {
        "allow_real_data": False,
        "real_data_policy": "synthetic_only",
    }
    monkeypatch.setenv("REAL_DATA_POLICY", "approved_sanitized_only")
    staged = Settings.from_env()
    assert staged.allow_real_data is False
    monkeypatch.setenv("ALLOW_REAL_DATA", "true")
    monkeypatch.setenv("INLINE_WORKER", "true")
    enabled = Settings.from_env()
    assert enabled.allow_real_data is True
    assert enabled.real_data_policy == "approved_sanitized_only"
    assert enabled.inline_worker is True
    assert enabled.execution_policy != staged.execution_policy != closed.execution_policy
    assert enabled.execution_policy["model_config_hash"] == closed.execution_policy["model_config_hash"]
    serialized = json.dumps(enabled.execution_policy)
    assert "test-only" not in serialized
    closed_work = {"research": {"company_id": "DEMO-AI"}, "execution_policy": closed.execution_policy}
    enabled_work = {**closed_work, "execution_policy": enabled.execution_policy}
    assert canonical_work_key("team", "alice", closed_work) != canonical_work_key(
        "team", "alice", enabled_work
    )


@pytest.mark.parametrize("inline", [True, False])
def test_real_data_switch_without_explicit_policy_is_rejected(production_environment, monkeypatch, inline):
    monkeypatch.setenv("MODEL_API_KEY", "test-only")
    monkeypatch.setenv("ALLOW_REAL_DATA", "true")
    monkeypatch.setenv("INLINE_WORKER", str(inline).lower())
    with pytest.raises(ValueError, match="approved_sanitized_only"):
        Settings.from_env()


@pytest.mark.parametrize(
    "policy", ["", "all", "approved", "APPROVED_SANITIZED_ONLY", " synthetic_only", None]
)
def test_unknown_real_data_policy_fails_closed_without_echo(production_environment, monkeypatch, policy):
    monkeypatch.setenv("MODEL_API_KEY", "test-only")
    settings = Settings.from_env()
    with pytest.raises(ValueError, match="REAL_DATA_POLICY must"):
        replace(settings, real_data_policy=policy).validate()


@pytest.mark.parametrize(
    "changes, error",
    [
        ({"database_url": "sqlite://"}, "PostgreSQL"),
        ({"model_base_url": "http://api.deepseek.com"}, "HTTPS"),
        ({"model_api_key": ""}, "model gateway"),
    ],
)
def test_explicit_approved_policy_does_not_relax_production_guards(
    production_environment, monkeypatch, changes, error
):
    monkeypatch.setenv("MODEL_API_KEY", "test-only")
    settings = replace(
        Settings.from_env(),
        allow_real_data=True,
        real_data_policy="approved_sanitized_only",
        inline_worker=True,
        **changes,
    )
    with pytest.raises(ValueError, match=error):
        settings.validate()


def test_non_boolean_programmatic_data_switch_is_not_truthy_authorization(
    production_environment, monkeypatch
):
    monkeypatch.setenv("MODEL_API_KEY", "test-only")
    with pytest.raises(ValueError, match="must be a boolean"):
        replace(
            Settings.from_env(), allow_real_data="false", real_data_policy="approved_sanitized_only"
        ).validate()


@pytest.mark.parametrize("seconds", [0, 29, 1801, True, 2.5])
def test_run_deadline_cannot_be_disabled_or_unbounded(seconds):
    with pytest.raises(ValueError, match="RUN_TIMEOUT_SECONDS"):
        Settings(
            service_secret="synthetic-runtime-secret-1234567890",
            principal_registry_json=json.dumps(
                [{"subject": "synthetic", "tenant": "synthetic", "permissions": ["research:read"]}]
            ),
            run_timeout_seconds=seconds,
        ).validate()


def test_run_deadline_from_environment_preserves_execution_policy(monkeypatch):
    monkeypatch.setenv("RUN_TIMEOUT_SECONDS", "120")
    monkeypatch.setenv("SERVICE_SECRET", "synthetic-runtime-secret-1234567890")
    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv(
        "PRINCIPALS_JSON",
        json.dumps([{"subject": "synthetic", "tenant": "synthetic", "permissions": ["research:read"]}]),
    )
    settings = Settings.from_env()
    assert settings.run_timeout_seconds == 120
    assert settings.execution_policy == replace(settings, run_timeout_seconds=360).execution_policy
