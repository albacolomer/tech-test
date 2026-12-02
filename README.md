# catalog-sync

Sincroniza el catálogo de Desguaces Rovira (el feed CSV de su programa de gestión) con sus
cuatro cuentas de Piezalia. Está pensado para lanzarse desde cron, sin nadie mirando:

| Comando | Qué hace |
|---|---|
| `import <feed>` | Valida el feed y, si es fiable, lo guarda como catálogo en Postgres. |
| `sync` | Deja cada cuenta de Piezalia como dice el catálogo. `--dry-run` muestra el plan sin escribir nada; `--allow-mass-delete` levanta el límite de retiradas. |
| `status <product_id>` | Explica el estado de una pieza en el catálogo y en cada cuenta (según la última lectura de cada una), y por qué. |

Comandos de operación: `migrate` (aplica las migraciones) y `doctor` (comprueba la
configuración, la base de datos y el acceso a cada cuenta).

Las decisiones de diseño y su porqué están en [DECISIONES.md](DECISIONES.md).

## Arrancar el entorno

Requisitos: Docker con Docker Compose v2. No hace falta Python en la máquina.

```sh
docker compose up -d --build db portal     # Postgres + simulador de Piezalia (sin modificar)
docker compose build app                   # imagen de la aplicación
docker compose run --rm app migrate        # esquema de la base de datos
docker compose run --rm app doctor         # comprueba que todo está conectado
```

Si ya tenías la base de una versión anterior, vuelve a ejecutar `migrate` tras actualizar el
código. Con la configuración por defecto del simulador, `doctor` muestra la cuenta 4 como
`AVISO` (token caducado): es intencionado.

El simulador queda en <http://localhost:8080/docs> y Postgres en `localhost:5432`
(usuario, contraseña y base: `catalog`). Si esos puertos están ocupados, cámbialos con
`DB_HOST_PORT` / `PORTAL_HOST_PORT` (ver `.env.example`). Para parar y borrar los datos:
`docker compose down -v`.

> **Git Bash en Windows** convierte `/data/...` en una ruta de Windows. Antepón
> `MSYS_NO_PATHCONV=1` a los comandos o usa PowerShell.

## Recorrido con los feeds de ejemplo

Los feeds de `data/` están montados en `/data` dentro del contenedor. Salidas reales
(recortadas) contra el simulador recién arrancado. Con `CATALOG_SYNC_LOG_LEVEL=WARNING` se
ocultan los logs de progreso, que van a stderr.

**Día 1.** El feed es correcto; la `sync` crea, actualiza y retira lo necesario en las cuentas
1 a 3, pero la cuenta 4 tiene el token caducado, así que la `sync` sale con código 4:

```text
$ docker compose run --rm app import /data/feed_dia1.csv
Importación #1 de feed_dia1.csv aceptada.
  Productos: 600 nuevos, 0 actualizados, 0 retirados, 0 restaurados, 0 sin cambios

$ docker compose run --rm app sync
Cuenta 1: sincronizada
  105 creados (1 recuperados tras perder la respuesta), 11 actualizados, 6 retirados, 21 sin cambios; 2 manuales sin tocar
...
Cuenta 4: NO DISPONIBLE (token_expired); no se ha leído ni modificado. Renueva el token en el portal o revisa accounts.csv.
Resultado: incompleta; lo pendiente se volverá a evaluar en la próxima ejecución (código 4)
```

**Día 2.** El feed trae 36 filas inválidas de 602 (6 %, por debajo del umbral del 10 %), así
que se acepta. Las 28 piezas afectadas (hay ids repetidos en varias filas y 2 filas sin
`product_id`) quedan en cuarentena: conservan sus últimos datos válidos y no se retiran. Las 30
piezas que ya no vienen se retiran del catálogo:

```text
$ docker compose run --rm app import /data/feed_dia2.csv
Importación #2 de feed_dia2.csv aceptada.
  Filas: 602 (36 inválidas, 2 en blanco); productos válidos: 562
  Productos: 20 nuevos, 64 actualizados, 30 retirados, 0 restaurados, 478 sin cambios
  En cuarentena: 28 (fila inválida: conservan sus últimos datos válidos y no se retiran)
Filas inválidas (36):
  línea 30 [312042G]: price '443,90' no es un número con punto decimal
  ...

$ docker compose run --rm app sync --dry-run      # qué haría, sin tocar nada
$ docker compose run --rm app sync
```

**La pregunta de Jordi**, «¿por qué este elevalunas no está en mi cuenta 4?»:

