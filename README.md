# expend-machine-procesor

### IMPORTANTE! al inicializar el proyecto en el raspberry
```sh
$ ## Generar la carpeta en el raspberry y luego clonar el repo
mkdir /home/rasp/automatica-vending
```


### Inicializar el proyecto localmente
```sh
$ python3 -m venv .venv
$ . .venv/bin/activate

## Para todo lo fundamenta
$ pip3 install -r ./requirements.txt

## Para ejecutarlo desde rasperry 
$ pip3 install -r ./requirements-pi.txt

## Aplicar migraciones manualmente (tambien se aplican solas al iniciar la app)
$ flask init-db
```

### Base de datos local y migraciones
- La base sqlite queda en `DATABASE_PATH` (por defecto `db/expend_local.db`, ignorada por git).
- Al iniciar la app se aplican solo las migraciones pendientes de `database/migrations/*.sql`
  (quedan registradas en la tabla `schema_migrations`, las ya aplicadas no se tocan).
- Para cambiar el esquema agregar un archivo nuevo, ej. `0003_descripcion.sql`. No editar los ya aplicados.

### Stock local
El stock vive en la maquina (tabla `stock_slots`). Cada `STOCK_SYNC_INTERVAL` segundos:
1. **pull** `GET {API_URL}/maquinas/{MACHINE_ID}/stock-sync`: actualiza producto, precio y fila/columna
   de cada slot y aplica las reposiciones pendientes (tipo `R` suma, tipo `A` ajusta el stock al valor).
   El stock remoto solo se toma la primera vez que aparece un slot.
2. **push** `PUT {API_URL}/maquinas/{MACHINE_ID}/stock-sync`: envia el stock local y confirma las reposiciones aplicadas.

Sin conexion se sigue vendiendo con el stock local y se reintenta en el proximo ciclo.

### Configuracion GPIO (fila/columna)
La fila/columna de cada slot (pines BCM de los reles) se configura en el admin
(Maquina -> Configuracion) y la maquina la descarga en cada sync, igual que producto y precio.
- `GET /slots/config` configuracion descargada de todos los slots
- `GET /slots/<slot_num>` prueba el slot con esa configuracion (sin ir a la api)
- `GET /slots/<fila>/<columna>` prueba directa de un par de pines

En el kiosko: menu "Configuración GPIO" (ver, sincronizar ahora y probar).

### Reintento automatico del despacho
Si el motor gira pero el sensor no detecta la caida, la maquina espera 1 s y gira **una vez mas**
(producto trabado en la punta de la espiral). No reintenta si el sensor quedo tapado (algo delante
del sensor: otro giro podria entregar un segundo producto) ni si el motor fallo. Se descuenta una
unidad de stock por venta, haya reintento o no. Cada reintento (o reintento omitido) queda como
evento `DESPACHO_REINTENTO` (`WARNING` si entrego, `ERROR` si no) y la respuesta de la venta trae
`despacho.reintentos`. Se configura con `DESPACHO_REINTENTOS` en `services/vending_service.py`.

### Maquinas sin sensor de caida
En el `env.py` de la maquina:
```python
SENSOR_CAIDA = False
ESPIRAL_SEGUNDOS_SIN_SENSOR = 3   # calibrar: una sola vuelta de espiral
```
Sin sensor la espiral gira siempre `ESPIRAL_SEGUNDOS_SIN_SENSOR`, no se lee el pin del sensor
(quedaria flotando y daria lecturas al azar), **no se reintenta** (entregaria otro producto) y la
venta queda como entregada sin confirmar (`despacho.sin_sensor = true`). La maquina informa
`sensor_caida` en el stock-sync y el admin la marca como "sin sensor".

Para calibrar el tiempo: `GET /slots/<slot_num>` gira lo mismo que una venta; ajustar hasta que la
espiral de exactamente una vuelta. Por defecto (sin definir) `SENSOR_CAIDA = True`.

### "No recibi mi producto"
`POST /vending/<id>/no-recibido`: la pantalla lo llama cuando el cliente toca el boton despues de
una venta cobrada. Registra el evento `NO_RECIBIDO` (uno por venta) que el admin cuenta como traba.
No devuelve dinero. Es la unica señal de traba en las maquinas sin sensor.

Ademas gira la espiral **una vez mas** (una sola por venta, sin descontar stock) si se cumple todo:
- la venta se cobro y el sensor no vio caer el producto (tampoco en el reintento automatico),
- es la ultima venta: no hay otra posterior cobrada o en curso,
- no pasaron mas de 3 minutos desde que se concreto el pago (`REINTENTO_CLIENTE_SEGUNDOS`),
- el sensor no esta tapado.

