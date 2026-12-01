import logging

from fastapi import FastAPI
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import format_span_id, format_trace_id
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from tests.conftest import TelemetryHarness

from libra_sdk import Exporters, setup_telemetry


async def test_una_peticion_produce_un_span_de_servidor_con_la_ruta(
    harness: TelemetryHarness, get_path
):
    response = await get_path("/items/7")

    assert response.status_code == 200
    server_spans = harness.server_spans()
    assert len(server_spans) == 1
    assert server_spans[0].attributes["http.route"] == "/items/{item_id}"
    assert server_spans[0].resource.attributes["service.name"] == "servicio-prueba"


async def test_el_span_de_httpx_es_hijo_del_servidor_y_propaga_traceparent(
    harness: TelemetryHarness, get_path
):
    await get_path("/items/7")

    spans = harness.finished_spans()
    server_span = next(span for span in spans if span.kind.name == "SERVER")
    client_span = next(span for span in spans if span.kind.name == "CLIENT")
    assert client_span.parent.span_id == server_span.context.span_id
    assert client_span.context.trace_id == server_span.context.trace_id
    traceparent = harness.downstream_headers[0]["traceparent"]
    _version, trace_id, span_id, _flags = traceparent.split("-")
    assert trace_id == format_trace_id(client_span.context.trace_id)
    assert span_id == format_span_id(client_span.context.span_id)


async def test_el_log_exportado_lleva_trace_id_y_span_id(harness: TelemetryHarness, get_path):
    await get_path("/items/7")

    server_span = harness.server_spans()[0]
    route_logs = [
        exported.log_record
        for exported in harness.finished_logs()
        if exported.log_record.body == "leyendo item 7"
    ]
    assert len(route_logs) == 1
    assert route_logs[0].trace_id == server_span.context.trace_id
    assert route_logs[0].span_id == server_span.context.span_id


async def test_los_registros_de_logging_reciben_trace_id_y_span_id(
    harness: TelemetryHarness, get_path
):
    captured: list[logging.LogRecord] = []

    class CaptureHandler(logging.Handler):
        def emit(self, record):
            captured.append(record)

    route_logger = logging.getLogger("libra_sdk_tests.routes")
    capture_handler = CaptureHandler()
    route_logger.addHandler(capture_handler)
    try:
        await get_path("/items/7")
    finally:
        route_logger.removeHandler(capture_handler)

    server_span = harness.server_spans()[0]
    assert captured[0].trace_id == format_trace_id(server_span.context.trace_id)
    assert captured[0].span_id == format_span_id(server_span.context.span_id)


def test_un_log_fuera_de_una_peticion_tiene_trace_id_vacio(harness: TelemetryHarness):
    outside_record = logging.getLogger("libra_sdk_tests.outside").makeRecord(
        "libra_sdk_tests.outside", logging.WARNING, __file__, 1, "sin contexto", (), None
    )

    assert outside_record.trace_id == ""
    assert outside_record.span_id == ""


async def test_las_metricas_red_se_exportan(harness: TelemetryHarness, get_path):
    await get_path("/items/7")

    harness.telemetry.force_flush()
    metrics_data = harness.metric_reader.get_metrics_data()
    metric_names = {
        metric.name
        for resource_metrics in metrics_data.resource_metrics
        for scope_metrics in resource_metrics.scope_metrics
        for metric in scope_metrics.metrics
    }
    assert metric_names & {"http.server.duration", "http.server.request.duration"}


async def test_el_motor_async_de_sqlalchemy_produce_spans_con_sentencia_redactada():
    engine = create_async_engine("sqlite+aiosqlite://")
    span_exporter = InMemorySpanExporter()
    telemetry = setup_telemetry(
        FastAPI(),
        "servicio-prueba",
        engine=engine,
        exporters=Exporters(span_exporter=span_exporter),
    )

    async with engine.connect() as connection:
        await connection.execute(text("SELECT 1 WHERE 'ana@correo.co' = 'ana@correo.co'"))
    telemetry.force_flush()
    await engine.dispose()

    statements = [
        span.attributes["db.statement"]
        for span in span_exporter.get_finished_spans()
        if "db.statement" in span.attributes
    ]
    assert statements == ["SELECT ? WHERE ? = ?"]
    telemetry.shutdown()


async def test_ningun_span_exporta_el_id_concreto_de_la_ruta(harness: TelemetryHarness, get_path):
    await get_path("/items/12345", headers={"User-Agent": "agente-secreto"})

    spans = harness.finished_spans()
    server_span = harness.server_spans()[0]
    assert server_span.attributes["http.route"] == "/items/{item_id}"
    for span in spans:
        exported = f"{span.name} {' '.join(str(value) for value in span.attributes.values())}"
        assert "12345" not in exported
    assert "agente-secreto" not in str([dict(span.attributes) for span in spans])
    for removed_key in ("net.peer.ip", "http.user_agent", "http.host", "http.server_name"):
        assert removed_key not in server_span.attributes
