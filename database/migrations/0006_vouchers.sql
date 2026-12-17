-- Vouchers de un solo uso que se cargan en el admin para un slot de esta maquina.
-- Se descargan en el stock-sync (como las reposiciones) y se canjean localmente,
-- asi que funcionan sin conexion. El uso se informa a la api con la venta
-- (ventas_locales.voucher_codigo).
-- Fechas en UTC con el mismo formato que strftime('%Y-%m-%dT%H:%M:%SZ', 'now').
CREATE TABLE IF NOT EXISTS vouchers (
    codigo TEXT PRIMARY KEY,
    voucher_id INTEGER,                    -- id en la api
    slot_num INTEGER NOT NULL,
    fecha_desde TEXT NOT NULL,
    fecha_hasta TEXT NOT NULL,
    venta_id INTEGER,                      -- ventas_locales.id donde se uso (NULL = disponible)
    fecha_uso TEXT
);

ALTER TABLE ventas_locales ADD COLUMN voucher_codigo TEXT;
