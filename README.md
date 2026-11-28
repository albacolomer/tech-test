# catalog-sync

Sincroniza el catálogo de Desguaces Rovira (el feed CSV de su programa de gestión) con sus
cuentas de Piezalia. Tres comandos, pensados para lanzarse desde cron:

| Comando | Qué hace |
|---|---|
| `import <feed>` | Valida el feed y guarda el catálogo en Postgres. *(en construcción)* |
| `sync` | Deja cada cuenta de Piezalia como dice el catálogo. *(en construcción)* |
| `status <product_id>` | Explica el estado de una pieza y su historial. *(en construcción)* |

Comandos de operación: `migrate` (aplica las migraciones) y `doctor` (comprueba configuración,
base de datos y acceso a cada cuenta).

## Arrancar el entorno

Requisitos: Docker con Docker Compose v2.

```sh
docker compose up -d --build db portal     # Postgres + simulador de Piezalia
docker compose build app                   # imagen de la aplicación
docker compose run --rm app migrate        # esquema de la base de datos
docker compose run --rm app doctor         # comprueba que todo está conectado
```

`doctor` hace una sola petición de lectura por cuenta. Con la configuración por defecto del
simulador, la cuenta 4 sale como `AVISO` (token caducado): es intencionado.

Los feeds de `data/` están montados en `/data` dentro del contenedor:

```sh
docker compose run --rm app import /data/feed_dia1.csv
docker compose run --rm app sync
docker compose run --rm app status 0044000602
```

El simulador queda en <http://localhost:8080/docs> y Postgres en `localhost:5432`
(usuario/contraseña/base `catalog`). Si esos puertos están ocupados, cámbialos con
`DB_HOST_PORT` / `PORTAL_HOST_PORT` (ver `.env.example`).

Parar y borrar los datos: `docker compose down -v`.

## Códigos de salida

| Código | Significado |
|---|---|
| 0 | Correcto |
| 1 | Error inesperado, configuración inválida o comprobación fallida |
| 2 | Uso incorrecto de la línea de comandos |
| 3 | `import`: feed rechazado entero por un umbral de seguridad; el catálogo no cambia |
| 4 | `sync`: terminó, pero alguna operación o cuenta falló (se reintenta en la siguiente) |
| 5 | `sync`: el límite de retiradas bloqueó las retiradas de alguna cuenta |

## Configuración

Variables de entorno con prefijo `CATALOG_SYNC_` (o un fichero `.env`; ver `.env.example`):
URL de la base de datos y del portal, fichero de cuentas, timeout HTTP, longitud máxima del
título y los umbrales de seguridad.

## Desarrollo

```sh
python -m venv .venv
.venv/Scripts/activate        # Windows; en Linux/macOS: source .venv/bin/activate
pip install -e ".[dev]"

pytest                        # tests
ruff check . && ruff format --check .
mypy
```

Los tests marcados `integration` necesitan Postgres (`docker compose up -d db`). Usan su
propia base `catalog_test`, que se borra y se recrea en cada ejecución; se puede cambiar con
`TEST_DATABASE_URL` (tiene que acabar en `_test`). Si Postgres no está accesible, esos tests se
saltan e indican el motivo; `pytest -m "not integration"` los excluye.

Nueva migración tras cambiar los modelos:

```sh
alembic revision --autogenerate -m "descripción"   # revisar el fichero generado
catalog-sync migrate
```
