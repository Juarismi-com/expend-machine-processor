import RPi.GPIO as GPIO
import time
import logging
from env import PIN_INTRARROJO
from services.despacho_config import SENSOR_CAIDA

# Configuración del logger
logging.basicConfig(
    level=logging.INFO,
    format='[%(asctime)s] %(levelname)s in %(module)s: %(message)s'
)
logger = logging.getLogger(__name__)

# Bandera para no repetir inicialización
GPIO_initialized = False

def init_gpio():
    global GPIO_initialized
    if not GPIO_initialized:
        try:
            GPIO.setmode(GPIO.BCM)
            GPIO.setwarnings(True)
            GPIO_initialized = True
            logger.info("GPIO inicializado en modo BCM")
        except RuntimeError as e:
            logger.error("Fallo al inicializar GPIO: %s", e)
    else:
        logger.debug("GPIO ya estaba inicializado")


def active_slot(pin1, pin2):
    """Activa cada relé uno por uno durante 5 segundos, luego lo apaga."""
    try:
        init_gpio()

        GPIO.setup(pin1, GPIO.OUT, initial=GPIO.LOW)
        GPIO.setup(pin2, GPIO.OUT, initial=GPIO.LOW)

        logger.info(f"Activando relés en pines {pin1} y {pin2}")
        GPIO.output(pin1, GPIO.LOW)
        GPIO.output(pin2, GPIO.LOW)

        time.sleep(5)

    except (RuntimeError, KeyboardInterrupt) as e:
        logger.error("Error durante active_slot: %s", e)

    finally:
        logger.info("Limpiando GPIO (active_slot)")
        GPIO.cleanup()


# Lecturas del sensor antes de girar para saber si ya esta tapado (10 ms cada una)
LECTURAS_SENSOR_INICIAL = 10


def _sensor_bloqueado(detecta):
    """True si el sensor marca deteccion en todas las lecturas antes de girar la espiral."""
    for _ in range(LECTURAS_SENSOR_INICIAL):
        if not detecta():
            return False
        time.sleep(0.01)
    return True


def sensor_tapado(modo_high):
    """True si el sensor de caida esta tapado con la espiral quieta (algo delante del sensor).

    modo_high: misma logica de lectura que activar_espilar_en_high (MODO_RELES == 1);
    si no, la de activar_espiral_en_low.
    """
    if not SENSOR_CAIDA:
        return False
    pin_sensor = PIN_INTRARROJO
    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(True)
        if modo_high:
            GPIO.setup(pin_sensor, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)
            return _sensor_bloqueado(lambda: bool(GPIO.input(pin_sensor)))
        GPIO.setup(pin_sensor, GPIO.IN)
        return _sensor_bloqueado(lambda: GPIO.input(pin_sensor) == GPIO.LOW)
    finally:
        GPIO.cleanup(pin_sensor)


def _girar(detecta, umbral, tiempo_maximo, sensor_bloqueado):
    """Gira hasta que el sensor detecta la caida (umbral lecturas seguidas) o hasta tiempo_maximo.

    Con el sensor bloqueado no corta por el sensor: gira el tiempo completo.
    Retorna (detectado, sensor_liberado).
    """
    tiempo_inicio = time.time()
    lecturas_consecutivas = 0
    sensor_liberado = False

    while True:
        if detecta():
            lecturas_consecutivas += 1
        else:
            lecturas_consecutivas = 0
            sensor_liberado = sensor_bloqueado

        if not sensor_bloqueado and lecturas_consecutivas >= umbral:
            logger.info("Sensor detecto la caida. Interrumpiendo expendio.")
            return True, False

        if time.time() - tiempo_inicio >= tiempo_maximo:
            logger.info("Tiempo maximo de %s segundos alcanzado. Finalizando expendio.", tiempo_maximo)
            return False, sensor_liberado

        time.sleep(0.01)


def _resultado(detectado, sensor_bloqueado, sensor_liberado):
    """detectado es None cuando el sensor estaba bloqueado o la maquina no tiene
    sensor (no se puede saber si cayo)."""
    if not SENSOR_CAIDA:
        return {"detectado": None, "sensor_bloqueado": False, "sensor_liberado": False, "sin_sensor": True}
    return {
        "detectado": None if sensor_bloqueado else detectado,
        "sensor_bloqueado": sensor_bloqueado,
        "sensor_liberado": sensor_liberado,
    }


def _sin_sensor():
    """Sin sensor no se lee el pin (quedaria flotando y daria lecturas al azar):
    nunca detecta, asi que la espiral gira el tiempo completo."""
    return False


