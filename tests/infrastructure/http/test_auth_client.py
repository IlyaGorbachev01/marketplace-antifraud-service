import httpx
import pytest

from src.application.exceptions import AuthServiceError, AuthUnavailable
from src.infrastructure.http.auth_client import HttpAuthGateway


def client_for(handler) -> tuple[HttpAuthGateway, httpx.AsyncClient]:
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return HttpAuthGateway(http, "http://auth.test", timeout_seconds=1), http


@pytest.mark.parametrize("status", [200, 204, 404])
async def test_delete_account_accepts_success_and_missing(status: int) -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        assert req.method == "DELETE"
        assert req.url.path == "/internal/users/5"
        return httpx.Response(status)

    gateway, http = client_for(handler)
    try:
        await gateway.delete_account(5)
    finally:
        await http.aclose()


async def test_delete_account_server_error_is_retryable() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    gateway, http = client_for(handler)
    try:
        with pytest.raises(AuthUnavailable):
            await gateway.delete_account(5)
    finally:
        await http.aclose()


async def test_delete_account_timeout_is_retryable() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timeout", request=req)

    gateway, http = client_for(handler)
    try:
        with pytest.raises(AuthUnavailable):
            await gateway.delete_account(5)
    finally:
        await http.aclose()


async def test_delete_account_client_error_is_not_retried() -> None:
    async def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(403)

    gateway, http = client_for(handler)
    try:
        with pytest.raises(AuthServiceError):
            await gateway.delete_account(5)
    finally:
        await http.aclose()
