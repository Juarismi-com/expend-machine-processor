"""Canal remoto del processor con la api (ver expend-api-node processor-remoto).

- Relay: si la pantalla no llega a este servidor por la red local, deja sus
  pedidos en la api. Aca se consultan (long-poll), se ejecutan contra el servidor
  local y se devuelve la respuesta. Solo rutas de venta y consulta.
- Actualizacion a pedido: la api avisa en la misma consulta (auto_update_service).
- Estado y logs: commit, red (interfaces, wifi) y los logs del processor, para
  ver la maquina sin ir al lugar. La api guarda los logs de las ultimas 24 h.

Si la api no tiene estas rutas (version vieja) o no hay internet, se reintenta
con espera creciente y el resto del processor sigue igual.
"""
import collections
import datetime
import logging
import os
import re
import subprocess
import threading
import time

import requests

import env
from env import API_URL, MACHINE_ID
from services import auto_update_service

logger = logging.getLogger(__name__)

PUERTO_LOCAL = int(os.environ.get("PROCESSOR_PORT") or getattr(env, "PROCESSOR_PORT", 5001))
URL_LOCAL = f"http://127.0.0.1:{PUERTO_LOCAL}"
ESPERA_S = 20               # long-poll en la api (la api corta en 25)
TIMEOUT_CONSULTA_S = ESPERA_S + 15
TIMEOUT_PEDIDO_S = 15 * 60  # el cobro por POS no tiene limite en el servidor local
INTERVALO_LOGS_S = 60
INTERVALO_RED_S = 5 * 60
LOGS_EN_MEMORIA = 5000      # si no hay internet se guardan las ultimas
LOGS_POR_ENVIO = 1000

# misma lista que la api: la api ya filtra, esto es por si acaso
RUTAS_PERMITIDAS = [
    ("GET", re.compile(r"^/$")),
    ("GET", re.compile(r"^/stock/?$")),
    ("POST", re.compile(r"^/stock/sync$")),
    ("POST", re.compile(r"^/vending/?$")),
    ("PATCH", re.compile(r"^/vending/\d+/(ux|qr|voucher)$")),
    ("POST", re.compile(r"^/vending/\d+/no-recibido$")),
]

_iniciado_en = datetime.datetime.now(datetime.timezone.utc).isoformat()
_pedidos_lock = threading.Lock()
_pedidos_en_curso = 0
_logs = collections.deque(maxlen=LOGS_EN_MEMORIA)
_logs_lock = threading.Lock()
_hilos = []


def _url(sufijo):
    return f"{API_URL}/maquinas/{MACHINE_ID}{sufijo}"


def ruta_permitida(method, path):
    return any(m == method and r.match(path) for m, r in RUTAS_PERMITIDAS)


# ------------------------------------------------------------------ logs

class _HandlerRemoto(logging.Handler):
    """Guarda los logs para mandarlos a la api (sin los de cada pedido HTTP)."""

    def emit(self, record):
        try:
            if record.name.startswith("werkzeug") and record.levelno < logging.WARNING:
                return
            if record.name.startswith("urllib3"):
                return
            _agregar_log(record.levelname, record.name, self.format(record), record.created)
        except Exception:  # noqa: BLE001 - un log nunca debe romper el processor
            pass


def _agregar_log(nivel, origen, msg, creado=None):
    t = datetime.datetime.fromtimestamp(creado or time.time(), datetime.timezone.utc).isoformat()
    with _logs_lock:
        _logs.append({"t": t, "nivel": nivel, "origen": origen, "msg": str(msg)[:2000]})


def _enviar_logs():
    with _logs_lock:
        lote = list(_logs)[:LOGS_POR_ENVIO]
    if not lote:
        return
    res = requests.post(_url("/processor/logs"), json={"lineas": lote}, timeout=20)
    res.raise_for_status()
    with _logs_lock:
        for _ in range(min(len(lote), len(_logs))):
            _logs.popleft()


def _journal_al_iniciar():
    """Lo ultimo del registro del sistema: arranques, errores al iniciar, pip, actualizaciones."""
    try:
        r = subprocess.run(
            ["journalctl", "-u", "automatica-vending", "-u", "automatica-vending-update",
             "--since", "-24h", "-n", "400", "-o", "short-iso", "--no-pager"],
            capture_output=True, text=True, timeout=20,
        )
        texto = (r.stdout or "").strip()
        # sin permisos journalctl no falla: avisa en stderr y devuelve "-- No entries --"
        if r.returncode != 0 or not texto or "No entries" in texto:
            _agregar_log("WARNING", "journal", "Sin acceso al registro del sistema: " + ((r.stderr or "") + texto)[:500])
            return
        for linea in texto.splitlines()[-400:]:
            _agregar_log("INFO", "journal", linea)
    except Exception as e:  # noqa: BLE001
        _agregar_log("WARNING", "journal", f"No se pudo leer el registro del sistema: {e}")


def _loop_logs():
    while True:
        time.sleep(INTERVALO_LOGS_S)
        try:
            _enviar_logs()
        except Exception as e:  # noqa: BLE001 - sin internet se reintenta en el proximo ciclo
            logger.debug("No se pudieron enviar los logs: %s", e)


# ------------------------------------------------------------------ estado