def activar_espilar_en_high(pin_fila, pin_columna, tiempo_maximo=5, forzado=False):
    """Gira la espiral hasta que el sensor detecta la caida o hasta tiempo_maximo.

    forzado: si el sensor ya esta tapado al arrancar, lo ignora y gira el tiempo completo
    (despacho forzado de un producto atascado). Retorna el dict de _resultado.
    """
    pin_sensor = PIN_INTRARROJO     # Sensor infrarrojo de movimiento
    detectado, sensor_bloqueado, sensor_liberado = False, False, False

    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(True)

        # Configurar relés y sensor con pull-down
        GPIO.setup(pin_fila, GPIO.OUT, initial=GPIO.HIGH)
        GPIO.setup(pin_columna, GPIO.OUT, initial=GPIO.HIGH)

        if SENSOR_CAIDA:
            GPIO.setup(pin_sensor, GPIO.IN, pull_up_down=GPIO.PUD_DOWN)

            def detecta():
                return bool(GPIO.input(pin_sensor))
        else:
            detecta = _sin_sensor

        # Leer estado inicial del sensor antes de activar relés
        if not SENSOR_CAIDA:
            logger.info("Maquina sin sensor de caida: giro fijo de %s segundos", tiempo_maximo)
        elif forzado:
            sensor_bloqueado = _sensor_bloqueado(detecta)
            logger.warning("Despacho forzado: sensor %s", "bloqueado, se ignora" if sensor_bloqueado else "libre")
        else:
            print(f"Estado inicial del sensor (pin {pin_sensor}): {GPIO.input(pin_sensor)}")
            time.sleep(0.1)  # Breve espera para estabilizar

        # Activar relés (LOW activa en la mayoría de módulos)
        GPIO.output(pin_fila, GPIO.LOW)
        GPIO.output(pin_columna, GPIO.LOW)

        print(f"Expedición en proceso, monitoreando sensor en pin {pin_sensor} por {tiempo_maximo} segundos...")
        detectado, sensor_liberado = _girar(detecta, 5, tiempo_maximo, sensor_bloqueado)

    except RuntimeError as e:
        print("\nError en el proceso.")
        print(e)

    finally:
        # Desactivar relés (HIGH = desactivado en la mayoría)
        GPIO.output(pin_fila, GPIO.HIGH)
        GPIO.output(pin_columna, GPIO.HIGH)

        print("Proceso finalizado, relés desactivados.")
        GPIO.cleanup()

    return _resultado(detectado, sensor_bloqueado, sensor_liberado)


def activar_espiral_en_low(pin_fila, pin_columna, tiempo_maximo=20, forzado=False):
    """
    Activa dos relés para expendio y monitoriza sensor en pin definido.
    Si el sensor infrarrojo detecta presencia, se interrumpe el proceso.
    forzado: si el sensor ya esta tapado al arrancar, lo ignora y gira el tiempo completo
    (despacho forzado de un producto atascado). Retorna el dict de _resultado.
    """
    pin_sensor = PIN_INTRARROJO
    detectado, sensor_bloqueado, sensor_liberado = False, False, False

    try:
        init_gpio()

        if SENSOR_CAIDA:
            # El sensor se configura antes que los relés para leerlo con la espiral quieta
            GPIO.setup(pin_sensor, GPIO.IN)

            def detecta():
                return GPIO.input(pin_sensor) == GPIO.LOW
        else:
            detecta = _sin_sensor
            logger.info("Maquina sin sensor de caida: giro fijo de %s segundos", tiempo_maximo)

        if forzado and SENSOR_CAIDA:
            sensor_bloqueado = _sensor_bloqueado(detecta)
            logger.warning("Despacho forzado: sensor %s", "bloqueado, se ignora" if sensor_bloqueado else "libre")

        # Configurar pines
        GPIO.setup(pin_fila, GPIO.OUT, initial=GPIO.LOW)
        GPIO.setup(pin_columna, GPIO.OUT, initial=GPIO.LOW)

        # Activar relés (o preparar señal)
        GPIO.output(pin_fila, GPIO.LOW)
        GPIO.output(pin_columna, GPIO.LOW)

        logger.info(f"Expedición en proceso (máximo {tiempo_maximo} segundos)")
        detectado, sensor_liberado = _girar(detecta, 1, tiempo_maximo, sensor_bloqueado)

    except (RuntimeError, KeyboardInterrupt) as e:
        logger.error("Error durante activar_espiral: %s", e)

    finally:
        # Desactivar relés o señales
        GPIO.output(pin_fila, GPIO.HIGH)
        GPIO.output(pin_columna, GPIO.HIGH)
        logger.info("Proceso finalizado. Relés desactivados.")
        GPIO.cleanup()  # Limpieza segura
        global GPIO_initialized
        GPIO_initialized = False  # Marcar como no inicializado para futuras llamadas

    return _resultado(detectado, sensor_bloqueado, sensor_liberado)


def probar_sensor_infrarrojo():
    """
    Monitorea continuamente el sensor en el pin 25 e imprime el estado.
    Usa Ctrl + C para detener.
    """

    pin_sensor = PIN_INTRARROJO  # Número de pin para el sensor

    try:
        GPIO.setmode(GPIO.BCM)
        GPIO.setwarnings(True)
        GPIO.setup(pin_sensor, GPIO.IN)

        print("Leyendo el sensor infrarrojo en pin 25. Presiona Ctrl + C para salir.")

        while True:
            estado = GPIO.input(pin_sensor)
            logger.info("Movimiento detectado. Interrumpiendo expendio.")
            
            if estado == GPIO.LOW:
                print("➡ Movimiento detectado.")
            else:
                print("⏸ Sin movimiento.")

            time.sleep(0.5)  # Lectura cada medio segundo

    except KeyboardInterrupt:
        print("\nLectura interrumpida por el usuario.")

    finally:
        GPIO.cleanup()
        print("GPIO limpio. Finalizado.")