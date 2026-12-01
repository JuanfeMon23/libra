#!/bin/sh
# Se ejecuta una sola vez, al crear el volumen (docker-entrypoint-initdb.d). Contraseñas desde el entorno.
set -eu

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
    -v telemetry_password="$YING_TELEMETRY_PASSWORD" <<'SQL'
CREATE ROLE ying_telemetry LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :'telemetry_password';
CREATE DATABASE ying_telemetry OWNER ying_telemetry;
SQL

# El esquema lo aplica el propio rol para que sea dueño de la tabla y sus particiones.
psql -v ON_ERROR_STOP=1 --username ying_telemetry --dbname ying_telemetry \
    --file /opt/harness-db/schema.sql

# Particiones del mes en curso y del siguiente, para que los primeros inserts no fallen.
psql -v ON_ERROR_STOP=1 --username ying_telemetry --dbname ying_telemetry <<'SQL'
SELECT ensure_month_partition(now());
SELECT ensure_month_partition(now() + interval '1 month');
SQL
