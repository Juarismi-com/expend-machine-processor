"""Configuracion del despacho segun el hardware de la maquina (env.py).

SENSOR_CAIDA: la maquina tiene sensor infrarrojo de caida (por defecto True).
    Sin sensor la espiral gira un tiempo fijo (ESPIRAL_SEGUNDOS_SIN_SENSOR), no se
    reintenta y la entrega queda como no confirmada: el unico aviso de una traba es
    el boton "No recibi mi producto" de la pantalla.
ESPIRAL_SEGUNDOS_SIN_SENSOR: segundos de giro sin sensor. Calibrarlo por maquina
    para que la espiral de una sola vuelta (ver README, "Maquinas sin sensor").
"""
import env

# con sensor: tiempo maximo de giro, se corta antes al detectar la caida
ESPIRAL_TIEMPO_SEGUNDOS = 5

SENSOR_CAIDA = bool(getattr(env, "SENSOR_CAIDA", True))
ESPIRAL_SEGUNDOS_SIN_SENSOR = float(getattr(env, "ESPIRAL_SEGUNDOS_SIN_SENSOR", 3))


def segundos_despacho():
    """Segundos de giro de un despacho normal segun si hay sensor."""
    return ESPIRAL_TIEMPO_SEGUNDOS if SENSOR_CAIDA else ESPIRAL_SEGUNDOS_SIN_SENSOR