La respuesta trae `reintento: {realizado, entregado}` y el giro queda como evento
`DESPACHO_REINTENTO` con `pedido_por_cliente`. Si entrego, la venta deja de figurar sin entrega.

### Despacho forzado (destrabar un producto atascado)
En un despacho normal la espiral gira hasta que el sensor infrarrojo detecta el producto, o hasta
`ESPIRAL_TIEMPO_SEGUNDOS`. Si el producto queda atascado (en la espiral o tapando el sensor), un
tecnico puede forzar un giro corto del slot para que caiga.

`POST /slots/<slot_num>/forzar` con `Authorization: Bearer <clave>`. La clave puede ser:
- el `AUTH_TOKEN` completo de `env.py`, o
- el PIN corto: `FORZAR_PIN` de `env.py` si esta definido, o por defecto los **primeros 6
  caracteres del `AUTH_TOKEN`**. Es la clave que se escribe en el kiosko.

Tras 5 claves incorrectas seguidas el endpoint queda bloqueado 5 minutos (responde `429`).

```py
FORZAR_PIN = "123456"  # opcional en env.py, reemplaza a los primeros 6 del AUTH_TOKEN
```

En el kiosko (`expend-local-app`): menu "Teclado Prueba" -> numero de slot -> Confirmar ->
"Forzar caida (atascado)" -> clave tecnica. Muestra el resultado del sensor en palabras.

Como decide cuando cortar:
1. Antes de girar lee el sensor ~0,1 s.
2. **Sensor libre**: gira hasta que detecta la caida (corta ahi, no suelta otro) o hasta `segundos`.
3. **Sensor tapado** (ej. por el mismo producto atascado): lo ignora y gira los `segundos` completos.

Body (todo opcional):
| campo | default | descripcion |
|---|---|---|
| `segundos` | `2` | tiempo maximo de giro (mayor a 0, maximo 2) |
| `descontar_stock` | `false` | descuenta 1 del stock local (llega a la api en el proximo sync) |
| `motivo` | `"sin motivo"` | queda en el log del processor |

`descontar_stock` es `false` por defecto porque el producto atascado ya se desconto en la venta
original. Usar `true` solo si se despacha un producto que no tuvo venta (regalo, prueba).

```sh
$ curl -X POST http://<ip-maquina>:5001/slots/3/forzar \
    -H "Authorization: Bearer <clave>" -H "Content-Type: application/json" \
    -d '{"motivo": "producto atascado, cliente pago y no salio"}'
# {"status": "ok", "slot_num": 3, "segundos": 2, "detectado": true, "sensor_bloqueado": false,
#  "sensor_liberado": false, "stock_descontado": false, "motivo": "..."}
```

Como leer la respuesta:
| respuesta | significado | que hacer |
|---|---|---|
| `detectado: true` | el sensor vio caer el producto | listo |
| `detectado: false` | sensor libre y no vio caer nada | repetir (o revisar la espiral) |
| `detectado: null`, `sensor_liberado: true` | estaba tapado y se destapo mientras giraba: lo mas probable es que el atascado cayo | verificar y no repetir sin mirar |
| `detectado: null`, `sensor_liberado: false` | sigue tapado, no se puede saber si cayo | revisar fisicamente antes de repetir |

- **No registra venta**: no aparece en `ventas_locales` ni en la api. Queda solo en el log
  (`WARNING ... Despacho forzado slot=... motivo=...` y el resultado del sensor).
- El maximo de 2 segundos es para no soltar 2 productos de una vez; si no cayo, se repite.
- Errores: `401` clave invalida, `429` bloqueado por claves incorrectas, `400` segundos fuera de rango, `404` slot no sincronizado,
  `409` slot sin fila/columna.

### Errores de cobro (`PATCH /vending/<id>/<qr|tarjeta>`)

Si la venta no se concreta la respuesta trae `message`, `motivo` y `bancard_status`
(y `bancard_response` con lo que contesto el POS, si llego a contestar):

| motivo | significado | evento |
|---|---|---|
| `CANCELADO` | el cliente no completo el pago (cancelo, no paso la tarjeta, no escaneo) | `BANCARD_CANCELADO` (INFO) |
| `RECHAZADO` | el banco o la tarjeta rechazo el pago | `BANCARD_RECHAZO` (WARNING) |
| `ERROR_POS` | el POS fallo o respondio algo invalido | `BANCARD_ERROR` (ERROR) |
| `SIN_CONEXION` | no se pudo conectar con el POS | `BANCARD_CONEXION` (ERROR) |
| `ERROR_INTERNO` | fallo de la maquina (slot sin fila/columna, venta invalida, excepcion) | `COBRO_ERROR` si fue una excepcion |

