from env import BANCARD_API_URL, APP_PLATFORM, MODO_RELES
import requests
import logging
import threading
import time
from services import stock_service, venta_local_service, evento_service, voucher_service
from services.venta_local_service import VentaError, NOTA_SIN_ENTREGA, MOTIVO_SENSOR
from services.stock_sync_service import request_sync
from services.despacho_config import SENSOR_CAIDA, segundos_despacho

# Configuración de logging
logger = logging.getLogger(__name__)

# Constantes
DEFAULT_TIMEOUT = 20
# Al POS no se le pone limite de espera de la respuesta: el resultado del cobro
# (aprobado o no) lo decide el POS. Si cortaramos antes, la venta quedaba
# rechazada aunque Bancard la terminara cobrando. Solo se limita la conexion:
# si no se puede conectar, el pedido nunca llego al POS y no hubo cobro.
BANCARD_CONNECT_TIMEOUT = 10
# Una respuesta de Bancard que tarda mas que esto queda registrada como evento (WARNING)
BANCARD_LENTO_SEGUNDOS = 60
# Si el sensor no ve caer el producto se gira una vez mas (producto trabado en
# la punta de la espiral). Uno solo: si el producto si cayo y el sensor no lo
# vio, cada reintento entrega otro producto.
DESPACHO_REINTENTOS = 1
DESPACHO_PAUSA_REINTENTO_SEGUNDOS = 1
# Un solo giro a la vez: el reintento pedido por el cliente no puede cruzarse con
# el despacho de otra venta (al terminar cada giro se liberan todos los pines)
_motor_lock = threading.Lock()

if (APP_PLATFORM == "raspberry"):
    from services.slot_service import activar_espiral_en_low, activar_espilar_en_high, sensor_tapado


# La venta se ejecuta completa en la maquina (sqlite local): no depende de la api.
# El sync en segundo plano la sube a la api (ver stock_sync_service).

def create_pending_vending(slot_num):
    """Registra la venta pendiente localmente. Retorna (body, status)."""
    try:
        return venta_local_service.crear_venta(slot_num), 200
    except VentaError as e:
        return {"message": e.message}, e.status

def _activar_rele(fila, columna):
    """Gira la espiral. Retorna el resultado del sensor (ver slot_service._resultado),
    None si no es raspberry (no hay motor), o lanza la excepcion si el motor fallo."""
    logger.info("_activar_rele llamado: fila=%s columna=%s platform=%s", fila, columna, APP_PLATFORM)
    if APP_PLATFORM != "raspberry":
        logger.warning("Relé NO activado: APP_PLATFORM='%s' (debe ser 'raspberry')", APP_PLATFORM)
        return None

    segundos = segundos_despacho()
    logger.info("Activando relé: fila=%s columna=%s modo=%s segundos=%s sensor=%s",
                fila, columna, MODO_RELES, segundos, SENSOR_CAIDA)
    with _motor_lock:
        if MODO_RELES == 1:
            resultado = activar_espilar_en_high(fila, columna, segundos)
        else:
            resultado = activar_espiral_en_low(fila, columna, segundos)
    logger.info("Relé activado: fila=%s columna=%s resultado=%s", fila, columna, resultado)
    return resultado

def _sensor_tapado():
    """True si el sensor de caida esta tapado con la espiral quieta. False fuera de la raspberry."""
    if APP_PLATFORM != "raspberry":
        return False
    with _motor_lock:
        return sensor_tapado(MODO_RELES == 1)

