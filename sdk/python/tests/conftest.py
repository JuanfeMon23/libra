import logging
import threading
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from fastapi import FastAPI
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from libra_sdk import Exporters, Telemetry, setup_telemetry

LIBRA_ENVIRONMENT_VARIABLES = (
    "LIBRA_OTLP_ENDPOINT",
    "LIBRA_ENVIRONMENT",
    "LIBRA_SAMPLE_RATIO",
)

ROUTE_LOGGER = logging.getLogger("libra_sdk_tests.routes")
ROUTE_LOGGER.setLevel(logging.INFO)


@dataclass
class TelemetryHarness:
    app: FastAPI
    telemetry: Telemetry
    span_exporter: InMemorySpanExporter
    log_exporter: InMemoryLogRecordExporter
    metric_reader: InMemoryMetricReader
    downstream_headers: list[dict[str, str]]

    def finished_spans(self):
        self.telemetry.force_flush()
        return self.span_exporter.get_finished_spans()

    def server_spans(self):
        return [span for span in self.finished_spans() if span.kind.name == "SERVER"]

    def finished_logs(self):
        self.telemetry.force_flush()
        return self.log_exporter.get_finished_logs()


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for variable_name in LIBRA_ENVIRONMENT_VARIABLES:
        monkeypatch.delenv(variable_name, raising=False)


class DownstreamServer:
    """Servidor HTTP local que hace de Leo/Incubus y guarda las cabeceras recibidas."""

    def __init__(self) -> None:
        self.received_headers: list[dict[str, str]] = []
        received_headers = self.received_headers

        class RecordingHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                received_headers.append({key.lower(): value for key, value in self.headers.items()})
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"{}")

            def log_message(self, *args) -> None:
                return None

        self._server = HTTPServer(("127.0.0.1", 0), RecordingHandler)
        self.url = f"http://127.0.0.1:{self._server.server_port}"
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()


@pytest.fixture
def downstream_server() -> Iterator[DownstreamServer]:
    server = DownstreamServer()
    server.start()
    yield server
    server.stop()


def build_sample_app(downstream_url: str) -> FastAPI:
    app = FastAPI()

    @app.get("/items/{item_id}")
    async def read_item(item_id: int) -> dict:
        ROUTE_LOGGER.info("leyendo item %s", item_id)
        async with httpx.AsyncClient() as downstream_client:
            await downstream_client.get(f"{downstream_url}/ping?token=secreto")
        return {"item_id": item_id}

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok"}

    @app.get("/api/v1/health")
    async def api_health() -> dict:
        return {"status": "ok"}

    return app


async def request_app(app: FastAPI, path: str, **kwargs) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        return await client.get(path, **kwargs)


@pytest.fixture
def harness(downstream_server: DownstreamServer) -> Iterator[TelemetryHarness]:
    app = build_sample_app(downstream_server.url)
    span_exporter = InMemorySpanExporter()
    log_exporter = InMemoryLogRecordExporter()
    metric_reader = InMemoryMetricReader()
    telemetry = setup_telemetry(
        app,
        "servicio-prueba",
        environment="test",
        version="1.2.3",
        exporters=Exporters(
            span_exporter=span_exporter,
            log_exporter=log_exporter,
            metric_reader=metric_reader,
        ),
    )
    yield TelemetryHarness(
        app,
        telemetry,
        span_exporter,
        log_exporter,
        metric_reader,
        downstream_server.received_headers,
    )
    telemetry.shutdown()


@pytest.fixture
async def get_path(harness: TelemetryHarness) -> AsyncIterator:
    async def get(path: str, **kwargs) -> httpx.Response:
        return await request_app(harness.app, path, **kwargs)

    yield get
