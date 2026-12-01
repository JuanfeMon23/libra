import logging

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind
from tests.conftest import TelemetryHarness

from libra_sdk import REDACTED, RedactingSpanProcessor, RedactionLogFilter


def build_processed_span(
    attributes=None, events=(), allow_attributes=(), kind=SpanKind.INTERNAL, name="operacion"
):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(
        RedactingSpanProcessor(SimpleSpanProcessor(exporter), allow_attributes=allow_attributes)
    )
    with provider.get_tracer("prueba").start_as_current_span(name, kind=kind) as span:
        span.set_attributes(attributes or {})
        for event_name, event_attributes in events:
            span.add_event(event_name, event_attributes)
    return exporter.get_finished_spans()[0]


def redact_attributes(attributes, allow_attributes=(), kind=SpanKind.INTERNAL):
    span = build_processed_span(attributes, allow_attributes=allow_attributes, kind=kind)
    return dict(span.attributes)


def test_se_elimina_el_query_string_de_las_urls():
    attributes = redact_attributes(
        {
            "http.url": "http://leo.test/a?token=abc&x=1#frag",
            "url.full": "https://leo.test/a?q=1",
            "http.target": "/items?email=a@b.co",
            "url.query": "token=abc",
        }
    )

    assert attributes["http.url"] == "http://leo.test/a"
    assert attributes["url.full"] == "https://leo.test/a"
    assert attributes["http.target"] == "/items"
    assert attributes["url.query"] == REDACTED


@pytest.mark.parametrize(
    "attribute_name",
    [
        "user.email",
        "enduser.id",
        "http.request.header.authorization",
        "http.request.header.cookie",
        "http.response.header.set_cookie",
        "patient.document_number",
        "app.password",
        "auth.access_token",
        "client.secret",
        "contact.phone",
        "patient.full_name",
    ],
)
def test_los_atributos_sensibles_se_enmascaran(attribute_name):
    attributes = redact_attributes({attribute_name: "valor-sensible"})

    assert attributes[attribute_name] == REDACTED


@pytest.mark.parametrize(
    ("attribute_name", "attribute_value"),
    [
        ("service.name", "servicio"),
        ("http.route", "/items/{item_id}"),
        ("http.method", "GET"),
        ("http.status_code", 200),
        ("db.system", "postgresql"),
        ("telemetry.sdk.name", "opentelemetry"),
    ],
)
def test_los_atributos_estandar_de_otel_quedan_intactos(attribute_name, attribute_value):
    attributes = redact_attributes({attribute_name: attribute_value})

    assert attributes[attribute_name] == attribute_value


def test_la_lista_de_permitidos_exime_solo_la_regla_por_nombre():
    attributes = redact_attributes(
        {"app.display_name": "tienda", "user.email": "a@b.co", "http.request.header.cookie": "s=1"},
        allow_attributes=["app.display_name", "user.email", "http.request.header.cookie"],
    )

    assert attributes["app.display_name"] == "tienda"
    assert attributes["user.email"] == REDACTED
    assert attributes["http.request.header.cookie"] == REDACTED


SERVER_ATTRIBUTES = {
    "http.route": "/api/v1/results/{order_number}",
    "http.target": "/api/v1/results/ABC123",
    "http.url": "http://127.0.0.1:8200/api/v1/results/ABC123?x=1",
    "url.full": "http://127.0.0.1:8200/api/v1/results/ABC123",
    "url.path": "/api/v1/results/ABC123",
    "net.peer.ip": "10.0.0.5",
    "client.address": "10.0.0.5",
    "net.sock.peer.addr": "10.0.0.5",
    "http.client_ip": "10.0.0.5",
    "http.user_agent": "Mozilla/5.0",
    "user_agent.original": "Mozilla/5.0",
    "http.host": "127.0.0.1:8200",
    "server.address": "127.0.0.1",
    "http.server_name": "acuarius",
    "http.method": "GET",
}


def test_el_span_de_servidor_reemplaza_la_ruta_concreta_por_el_patron():
    span = build_processed_span(
        SERVER_ATTRIBUTES, kind=SpanKind.SERVER, name="GET /api/v1/results/ABC123"
    )

    attributes = dict(span.attributes)
    pattern = "/api/v1/results/{order_number}"
    assert attributes["http.route"] == pattern
    assert attributes["http.target"] == pattern
    assert attributes["url.path"] == pattern
    assert attributes["http.url"] == f"http://{pattern}"
    assert attributes["url.full"] == f"http://{pattern}"
    assert attributes["http.method"] == "GET"
    assert span.name == f"GET {pattern}"
    assert "ABC123" not in str(attributes)


def test_el_span_de_servidor_elimina_ip_user_agent_y_host():
    attributes = redact_attributes(SERVER_ATTRIBUTES, kind=SpanKind.SERVER)

    removed = {
        "net.peer.ip",
        "client.address",
        "net.sock.peer.addr",
        "http.client_ip",
        "http.user_agent",
        "user_agent.original",
        "http.host",
        "server.address",
        "http.server_name",
    }
    assert removed.isdisjoint(attributes)


