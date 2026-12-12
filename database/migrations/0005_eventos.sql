-- Registro de errores/eventos de la maquina (timeouts de Bancard, fallos de despacho, etc.).
-- Se guardan primero en la maquina y el sync los sube a la api (idempotente por uuid).
-- nivel: ERROR, WARNING, INFO
-- sincronizado: 0 pendiente, 1 subido a la api
CREATE TABLE IF NOT EXISTS eventos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    uuid TEXT NOT NULL UNIQUE,
    nivel TEXT NOT NULL DEFAULT 'ERROR',
    tipo TEXT NOT NULL,                    -- ej. BANCARD_TIMEOUT, BANCARD_ERROR, DESPACHO_ERROR
    mensaje TEXT NOT NULL,
    detalle TEXT,                          -- json con datos extra (url, duracion_ms, respuesta...)
    venta_uuid TEXT,                       -- ventas_locales.uuid si el evento es de una venta
    fecha TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now')),  -- UTC
    sincronizado BOOLEAN NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_eventos_sync ON eventos (sincronizado, id);
