import logging

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from tests.conftest import TelemetryHarness

from libra_sdk import REDACTED, RedactingSpanProcessor, RedactionLogFilter


def build_processed_span(attributes=None, events=(), allow_attributes=()):
    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(
        RedactingSpanProcessor(SimpleSpanProcessor(exporter), allow_attributes=allow_attributes)
    )
    with provider.get_tracer("prueba").start_as_current_span("operacion") as span:
        span.set_attributes(attributes or {})
        for event_name, event_attributes in events:
            span.add_event(event_name, event_attributes)
    return exporter.get_finished_spans()[0]


def redact_attributes(attributes, allow_attributes=()):
    return dict(build_processed_span(attributes, allow_attributes=allow_attributes).attributes)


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