def _despachar(fila, columna, slot_num, vending_id=None):
    """Despacha el producto ya cobrado.

    Retorna {"entregado": bool, "motivo": str|None, "reintentos": int}.

    Antes un fallo del motor solo quedaba en el log: la venta quedaba aceptada
    y el cliente pagaba sin recibir nada sin que nadie se enterara. Ahora el
    resultado vuelve al front y queda en las notas de la venta (se sincronizan
    a la api).

    En una maquina sin sensor (SENSOR_CAIDA = False) se gira una vez el tiempo
    fijo y se toma como entregado sin confirmar ("sin_sensor": True).

    Si el motor giro pero el sensor no vio la caida, se gira hasta
    DESPACHO_REINTENTOS veces mas, salvo que el sensor este tapado (algo quedo
    delante: girar de nuevo puede entregar un segundo producto). Un fallo del
    motor no se reintenta.
    """
    try:
        resultado = _activar_rele(fila, columna)
    except Exception as e:
        # el motor no giro: el producto sigue en el slot, no se descuenta stock
        logger.exception("Error al activar relé (fila=%s columna=%s)", fila, columna)
        return {"entregado": False, "motivo": f"Fallo del motor: {e}", "reintentos": 0}

    # Se descuenta una unidad por venta, con o sin reintento: el producto
    # salio o quedo trabado, en los dos casos ya no se puede vender.
    if not stock_service.descontar_stock(slot_num):
        logger.warning("No se pudo descontar stock local (slot_num=%s)", slot_num)

    intentos = [resultado]
    reintentos = 0
    motivo_sin_reintento = None
    while not _entregado(resultado) and reintentos < DESPACHO_REINTENTOS:
        time.sleep(DESPACHO_PAUSA_REINTENTO_SEGUNDOS)
        try:
            tapado = _sensor_tapado()
        except Exception as e:
            logger.exception("No se pudo leer el sensor antes de reintentar (slot_num=%s)", slot_num)
            motivo_sin_reintento = f"no se pudo leer el sensor: {e}"
            break
        if tapado:
            motivo_sin_reintento = "sensor tapado"
            break

        reintentos += 1
        logger.warning("Sensor no detecto la caida (slot_num=%s): reintento %s/%s",
                       slot_num, reintentos, DESPACHO_REINTENTOS)
        try:
            resultado = _activar_rele(fila, columna)
        except Exception as e:
            logger.exception("Error al activar relé en el reintento (fila=%s columna=%s)", fila, columna)
            resultado = {"detectado": False, "error": str(e)}
        intentos.append(resultado)

    if motivo_sin_reintento or reintentos:
        entregado = _entregado(resultado)
        if motivo_sin_reintento:
            mensaje = f"No se reintento el despacho: {motivo_sin_reintento}"
        else:
            mensaje = f"Reintento de despacho ({reintentos}): {'entregado' if entregado else 'sin entrega'}"
        evento_service.registrar("DESPACHO_REINTENTO", mensaje,
                                 nivel="WARNING" if entregado else "ERROR", venta_id=vending_id,
                                 detalle={"slot_num": slot_num, "fila": fila, "columna": columna,
                                          "reintentos": reintentos, "intentos": intentos,
                                          "sin_reintento": motivo_sin_reintento})

    if _sin_sensor(resultado):
        # sin sensor no se sabe si cayo: se toma como entregado sin confirmar
        return {"entregado": True, "motivo": None, "reintentos": 0, "sin_sensor": True}
    if _entregado(resultado):
        return {"entregado": True, "motivo": None, "reintentos": reintentos}

    # El motor giro pero el sensor no vio caer el producto (atascado, o el
    # sensor no lo detecto)
    logger.warning("Sensor no detecto la caida (slot_num=%s reintentos=%s): %s", slot_num, reintentos, resultado)
    motivo = MOTIVO_SENSOR
    if reintentos:
        motivo += f" (tras {reintentos} reintento{'s' if reintentos > 1 else ''})"
    elif motivo_sin_reintento:
        motivo += f" (sin reintento: {motivo_sin_reintento})"
    return {"entregado": False, "motivo": motivo, "reintentos": reintentos}

def _sin_sensor(resultado):
    return bool(resultado and resultado.get("sin_sensor"))

def _entregado(resultado):
    # None: no hay motor (fuera de la raspberry), se toma como entregado.
    # Sin sensor tampoco se reintenta: girar de nuevo entregaria otro producto.
    return resultado is None or _sin_sensor(resultado) or bool(resultado.get("detectado"))