```text
$ docker compose run --rm app status 161298364
Pieza 161298364
Catálogo: activa
  Título: «MANDO ELEVALUNAS TRASERO IZQUIERDO RENAULT LAGUNA GRANDTOUR»
  Precio: 9.74
  Cuentas: 3, 4
  ...
Piezalia (según la última lectura de cada cuenta; status no consulta el portal):
  Cuenta 3: AL DÍA · anuncio L531 «MANDO ELEVALUNAS TRASERO IZQUIERDO RENAULT LAGUNA GRANDTOUR» 9.74
    Última lectura de la cuenta: 2026-12-01 19:43 UTC
    Último cambio: publicada en la sincronización #1 (2026-12-01 19:42 UTC)
  Cuenta 4: PENDIENTE DE PUBLICAR
    Esta cuenta aún no se ha leído de Piezalia.
    Por qué: la cuenta no está disponible (token_expired) desde 2026-12-01 19:43 UTC; no se sincroniza hasta que se renueve el token en el portal o se corrija accounts.csv.
Historial en el catálogo (más reciente primero):
  2026-12-01 19:42 UTC · importación #1 · alta: «MANDO ELEVALUNAS TRASERO IZQUIERDO RENAULT LAGUNA GRANDTOUR» 9.74, cuentas 3, 4
```

Al renovar el token (en el simulador: `curl -X POST localhost:8080/_admin/accounts/4/renew`),
la siguiente `sync` publica lo pendiente en la cuenta 4 y termina con código 0. Otros casos que
`status` explica: `status 5636619217` (en cuarentena por `price 'GRATIS'`), `status 108042E`
(retirada del catálogo y de Piezalia), `status 5110541` (el portal perdió la respuesta del
alta y se comprobó que el anuncio sí se había creado).

## Uso desde cron

Todo corre con Docker Compose desde la carpeta del proyecto (aquí, `/opt/catalog-sync`). `-T`
evita pedir una terminal, que cron no tiene, y `docker compose run` devuelve el código de
salida del comando. El resumen va a stdout y los logs a stderr; conviene guardar los dos.

`sync` cada hora:

```cron
0 * * * * cd /opt/catalog-sync && docker compose run --rm -T app sync >> /var/log/catalog-sync/sync.log 2>&1
```

`import` se lanza cuando llega un feed, desde el proceso que lo recibe. El contenedor solo ve
`./data` (montado en `/data`), así que el feed se deja ahí o se monta su carpeta con `-v`:

```sh
cd /opt/catalog-sync
# feed copiado en ./data
docker compose run --rm -T app import /data/feed.csv
# o montando la carpeta donde llegan los feeds
docker compose run --rm -T -v /srv/rovira/feeds:/feeds:ro app import /feeds/feed.csv
```

cron usa un `PATH` mínimo: si no encuentra `docker`, pon su ruta completa (`command -v docker`).

- Una `sync` que encuentra otra en marcha no hace nada y sale con 0. Dos `import` a la vez se
  ejecutan uno detrás de otro.
- Si una `sync` se interrumpe (kill, reinicio), la siguiente vuelve a leer las cuentas y
  planifica de cero: no hay nada que limpiar a mano.
- Un token renovado solo requiere actualizar `accounts.csv`; se lee en cada ejecución.
- Propuesta inicial, pendiente de decidir con el cliente (ver [DECISIONES.md](DECISIONES.md)):
  alertar con los códigos 1, 3, 4 (si se repite) y 5.

## Códigos de salida

| Código | Significado |
|---|---|
| 0 | Correcto (también una `sync` que no hace nada porque ya hay otra en marcha) |
| 1 | Error inesperado, configuración inválida, comprobación fallida o pieza desconocida en `status` |
| 2 | Uso incorrecto de la línea de comandos |
| 3 | `import`: feed rechazado entero; el catálogo no cambia |
| 4 | `sync`: terminó, pero alguna operación o cuenta falló o quedó incierta; la siguiente `sync` vuelve a leer el portal y reevalúa lo pendiente |
| 5 | `sync`: el límite de retiradas bloqueó las retiradas de alguna cuenta |

## Configuración

La aplicación lee variables de entorno con el prefijo `CATALOG_SYNC_` y, si existe, un fichero
`.env` en el directorio desde el que se ejecuta (ver `.env.example`):

