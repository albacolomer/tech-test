# Decisiones

**Estado deseado y estado real.** El catálogo en Postgres es el estado deseado y Piezalia el
real. Cada `sync` lee todas las páginas de cada cuenta, planifica con una función pura y
ejecuta. Una cuenta que no se ha podido leer por completo no se planifica, para evitar tomar
decisiones sobre una visión incompleta de los anuncios. Nunca se reanuda un plan anterior: el
portal ha podido cambiar y una operación cortada pudo aplicarse o no.

**Feeds incompletos.** Evitar retiradas masivas por un feed malo sin bloquear las de lo vendido.
- *Fichero*: se rechaza entero (código 3, catálogo intacto) si su formato no es el esperado,
  no tiene filas, parece cortado, retiraría más del 20 % de las piezas activas o tiene más del
  10 % de filas inválidas. `--force` salta umbrales y aviso de corte, nunca un formato inválido
  ni un fichero sin filas.
- *Fila*: una fila inválida pone su pieza en cuarentena: conserva sus últimos datos válidos y no
  se retira, porque una fila rota no es una pieza vendida.

**Propiedad de los anuncios.** Solo el `sku` liga un anuncio al catálogo. Los anuncios sin `sku`
son de Jordi: ni se tocan ni cuentan para el límite. Los demás son nuestros, incluso los de la
integración previa. Lo que sigue a la venta se actualiza con `PUT`: recrearlo perdería visitas
y posición. De los anuncios con el mismo `sku` se conserva el más antiguo. El orden de
ejecución es: retiradas, actualizaciones y altas, priorizando evitar que un producto vendido
siga publicado.

**Límite de retiradas.** Segunda capa, independiente del feed: compara el plan de cada cuenta
con lo publicado y frena lo que el import no ve o entra con `--force`, como un `store_id`
erróneo. Por cuenta pasan siempre 10; por encima, como mucho el 50 % de los gestionados. Si se
supera, solo se omiten las retiradas (no altas ni cambios), con alerta y código 5;
`--allow-mass-delete` lo fuerza.

**Errores del portal.** Solo se reintenta cuando repetir es seguro; si no, se comprueba y no se
repite.
- *429 y 503*: según la especificación no se aplica nada (el simulador lo cumple), así que se
  reintenta un número acotado de veces, con el `Retry-After` o con backoff exponencial y jitter.
- *504 o timeout*: la operación puede haberse aplicado. `PUT` (título y precio completos) y
  `DELETE` (por id) se reintentan porque repetirlos deja el mismo estado; un 404 al repetir el
  `DELETE` se da por hecho. La API no los declara idempotentes: es una deducción.
- *`POST` incierto*: nunca se reenvía. Se relee la cuenta: si hay un anuncio nuevo con ese
  `sku`, el alta está recuperada; si no aparece o no se puede leer, queda incierta y la
  siguiente `sync`, al releer la cuenta, decide si crearlo. Sin claves de idempotencia en la
  API, que admite `sku` duplicados y puede aplicar el alta después de nuestra lectura, reenviar
  podría publicar la pieza dos veces y venderla dos veces; retrasar el alta una `sync` es más
  barato. Si el portal aplica la petición antigua más tarde, una `sync` posterior que detecte
  ambos anuncios retirará el duplicado y conservará el más antiguo.
- *401* detiene esa cuenta en el acto; *422* y *404 de anuncio* se registran y se sigue.
- *Circuit breaker por cuenta*: tres escrituras seguidas sin respuesta paran la cuenta hasta la
  siguiente `sync`, en vez de agotar reintentos contra un portal caído; solo un éxito lo reinicia.

**`status` y observabilidad.** Cada operación se marca *en curso* antes de enviarse y la copia
local solo refleja lo leído del portal o lo que este confirmó: si el proceso muere, queda
interrumpida, no perdida. Así `status` explica una pieza sin logs ni portal, indicando cuándo
se leyó cada cuenta.

**Concurrencia.** Un advisory lock de Postgres (liberado si el proceso muere) impide ejecutar
dos `sync` simultáneas sobre el mismo estado, evitando posibles operaciones duplicadas o
contradictorias. Si una `sync` dura más de una hora, la siguiente ejecución horaria no hace
nada y sale con código 0, porque la anterior sigue trabajando.

**Límites y decisiones pendientes.** Los `\xNN` literales en títulos (`el\xe9ctrico`) se
publican tal cual hasta que Jordi confirme que son un defecto de su exportación: decodificarlos
cambia sus datos. Las alertas van a la base y al código de salida; falta decidir qué códigos
notificar y por qué canal.