def _bancard_post(url, payload, vending_id):
    """POST a Bancard: espera la respuesta del POS sin limite. Los fallos de
    conexion y las respuestas lentas quedan registrados como evento (con la
    duracion) para revisarlos desde la api."""
    headers = {
        "Content-Type": "application/json",
        "Accept": "application/json",
        "User-Agent": "PostmanRuntime/7.36.0"
    }
    logger.info("Enviando request a Bancard: url=%s payload=%s", url, payload)
    inicio = time.monotonic()
    detalle = {"url": url, "payload": payload}
    try:
        # (conexion, lectura): la lectura sin limite, se espera lo que diga el POS
        res = requests.post(url, json=payload, headers=headers, timeout=(BANCARD_CONNECT_TIMEOUT, None))
    except requests.exceptions.RequestException as e:
        detalle.update(duracion_ms=_ms_desde(inicio), error=str(e))
        evento_service.registrar("BANCARD_CONEXION", f"Fallo la conexion con Bancard: {e}",
                                 venta_id=vending_id, detalle=detalle)
        raise

    duracion_ms = _ms_desde(inicio)
    logger.info("Respuesta Bancard: status=%s duracion_ms=%s body=%s", res.status_code, duracion_ms, res.text)
    if duracion_ms > BANCARD_LENTO_SEGUNDOS * 1000:
        detalle.update(duracion_ms=duracion_ms, status=res.status_code)
        evento_service.registrar("BANCARD_LENTO", f"Bancard respondio en {duracion_ms / 1000:.0f}s",
                                 nivel="WARNING", venta_id=vending_id, detalle=detalle)
    return res

def _ms_desde(inicio):
    return int((time.monotonic() - inicio) * 1000)

# motivo: por que no se concreto la venta. El front lo usa para elegir el
# mensaje al cliente sin tener que interpretar message ni bancard_status.
MOTIVO_CANCELADO = "CANCELADO"        # el cliente no completo el pago (cancelo / no paso la tarjeta / no escaneo)
MOTIVO_RECHAZADO = "RECHAZADO"        # el banco o la tarjeta rechazo el pago
MOTIVO_ERROR_POS = "ERROR_POS"        # el POS fallo o respondio algo invalido
MOTIVO_SIN_CONEXION = "SIN_CONEXION"  # no se pudo conectar con el POS
MOTIVO_ERROR_INTERNO = "ERROR_INTERNO"  # fallo de la maquina (config del slot, venta invalida, excepcion)

# Palabras que se buscan en la respuesta del POS (en minusculas) para saber si
# fue el cliente o el banco. AJUSTAR con respuestas reales del POS. Lo que no
# matchea ninguna depende del paso: mientras el POS espera al cliente (venta-qr,
# venta-ux) lo normal es que no haya escaneado el QR o pasado la tarjeta, asi
# que cae en CANCELADO; en el paso de descuento (tarjeta ya leida) cae en ERROR_POS.
_PALABRAS_CANCELADO = ("cancel", "abort", "expir", "tiempo", "timeout", "time out")
_PALABRAS_RECHAZADO = ("rechaz", "denegad", "declin", "deneg", "insuficiente", "no aprobad",
                       "no autorizad", "pin incorrecto", "tarjeta invalida", "tarjeta vencida")

# evento que se registra por motivo de rechazo del POS: (tipo, nivel)
_EVENTO_POR_MOTIVO = {
    MOTIVO_CANCELADO: ("BANCARD_CANCELADO", "INFO"),
    MOTIVO_RECHAZADO: ("BANCARD_RECHAZO", "WARNING"),
    MOTIVO_ERROR_POS: ("BANCARD_ERROR", "ERROR"),
}

