import hmac
import logging
import threading
import time
from flask import Blueprint, jsonify, request
import env
from env import APP_PLATFORM, MODO_RELES, AUTH_TOKEN
from services import stock_service
from services.despacho_config import SENSOR_CAIDA, segundos_despacho

slot_bp = Blueprint('slots', __name__)
logger = logging.getLogger(__name__)

# Despacho forzado: segundos que gira la espiral sin mirar el sensor
FORZAR_SEGUNDOS_DEFAULT = 2
FORZAR_SEGUNDOS_MAX = 2

# Clave del despacho forzado: el AUTH_TOKEN completo o un PIN corto para el kiosko.
# El PIN es FORZAR_PIN de env.py, o por defecto los primeros 6 caracteres del AUTH_TOKEN.
FORZAR_PIN = str(getattr(env, "FORZAR_PIN", "") or (AUTH_TOKEN or "")[:6])
# Tras FORZAR_MAX_FALLOS claves incorrectas seguidas se bloquea por FORZAR_BLOQUEO_SEGUNDOS
FORZAR_MAX_FALLOS = 5
FORZAR_BLOQUEO_SEGUNDOS = 300
_forzar_lock = threading.Lock()
_forzar_fallos = 0
_forzar_bloqueado_hasta = 0.0

if APP_PLATFORM == "raspberry":
    from services.slot_service import activar_espiral_en_low, activar_espilar_en_high


def _activar(fila, columna, segundos, forzado=False):
    """Retorna {detectado, sensor_bloqueado, sensor_liberado}, o None fuera de la raspberry."""
    if APP_PLATFORM == "raspberry":
        if MODO_RELES == 1:
            return activar_espilar_en_high(fila, columna, segundos, forzado)
        return activar_espiral_en_low(fila, columna, segundos, forzado)
    return None


@slot_bp.route('/config', methods=['GET'])
def get_gpio_config():
    """Configuracion GPIO (fila/columna) descargada del admin, con producto y stock"""
    return jsonify([
        {
            "slot_num": s["slot_num"],
            "producto_id": s["producto_id"],
            "stock": s["stock"],
            "fila": s["fila"],
            "columna": s["columna"],
            "fecha_sync": s["fecha_sync"],
        }
        for s in stock_service.list_slots()
    ])


@slot_bp.route('/<int:slot_num>', methods=['GET'])
def get_slot_by_slot_id(slot_num):
    """Prueba de despacho de un slot con su configuracion GPIO local"""
    slot = stock_service.get_slot(slot_num)
    if slot is None:
        return jsonify({"error": "Slot no sincronizado todavia"}), 404
    if slot['fila'] is None or slot['columna'] is None:
        return jsonify({"error": "Slot sin fila/columna configurada"}), 409

    # mismo giro que una venta: sirve para calibrar ESPIRAL_SEGUNDOS_SIN_SENSOR
    segundos = segundos_despacho()
    try:
        sensor = _activar(slot['fila'], slot['columna'], segundos)
    except Exception as e:
        return jsonify({"error": "Error al activar el slot", "details": str(e)}), 500

    return jsonify({
        "status": "ok",
        "slot_num": slot_num,
        "fila": slot['fila'],
        "columna": slot['columna'],
        "segundos": segundos,
        "sensor_caida": SENSOR_CAIDA,
        "detectado": sensor["detectado"] if sensor else None,
    })


@slot_bp.route('/<int:fila>/<int:columna>', methods=['GET'])
def get_slot_by_fila_columna(fila, columna):
    """Prueba directa de un par de pines (para descubrir el cableado)"""
    try:
        _activar(fila, columna, 20)
        return jsonify({
            "status": "ok",
            "fila": fila,
            "columna": columna
        })
    except Exception as e:
        return jsonify({"error": "Error inesperado", "details": str(e)}), 500


