# Infraestructura de observabilidad de Libra

## Requisitos

- Docker Desktop con Compose v2.
- PowerShell (Windows) para los scripts de `scripts/`.

## Cómo correr

```powershell
powershell -File infra/scripts/write-env.ps1                 # una vez: crea infra/.env y la línea de pgpass.conf
docker compose -f infra/compose.yaml up -d
powershell -File infra/scripts/smoke.ps1                     # verifica todo; sale ≠ 0 si algo falla
```

| Qué | Dónde |
|---|---|
| Grafana | http://127.0.0.1:3900 |
| OTLP gRPC / HTTP (desde el host) | `127.0.0.1:4317` / `127.0.0.1:4318` |
| OTLP desde otros contenedores | red Docker `libra`, `http://lgtm:4318` |
| Postgres del harness (desde el host) | `127.0.0.1:5442`, base y rol `ying_telemetry` |

Los puertos solo escuchan en 127.0.0.1. Fuentes de datos y tableros se versionan en `infra/grafana/`; los tableros están en una carpeta por proyecto (`grafana/dashboards/<Proyecto>/`). La redacción de datos sensibles del collector está en `infra/otelcol/redact.yaml`.

## Tableros de Ying

Dos tableros en la carpeta «Ying» de Grafana, cada uno con un panel «Cómo leer este tablero» y una descripción en español en cada panel (el icono «i»):

- **Ying · harness** (`ying-harness`, fuente Postgres `ying-harness`): resumen, subagentes, reglas, verificación, RAG y hooks (lógica interna). Variable `Sesión`; el enlace «Claude Code · misma sesión» abre `claude-code` con esa sesión.
- **Claude Code** (`claude-code`, fuentes Prometheus y Loki): costo, tokens y caché, latencia de la API, herramientas, duración real de los hooks y actividad. Variable `Sesión` (sale de `claude_code_session_count_total`, no de Loki: `session_id` es metadato estructurado y Loki no lo lista como etiqueta).

Los JSON son la fuente; se generaron a mano con consultas verificadas contra datos reales. Los contadores de Claude Code son acumulados y cada sesión es una serie nueva (`session_id`), así que `increase()` pierde el salto inicial de cada sesión: los paneles usan `max_over_time(ventana) - max_over_time(ventana anterior)`. Un panel diario muestra el día en curso al cerrar (UTC); lo de hoy está en «Costo últimas 24 h» y «Costo por hora». `tool_result` no trae `session_id`, así que los paneles de herramientas no obedecen la variable de sesión.

## Retención de datos (30 días)

`compose.yaml` fija la retención de los tres almacenes del contenedor `lgtm` con las variables `*_EXTRA_ARGS` de la imagen (no se pierde el resto de su configuración). Todo sale de una sola variable, `LGTM_RETENTION` (por defecto `720h` = 30 días):

| Almacén | Mecanismo |
|---|---|
| Prometheus | `--storage.tsdb.retention.time` |
| Loki | `-store.retention` con el compactor con borrado (`-compactor.retention-enabled=true`, `-compactor.delete-request-store=filesystem`) |
| Tempo 3 | `-backend-scheduler.provider.work.compaction.block-retention` y `-backend-worker.compaction.block-retention` (por defecto de la imagen: 14 días) |

Para cambiarla: añade `LGTM_RETENTION=1440h` (60 días) a `infra/.env` y recrea el contenedor con `docker compose -f infra/compose.yaml up -d lgtm`; el smoke espera 30 días, ajústalo si cambias el valor. Los datos del harness (Postgres) tienen su propia retención por particiones mensuales (`drop_old_partitions`), no la de `LGTM_RETENTION`.

Tamaño del volumen `libra-observability_lgtm-data` el 2026-12-01: 549 MB (Grafana 448 MB, Pyroscope 76 MB, Prometheus 2,6 MB, Tempo 2,5 MB, Loki 0,6 MB); `harness-db-data`: 66 MB. Medirlo: `docker system df -v` o `docker exec libra-observability-lgtm-1 du -sh /data/*`. El grueso es la base y los plugins de Grafana, que no crecen con la retención.