_MENSAJES = {
    MOTIVO_CANCELADO: "El pago con {medio} no se completó ({accion_cliente})",
    MOTIVO_RECHAZADO: "El pago con {medio} fue rechazado",
    MOTIVO_ERROR_POS: "Error del POS de Bancard al cobrar con {medio}",
}

# que no hizo el cliente, para el mensaje de CANCELADO
_ACCION_CLIENTE = {
    "QR": "no se escaneó el QR o se canceló",
    "tarjeta": "no se pasó la tarjeta o se canceló",
}

# pasos en los que el POS espera al cliente: una respuesta no reconocida se toma
# como que el cliente no completo el pago
_PASOS_ESPERA_CLIENTE = ("venta-qr", "venta-ux")


def _error(message, status, motivo=MOTIVO_ERROR_INTERNO, **extra):
    # bancard_status: codigo HTTP del POS (o el nuestro si no se llego a cobrar)
    return {"message": message, "motivo": motivo, "bancard_status": status, **extra}

def _clasificar_rechazo(texto, paso):
    """Motivo de una respuesta no aprobada del POS, segun el cuerpo de la respuesta y el paso."""
    texto = (texto or "").lower()
    if any(p in texto for p in _PALABRAS_CANCELADO):
        return MOTIVO_CANCELADO
    if any(p in texto for p in _PALABRAS_RECHAZADO):
        return MOTIVO_RECHAZADO
    return MOTIVO_CANCELADO if paso in _PASOS_ESPERA_CLIENTE else MOTIVO_ERROR_POS

def _error_pos(res, medio, paso):
    """Error para una respuesta no-200 del POS, clasificada por motivo."""
    motivo = _clasificar_rechazo(res.text, paso)
    mensaje = _MENSAJES[motivo].format(medio=medio, accion_cliente=_ACCION_CLIENTE.get(medio, "se canceló"))
    return _error(mensaje, res.status_code, motivo, paso=paso, bancard_response=res.text)

def confirm_vending_card(vending_id, metodo_pago="TARJETA", codigo_voucher=None):
    """Cobra con el POS (o canjea el voucher), despacha y confirma la venta local."""
    try:
        venta_local_service.tomar_venta(vending_id)
    except VentaError as e:
        return _error(e.message, e.status, MOTIVO_ERROR_INTERNO)

    venta = venta_local_service.get_venta(vending_id)
    slot = stock_service.get_slot(venta['slot_num'])
    if slot is None or slot['fila'] is None or slot['columna'] is None:
        venta_local_service.finalizar_venta(vending_id, "R", metodo_pago, "Slot sin fila/columna")
        return _error("Configuración de fila o columna no válida", 500, MOTIVO_ERROR_INTERNO)

    monto = int(float(venta['precio_venta']))

    try:
        if metodo_pago == "voucher":
            error = _cobrar_voucher(vending_id, venta['slot_num'], codigo_voucher)
        elif metodo_pago == "qr":
            error = _cobrar_qr(vending_id, monto)
        else:
            error = _cobrar_tarjeta(vending_id, monto)
    except requests.exceptions.RequestException as e:
        # el evento BANCARD_CONEXION ya quedo registrado en _bancard_post
        logger.error("Fallo de conexion con Bancard (vending_id=%s): %s", vending_id, e)
        error = _error("No se pudo conectar con el servidor de Bancard", 502, MOTIVO_SIN_CONEXION)
    except Exception as e:
        logger.exception("Error inesperado en confirm_vending_card (vending_id=%s): %s", vending_id, str(e))
        evento_service.registrar("COBRO_ERROR", f"Error inesperado al cobrar: {e}",
                                 venta_id=vending_id, detalle={"metodo_pago": metodo_pago})
        error = _error(str(e), 500, MOTIVO_ERROR_INTERNO)
    else:
        if error:
            # Bancard respondio pero no aprobo: el tipo/nivel del evento depende
            # de si fue el cliente, el banco o el POS
            tipo, nivel = _EVENTO_POR_MOTIVO.get(error["motivo"], ("BANCARD_ERROR", "ERROR"))
            if metodo_pago == "voucher":
                tipo, nivel = "VOUCHER_RECHAZO", "INFO"
            evento_service.registrar(tipo, error["message"], nivel=nivel,
                                     venta_id=vending_id, detalle={"metodo_pago": metodo_pago, **error})

    if error:
        venta_local_service.finalizar_venta(vending_id, "R", metodo_pago, error["message"])
        request_sync()
        return error

    despacho = _despachar(slot['fila'], slot['columna'], venta['slot_num'], vending_id)
    # la venta queda aceptada (el pago ya se cobro); si no se confirmo la
    # entrega queda anotado para revisarla o devolver el dinero
    notas = None if despacho["entregado"] else f"{NOTA_SIN_ENTREGA}: {despacho['motivo']}"
    if not despacho["entregado"]:
        evento_service.registrar("DESPACHO_ERROR", notas, venta_id=vending_id,
                                 detalle={"slot_num": venta['slot_num'], "fila": slot['fila'],
                                          "columna": slot['columna'], "metodo_pago": metodo_pago})
    venta = venta_local_service.finalizar_venta(vending_id, "A", metodo_pago, notas)
    request_sync()
    return {**venta, "despacho": despacho}