No hay limite de espera de la respuesta del POS: la maquina espera hasta que el POS
diga si cobro o no (solo se limita a 10 s la conexion). Respuestas de mas de 60 s quedan
como evento `BANCARD_LENTO` (WARNING).

`CANCELADO` / `RECHAZADO` / `ERROR_POS` salen de buscar palabras en la respuesta del POS
(`_PALABRAS_CANCELADO` y `_PALABRAS_RECHAZADO` en `services/vending_service.py`). Lo que no
matchea ninguna depende del paso: en `venta-qr` y `venta-ux` (el POS espera al cliente) queda
como `CANCELADO`, porque lo normal es que no se escaneo el QR o no se paso la tarjeta; en
`descuento` (la tarjeta ya se leyo) queda como `ERROR_POS`. La respuesta del POS queda en el
detalle del evento: si aparecen errores reales del POS como `CANCELADO`, agregar palabras.

### Ventas locales
La venta se registra y ejecuta completa en la maquina (tabla `ventas_locales`), sin llamar a la api:
1. `POST /vending/ {slot_num}` valida stock/producto/precio locales y crea la venta `P`.
2. `PATCH /vending/<id>/<qr|ux>` reserva el stock (estado `E`), cobra con el POS, despacha,
   descuenta el stock local y deja la venta `A` (o `R` si el pago falla).
3. El sync sube las ventas terminadas a `POST {API_URL}/maquinas/{MACHINE_ID}/ventas-sync`
   (idempotente por `uuid`). Ventas `P`/`E` sin terminar en 15 min pasan a `C`.

El sync no bloquea: corre en su propio hilo, las llamadas http van fuera de transacciones y
`POST /stock/sync` responde `{"en_curso": true}` si ya hay uno corriendo. Tras cada venta se
pide un sync inmediato en segundo plano. `GET /vending/` lista las ultimas ventas locales.

Variables nuevas en `env.py` (opcionales):
```py
DATABASE_PATH = "db/expend_local.db"
STOCK_SYNC_INTERVAL = 60  # segundos, 0 deshabilita el sync
```

Endpoints:
- `GET /stock/` stock local de todos los slots
- `GET /stock/<slot_num>` stock local de un slot
- `POST /stock/sync` fuerza un ciclo de sincronizacion (ventas + stock)

### Probar localmente (stock + sync + migraciones)
Levanta MySQL (docker), `expend-api-node` (node), un POS falso y el processor con una configuracion
de prueba (`scripts/local_test/test_env.py`, no toca `env.py`), corre los escenarios y baja todo.
Requiere docker, node y `npm install` en `../expend-api-node/app`.
```sh
$ .venv/bin/python scripts/local_test/e2e_stock.py          # corre las verificaciones
$ .venv/bin/python scripts/local_test/e2e_stock.py --keep   # y deja todo levantado para probar a mano
$ .venv/bin/python scripts/local_test/e2e_stock.py --serve  # solo levanta el entorno con datos de demo (sin verificaciones)

# solo el processor contra otra api (variables TEST_API_URL, TEST_MACHINE_ID, TEST_POS_URL...)
$ TEST_API_URL=http://localhost:8000 .venv/bin/python scripts/local_test/run_processor.py 5001
```

### Ejecutar el proyecto
```sh
$ flask run --host=0.0.0.0 --port 5001 --debug 

# tb podemos ejecutar el run.sh que se encuentra en la consola, es lo mismo
$ bash run.sh

```

### Actualizacion automatica (timer de systemd)
Todas las noches (03:30, con hasta 20 min al azar) `autostart/update_processor.sh` hace `git fetch`
de `origin/main`. Si hay commits nuevos avanza con fast-forward, reinicia `automatica-vending` y
espera hasta 120 s a que `http://127.0.0.1:5001/` responda. Si no responde, vuelve al commit
anterior y reinicia de nuevo.

No actualiza si hay cambios sin commitear en la maquina ni si la rama local diverge de origin.
`env.py` y la base sqlite estan en `.gitignore`, asi que no se tocan.

