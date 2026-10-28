"""Package only source allowlists; never include configuration, data or tokens."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

ROOT = Path(__file__).resolve().parents[1]
DIRECTORIES = ("src/fundamentals", "tests", "scripts", "docs", "examples", "fixtures", "java-gateway/src", "deploy")
FILES = ("README.md", "pyproject.toml", "constraints.txt", "Dockerfile", "compose.yaml",
         ".gitignore", ".dockerignore", "java-gateway/pom.xml", "java-gateway/Dockerfile", "java-gateway/.dockerignore")


def main() -> None:
    paths = [ROOT / filename for filename in FILES]
    for directory in DIRECTORIES:
        paths.extend(path for path in (ROOT / directory).rglob("*") if path.is_file())
    selected = sorted({path for path in paths if path.is_file() and not path.is_symlink()
                       and not any(part in {"__pycache__", ".runtime", ".venv", ".pytest_cache", ".ruff_cache"}
                                   or part.startswith(".env") for part in path.relative_to(ROOT).parts)
                       and path.suffix not in {".pyc", ".pyo"}})
    output = ROOT / "outputs"
    output.mkdir(exist_ok=True)
    archive = output / "chenxi-fundamentals-java-python.zip"
    manifest = {str(path.relative_to(ROOT)).replace("\\", "/"): hashlib.sha256(path.read_bytes()).hexdigest()
                for path in selected}
    with ZipFile(archive, "w", ZIP_DEFLATED) as bundle:
        for path in selected:
            bundle.write(path, "fundamentals-agent/" + path.relative_to(ROOT).as_posix())
        bundle.writestr("fundamentals-agent/SOURCE_SHA256.json", json.dumps(manifest, ensure_ascii=False, indent=2))
    print(json.dumps({"archive": str(archive), "files": len(selected),
                      "sha256": hashlib.sha256(archive.read_bytes()).hexdigest()}, ensure_ascii=False))


if __name__ == "__main__":
    main()
