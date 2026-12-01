"""Redaccion por defecto de telemetria: spans y logs se limpian antes de exportar.

La lista de redaccion es fija (no se puede desactivar). Los argumentos
`allow_attributes` solo eximen atributos de la regla por nombre (`name`, `token`...),
nunca de las categorias explicitas (cabeceras de autenticacion, correo, `enduser.id`,
query strings, segmentos identificadores de rutas ni valores literales en sentencias SQL).
Tambien son obligatorios: la ruta concreta se sustituye por el patron (`http.route`) o, sin
patron, se enmascaran los segmentos que parecen identificadores, y se eliminan IP del cliente,
user-agent y host.
"""

import copy
import logging
import re
from collections.abc import Iterable, Mapping
from typing import Any

from opentelemetry.context import Context
from opentelemetry.sdk.trace import Event, ReadableSpan, Span, SpanProcessor
from opentelemetry.trace import SpanKind
from opentelemetry.util.types import Attributes

REDACTED = "[REDACTED]"

# Una clave que contenga alguna de estas partes se enmascara (salvo las permitidas).
SENSITIVE_NAME_PARTS = ("document", "password", "token", "secret", "email", "phone", "name")

# Atributos estandar de OTel cuyo nombre contiene una parte sensible pero no son datos personales.
OTEL_ALLOWED_ATTRIBUTES = frozenset(
    {
        "service.name",
        "span.name",
        "telemetry.sdk.name",
        "otel.scope.name",
        "otel.library.name",
        "code.function.name",
        "db.name",
        "db.namespace",
        "db.collection.name",
        "db.operation.name",
        "net.host.name",
        "net.peer.name",
        "host.name",
        "process.runtime.name",
        "os.name",
        "thread.name",
        "container.name",
    }
)

# Categorias que se enmascaran siempre, aunque el atributo este en la lista de permitidos.
ALWAYS_REDACTED_EXACT_KEYS = frozenset({"user.email", "enduser.id", "url.query", "http.query"})
ALWAYS_REDACTED_KEY_PARTS = ("authorization", "cookie")

URL_KEYS = frozenset({"http.url", "url.full", "http.target", "url.path", "http.request.url"})
ROUTE_KEY = "http.route"

# Atributos que identifican al cliente o al host: se eliminan siempre (no eximibles).
DROPPED_KEYS = frozenset(
    {
        "net.peer.ip",
        "client.address",
        "net.sock.peer.addr",
        "http.client_ip",
        "http.user_agent",
        "user_agent.original",
        "http.server_name",
    }
)
# En spans de servidor son el host propio; en spans de cliente `server.address` es el destino.
SERVER_DROPPED_KEYS = frozenset({"http.host", "server.address"})

SQL_KEYS = frozenset({"db.statement", "db.query.text"})

_URL_WITH_QUERY = re.compile(r"(https?://[^\s?#]+)\?\S*")
_URL_PARTS = re.compile(
    r"^(?:(?P<scheme>[A-Za-z][A-Za-z0-9+.-]*):)?(?P<authority>//[^/]*)?(?P<path>.*)$"
)
_UUID_SEGMENT = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_LONG_HEX_SEGMENT = re.compile(r"^[0-9a-fA-F]{8,}$")
_ALPHANUMERIC_WITH_DIGITS = re.compile(r"^(?=[A-Za-z0-9]*\d)[A-Za-z0-9]+$")
_VERSION_SEGMENT = re.compile(r"^[vV]\d+$")
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_CREDENTIAL_HEADER = re.compile(
    r"(?i)\b(proxy-authorization|authorization|set-cookie|cookie)(\s*[:=]\s*)"
    r"(?:(?:bearer|basic)\s+)?[^\s,;]+"
)
_SQL_STRING_LITERAL = re.compile(r"'(?:[^']|'')*'")
_SQL_NUMBER_LITERAL = re.compile(r"(?<![\w$:.])\d+(?:\.\d+)?(?!\w)")


def strip_url_query(url: str) -> str:
    """Quita query string y fragmento de una URL o ruta."""
    return re.split(r"[?#]", url, maxsplit=1)[0]


def looks_like_identifier(segment: str) -> bool:
    """Indica si un segmento de ruta parece un identificador (digitos, UUID, hex o ID mixto)."""
    if _VERSION_SEGMENT.match(segment):
        return False
    return bool(
        segment.isdigit()
        or _UUID_SEGMENT.match(segment)
        or _LONG_HEX_SEGMENT.match(segment)
        or _ALPHANUMERIC_WITH_DIGITS.match(segment)
    )


def mask_path_identifiers(path: str) -> str:
    """Enmascara cada segmento de una ruta que parezca un identificador."""
    return "/".join(
        REDACTED if looks_like_identifier(segment) else segment for segment in path.split("/")
    )


def redact_url_path(url: str, route: str | None = None) -> str:
    """Quita query y fragmento; sustituye la ruta concreta por el patron o enmascara segmentos.

    Con patron conocido de un URL absoluto solo se conserva esquema y patron (sin host).
    """
    parts = _URL_PARTS.match(strip_url_query(url))
    scheme, authority, path = parts["scheme"], parts["authority"], parts["path"]
    if route is not None:
        return f"{scheme}://{route}" if authority is not None and scheme else route
    return f"{scheme + ':' if scheme else ''}{authority or ''}{mask_path_identifiers(path)}"


