from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore"
    )

    lms_llm_api_key: str = ""
    lms_llm_endpoint: str = "https://llm.python-labs.ru/v1/answers"

    llm_timeout_seconds: float = 120.0
    llm_max_attempts: int = 3
    llm_backoff_base_seconds: float = 1.0
    llm_backoff_max_seconds: float = 30.0
    llm_max_retry_after_inline_seconds: float = 10.0

    llm_budget_total_requests: int | None = None
    llm_budget_reserve_requests: int = 20

    port: int = 8000
