# Decisiones

> Borrador en curso: se condensará a una página al final.

**Estado deseado y estado real.** El catálogo (Postgres) es el estado deseado; Piezalia es el
estado real. Cada `sync` lee todas las páginas de cada cuenta, calcula un plan y lo ejecuta.
Si una ejecución se interrumpe, la siguiente vuelve a leer y a planificar: no se reanudan
planes antiguos. Las operaciones se guardan para auditoría y para `status`.

**Feed: dos niveles de validación.** Un feed a medias no puede retirar medio catálogo, pero
unas filas malas tampoco pueden bloquear las retiradas de piezas vendidas.
- *Fichero*: se rechaza entero (código 3, catálogo intacto) si la cabecera no es la esperada,
  no hay filas, falta el salto de línea final o la última fila está rota, si dejaría inactivos
  más del 20 % de los productos activos distintos, o si más del 10 % de las filas son
  inválidas. `import --force` lo fuerza. Si no hay un catálogo anterior, el 20 % no aplica.
- *Fila*: una fila inválida se pone en cuarentena. Si su `product_id` es legible y no vacío,
  el producto sigue presente y conserva sus últimos datos válidos; si es nuevo, no se crea.
  Los `product_id` duplicados con datos distintos se rechazan los dos (y conservan los datos
  anteriores); si son idénticos, se unifican.
- `product_id` se recorta de espacios, se trata como texto (ceros a la izquierda) y distingue
  mayúsculas. El precio exige punto decimal y como mucho 2 decimales; no se adivinan formatos.
  Los títulos largos se recortan a la longitud máxima (como hacía la integración anterior).

**Anuncios.** Los que no tienen `sku` son de Jordi y no se tocan. Los que tienen `sku` son
nuestros, también los de la integración anterior. Un anuncio que sigue a la venta se actualiza
con `PUT`, nunca se retira y se vuelve a crear. Si hay duplicados de un `sku` en una cuenta,
se conserva el más antiguo. Orden de ejecución: retiradas, actualizaciones y altas.

**Límite de retiradas en `sync`.** Por cuenta, hasta 10 retiradas siempre se permiten; por
encima, no pueden superar el 50 % de los anuncios que gestionamos (cuentan también los
duplicados). Si se supera, se omiten las retiradas de esa cuenta, se guarda una alerta y se sale
con código 5. `sync --allow-mass-delete` lo fuerza.

**Errores del portal.** 429 y 503 no aplican nada: se reintenta (respetando `Retry-After`).
Un 504 o un timeout en un `POST` puede haberse aplicado: no se reintenta a ciegas, se vuelve a
leer la cuenta y se busca el `sku`. Un token caducado detiene solo esa cuenta.

**Concurrencia.** Un advisory lock de Postgres impide dos `sync` a la vez y se libera solo si
el proceso muere.

**Mejoras opcionales.** Decodificar las secuencias literales `\xNN` de algunos títulos.