def _cobrar_voucher(vending_id, slot_num, codigo):
    """Canjea el voucher localmente (no usa el POS ni la api). None si se canjeo, o el error."""
    if not voucher_service.normalizar(codigo):
        return _error("Ingrese el código del voucher", 400, voucher_service.MOTIVO_INVALIDO)
    motivo = voucher_service.canjear(codigo, vending_id, slot_num)
    if motivo is None:
        return None
    status = 429 if motivo == voucher_service.MOTIVO_BLOQUEADO else 400
    return _error(voucher_service.MENSAJES[motivo], status, motivo)

def _cobrar_qr(vending_id, monto):
    """Retorna None si el pago fue aprobado, o el error."""
    payload = {
        "facturaNro": int(vending_id),
        "monto": monto,
        "montoVuelto": 0
    }
    res = _bancard_post(BANCARD_API_URL + "/pos/venta-qr", payload, vending_id)

    if res.status_code == 200:
        return None

    logger.warning("Pago QR no satisfactorio (vending_id=%s status=%s): %s",
                   vending_id, res.status_code, res.text)
    return _error_pos(res, "QR", "venta-qr")

def _cobrar_tarjeta(vending_id, monto):
    """Retorna None si el pago fue aprobado, o el error."""
    # Paso 1: solicitar venta UX → obtiene NSU y BIN
    payload_paso1 = {
        "facturaNro": int(vending_id),
        "monto": monto,
        "montoVuelto": 0
    }
    res_paso1 = _bancard_post(BANCARD_API_URL + "/pos/venta-ux", payload_paso1, vending_id)

    if res_paso1.status_code != 200:
        logger.warning("Paso 1 tarjeta fallido (vending_id=%s status=%s): %s",
                       vending_id, res_paso1.status_code, res_paso1.text)
        return _error_pos(res_paso1, "tarjeta", "venta-ux")

    try:
        paso1_json = res_paso1.json()
    except Exception:
        return _error("Respuesta del POS (paso 1) no es JSON válida", 502, MOTIVO_ERROR_POS,
                      paso="venta-ux", raw=res_paso1.text)

    nsu = paso1_json.get("nsu")
    bin_ = paso1_json.get("bin")
    if nsu is None or bin_ is None:
        logger.warning("Paso 1 tarjeta no retornó nsu/bin (vending_id=%s): %s", vending_id, paso1_json)
        return _error("Respuesta del POS (paso 1) no contiene nsu o bin", 502, MOTIVO_ERROR_POS,
                      paso="venta-ux", bancard_response=paso1_json)

    # Paso 2: confirmar venta con NSU y BIN
    payload_paso2 = {
        "nsu": nsu,
        "bin": bin_,
        "monto": monto
    }
    res_paso2 = _bancard_post(BANCARD_API_URL + "/pos/descuento", payload_paso2, vending_id)

    if res_paso2.status_code == 200:
        return None

    logger.warning("Paso 2 tarjeta fallido (vending_id=%s status=%s): %s",
                   vending_id, res_paso2.status_code, res_paso2.text)
    return _error_pos(res_paso2, "tarjeta", "descuento")


