import logging

from fastapi import FastAPI
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tests.conftest import TelemetryHarness, build_sample_app, request_app

from libra_sdk import Exporters, setup_telemetry


async def test_sin_endpoint_la_app_arranca_y_no_exporta(downstream_server):
    app = build_sample_app(downstream_server.url)
    handlers_before = list(logging.getLogger().handlers)

    telemetry = setup_telemetry(app, "servicio-prueba")
    response = await request_app(app, "/items/1")

    assert telemetry.enabled is False
    assert response.status_code == 200
    assert logging.getLogger().handlers == handlers_before
    telemetry.shutdown()


def test_endpoint_en_blanco_deja_la_telemetria_apagada(monkeypatch):
    monkeypatch.setenv("LIBRA_OTLP_ENDPOINT", "   ")

    telemetry = setup_telemetry(FastAPI(), "servicio-prueba")

    assert telemetry.enabled is False


def test_con_endpoint_la_telemetria_queda_activa(monkeypatch):
    monkeypatch.setenv("LIBRA_OTLP_ENDPOINT", "http://localhost:4318")

    telemetry = setup_telemetry(FastAPI(), "servicio-prueba", version="0.9.0")

    assert telemetry.enabled is True
    telemetry.shutdown()


def test_el_recurso_lleva_servicio_version_y_entorno(harness: TelemetryHarness):
    attributes = harness.telemetry.resource.attributes

    assert attributes["service.name"] == "servicio-prueba"
    assert attributes["service.version"] == "1.2.3"
    assert attributes["deployment.environment"] == "test"


def test_el_entorno_sale_de_la_variable_si_no_se_pasa(monkeypatch):
    monkeypatch.setenv("LIBRA_ENVIRONMENT", "staging")

    telemetry = setup_telemetry(
        FastAPI(),
        "servicio-prueba",
        exporters=Exporters(span_exporter=InMemorySpanExporter()),
    )

    assert telemetry.resource.attributes["deployment.environment"] == "staging"
    telemetry.shutdown()


async def test_las_rutas_de_salud_no_se_trazan(harness: TelemetryHarness, get_path):
    await get_path("/health")
    await get_path("/api/v1/health")
    await get_path("/items/1")

    routes = [span.attributes.get("http.route") for span in harness.server_spans()]
    assert routes == ["/items/{item_id}"]


async def test_con_proporcion_de_muestreo_cero_no_se_exportan_trazas(
    monkeypatch, downstream_server
):
    monkeypatch.setenv("LIBRA_SAMPLE_RATIO", "0")
    app = build_sample_app(downstream_server.url)
    span_exporter = InMemorySpanExporter()
    telemetry = setup_telemetry(
        app, "servicio-prueba", exporters=Exporters(span_exporter=span_exporter)
    )

    await request_app(app, "/items/1")
    telemetry.force_flush()

    assert span_exporter.get_finished_spans() == ()
    telemetry.shutdown()


def test_shutdown_es_idempotente(harness: TelemetryHarness):
    harness.telemetry.shutdown()
    harness.telemetry.shutdown()

    assert harness.telemetry.enabled is False


def test_con_conflicto_de_version_de_sqlalchemy_arranca_avisa_y_la_omite(monkeypatch, caplog):
    from opentelemetry.instrumentation.dependencies import DependencyConflict
    from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor

    from libra_sdk import telemetry as telemetry_module

    monkeypatch.setattr(telemetry_module, "_sqlalchemy_skip_warned", False)
    monkeypatch.setattr(
        SQLAlchemyInstrumentor,
        "_check_dependency_conflicts",
        lambda self: DependencyConflict("sqlalchemy < 2.1.0", "sqlalchemy 2.1.6"),
    )

    with caplog.at_level(logging.WARNING, logger="libra_sdk"):
        first = setup_telemetry(
            FastAPI(), "servicio-prueba", exporters=Exporters(span_exporter=InMemorySpanExporter())
        )
        second = setup_telemetry(
            FastAPI(), "servicio-prueba", exporters=Exporters(span_exporter=InMemorySpanExporter())
        )

    assert first.enabled is True
    assert "sqlalchemy" not in first.instrumented
    assert {"fastapi", "httpx", "logging"} <= first.instrumented
    warnings_about_sqlalchemy = [
        record for record in caplog.records if "SQLAlchemy" in record.getMessage()
    ]
    assert len(warnings_about_sqlalchemy) == 1
    second.shutdown()
    first.shutdown()


def test_con_version_compatible_sqlalchemy_figura_como_instrumentada(harness: TelemetryHarness):
    assert harness.telemetry.instrumented == {"fastapi", "httpx", "sqlalchemy", "logging"}
