import asyncio
import logging
import math
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any

import httpx

from src.application.exceptions import (
    JevAuthError,
    JevConfigurationError,
    JevInvalidResponse,
    JevRateLimited,
    JevRequestError,
    JevTimeout,
    JevUnavailable,
)
from src.application.ports.jev import BudgetGuard, JevClient
from src.domain.moderation import (
    CATEGORY_ORDER,
    JevAssessment,
    JevUsage,
    ViolationCategory,
)
from src.infrastructure.jev.prompts import QUESTIONS

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class JevHttpConfig:
    endpoint: str
    api_key: str
    timeout_seconds: float = 120.0
    max_attempts: int = 3
    backoff_base_seconds: float = 1.0
    backoff_max_seconds: float = 30.0
    max_retry_after_inline_seconds: float = 10.0

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be positive")
        if self.backoff_base_seconds < 0 or self.backoff_max_seconds < 0:
            raise ValueError("backoff values must be non-negative")
        if self.max_retry_after_inline_seconds < 0:
            raise ValueError("max_retry_after_inline_seconds must be non-negative")


class HttpJevClient(JevClient):
    def __init__(
        self,
        http_client: httpx.AsyncClient,
        config: JevHttpConfig,
        budget: BudgetGuard,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._http = http_client
        self._config = config
        self._budget = budget
        self._sleep = sleep
        self._clock = clock

    async def assess(self, text: str) -> JevAssessment:
        if not self._config.api_key:
            raise JevConfigurationError("LMS_LLM_API_KEY is not configured")
        if not text.strip():
            raise JevRequestError("ad text must not be empty")

        questions = len(CATEGORY_ORDER)
        payload = {"state": text, "questions": QUESTIONS}
        headers = {
            "x-api-key": self._config.api_key,
            "content-type": "application/json",
        }
        last_error: Exception | None = None

        for attempt in range(1, self._config.max_attempts + 1):
            attempt_id = str(uuid.uuid4())
            await self._budget.before_request(questions)
            started_at = self._clock()

            try:
                response = await self._http.post(
                    self._config.endpoint,
                    json=payload,
                    headers=headers,
                    timeout=self._config.timeout_seconds,
                )
            except httpx.TimeoutException:
                await self._budget.after_failed_request(
                    questions, possibly_charged=True
                )
                last_error = JevTimeout("Jev request timed out", attempt_id=attempt_id)
                self._log_failure(attempt, attempt_id, "timeout", started_at)
            except httpx.HTTPError as exc:
                await self._budget.after_failed_request(
                    questions, possibly_charged=True
                )
                last_error = JevUnavailable(
                    f"Jev request failed: {type(exc).__name__}",
                    attempt_id=attempt_id,
                )
                self._log_failure(attempt, attempt_id, "network_error", started_at)
            else:
                status = response.status_code
                if status == 200:
                    try:
                        assessment = self._parse(response, attempt_id)
                    except JevInvalidResponse as exc:
                        await self._budget.after_failed_request(
                            questions, possibly_charged=True
                        )
                        last_error = exc
                        self._log_failure(
                            attempt, attempt_id, "invalid_response", started_at
                        )
                    else:
                        await self._budget.after_response(questions, assessment.usage)
                        logger.info(
                            "jev assessment ok attempt_id=%s model=%s "
                            "charged=%s remaining=%s latency_ms=%s",
                            attempt_id,
                            assessment.model,
                            assessment.usage.requests_charged,
                            assessment.usage.remaining_requests,
                            self._latency_ms(started_at),
                        )
                        return assessment
                elif status in (401, 403):
                    await self._budget.after_failed_request(
                        questions, possibly_charged=False
                    )
                    raise JevAuthError(
                        f"Jev authentication failed (HTTP {status})",
                        attempt_id=attempt_id,
                    )
                elif status == 429:
                    await self._budget.after_failed_request(
                        questions, possibly_charged=False
                    )
                    retry_after = self._retry_after(response, attempt)
                    if (
                        attempt < self._config.max_attempts
                        and retry_after <= self._config.max_retry_after_inline_seconds
                    ):
                        logger.warning(
                            "jev rate limited attempt_id=%s attempt=%s retry_after=%s",
                            attempt_id,
                            attempt,
                            retry_after,
                        )
                        await self._sleep(retry_after)
                        last_error = JevRateLimited(
                            "Jev rate limited",
                            attempt_id=attempt_id,
                            retry_after=retry_after,
                        )
                        continue
                    raise JevRateLimited(
                        "Jev rate limited",
                        attempt_id=attempt_id,
                        retry_after=retry_after,
                    )
                elif 500 <= status <= 599:
                    await self._budget.after_failed_request(
                        questions, possibly_charged=True
                    )
                    last_error = JevUnavailable(
                        f"Jev is unavailable (HTTP {status})",
                        attempt_id=attempt_id,
                    )
                    self._log_failure(attempt, attempt_id, f"http_{status}", started_at)
                else:
                    await self._budget.after_failed_request(
                        questions, possibly_charged=False
                    )
                    raise JevRequestError(
                        f"Jev rejected the request (HTTP {status})",
                        attempt_id=attempt_id,
                    )

            if attempt < self._config.max_attempts:
                await self._sleep(self._backoff(attempt))

        if isinstance(last_error, JevUnavailable | JevTimeout | JevInvalidResponse):
            raise last_error
        raise JevUnavailable("Jev request failed")

    def _parse(self, response: httpx.Response, attempt_id: str) -> JevAssessment:
        try:
            data = response.json()
        except ValueError:
            raise JevInvalidResponse(
                "Jev response is not valid JSON", attempt_id=attempt_id
            ) from None
        if not isinstance(data, dict):
            raise JevInvalidResponse(
                "Jev response must be a JSON object", attempt_id=attempt_id
            )

        answers = data.get("answers")
        if not isinstance(answers, dict):
            raise JevInvalidResponse(
                "Jev response has no answers object", attempt_id=attempt_id
            )

        scores: dict[ViolationCategory, float] = {}
        for category in CATEGORY_ORDER:
            answer = answers.get(category.value)
            if not isinstance(answer, dict):
                raise JevInvalidResponse(
                    f"Jev response has no answer for {category.value}",
                    attempt_id=attempt_id,
                )
            if answer.get("type") != "noul":
                raise JevInvalidResponse(
                    f"Jev answer for {category.value} is not noul",
                    attempt_id=attempt_id,
                )
            value = answer.get("noul")
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise JevInvalidResponse(
                    f"Jev score for {category.value} is not a number",
                    attempt_id=attempt_id,
                )
            score = float(value)
            if not math.isfinite(score) or not 0.0 <= score <= 1.0:
                raise JevInvalidResponse(
                    f"Jev score for {category.value} is out of range",
                    attempt_id=attempt_id,
                )
            scores[category] = score

        usage = self._parse_usage(data.get("usage"), attempt_id)
        model = data.get("model")
        if model is not None and not isinstance(model, str):
            raise JevInvalidResponse(
                "Jev response model must be a string", attempt_id=attempt_id
            )

        return JevAssessment(
            model=model,
            scores=scores,
            usage=usage,
            attempt_id=attempt_id,
            raw_answers=answers,
        )

    def _parse_usage(self, value: Any, attempt_id: str) -> JevUsage:
        if value is None:
            return JevUsage(
                input_tokens=0,
                output_tokens=0,
                requests_charged=len(CATEGORY_ORDER),
                remaining_requests=None,
            )
        if not isinstance(value, dict):
            raise JevInvalidResponse(
                "Jev usage must be an object", attempt_id=attempt_id
            )

        input_tokens = self._non_negative_int(
            value, "input_tokens", default=0, attempt_id=attempt_id
        )
        output_tokens = self._non_negative_int(
            value, "output_tokens", default=0, attempt_id=attempt_id
        )
        charged = self._non_negative_int(
            value,
            "requests_charged",
            default=len(CATEGORY_ORDER),
            attempt_id=attempt_id,
        )
        remaining_raw = value.get("remaining_requests")
        if remaining_raw is None:
            remaining = None
        else:
            remaining = self._non_negative_int(
                value,
                "remaining_requests",
                default=0,
                attempt_id=attempt_id,
            )
        return JevUsage(
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            requests_charged=charged,
            remaining_requests=remaining,
        )

    @staticmethod
    def _non_negative_int(
        data: dict[str, Any],
        key: str,
        *,
        default: int,
        attempt_id: str,
    ) -> int:
        value = data.get(key, default)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise JevInvalidResponse(
                f"Jev usage field {key} is invalid", attempt_id=attempt_id
            )
        return value

    def _retry_after(self, response: httpx.Response, attempt: int) -> float:
        value = response.headers.get("Retry-After")
        if not value:
            return self._backoff(attempt)
        value = value.strip()
        try:
            seconds = float(value)
        except ValueError:
            try:
                parsed = parsedate_to_datetime(value)
            except (TypeError, ValueError):
                return self._backoff(attempt)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=UTC)
            seconds = (parsed - datetime.now(UTC)).total_seconds()
        if not math.isfinite(seconds):
            return self._backoff(attempt)
        return max(0.0, seconds)

    def _backoff(self, attempt: int) -> float:
        delay = self._config.backoff_base_seconds * (2 ** (attempt - 1))
        return min(delay, self._config.backoff_max_seconds)

    def _latency_ms(self, started_at: float) -> int:
        return int((self._clock() - started_at) * 1000)

    def _log_failure(
        self,
        attempt: int,
        attempt_id: str,
        reason: str,
        started_at: float,
    ) -> None:
        logger.warning(
            "jev request failed attempt=%s attempt_id=%s reason=%s latency_ms=%s",
            attempt,
            attempt_id,
            reason,
            self._latency_ms(started_at),
        )
