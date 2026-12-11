-- Ventas que la api rechazo al sincronizar: quedan registradas con el motivo.
-- sincronizada: 0 pendiente, 1 sincronizada, 2 rechazada por la api (se dejo de reintentar)
ALTER TABLE ventas_locales ADD COLUMN sync_error TEXT;
ALTER TABLE ventas_locales ADD COLUMN sync_intentos INTEGER NOT NULL DEFAULT 0;