def reportar_no_recibido(vending_id):
    """El cliente avisa desde la pantalla que no recibio el producto de una venta cobrada.

    Queda como evento NO_RECIBIDO (se sube a la api y cuenta como traba), uno por venta.
    Ademas, si el sensor no vio caer el producto, es la ultima venta y no pasaron mas de
    REINTENTO_CLIENTE_SEGUNDOS desde el pago, gira la espiral una vez mas (una sola vez
    por venta). No devuelve dinero. Retorna (body, status); body["reintento"] es
    {"realizado": bool, "entregado": bool}.
    """
    venta = venta_local_service.get_venta(vending_id)
    if venta is None:
        return {"message": "Venta no encontrada"}, 404
    if venta["estado"] != "A":
        return {"message": "La venta no fue cobrada"}, 409

    ya_registrado = evento_service.existe("NO_RECIBIDO", vending_id)
    if not ya_registrado:
        evento_service.registrar(
            "NO_RECIBIDO", "El cliente indico en la pantalla que no recibio el producto",
            nivel="WARNING", venta_id=vending_id,
            detalle={"slot_num": venta["slot_num"], "metodo_pago": venta.get("metodo_pago"),
                     "sin_sensor": not SENSOR_CAIDA, "notas": venta.get("notas")})

    reintento = _reintentar_por_cliente(venta)
    request_sync()
    return {"registrado": True, "ya_registrado": ya_registrado, "reintento": reintento}, 200


def _reintentar_por_cliente(venta):
    """Giro extra pedido por el cliente. No descuenta stock: ya se desconto en la venta."""
    no_realizado = {"realizado": False, "entregado": False}
    vending_id, slot_num = venta["id"], venta["slot_num"]
    if not SENSOR_CAIDA or not venta_local_service.puede_reintentar_cliente(vending_id):
        return no_realizado

    slot = stock_service.get_slot(slot_num)
    if slot is None or slot["fila"] is None or slot["columna"] is None:
        return no_realizado
    try:
        if _sensor_tapado():
            # algo quedo delante del sensor: girar puede entregar un segundo producto
            logger.warning("Reintento del cliente omitido, sensor tapado (vending_id=%s)", vending_id)
            return no_realizado
    except Exception:
        logger.exception("No se pudo leer el sensor para el reintento del cliente (vending_id=%s)", vending_id)
        return no_realizado

    if not venta_local_service.tomar_reintento_cliente(vending_id):
        return no_realizado

    logger.warning("Reintento pedido por el cliente (vending_id=%s slot_num=%s)", vending_id, slot_num)
    try:
        resultado = _activar_rele(slot["fila"], slot["columna"])
    except Exception as e:
        logger.exception("Error al activar relé en el reintento del cliente (vending_id=%s)", vending_id)
        resultado = {"detectado": False, "error": str(e)}

    entregado = _entregado(resultado)
    evento_service.registrar(
        "DESPACHO_REINTENTO",
        f"Reintento pedido por el cliente: {'entregado' if entregado else 'sin entrega'}",
        nivel="WARNING" if entregado else "ERROR", venta_id=vending_id,
        detalle={"slot_num": slot_num, "fila": slot["fila"], "columna": slot["columna"],
                 "reintentos": 1, "intentos": [resultado], "pedido_por_cliente": True})
    if entregado:
        # sin NOTA_SIN_ENTREGA la api pasa la venta a entregada
        venta_local_service.finalizar_venta(vending_id, "A", notas="Entregada en el reintento pedido por el cliente")
    return {"realizado": True, "entregado": entregado}