def _cmd(*args):
    try:
        r = subprocess.run(list(args), capture_output=True, text=True, timeout=10)
        return (r.stdout or r.stderr or "").strip()[:2000]
    except Exception as e:  # noqa: BLE001
        return f"no disponible: {e}"


def info_red():
    """Interfaces y wifi: para entender si la pantalla puede llegar a este equipo."""
    return {
        "interfaces": _cmd("ip", "-4", "-o", "addr", "show"),
        "ruta_default": _cmd("ip", "route", "show", "default"),
        "wifi_ssid": _cmd("iwgetid", "-r"),
        "wifi_ahorro_energia": _cmd("iw", "dev", "wlan0", "get", "power_save"),
        "wifi_enlace": _cmd("iw", "dev", "wlan0", "link"),
    }


def reportar(actualizacion=None, red=False):
    body = {"commit": auto_update_service.commit_actual(), "iniciado_en": _iniciado_en}
    if red:
        body["red"] = info_red()
    if actualizacion:
        body["actualizacion"] = actualizacion
    try:
        requests.post(_url("/processor"), json=body, timeout=15).raise_for_status()
        return True
    except Exception as e:  # noqa: BLE001
        logger.warning("No se pudo reportar el estado a la api: %s", e)
        return False


def _reportar_actualizacion(datos):
    reportar(actualizacion=datos)


# ------------------------------------------------------------------ relay

def _pedidos_en_curso_count():
    with _pedidos_lock:
        return _pedidos_en_curso


def _atender(pedido):
    global _pedidos_en_curso
    with _pedidos_lock:
        _pedidos_en_curso += 1
    method = str(pedido.get("method") or "GET").upper()
    path = str(pedido.get("path") or "")
    try:
        if not ruta_permitida(method, path):
            status, data = 403, {"message": f"Ruta no permitida: {method} {path}"}
        else:
            try:
                res = requests.request(
                    method, URL_LOCAL + path, json=pedido.get("body"), timeout=TIMEOUT_PEDIDO_S
                )
                status = res.status_code
                try:
                    data = res.json()
                except ValueError:
                    data = res.text
            except requests.RequestException as e:
                status, data = 502, {"message": f"El servidor local no respondio: {e}"}
        for intento in range(5):
            try:
                requests.post(
                    _url(f"/relay/{pedido['id']}/respuesta"),
                    json={"status": status, "data": data},
                    timeout=15,
                ).raise_for_status()
                break
            except Exception as e:  # noqa: BLE001
                logger.warning("No se pudo devolver la respuesta del pedido %s: %s", pedido.get("id"), e)
                time.sleep(2 * (intento + 1))
    finally:
        with _pedidos_lock:
            _pedidos_en_curso -= 1


def _loop_relay():
    espera = 1
    ultimo_red = 0
    while True:
        try:
            if time.time() - ultimo_red > INTERVALO_RED_S:
                if reportar(red=True):
                    ultimo_red = time.time()
            res = requests.get(
                _url("/relay"),
                params={"espera": ESPERA_S, "commit": auto_update_service.commit_actual()},
                timeout=TIMEOUT_CONSULTA_S,
            )
            res.raise_for_status()
            data = res.json()
            # la version llego a la api: si venia de una actualizacion, quedo bien
            auto_update_service.confirmar_arranque(_reportar_actualizacion)
            for pedido in data.get("pedidos") or []:
                if pedido.get("method", "").upper() != "GET" or pedido.get("path") != "/":
                    logger.info("Pedido de la pantalla por la api: %s %s", pedido.get("method"), pedido.get("path"))
                threading.Thread(target=_atender, args=(pedido,), name="relay-pedido", daemon=True).start()
            if data.get("actualizar"):
                logger.info("La api pidio actualizar el processor (%s)", data["actualizar"].get("id"))
                auto_update_service.solicitar(
                    data["actualizar"].get("id"), _reportar_actualizacion, _pedidos_en_curso_count
                )
            espera = 1
        except Exception as e:  # noqa: BLE001 - sin internet o api vieja: reintenta
            logger.debug("Consulta de pedidos a la api fallo: %s", e)
            time.sleep(espera)
            espera = min(espera * 2, 60)


def start_remoto():
    """Levanta los hilos del canal remoto (una sola vez por proceso)."""
    if _hilos:
        return
    handler = _HandlerRemoto(level=logging.INFO)
    handler.setFormatter(logging.Formatter("%(name)s - %(message)s"))
    logging.getLogger().addHandler(handler)
    if logging.getLogger().level > logging.INFO or logging.getLogger().level == logging.NOTSET:
        logging.getLogger().setLevel(logging.INFO)

    pendiente = auto_update_service.actualizacion_pendiente()
    _agregar_log("INFO", "processor", (
        f"Processor iniciado en {auto_update_service.commit_actual()}"
        + (f" (despues de actualizar desde {pendiente.get('antes')})" if pendiente else "")
    ))
    threading.Thread(target=_journal_al_iniciar, name="remoto-journal", daemon=True).start()
    for nombre, destino in (("remoto-relay", _loop_relay), ("remoto-logs", _loop_logs)):
        hilo = threading.Thread(target=destino, name=nombre, daemon=True)
        hilo.start()
        _hilos.append(hilo)
    logger.info("Canal remoto con la api iniciado (servidor local %s)", URL_LOCAL)
