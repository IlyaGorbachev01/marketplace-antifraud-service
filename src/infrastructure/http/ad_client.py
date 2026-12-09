import logging
from datetime import datetime
from typing import Any

import httpx

from src.application.exceptions import (
    AdContractError,
    AdUnavailable,
)
from src.application.ports.moderation import AdGateway
from src.domain.decisions import ModerationDecision
from src.domain.entities import (
    AdContentStatus,
    AdSnapshot,
    ApplicationOutcome,
    ApplyResult,
    ModerationApplicationRequest,
)

logger = logging.getLogger(__name__)

RESULT_MAP = {result.value: result for result in ApplyResult}


class HttpAdGateway(AdGateway):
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

    async def get_snapshot(self, ad_id: int) -> AdSnapshot | None:
        try:
            response = await self._client.get(
                f"{self._base_url}/internal/ads/{ad_id}",
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise AdUnavailable(
                f"Ad snapshot request failed: {type(exc).__name__}"
            ) from exc

        if response.status_code == 404:
            return None
        if response.status_code >= 500:
            raise AdUnavailable(
                f"Ad snapshot request failed (HTTP {response.status_code})"
            )
        if response.status_code != 200:
            raise AdContractError(
                f"Ad snapshot request rejected (HTTP {response.status_code})"
            )
        return self._parse_snapshot(response)

    async def apply_moderation(
        self,
        ad_id: int,
        request: ModerationApplicationRequest,
    ) -> ApplicationOutcome:
        payload = {
            "decision": (
                "active"
                if request.decision == ModerationDecision.APPROVED
                else "blocked"
            ),
            "categories": [category.value for category in request.categories],
            "reason": request.reason,
            "check_id": str(request.check_id),
            "expected_content_version": request.expected_content_version,
            "expected_content_hash": request.expected_content_hash,
        }
        try:
            response = await self._client.post(
                f"{self._base_url}/internal/ads/{ad_id}/moderation",
                json=payload,
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            return ApplicationOutcome(
                result=ApplyResult.UNAVAILABLE,
                detail=f"ad apply request failed: {type(exc).__name__}",
            )

        status = response.status_code
        if status == 200:
            return self._parse_apply_response(response, request)
        if status == 404:
            return ApplicationOutcome(result=ApplyResult.NOT_FOUND)
        if status == 409:
            code = self._error_code(response)
            if code == "ad_archived":
                return ApplicationOutcome(
                    result=ApplyResult.ARCHIVED,
                    detail=code,
                )
            if code == "stale_moderation_result":
                return ApplicationOutcome(result=ApplyResult.STALE, detail=code)
            logger.warning("Ad returned unknown 409 code=%s", code)
            return ApplicationOutcome(result=ApplyResult.STALE, detail=code)
        if status >= 500:
            return ApplicationOutcome(
                result=ApplyResult.UNAVAILABLE,
                detail=f"ad apply failed (HTTP {status})",
            )
        raise AdContractError(f"Ad rejected moderation result (HTTP {status})")

    async def archive_user_ads(self, user_id: int) -> None:
        try:
            response = await self._client.post(
                f"{self._base_url}/internal/users/{user_id}/archive-ads",
                timeout=self._timeout,
            )
        except httpx.HTTPError as exc:
            raise AdUnavailable(
                f"Ad archive request failed: {type(exc).__name__}"
            ) from exc
        if response.status_code in (200, 204, 404):
            return
        if response.status_code >= 500:
            raise AdUnavailable(
                f"Ad archive request failed (HTTP {response.status_code})"
            )
        raise AdContractError(
            f"Ad archive request rejected (HTTP {response.status_code})"
        )

    @staticmethod
    def _parse_snapshot(response: httpx.Response) -> AdSnapshot:
        try:
            data = response.json()
        except ValueError as exc:
            raise AdContractError("Ad snapshot is not valid JSON") from exc
        if not isinstance(data, dict):
            raise AdContractError("Ad snapshot must be an object")
        try:
            return AdSnapshot(
                ad_id=int(data["id"]),
                user_id=int(data["user_id"]),
                status=AdContentStatus(data["status"]),
                content_version=int(data["content_version"]),
                content_hash=str(data["content_hash"]),
                title=str(data["title"]),
                description=str(data["description"]),
                price=int(data["price"]),
                category=str(data["category"]),
                city=str(data["city"]),
                created_at=_datetime(data["created_at"]),
                updated_at=_datetime(data["updated_at"]),
                reason=data.get("reason"),
                moderated_at=(
                    _datetime(data["moderated_at"])
                    if data.get("moderated_at") is not None
                    else None
                ),
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise AdContractError(
                f"Ad snapshot does not match the contract: {exc}"
            ) from exc

    @staticmethod
    def _parse_apply_response(
        response: httpx.Response,
        request: ModerationApplicationRequest,
    ) -> ApplicationOutcome:
        try:
            data = response.json()
        except ValueError as exc:
            raise AdContractError("Ad moderation response is not valid JSON") from exc
        if not isinstance(data, dict):
            raise AdContractError("Ad moderation response must be an object")

        result_value = data.get("result")
        if isinstance(result_value, str) and result_value in RESULT_MAP:
            result = RESULT_MAP[result_value]
        elif data.get("applied") is True:
            result = ApplyResult.APPLIED
        elif data.get("status") == AdContentStatus.ACTIVE.value:
            result = ApplyResult.ALREADY_ACTIVE
        elif data.get("status") == AdContentStatus.BLOCKED.value:
            result = (
                ApplyResult.ALREADY_BLOCKED
                if request.decision == ModerationDecision.BLOCKED
                else ApplyResult.BLOCKED_REQUIRES_EDIT
            )
        else:
            result = ApplyResult.IGNORED

        reason = data.get("reason")
        return ApplicationOutcome(
            result=result,
            status=data.get("status"),
            reason=reason if isinstance(reason, str) else None,
            applied=bool(data.get("applied")),
            detail=data.get("detail") if isinstance(data.get("detail"), str) else None,
        )

    @staticmethod
    def _error_code(response: httpx.Response) -> str | None:
        try:
            data: Any = response.json()
        except ValueError:
            return None
        if not isinstance(data, dict):
            return None
        detail = data.get("detail")
        if isinstance(detail, str):
            return detail
        if isinstance(detail, dict):
            code = detail.get("code") or detail.get("error")
            return code if isinstance(code, str) else None
        code = data.get("code") or data.get("error")
        return code if isinstance(code, str) else None


def _datetime(value: Any) -> datetime:
    if not isinstance(value, str):
        raise TypeError("datetime value must be a string")
    return datetime.fromisoformat(value.replace("Z", "+00:00"))
