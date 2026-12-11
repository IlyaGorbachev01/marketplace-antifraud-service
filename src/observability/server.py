"""Небольшой HTTP-сервер для scrape-запросов Prometheus.

API-процесс отдаёт метрики через FastAPI, а worker и consumer — через этот
сервер, потому что у них нет собственного HTTP-приложения.
"""

import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

from src.observability.metrics import AntifraudMetrics

logger = logging.getLogger(__name__)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


class MetricsServer:
    def __init__(self, metrics: AntifraudMetrics, port: int, host: str = "0.0.0.0"):
        self._metrics = metrics
        self._server = ThreadingHTTPServer((host, port), self._handler())
        self._thread = Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()
        host, port = self._server.server_address[:2]
        logger.info("metrics server listening on %s:%s", host, port)

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()

    def _handler(self) -> type[BaseHTTPRequestHandler]:
        metrics = self._metrics

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802 - API BaseHTTPRequestHandler
                if self.path.split("?", 1)[0] not in ("/metrics", "/"):
                    self.send_error(404)
                    return
                body = metrics.registry.render().encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", CONTENT_TYPE)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                logger.debug("metrics request: " + format, *args)

        return Handler


def start_metrics_server(
    metrics: AntifraudMetrics,
    port: int,
    *,
    enabled: bool = True,
) -> MetricsServer | None:
    if not enabled:
        logger.info("metrics server is disabled")
        return None
    try:
        server = MetricsServer(metrics, port)
    except OSError:
        logger.exception("failed to start metrics server on port %s", port)
        return None
    server.start()
    return server
