from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SCA_", env_file=None)
    db_url: str = "postgresql://sca:local-dev-only@127.0.0.1:55432/sca"
    spicedb_addr: str = "127.0.0.1:50052"
    spicedb_key: str = "local-dev-only"
    base_url: str = "http://127.0.0.1:8000"
    issuer: str = "http://127.0.0.1:8000/auth"
    provider_url: str = "http://127.0.0.1:8100"
    authz_timeout_s: float = 3.0
    send_timeout_s: float = 2.0
    embedder: str = "hash"


settings = Settings()