Instalacion (una vez, en el raspberry). El usuario `rasp` tiene que poder hacer `git fetch` sin
pedir clave (deploy key ssh de solo lectura en GitHub):
```sh
$ cd /home/rasp/automatica-vending/expend-machine-processor
$ sudo -u rasp git fetch origin main   # verificar acceso al repo
$ sudo cp autostart/automatica-vending-update.service autostart/automatica-vending-update.timer /etc/systemd/system/
$ sudo systemctl daemon-reload
$ sudo systemctl enable --now automatica-vending-update.timer
```

Uso:
```sh
$ systemctl list-timers automatica-vending-update.timer   # proxima ejecucion
$ sudo systemctl start automatica-vending-update           # actualizar ahora
$ journalctl -u automatica-vending-update -n 50            # que hizo la ultima vez
```
Para seguir otra rama (ej. `release`), cambiar `UPDATE_BRANCH` en el `.service`.

Limitaciones:
- El rollback solo detecta que la app no levanta (no responde en `/`). Un error de logica que no
  tumbe la app se queda instalado hasta que se suba un arreglo.
- Si un commit se revierte por rollback, se vuelve a intentar cada noche (y se revierte otra vez)
  mientras siga siendo el ultimo de la rama. Se corta subiendo un commit que lo arregle o lo revierta.

### Verificar internamente los datos en el sqlitea
```sh
$ sqlite3 db/expend_local.db
$ .tables # ver listado de tablas generadas
$ .schema table_name # ver estructura de una tabla
```


### Docs
[db diagram](https://dbdiagram.io/d/evending-local-db-68559a7cf039ec6d362f6303)

```js
Table productos {
  id INTEGER [pk, increment]
  nombre TEXT
}

Table maquinas {
  id INTEGER [pk, increment] 
  uuid TEXT [uk]
  local_id INTEGER
}

Table slot_config {
  id INTEGER [pk, increment]
  slot_num INTEGER 
  fila INTEGER
  columna INTEGER
  activo BOOLEAN [default: true]
}

Table slots { // podemos moverlo y tomarlo como opciones
  id INTEGER [pk, increment]
  maquina_id TEXT
  slot_num INTEGER
  producto_id INTEGER [ref: > productos.id]
  stock INTEGER
  stock_minimo INTEGER
  stock_inicial INTEGER
  precio REAL
  precio_oferta REAL
  fecha_actualizacion TIMESTAMP
}

Table ventas {
  id INTEGER [pk, increment]
  slot_id INTEGER [ref: > slots.id]
  producto_id INTEGER [ref: > productos.id]
  maquina_id TEXT
  precio_venta REAL
  fecha TIMESTAMP
  estado TEXT [default: 'P']
  metodo_pago TEXT
  notas TEXT
}

// no implementado
Table usuarios {
  id INTEGER [pk, increment]
  username TEXT [unique]
  password_hash TEXT
  rol TEXT [default: 'user']
}


## Info
```sh
Ver paquetes instalados de python en .venv
pip show requests

Ver todos los pquetes instalados en env
pip list
```

### Canal remoto con la api (services/remoto_service.py)
El processor mantiene una consulta abierta con la api (long-poll de 20 s) para:
- **Ventas sin red local**: si la pantalla no llega a `http://IP:5001` (aislamiento del wifi,
  otra red, etc.) pero los dos tienen internet, la pantalla deja sus pedidos en la api y el
  processor los ejecuta contra su servidor local. Solo rutas de venta y consulta
  (`GET /`, `GET /stock/`, `POST /stock/sync`, `POST /vending/`, `PATCH /vending/<id>/ux|qr|voucher`,
  `POST /vending/<id>/no-recibido`); las de prueba de motores y despacho forzado no pasan.
  El admin lo muestra como "Responde por la API".
- **Actualizacion a pedido**: boton "Actualizar ahora" en el admin (pestaña Estado). Espera a que
  no haya ventas en curso, hace `git fetch` + `merge --ff-only` como el usuario del servicio y
  termina el proceso para que systemd lo levante con la version nueva (`run.sh` instala
  dependencias). Si la version nueva no arranca en 3 intentos, `run.sh` vuelve al commit anterior.
  La actualizacion nocturna (03:30) sigue igual.
- **Estado y logs**: commit, red (interfaces, wifi, ahorro de energia) y los logs del processor
  (nivel INFO o mas, sin cada pedido HTTP) se ven en el admin. La api guarda las ultimas 24 h,
  en memoria: un redeploy de la api borra lo anterior. Al arrancar tambien manda lo ultimo del
  registro del sistema si el usuario `rasp` puede leerlo (grupo `systemd-journal` o `adm`).

`PROCESSOR_PORT` (variable de entorno o `env.py`, por defecto 5001) es el puerto del servidor local.
