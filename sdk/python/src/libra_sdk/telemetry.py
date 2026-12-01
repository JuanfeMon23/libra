"""Activacion de la telemetria de Libra en una app FastAPI."""

import logging
import os
import re
import warnings
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.dependencies import DependencyConflictError
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.sqlalchemy import SQLAlchemyInstrumentor
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased

from libra_sdk.redaction import RedactingSpanProcessor, RedactionLogFilter

ENDPOINT_VARIABLE = "LIBRA_OTLP_ENDPOINT"
ENVIRONMENT_VARIABLE = "LIBRA_ENVIRONMENT"
SAMPLE_RATIO_VARIABLE = "LIBRA_SAMPLE_RATIO"
DEFAULT_ENVIRONMENT = "dev"
DEFAULT_SAMPLE_RATIO = 1.0
HEALTH_PATHS = ("/health", "/api/v1/health")
LOGGER = logging.getLogger("libra_sdk")
_sqlalchemy_skip_warned = False


@dataclass(frozen=True)
class Exporters:
    """Exportadores a usar en lugar de OTLP (por ejemplo en memoria, para pruebas)."""

    span_exporter: SpanExporter | None = None
    log_exporter: LogRecordExporter | None = None
    metric_reader: MetricReader | None = None


class Telemetry:
    """Manejador de la telemetria activa; `shutdown()` es idempotente."""

    def __init__(self, resource: Resource) -> None:
        self.resource = resource
        self._enabled = False
        self._tracer_provider: TracerProvider | None = None
        self._logger_provider: LoggerProvider | None = None
        self._meter_provider: MeterProvider | None = None
        self._cleanups: list[Callable[[], None]] = []
        self._instrumented: set[str] = set()

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def instrumented(self) -> frozenset[str]:
        """Instrumentaciones activas: subconjunto de fastapi, httpx, sqlalchemy y logging."""
        return frozenset(self._instrumented)

    def force_flush(self) -> None:
        for provider in (self._tracer_provider, self._logger_provider, self._meter_provider):
            if provider is not None:
                provider.force_flush()

    def shutdown(self) -> None:
        if not self._enabled:
            return
        self._enabled = False
        self._instrumented.clear()
        self.force_flush()
        for cleanup in reversed(self._cleanups):
            cleanup()
        self._cleanups.clear()
        for provider in (self._tracer_provider, self._logger_provider, self._meter_provider):
            if provider is not None:
                provider.shutdown()


def read_sample_ratio() -> float:
    raw_ratio = os.environ.get(SAMPLE_RATIO_VARIABLE, "").strip()
    try:
        return min(1.0, max(0.0, float(raw_ratio)))
    except ValueError:
        return DEFAULT_SAMPLE_RATIO


def build_otlp_exporters(endpoint: str) -> Exporters:
    base_endpoint = endpoint.rstrip("/")
    return Exporters(
        span_exporter=OTLPSpanExporter(endpoint=f"{base_endpoint}/v1/traces"),
        log_exporter=OTLPLogExporter(endpoint=f"{base_endpoint}/v1/logs"),
        metric_reader=PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{base_endpoint}/v1/metrics")
        ),
    )


def build_excluded_urls_pattern() -> str:
    return ",".join(rf"^(https?://[^/]+)?{re.escape(path)}/?(\?.*)?$" for path in HEALTH_PATHS)


def install_trace_context_record_factory() -> Callable[[], None]:
    """Anade `trace_id` y `span_id` (hex, vacios fuera de un span) a cada LogRecord."""
    previous_factory = logging.getLogRecordFactory()

    def build_record_with_trace_context(*args, **kwargs) -> logging.LogRecord:
        record = previous_factory(*args, **kwargs)
        span_context = trace.get_current_span().get_span_context()
        record.trace_id = (
            trace.format_trace_id(span_context.trace_id) if span_context.is_valid else ""
        )
        record.span_id = trace.format_span_id(span_context.span_id) if span_context.is_valid else ""
        return record

    logging.setLogRecordFactory(build_record_with_trace_context)

    def restore_factory() -> None:
        if logging.getLogRecordFactory() is build_record_with_trace_context:
            logging.setLogRecordFactory(previous_factory)

    return restore_factory


