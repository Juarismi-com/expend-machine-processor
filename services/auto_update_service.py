"""Actualizacion del processor a pedido (desde el admin, a traves de la api).

La actualizacion nocturna (autostart/update_processor.sh) corre como root a las
03:30. Esta permite aplicar un cambio en cualquier momento sin ir a la maquina:

1. Espera a que no haya ventas en curso ni pedidos de la pantalla en proceso.
2. Como el usuario del servicio (dueño del repo): git fetch + merge --ff-only.
3. Deja .update_pending con el commit anterior y termina el proceso: systemd
   (Restart=always) lo vuelve a levantar con run.sh, que instala dependencias.
4. Si la version nueva arranca y llega a la api, borra .update_pending (ok).
   Si no arranca, run.sh vuelve al commit anterior tras varios intentos.
"""
import json
import logging
import os
import subprocess
import threading
import time
from contextlib import closing

from database.conn import connect

logger = logging.getLogger(__name__)

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PENDIENTE = os.path.join(REPO_DIR, ".update_pending")
INTENTOS = os.path.join(REPO_DIR, ".update_attempts")
BRANCH = os.environ.get("UPDATE_BRANCH", "main")
# como mucho se espera esto a que terminen las ventas en curso
ESPERA_VENTAS_MAX_S = 20 * 60
# ventas P/E sin tocar en mas de esto se consideran abandonadas (stock_sync las cancela a los 15)
VENTA_EN_CURSO_MINUTOS = 15

_lock = threading.Lock()
_en_curso = False
_commit = None


def git(*args, timeout=120):
    return subprocess.run(
        ["git", "-C", REPO_DIR, *args], capture_output=True, text=True, timeout=timeout
    )


def commit_actual():
    global _commit
    if _commit is None:
        try:
            r = git("rev-parse", "--short", "HEAD", timeout=10)
            _commit = r.stdout.strip() or "desconocido"
        except Exception:  # noqa: BLE001 - sin git no se informa el commit
            _commit = "desconocido"
    return _commit


def actualizacion_pendiente():
    """Datos de la actualizacion que reinicio el proceso, o None."""
    try:
        with open(PENDIENTE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def confirmar_arranque(reportar):
    """La version nueva arranco y llego a la api: la actualizacion quedo bien."""
    pendiente = actualizacion_pendiente()
    if not pendiente:
        return
    for archivo in (PENDIENTE, INTENTOS):
        try:
            os.remove(archivo)
        except OSError:
            pass
    logger.info("Actualizacion confirmada: %s -> %s", pendiente.get("antes"), commit_actual())
    reportar({
        "id": pendiente.get("id"),
        "estado": "ok",
        "detalle": f"Actualizado y funcionando en {commit_actual()}",
        "commit_antes": pendiente.get("antes"),
        "commit_despues": commit_actual(),
    })


def _ventas_en_curso():
    try:
        with closing(connect()) as conn:
            row = conn.execute(
                f"""SELECT COUNT(*) FROM ventas_locales
                    WHERE estado IN ('P', 'E')
                      AND COALESCE(fecha_actualizacion, fecha)
                          > strftime('%Y-%m-%dT%H:%M:%SZ', 'now', '-{VENTA_EN_CURSO_MINUTOS} minutes')"""
            ).fetchone()
            return row[0] if row else 0
    except Exception:  # noqa: BLE001 - si no se puede consultar no se bloquea la actualizacion
        logger.exception("No se pudieron consultar las ventas en curso")
        return 0


def solicitar(solicitud_id, reportar, pedidos_en_curso, salir=None):
    """Arranca la actualizacion en segundo plano (una sola a la vez).

    reportar(dict): informa el avance a la api.
    pedidos_en_curso(): cantidad de pedidos de la pantalla en proceso.
    salir(): termina el proceso para que systemd lo reinicie (por defecto os._exit(0)).
    """
    global _en_curso
    with _lock:
        if _en_curso:
            return
        _en_curso = True
    threading.Thread(
        target=_actualizar,
        args=(solicitud_id, reportar, pedidos_en_curso, salir or (lambda: os._exit(0))),
        name="auto-update",
        daemon=True,
    ).start()


def _actualizar(solicitud_id, reportar, pedidos_en_curso, salir):
    global _en_curso
    antes = commit_actual()

    def informar(estado, detalle, despues=None):
        logger.info("Actualizacion %s: %s", estado, detalle)
        reportar({
            "id": solicitud_id,
            "estado": estado,
            "detalle": detalle,
            "commit_antes": antes,
            "commit_despues": despues,
        })

    try:
        inicio = time.time()
        while True:
            ventas, pedidos = _ventas_en_curso(), pedidos_en_curso()
            if not ventas and not pedidos:
                break
            if time.time() - inicio > ESPERA_VENTAS_MAX_S:
                informar("error", f"No se actualizo: sigue habiendo ventas en curso ({ventas}) o pedidos ({pedidos})")
                return
            informar("esperando", f"Esperando que terminen {ventas} venta(s) y {pedidos} pedido(s) en curso")
            time.sleep(10)

        informar("actualizando", f"Buscando cambios en origin/{BRANCH}")
        cambios = git("status", "--porcelain", "--untracked-files=no")
        if cambios.returncode != 0 or cambios.stdout.strip():
            informar("error", "Hay cambios locales sin commitear, no se actualiza:\n" + (cambios.stdout or cambios.stderr)[:1500])
            return

        fetch = git("fetch", "--quiet", "origin", BRANCH)
        if fetch.returncode != 0:
            informar("error", "No se pudo hacer git fetch: " + fetch.stderr[:1500])
            return

        destino = git("rev-parse", "--short", f"origin/{BRANCH}").stdout.strip()
        if not destino:
            informar("error", f"No se encontro origin/{BRANCH}")
            return
        if git("merge-base", "--is-ancestor", f"origin/{BRANCH}", "HEAD").returncode == 0:
            informar("sin_cambios", f"Ya estaba en la ultima version ({antes})", antes)
            return

        log = git("log", "--oneline", f"HEAD..origin/{BRANCH}").stdout.strip()
        merge = git("merge", "--ff-only", "--quiet", f"origin/{BRANCH}")
        if merge.returncode != 0:
            informar("error", "No se pudo avanzar con fast-forward: " + merge.stderr[:1500])
            return

        with open(PENDIENTE, "w") as f:
            json.dump({"id": solicitud_id, "antes": antes, "despues": destino}, f)
        try:
            os.remove(INTENTOS)
        except OSError:
            pass
        informar("reiniciando", f"Actualizado {antes} -> {destino}, reiniciando el servicio:\n{log[:1500]}", destino)
        time.sleep(2)  # que salgan el reporte y los logs
        salir()
    except Exception as e:  # noqa: BLE001
        logger.exception("Error en la actualizacion a pedido")
        informar("error", f"Error inesperado: {e}")
    finally:
        _en_curso = False
