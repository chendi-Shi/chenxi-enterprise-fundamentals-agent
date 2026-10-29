from __future__ import annotations

import os
from dataclasses import dataclass

from .model_protocol import configured_model_key
from .security import parse_principal_registry
from .storage import WORKFLOW_VERSION, content_hash, normalize_database_url


@dataclass(frozen=True)
class Settings:
    database_url: str = "sqlite:///./data/fundamentals.db"
    checkpoint_path: str = "./data/checkpoints.db"
    service_secret: str = ""
    environment: str = "development"
    model_base_url: str = ""
    model_api_key: str = ""
    model_name: str = ""
    principal_registry_json: str = "[]"
    allow_real_data: bool = False
    real_data_policy: str = "synthetic_only"
    inline_worker: bool = False
    worker_concurrency: int = 1
    run_timeout_seconds: int = 360

    def __post_init__(self):
        object.__setattr__(self, "database_url", normalize_database_url(self.database_url))

    @classmethod
    def from_env(cls):
        result = cls(
            database_url=os.getenv("DATABASE_URL", cls.database_url),
            checkpoint_path=os.getenv("CHECKPOINT_PATH", cls.checkpoint_path),
            service_secret=os.getenv("SERVICE_SECRET", ""),
            environment=os.getenv("APP_ENV", "development"),
            model_base_url=os.getenv("MODEL_BASE_URL", ""),
            model_api_key=configured_model_key(os.getenv("MODEL_BASE_URL", ""), os.environ),
            model_name=os.getenv("MODEL_NAME", ""),
            principal_registry_json=os.getenv("PRINCIPALS_JSON", "[]"),
            allow_real_data=os.getenv("ALLOW_REAL_DATA", "false").lower() == "true",
            real_data_policy=os.getenv("REAL_DATA_POLICY", "synthetic_only"),
            inline_worker=os.getenv("INLINE_WORKER", "false").lower() == "true",
            worker_concurrency=int(os.getenv("WORKER_CONCURRENCY", "1")),
            run_timeout_seconds=int(os.getenv("RUN_TIMEOUT_SECONDS", "360")),
        )
        result.validate()
        return result

    def validate(self):
        if self.environment not in {"development", "test", "production"}:
            raise ValueError("APP_ENV must be development, test or production")
        if len(self.service_secret) < 32:
            raise ValueError("SERVICE_SECRET must contain at least 32 characters")
        parse_principal_registry(self.principal_registry_json)
        if type(self.worker_concurrency) is not int or not 1 <= self.worker_concurrency <= 2:
            raise ValueError("WORKER_CONCURRENCY must be 1 or 2")
        if type(self.run_timeout_seconds) is not int or not 30 <= self.run_timeout_seconds <= 1800:
            raise ValueError("RUN_TIMEOUT_SECONDS must be an integer between 30 and 1800")
        if type(self.allow_real_data) is not bool:
            raise ValueError("ALLOW_REAL_DATA must be a boolean")
        if not isinstance(self.real_data_policy, str) or self.real_data_policy not in {
            "synthetic_only",
            "approved_sanitized_only",
        }:
            raise ValueError("REAL_DATA_POLICY must be synthetic_only or approved_sanitized_only")
        if self.allow_real_data and self.real_data_policy != "approved_sanitized_only":
            raise ValueError(
                "Real data requires REAL_DATA_POLICY=approved_sanitized_only; synthetic_only remains closed"
            )
        if self.environment == "production":
            if not self.database_url.startswith("postgresql"):
                raise ValueError("Production requires PostgreSQL persistent checkpoints")
            if not self.model_configured:
                raise ValueError("Production refuses to start without a model gateway")
            if not self.model_base_url.startswith("https://"):
                raise ValueError("Production model endpoint must use HTTPS")

    @property
    def model_configured(self):
        return all((self.model_base_url, self.model_api_key, self.model_name))

    @property
    def execution_policy(self):
        """Non-secret server policy used to scope reusable research work."""
        return {
            "workflow_version": WORKFLOW_VERSION,
            "data_policy": {
                "allow_real_data": self.allow_real_data,
                "real_data_policy": self.real_data_policy,
            },
            "mode": "gateway" if self.model_configured else "rules_preview",
            "model_config_hash": content_hash({"endpoint": self.model_base_url, "model": self.model_name})
            if self.model_configured
            else None,
        }
