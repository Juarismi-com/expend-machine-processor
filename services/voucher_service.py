"""Vouchers de un solo uso por slot.

El admin los carga en la api; el stock-sync los descarga a la tabla local `vouchers`
(ver aplicar_remotos) y la maquina los canjea sin depender de la api. El uso vuelve
a la api con la venta (ventas_locales.voucher_codigo).
"""
import logging
import threading
import time
from contextlib import closing
from datetime import datetime, timezone

from database.conn import connect

logger = logging.getLogger(__name__)

NOW_UTC = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"

# motivo de rechazo -> mensaje para el cliente
MOTIVO_INVALIDO = "VOUCHER_INVALIDO"      # no existe en esta maquina
MOTIVO_OTRO_SLOT = "VOUCHER_OTRO_SLOT"    # es de otro producto/slot
MOTIVO_USADO = "VOUCHER_USADO"
MOTIVO_NO_VIGENTE = "VOUCHER_NO_VIGENTE"  # todavia no empezo el periodo
MOTIVO_VENCIDO = "VOUCHER_VENCIDO"
MOTIVO_BLOQUEADO = "VOUCHER_BLOQUEADO"    # demasiados codigos invalidos seguidos

MENSAJES = {
    MOTIVO_INVALIDO: "El código del voucher no es válido",
    MOTIVO_OTRO_SLOT: "El voucher no corresponde a este producto",
    MOTIVO_USADO: "El voucher ya fue utilizado",
    MOTIVO_NO_VIGENTE: "El voucher todavía no está vigente",
    MOTIVO_VENCIDO: "El voucher está vencido",
    MOTIVO_BLOQUEADO: "Demasiados códigos incorrectos, intente de nuevo en unos minutos",
}

# Los codigos son numericos: tras MAX_FALLOS codigos inexistentes seguidos se
# bloquea el canje por BLOQUEO_SEGUNDOS para que no se puedan adivinar probando
MAX_FALLOS = 5
BLOQUEO_SEGUNDOS = 300
_lock = threading.Lock()
_fallos = 0
_bloqueado_hasta = 0.0


def normalizar(codigo):
    return "".join(str(codigo or "").split()).replace("-", "")


def _utc(valor):
    """ISO de la api ("2026-12-20T03:00:00.000Z") -> "2026-12-20T03:00:00Z"."""
    fecha = datetime.fromisoformat(str(valor).replace("Z", "+00:00"))
    if fecha.tzinfo is None:
        fecha = fecha.replace(tzinfo=timezone.utc)
    return fecha.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def aplicar_remotos(conn, vouchers):
    """Deja en la tabla local los vouchers disponibles que manda la api.

    Los que ya se usaron aca no se tocan (la api puede seguir mandandolos hasta
    recibir la venta). Los no usados que la api ya no manda (anulados o vencidos)
    se borran. Corre dentro de la transaccion del sync.
    """
    codigos = []
    for v in vouchers:
        try:
            codigo = normalizar(v["codigo"])
            fila = (codigo, v.get("id"), int(v["slot_num"]), _utc(v["fecha_desde"]), _utc(v["fecha_hasta"]))
        except (KeyError, TypeError, ValueError) as e:
            logger.warning("Voucher invalido desde la api, se ignora: %s (%s)", v, e)
            continue
        codigos.append(codigo)
        conn.execute(
            """INSERT INTO vouchers (codigo, voucher_id, slot_num, fecha_desde, fecha_hasta)
               VALUES (?, ?, ?, ?, ?)
               ON CONFLICT(codigo) DO UPDATE SET
                   voucher_id = excluded.voucher_id,
                   slot_num = excluded.slot_num,
                   fecha_desde = excluded.fecha_desde,
                   fecha_hasta = excluded.fecha_hasta""",
            fila,
        )

    placeholders = ",".join("?" * len(codigos))
    filtro = f"AND codigo NOT IN ({placeholders})" if codigos else ""
    cur = conn.execute(f"DELETE FROM vouchers WHERE venta_id IS NULL {filtro}", codigos)
    return len(codigos), cur.rowcount


def canjear(codigo, venta_id, slot_num):
    """Marca el voucher como usado por la venta. Retorna None si se canjeo, o el motivo."""
    global _fallos, _bloqueado_hasta
    codigo = normalizar(codigo)

    with _lock:
        if _bloqueado_hasta > time.time():
            return MOTIVO_BLOQUEADO

        with closing(connect()) as conn, conn:
            cur = conn.execute(
                f"""UPDATE vouchers SET venta_id = ?, fecha_uso = {NOW_UTC}
                    WHERE codigo = ? AND slot_num = ? AND venta_id IS NULL
                      AND {NOW_UTC} BETWEEN fecha_desde AND fecha_hasta""",
                (venta_id, codigo, slot_num),
            )
            if cur.rowcount == 1:
                conn.execute("UPDATE ventas_locales SET voucher_codigo = ? WHERE id = ?", (codigo, venta_id))
                _fallos = 0
                return None

            row = conn.execute(
                f"""SELECT slot_num, venta_id, fecha_desde > {NOW_UTC} AS antes,
                           fecha_hasta < {NOW_UTC} AS despues
                    FROM vouchers WHERE codigo = ?""",
                (codigo,),
            ).fetchone()

        if row is None:
            _fallos += 1
            logger.warning("Voucher inexistente (%s/%s)", _fallos, MAX_FALLOS)
            if _fallos >= MAX_FALLOS:
                _fallos = 0
                _bloqueado_hasta = time.time() + BLOQUEO_SEGUNDOS
            return MOTIVO_INVALIDO
        if row["venta_id"] is not None:
            return MOTIVO_USADO
        if row["slot_num"] != slot_num:
            return MOTIVO_OTRO_SLOT
        if row["antes"]:
            return MOTIVO_NO_VIGENTE
        return MOTIVO_VENCIDO
