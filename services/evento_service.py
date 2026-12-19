import json
import logging
import uuid
from contextlib import closing

from database.conn import connect

logger = logging.getLogger(__name__)

# Los eventos ya subidos a la api se borran de la maquina despues de estos dias
EVENTOS_RETENCION_DIAS = 30


def registrar(tipo, mensaje, nivel="ERROR", venta_id=None, detalle=None):
    """Guarda un evento en la base local; el sync lo sube a la api.

    Nunca lanza: un fallo al registrar el evento no puede cortar una venta.
    venta_id es el id local (ventas_locales.id); se guarda el uuid para cruzarlo en la api.
    """
    try:
        detalle_json = json.dumps(detalle, ensure_ascii=False, default=str) if detalle is not None else None
        with closing(connect()) as conn, conn:
            venta_uuid = None
            if venta_id is not None:
                row = conn.execute("SELECT uuid FROM ventas_locales WHERE id = ?", (venta_id,)).fetchone()
                venta_uuid = row["uuid"] if row else None
            conn.execute(
                """INSERT INTO eventos (uuid, nivel, tipo, mensaje, detalle, venta_uuid)
                   VALUES (?, ?, ?, ?, ?, ?)""",
                (str(uuid.uuid4()), nivel, tipo, str(mensaje), detalle_json, venta_uuid),
            )
    except Exception:
        logger.exception("No se pudo registrar el evento %s: %s", tipo, mensaje)


def existe(tipo, venta_id):
    """True si ya hay un evento de ese tipo para la venta local."""
    with closing(connect()) as conn:
        row = conn.execute(
            """SELECT 1 FROM eventos e JOIN ventas_locales v ON v.uuid = e.venta_uuid
               WHERE e.tipo = ? AND v.id = ? LIMIT 1""",
            (tipo, venta_id),
        ).fetchone()
    return row is not None


def pendientes(conn, desde_id, limit):
    return conn.execute(
        """SELECT id, uuid, nivel, tipo, mensaje, detalle, venta_uuid, fecha
           FROM eventos WHERE sincronizado = 0 AND id > ? ORDER BY id LIMIT ?""",
        (desde_id, limit),
    ).fetchall()


def marcar_sincronizados(conn, uuids):
    with conn:
        conn.executemany("UPDATE eventos SET sincronizado = 1 WHERE uuid = ?", [(u,) for u in uuids])


def purgar_viejos(conn):
    with conn:
        conn.execute(
            f"""DELETE FROM eventos WHERE sincronizado = 1
                AND fecha < strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-{EVENTOS_RETENCION_DIAS} days')"""
        )


def list_eventos(limit=100):
    with closing(connect()) as conn:
        rows = conn.execute("SELECT * FROM eventos ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(r) for r in rows]
