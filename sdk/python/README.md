# libra_sdk

SDK de telemetria de Libra para backends FastAPI: trazas, metricas RED y logs por OTLP (HTTP/protobuf), con redaccion de datos sensibles activada por defecto.

## Requisitos

- Python >= 3.12
- FastAPI. SQLAlchemy es opcional y el SDK no fija su version. La instrumentacion de OpenTelemetry soporta `sqlalchemy >= 1.0, < 2.1`; con una version fuera de rango se omite solo esa instrumentacion con un warning (una vez) y el resto sigue activo. `Telemetry.instrumented` (frozenset: `fastapi`, `httpx`, `sqlalchemy`, `logging`) indica cuales quedaron activas.

## Instalacion (por tag de git)

```bash
uv add "libra-sdk @ git+https://github.com/JuanfeMon23/libra@vX.Y.Z#subdirectory=sdk/python"
```

## Uso

```python
from contextlib import asynccontextmanager

from fastapi import FastAPI
from libra_sdk import setup_telemetry

from app.core.database import engine  # opcional


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    telemetry.shutdown()  # idempotente


app = FastAPI(lifespan=lifespan)
telemetry = setup_telemetry(app, "mi-servicio", version="1.0.0", engine=engine)
```

`setup_telemetry(app, service_name, *, environment=None, version=None, engine=None, allow_attributes=())` devuelve un `Telemetry`. Se instrumentan FastAPI (spans de servidor y metricas de duracion/conteo/errores), SQLAlchemy (el motor async si se pasa `engine`) y httpx (propaga `traceparent` W3C hacia Leo e Incubus). Las rutas `/health` y `/api/v1/health` no se trazan. Cada registro de `logging` recibe `trace_id` y `span_id` (usables en un formatter como `%(trace_id)s`) y se exporta por OTLP.

## Configuracion (variables de entorno)

| Variable | Efecto |
|---|---|
| `LIBRA_OTLP_ENDPOINT` | Base OTLP/HTTP, p. ej. `http://collector:4318`. Si falta o esta vacia, la telemetria queda apagada: no hace nada y no falla. |
| `LIBRA_ENVIRONMENT` | `deployment.environment` (por defecto `dev`). |
| `LIBRA_SAMPLE_RATIO` | Proporcion de trazas muestreadas, 0 a 1 (por defecto `1.0`). |

## Redaccion por defecto

Antes de exportar, un `SpanProcessor` y un filtro de logs enmascaran con `[REDACTED]`: query strings de URLs, `user.email`, `enduser.id`, cabeceras Authorization/Cookie/Set-Cookie, cualquier atributo cuyo nombre contenga `document`, `password`, `token`, `secret`, `email`, `phone` o `name` (salvo `service.name`, `span.name` y otros estandar de OTel), y los valores literales de `db.statement` (queda la forma con parametros). No se puede desactivar. `allow_attributes=["app.display_name"]` solo exime atributos de la regla por nombre; las categorias explicitas (correo, `enduser.id`, cabeceras de autenticacion) no son eximibles.

Tambien son obligatorias (no eximibles con `allow_attributes`): la ruta concreta se sustituye por el patron `http.route` en `http.target`, `http.url`, `url.full`, `url.path` y el nombre del span (sin patron, p. ej. en httpx hacia Leo o Incubus, cada segmento que parece un identificador pasa a `[REDACTED]`), y se eliminan `net.peer.ip`, `client.address`, `net.sock.peer.addr`, `http.client_ip`, `http.user_agent`, `user_agent.original`, `http.server_name` y, en spans de servidor, `http.host` y `server.address`.

## Desarrollo

```bash
uv sync
uv run pytest -q
uv run ruff check . && uv run ruff format --check .
```