def instrument_sqlalchemy(telemetry: Telemetry, engine, tracer_provider: TracerProvider) -> None:
    """Instrumenta SQLAlchemy; si la version no esta soportada por OTel, lo omite con un aviso.

    `instrument()` no lanza ante un conflicto de version: registra un error y devuelve None, por
    eso se pide `raise_exception_on_conflict=True` para poder omitir solo esta instrumentacion.
    """
    global _sqlalchemy_skip_warned
    instrumentor = SQLAlchemyInstrumentor()
    sync_engine = getattr(engine, "sync_engine", engine)
    try:
        instrumentor.instrument(
            engine=sync_engine, tracer_provider=tracer_provider, raise_exception_on_conflict=True
        )
    except DependencyConflictError as conflict:
        if not _sqlalchemy_skip_warned:
            _sqlalchemy_skip_warned = True
            LOGGER.warning(
                "libra_sdk: se omite la instrumentacion de SQLAlchemy porque la version "
                "instalada no es compatible con OpenTelemetry (%s). FastAPI, httpx, logs y "
                "metricas siguen activos.",
                conflict,
            )
        return
    telemetry._cleanups.append(instrumentor.uninstrument)
    telemetry._instrumented.add("sqlalchemy")


def setup_telemetry(
    app: FastAPI,
    service_name: str,
    *,
    environment: str | None = None,
    version: str | None = None,
    engine=None,
    allow_attributes: Iterable[str] = (),
    exporters: Exporters | None = None,
) -> Telemetry:
    """Activa trazas, metricas RED y logs de Libra en `app`.

    Sin `LIBRA_OTLP_ENDPOINT` (y sin `exporters`) la telemetria queda apagada: no hace nada y
    no falla. `allow_attributes` solo exime atributos de la regla de redaccion por nombre.
    """
    resource_attributes = {
        "service.name": service_name,
        "deployment.environment": environment
        or os.environ.get(ENVIRONMENT_VARIABLE, "").strip()
        or DEFAULT_ENVIRONMENT,
    }
    if version:
        resource_attributes["service.version"] = version
    telemetry = Telemetry(Resource.create(resource_attributes))

    endpoint = os.environ.get(ENDPOINT_VARIABLE, "").strip()
    if exporters is None:
        if not endpoint:
            return telemetry
        exporters = build_otlp_exporters(endpoint)

    resource = telemetry.resource
    tracer_provider = TracerProvider(
        resource=resource, sampler=ParentBased(TraceIdRatioBased(read_sample_ratio()))
    )
    if exporters.span_exporter is not None:
        tracer_provider.add_span_processor(
            RedactingSpanProcessor(
                BatchSpanProcessor(exporters.span_exporter), allow_attributes=allow_attributes
            )
        )
    meter_provider = MeterProvider(
        resource=resource,
        metric_readers=[exporters.metric_reader] if exporters.metric_reader else [],
    )
    logger_provider = LoggerProvider(resource=resource)
    if exporters.log_exporter is not None:
        logger_provider.add_log_record_processor(BatchLogRecordProcessor(exporters.log_exporter))

    telemetry._tracer_provider = tracer_provider
    telemetry._meter_provider = meter_provider
    telemetry._logger_provider = logger_provider

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        excluded_urls=build_excluded_urls_pattern(),
    )
    telemetry._cleanups.append(lambda: FastAPIInstrumentor.uninstrument_app(app))

    HTTPXClientInstrumentor().instrument(tracer_provider=tracer_provider)
    telemetry._cleanups.append(HTTPXClientInstrumentor().uninstrument)
    telemetry._instrumented.update({"fastapi", "httpx"})

    instrument_sqlalchemy(telemetry, engine, tracer_provider)

    telemetry._cleanups.append(install_trace_context_record_factory())

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        log_handler = LoggingHandler(logger_provider=logger_provider)
    log_handler.addFilter(RedactionLogFilter(allow_attributes=allow_attributes))
    root_logger = logging.getLogger()
    root_logger.addHandler(log_handler)
    telemetry._cleanups.append(lambda: root_logger.removeHandler(log_handler))

    telemetry._instrumented.add("logging")
    telemetry._enabled = True
    return telemetry