| Variable | Por defecto | Descripción |
|---|---|---|
| `CATALOG_SYNC_DATABASE_URL` | `postgresql+psycopg://catalog:catalog@localhost:5432/catalog` | Conexión a Postgres. |
| `CATALOG_SYNC_PIEZALIA_BASE_URL` | `http://localhost:8080` | URL base de la API de Piezalia. |
| `CATALOG_SYNC_ACCOUNTS_FILE` | `accounts.csv` | CSV con `account_id,token`; se lee en cada ejecución. |
| `CATALOG_SYNC_HTTP_TIMEOUT_SECONDS` | `30` | Timeout HTTP (conexión y respuesta) de las peticiones a Piezalia, en segundos. |
| `CATALOG_SYNC_LOG_LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, `ERROR` o `CRITICAL` (también `--log-level`). Los logs van a stderr, en inglés. |
| `CATALOG_SYNC_MAX_TITLE_LENGTH` | `80` | Los títulos más largos se publican recortados. |
| `CATALOG_SYNC_IMPORT_MAX_REMOVED_RATIO` | `0.20` | `import` rechaza el feed si retiraría más de esta parte del catálogo activo. |
| `CATALOG_SYNC_IMPORT_MAX_INVALID_RATIO` | `0.10` | `import` rechaza el feed si hay más de esta parte de filas inválidas. |
| `CATALOG_SYNC_SYNC_DELETE_FREE_ALLOWANCE` | `10` | Retiradas por cuenta siempre permitidas. |
| `CATALOG_SYNC_SYNC_DELETE_MAX_RATIO` | `0.50` | Por encima de esas, máximo de retiradas sobre los anuncios gestionados. |

En Docker Compose, el servicio `app` fija la base de datos (`db`), el portal
(`http://portal:8080`) y el fichero de cuentas (`./accounts.csv`, montado en
`/config/accounts.csv`). El contenedor no lee `.env`. Solo `CATALOG_SYNC_LOG_LEVEL` se toma
del entorno o del `.env` del proyecto. Cualquier otra variable se pasa con `-e`, por ejemplo:
`docker compose run --rm -e CATALOG_SYNC_HTTP_TIMEOUT_SECONDS=60 app sync`.

Docker Compose usa además `DB_HOST_PORT`, `PORTAL_HOST_PORT` y `POSTGRES_PASSWORD`; no son
variables de la aplicación.

## Qué se guarda

| Tabla | Contenido |
|---|---|
| `feed_imports`, `feed_row_errors` | Cada intento de importación (aceptado, rechazado o fallido), con sus filas inválidas. |
| `products`, `product_events` | El catálogo (estado deseado) y el historial de cambios de cada pieza. |
| `sync_runs`, `sync_operations` | Cada `sync`, su plan y el resultado de cada operación. |
| `listings` | La copia de lo que hay en Piezalia según la última lectura de cada cuenta. |
| `account_state`, `alerts` | La salud de cada cuenta y las alertas, abiertas hasta que se resuelven (token caducado, retiradas bloqueadas...). |

## Desarrollo

```sh
python -m venv .venv
.venv/Scripts/activate        # Windows; en Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"
docker compose up -d db portal

pytest                        # unos 3,5 minutos
ruff check . && ruff format --check .
mypy
```

> **Atención: los tests de integración borran datos.** Los marcados `integration` usan Postgres
> y el simulador:
> - **Base de datos dedicada.** Usan `catalog_test`, en el mismo Postgres, y la **borran y
>   recrean** en cada ejecución. Se puede cambiar con `TEST_DATABASE_URL`, que tiene que acabar
>   en `_test`. Nunca la apuntes a una base cuyos datos quieras conservar.
> - **Simulador.** **Reinician el simulador** (`http://127.0.0.1:8080`, o el de
>   `TEST_PIEZALIA_URL`) y se pierden sus anuncios. No los lances mientras usas el simulador para
>   otra cosa, ni contra un portal que no sea un simulador desechable.
>
> Si los servicios no están accesibles, esos tests se saltan e indican el motivo.
> `pytest -m "not integration"` los excluye.

Organización de `src/catalog_sync/`:

| Módulo | Responsabilidad |
|---|---|
| `feed/` | Lectura y validación del CSV (puro). |
| `importer.py` | Umbrales de seguridad y guardado del catálogo en una transacción. |
| `piezalia/` | Cliente HTTP: paginación, reintentos y verificación de altas dudosas. |
| `planner.py` | Calcula el plan de una cuenta a partir del catálogo y de sus anuncios (puro). |
| `sync/` | Orquesta la `sync`: lectura, límite de retiradas, ejecución y registro. |
| `status/` | Recoge los datos de una pieza y redacta la explicación. |
| `db/` | Modelos SQLAlchemy y migraciones Alembic. |

Nueva migración tras cambiar los modelos:

```sh
alembic revision --autogenerate -m "descripción"   # revisar el fichero generado
catalog-sync migrate
```