def _validar_clave_forzar(authorization):
    """Valida "Bearer <AUTH_TOKEN o FORZAR_PIN>". Retorna una respuesta de error o None."""
    global _forzar_fallos, _forzar_bloqueado_hasta
    with _forzar_lock:
        restante = _forzar_bloqueado_hasta - time.time()
        if restante > 0:
            return jsonify({"error": f"Bloqueado por claves incorrectas, reintente en {int(restante) + 1} segundos"}), 429

        clave = authorization[7:] if authorization.startswith("Bearer ") else ""
        validas = [c for c in (AUTH_TOKEN, FORZAR_PIN) if c]
        if clave and any(hmac.compare_digest(clave.encode(), str(c).encode()) for c in validas):
            _forzar_fallos = 0
            return None

        _forzar_fallos += 1
        logger.warning("Despacho forzado: clave incorrecta (%s/%s)", _forzar_fallos, FORZAR_MAX_FALLOS)
        if _forzar_fallos >= FORZAR_MAX_FALLOS:
            _forzar_fallos = 0
            _forzar_bloqueado_hasta = time.time() + FORZAR_BLOQUEO_SEGUNDOS
        return jsonify({"error": "Unauthorized"}), 401


@slot_bp.route('/<int:slot_num>/forzar', methods=['POST'])
def forzar_despacho(slot_num):
    """Despacho forzado (tecnico/admin) para destrabar un producto atascado.

    Gira hasta segundos. Si el sensor esta libre corta al detectar la caida; si ya esta
    tapado (ej. por el producto atascado) lo ignora y gira el tiempo completo.
    No registra venta. Por defecto no descuenta stock: el producto atascado ya se desconto
    en la venta original.
    body (opcional): {"segundos": 2, "descontar_stock": false, "motivo": "..."}
    """
    error = _validar_clave_forzar(request.headers.get("Authorization", ""))
    if error:
        return error

    data = request.get_json(silent=True) or {}
    segundos = data.get("segundos", FORZAR_SEGUNDOS_DEFAULT)
    if not isinstance(segundos, (int, float)) or isinstance(segundos, bool) \
            or not 0 < segundos <= FORZAR_SEGUNDOS_MAX:
        return jsonify({"error": f"segundos debe ser un numero entre 0 y {FORZAR_SEGUNDOS_MAX}"}), 400
    descontar = data.get("descontar_stock", False) is True
    motivo = str(data.get("motivo") or "sin motivo")[:200]

    slot = stock_service.get_slot(slot_num)
    if slot is None:
        return jsonify({"error": "Slot no sincronizado todavia"}), 404
    if slot['fila'] is None or slot['columna'] is None:
        return jsonify({"error": "Slot sin fila/columna configurada"}), 409

    logger.warning("Despacho forzado slot=%s segundos=%s descontar_stock=%s motivo=%s",
                   slot_num, segundos, descontar, motivo)
    try:
        sensor = _activar(slot['fila'], slot['columna'], segundos, forzado=True)
    except Exception as e:
        return jsonify({"error": "Error al activar el slot", "details": str(e)}), 500

    logger.warning("Despacho forzado slot=%s resultado sensor=%s", slot_num, sensor)

    # el stock nuevo llega a la api en el proximo sync
    stock_descontado = descontar and stock_service.descontar_stock(slot_num)
    if descontar and not stock_descontado:
        logger.warning("Despacho forzado slot=%s: no se pudo descontar stock (stock en 0?)", slot_num)

    return jsonify({
        "status": "ok",
        "slot_num": slot_num,
        "segundos": segundos,
        "stock_descontado": stock_descontado,
        "motivo": motivo,
        # detectado: true cayo, false no se vio caer, null sensor bloqueado (no se sabe)
        "detectado": sensor["detectado"] if sensor else None,
        "sensor_bloqueado": sensor["sensor_bloqueado"] if sensor else None,
        "sensor_liberado": sensor["sensor_liberado"] if sensor else None,
    })
