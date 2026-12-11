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

    postgres_host: str = "localhost"
    postgres_database_name: str = "antifraud_db"
    postgres_password: str = "postgres"
    postgres_port: int = 5432
    postgres_username: str = "postgres"
    postgres_connection_string: str = ""

    ad_service_url: str = "http://localhost:8002"
    auth_service_url: str = "http://localhost:8000"
    http_timeout_seconds: float = 10.0

    kafka_bootstrap_servers: str = ""
    kafka_brokers: str = ""
    kafka_topic_ads: str = "ads"
    kafka_consumer_group: str = "antifraud-service"

    moderation_block_threshold: float = 0.5
    moderation_approve_threshold: float = 0.2

    worker_lease_seconds: int = 180
    worker_max_attempts: int = 5
    worker_retry_base_seconds: float = 5.0
    worker_retry_max_seconds: float = 300.0
    worker_poll_seconds: float = 1.0
    worker_sweeper_interval_seconds: float = 30.0
    worker_enforcement_interval_seconds: float = 30.0
    worker_global_block_retry_seconds: float = 900.0
    consumer_retry_base_seconds: float = 1.0
    consumer_retry_max_seconds: float = 30.0

    fraud_sanction_threshold: int = 3
    fraud_sanction_window_days: int = 7
    fraud_sanction_rule: str = "fraud_ads_7d_3"
    enforcement_max_attempts: int = 10

    port: int = 8000
    metrics_enabled: bool = True
    metrics_port: int = 9100

    @property
    def kafka_servers(self) -> str:
        """Платформа может передавать брокеры как KAFKA_BROKERS."""
        return self.kafka_bootstrap_servers or self.kafka_brokers or "localhost:9092"

    @property
    def database_url(self) -> str:
        if self.postgres_connection_string:
            url = self.postgres_connection_string
            if url.startswith("postgres://"):
                return "postgresql+asyncpg://" + url[len("postgres://") :]
            if url.startswith("postgresql://"):
                return "postgresql+asyncpg://" + url[len("postgresql://") :]
            return url
        return (
            "postgresql+asyncpg://"
            f"{self.postgres_username}:{self.postgres_password}"
            f"@{self.postgres_host}:{self.postgres_port}"
            f"/{self.postgres_database_name}"
        )
