-- Giro extra pedido por el cliente con "No recibi mi producto" (uno solo por venta).
-- NULL = no se uso. Ver venta_local_service.tomar_reintento_cliente.
ALTER TABLE ventas_locales ADD COLUMN reintento_cliente TEXT;