def redact_span_name(name: str, route: str | None = None) -> str:
    """Sustituye la ruta concreta que pueda traer el nombre del span (`GET /items/7`)."""
    return " ".join(
        (route or mask_path_identifiers(token)) if token.startswith("/") else token
        for token in name.split(" ")
    )


def parametrize_sql(statement: str) -> str:
    """Reemplaza literales de una sentencia SQL por `?`, conservando los parametros."""
    without_strings = _SQL_STRING_LITERAL.sub("?", statement)
    return _SQL_NUMBER_LITERAL.sub("?", without_strings)


def redact_text(text: str) -> str:
    """Limpia texto libre: query strings de URLs, correos y cabeceras de credenciales."""
    without_queries = _URL_WITH_QUERY.sub(r"\1", text)
    without_emails = _EMAIL.sub(REDACTED, without_queries)
    return _CREDENTIAL_HEADER.sub(rf"\1\2{REDACTED}", without_emails)


def redact_attribute(
    key: str, value: Any, allowed_keys: frozenset[str], route: str | None = None
) -> Any:
    """Devuelve el valor a exportar para un atributo (el original si no es sensible)."""
    lowered_key = key.lower()
    if lowered_key in ALWAYS_REDACTED_EXACT_KEYS or any(
        part in lowered_key for part in ALWAYS_REDACTED_KEY_PARTS
    ):
        return REDACTED
    if lowered_key in SQL_KEYS and isinstance(value, str):
        return parametrize_sql(value)
    if lowered_key in URL_KEYS and isinstance(value, str):
        return redact_url_path(value, route)
    if lowered_key not in allowed_keys and any(
        part in lowered_key for part in SENSITIVE_NAME_PARTS
    ):
        return REDACTED
    if isinstance(value, str):
        return redact_text(value)
    return value


def build_allowed_keys(allow_attributes: Iterable[str]) -> frozenset[str]:
    return OTEL_ALLOWED_ATTRIBUTES | {name.lower() for name in allow_attributes}


def redact_attributes(
    attributes: Mapping[str, Any],
    allowed_keys: frozenset[str],
    span_kind: SpanKind | None = None,
) -> dict:
    """Redacta un conjunto de atributos; elimina los de IP/user-agent/host y usa `http.route`."""
    route = attributes.get(ROUTE_KEY)
    route = route if isinstance(route, str) and route else None
    dropped_keys = DROPPED_KEYS
    if span_kind == SpanKind.SERVER:
        dropped_keys = dropped_keys | SERVER_DROPPED_KEYS
    return {
        key: redact_attribute(key, value, allowed_keys, route)
        for key, value in attributes.items()
        if key.lower() not in dropped_keys
    }


class RedactingSpanProcessor(SpanProcessor):
    """Redacta los spans terminados y luego los entrega al procesador que exporta."""

    def __init__(self, delegate: SpanProcessor, allow_attributes: Iterable[str] = ()) -> None:
        self._delegate = delegate
        self._allowed_keys = build_allowed_keys(allow_attributes)

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        self._delegate.on_start(span, parent_context)

    def on_end(self, span: ReadableSpan) -> None:
        self._redact_span(span)
        self._delegate.on_end(span)

    def shutdown(self) -> None:
        self._delegate.shutdown()

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return self._delegate.force_flush(timeout_millis)

    def _redact_span(self, span: ReadableSpan) -> None:
        route = (span.attributes or {}).get(ROUTE_KEY)
        span._name = redact_span_name(span.name, route if isinstance(route, str) else None)
        if span.attributes:
            span._attributes = self._rebuild_attributes(span.attributes, span.kind)
        span._events = [self._redact_event(event) for event in span.events]

    def _redact_event(self, event: Event) -> Event:
        return Event(
            name=event.name,
            attributes=redact_attributes(event.attributes or {}, self._allowed_keys),
            timestamp=event.timestamp,
        )

    def _rebuild_attributes(self, attributes: Attributes, span_kind: SpanKind):
        redacted = redact_attributes(attributes, self._allowed_keys, span_kind)
        original_type = type(attributes)
        try:
            return original_type(
                maxlen=getattr(attributes, "maxlen", None), attributes=redacted, immutable=True
            )
        except TypeError:
            return redacted


class RedactionLogFilter(logging.Filter):
    """Filtro de logs: devuelve una copia redactada del registro (no muta el original)."""

    _STANDARD_RECORD_KEYS = frozenset(logging.LogRecord("", 0, "", 0, "", (), None).__dict__) | {
        "message",
        "asctime",
        "taskName",
    }

    def __init__(self, allow_attributes: Iterable[str] = ()) -> None:
        super().__init__()
        self._allowed_keys = build_allowed_keys(allow_attributes)

    def filter(self, record: logging.LogRecord) -> logging.LogRecord:  # type: ignore[override]
        redacted_record = copy.copy(record)
        if isinstance(record.msg, str) or record.args:
            redacted_record.msg = redact_text(record.getMessage())
            redacted_record.args = ()
        for key, value in vars(record).items():
            if key not in self._STANDARD_RECORD_KEYS:
                setattr(redacted_record, key, redact_attribute(key, value, self._allowed_keys))
        return redacted_record
