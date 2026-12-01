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
