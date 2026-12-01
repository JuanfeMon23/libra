-- Telemetría del harness Ying en PostgreSQL (decisión del usuario 2026-12-01: «el mismo PostgreSQL puede servirnos»).
-- Idempotente: lo aplica `ying telemetry setup` y cada envío lo da por supuesto.
--
-- Por qué así:
--   * Particionada por mes: la tabla crece con el tiempo, pero la retención borra particiones enteras
--     (DROP TABLE, instantáneo) en vez de DELETE fila a fila, y las consultas por fecha solo leen los meses pedidos.
--   * Columnas tipadas para lo que se filtra siempre (fecha, tipo, sesión, agente) y JSONB para el resto,
--     así un evento nuevo no exige migración.
--   * Solo metadatos: nunca texto de prompts, briefs ni comandos.

CREATE TABLE IF NOT EXISTS events (
    ts          timestamptz NOT NULL,
    tipo        text        NOT NULL,
    sesion      text        NOT NULL DEFAULT '',
    agente_id   text        NOT NULL DEFAULT '',
    agente      text        NOT NULL DEFAULT '',
    datos       jsonb       NOT NULL DEFAULT '{}'::jsonb,
    evento_id   text        NOT NULL,
    PRIMARY KEY (evento_id, ts)
) PARTITION BY RANGE (ts);

CREATE INDEX IF NOT EXISTS events_tipo_ts ON events (tipo, ts);
CREATE INDEX IF NOT EXISTS events_sesion ON events (sesion);

COMMENT ON TABLE events IS 'Eventos del harness Ying (hooks): una partición por mes; ver ~/.claude/telemetry/schema.sql';

-- Crea la partición del mes que contiene `instante` si no existe.
CREATE OR REPLACE FUNCTION ensure_month_partition(instante timestamptz) RETURNS text
LANGUAGE plpgsql AS $$
DECLARE
    inicio date := date_trunc('month', instante)::date;
    nombre text := format('events_%s', to_char(inicio, 'YYYY_MM'));
BEGIN
    EXECUTE format('CREATE TABLE IF NOT EXISTS %I PARTITION OF events FOR VALUES FROM (%L) TO (%L)',
                   nombre, inicio, (inicio + interval '1 month')::date);
    RETURN nombre;
END $$;

-- Borra las particiones anteriores a `meses` meses atrás. Devuelve cuántas borró.
CREATE OR REPLACE FUNCTION drop_old_partitions(meses integer) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    limite date := (date_trunc('month', now()) - make_interval(months => meses))::date;
    particion record;
    borradas integer := 0;
BEGIN
    FOR particion IN
        SELECT c.relname FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        JOIN pg_class p ON p.oid = i.inhparent
        WHERE p.relname = 'events' AND c.relname ~ '^events_\d{4}_\d{2}$'
    LOOP
        IF to_date(substr(particion.relname, 8), 'YYYY_MM') < limite THEN
            EXECUTE format('DROP TABLE %I', particion.relname);
            borradas := borradas + 1;
        END IF;
    END LOOP;
    RETURN borradas;
END $$;
