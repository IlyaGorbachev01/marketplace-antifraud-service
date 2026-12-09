class JevError(Exception):
    """Базовая ошибка взаимодействия с Jev."""

    retryable = False

    def __init__(
        self,
        message: str,
        *,
        attempt_id: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.attempt_id = attempt_id
        self.retry_after = retry_after


class JevConfigurationError(JevError):
    """Jev не настроен: отсутствует API-ключ или endpoint."""


class JevAuthError(JevError):
    """Ошибка авторизации в Jev."""


class JevBudgetExhausted(JevError):
    """Локальный budget guard не разрешает новый запрос."""


class JevRequestError(JevError):
    """Jev отклонил запрос; повторять бессмысленно."""


class JevInvalidResponse(JevError):
    """Ответ Jev не прошёл проверку схемы."""

    retryable = True


class JevRateLimited(JevError):
    """Jev вернул 429, повтор нужно отложить."""

    retryable = True


class JevTimeout(JevError):
    """Timeout запроса к Jev."""

    retryable = True


class JevUnavailable(JevError):
    """Jev временно недоступен."""

    retryable = True


class AdServiceError(Exception):
    """Ошибка взаимодействия с Ad Service."""


class AdUnavailable(AdServiceError):
    """Ad Service временно недоступен; результат задачи нужно повторить."""


class AdContractError(AdServiceError):
    """Ad Service вернул ответ, не соответствующий контракту."""


class AuthServiceError(Exception):
    """Ошибка взаимодействия с Auth Service."""


class AuthUnavailable(AuthServiceError):
    """Auth Service временно недоступен; enforcement нужно повторить."""
