import os

from pydantic_settings import BaseSettings, SettingsConfigDict

DEMO = "local-dev-only"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SCA_", env_file=None)
    dev: bool = False  # allows the published demo secrets below
    db_url: str = f"postgresql://sca:{DEMO}@127.0.0.1:55432/sca"
    spicedb_addr: str = "127.0.0.1:50052"
    spicedb_key: str = DEMO
    audit_key: str = DEMO
    base_url: str = "http://127.0.0.1:8000"
    issuer: str = "http://127.0.0.1:8000/auth"
    provider_url: str = "http://127.0.0.1:8100"
    authz_timeout_s: float = 3.0
    send_timeout_s: float = 2.0
    embedder: str = "hash"

    def require_secrets(self) -> None:
        """Called before anything connects. A missing secret must not become a published one."""
        for name in ("db_url", "spicedb_key", "audit_key"):
            _require(f"SCA_{name.upper()}", getattr(self, name), self.dev)


def _require(name: str, value: str, dev: bool) -> str:
    if not dev and (not value.strip() or DEMO in value):
        raise RuntimeError(f"set {name}, or SCA_DEV=1 to use demo secrets")
    return value


settings = Settings()


def provider_key() -> str:
    """Only the executor and the provider may call this (S7)."""
    return _require("SCA_PROVIDER_KEY", os.environ.get("SCA_PROVIDER_KEY", DEMO), settings.dev)