def test_la_lista_de_permitidos_no_exime_ruta_ip_ni_user_agent():
    attributes = redact_attributes(
        SERVER_ATTRIBUTES,
        allow_attributes=["http.target", "http.user_agent", "net.peer.ip", "http.host"],
        kind=SpanKind.SERVER,
    )

    assert attributes["http.target"] == "/api/v1/results/{order_number}"
    assert "http.user_agent" not in attributes
    assert "net.peer.ip" not in attributes
    assert "http.host" not in attributes


def test_el_span_de_cliente_sin_ruta_conocida_enmascara_segmentos_identificadores():
    span = build_processed_span(
        {
            "http.url": "http://leo.test:8000/patients/12345/orders/ABC123?token=x",
            "url.full": "http://leo.test/api/v1/items/3f2b8c1e-9d4a-4b6e-8f10-0a1b2c3d4e5f",
            "http.target": "/files/deadbeef0123/v2/info",
            "server.address": "leo.test",
        },
        kind=SpanKind.CLIENT,
        name="GET /patients/12345",
    )

    attributes = dict(span.attributes)
    assert attributes["http.url"] == (f"http://leo.test:8000/patients/{REDACTED}/orders/{REDACTED}")
    assert attributes["url.full"] == f"http://leo.test/api/v1/items/{REDACTED}"
    assert attributes["http.target"] == f"/files/{REDACTED}/v2/info"
    assert attributes["server.address"] == "leo.test"
    assert span.name == f"GET /patients/{REDACTED}"


def test_las_rutas_sin_identificadores_quedan_intactas():
    attributes = redact_attributes(
        {"http.url": "http://leo.test/api/v1/patients/search", "http.target": "/health"},
        kind=SpanKind.CLIENT,
    )

    assert attributes["http.url"] == "http://leo.test/api/v1/patients/search"
    assert attributes["http.target"] == "/health"


def test_db_statement_conserva_la_forma_sin_valores_literales():
    attributes = redact_attributes(
        {
            "db.statement": (
                "SELECT * FROM t1 WHERE name = 'Ana''s' AND age > 30 AND id = $1 AND x = :p"
            ),
            "db.query.text": "UPDATE users SET code = 'abc' WHERE id = 42",
        }
    )

    assert attributes["db.statement"] == (
        "SELECT * FROM t1 WHERE name = ? AND age > ? AND id = $1 AND x = :p"
    )
    assert attributes["db.query.text"] == "UPDATE users SET code = ? WHERE id = ?"


def test_los_eventos_del_span_tambien_se_redactan():
    span = build_processed_span(
        events=[("evento", {"user.email": "a@b.co", "detalle": "ok"})],
    )

    event_attributes = span.events[0].attributes
    assert event_attributes["user.email"] == REDACTED
    assert event_attributes["detalle"] == "ok"


async def test_ningun_atributo_sensible_sobrevive_en_una_peticion(
    harness: TelemetryHarness, get_path
):
    await get_path("/items/7?token=secreto&email=a@b.co", headers={"Authorization": "Bearer xyz"})

    exported = " ".join(
        str(value) for span in harness.finished_spans() for value in span.attributes.values()
    )
    assert "secreto" not in exported
    assert "a@b.co" not in exported
    assert "Bearer xyz" not in exported


def build_record(message: str, *args, **extra) -> logging.LogRecord:
    record = logging.LogRecord("prueba", logging.INFO, __file__, 1, message, args, None)
    for key, value in extra.items():
        setattr(record, key, value)
    return record


def test_el_filtro_de_logs_enmascara_extras_sensibles_sin_mutar_el_original():
    record = build_record("hola", user_email="a@b.co", detalle="ok")

    filtered = RedactionLogFilter().filter(record)

    assert filtered.user_email == REDACTED
    assert filtered.detalle == "ok"
    assert record.user_email == "a@b.co"


def test_el_filtro_de_logs_limpia_el_mensaje():
    record = build_record(
        "GET %s por %s con Authorization: Bearer abc.def", "http://leo.test/a?token=1", "a@b.co"
    )

    filtered = RedactionLogFilter().filter(record)

    assert filtered.getMessage() == (
        f"GET http://leo.test/a por {REDACTED} con Authorization: {REDACTED}"
    )


def test_el_log_exportado_sale_redactado(harness: TelemetryHarness):
    logger = logging.getLogger("libra_sdk_tests.redaction")
    logger.setLevel(logging.INFO)

    logger.info("usuario %s", "a@b.co", extra={"password": "p4ss"})

    exported_log = harness.finished_logs()[0].log_record
    assert "a@b.co" not in str(exported_log.body)
    assert exported_log.attributes["password"] == REDACTED
