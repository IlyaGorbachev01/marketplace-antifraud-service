import logging

import httpx

from src.application.exceptions import (
    AuthServiceError,
    AuthUnavailable,
)
from src.application.ports.moderation import AuthGateway

logger = logging.getLogger(__name__)


class HttpAuthGateway(AuthGateway):
    def __init__(
        self,
        client: httpx.AsyncClient,
        base_url: str,
        *,
        timeout_seconds: float = 10.0,
    ) -> None:
        self._client = client
        self._base_url = base_url.rstrip("/")
        self._timeout = timeout_seconds

    async def delete_account(self, user_id: int) -> None:
        # После этапа 6 Auth выполняет по этому endpoint мягкое удаление:
        # выставляет users.deleted_at. Повторный вызов идемпотентен.
        try:
            response = await self._client.delete(
                f"{self._base_url}/internal/users/{user_id}",
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise AuthUnavailable(
                f"Auth delete request failed: {type(exc).__name__}"
            ) from exc
        if response.status_code in (200, 204, 404):
            return
        if response.status_code >= 500:
            raise AuthUnavailable(
                f"Auth delete request failed (HTTP {response.status_code})"
            )
        raise AuthServiceError(
            f"Auth rejected delete request (HTTP {response.status_code})"
        )
