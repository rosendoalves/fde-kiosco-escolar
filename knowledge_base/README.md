# Base de conocimiento del kiosco y buffet escolar (FICTICIA)

Documentos ficticios del negocio de Mabel Ortiz (dueña) e Ignacio (vendedor). Los nombres de productos
son marcas que se venden en un kiosco; costos, proveedores, competidores y montos son inventados.

Cada archivo empieza con un encabezado de metadatos entre `---` que la ingesta exige:

| campo | qué es |
|---|---|
| `doc_id` | identificador del documento (se cita como fuente) |
| `title` | título legible |
| `roles` | quién puede leerlo: `owner` (dueña) y/o `seller` (vendedor) |
| `supplier` | `all` si aplica a todo el negocio, o el proveedor al que pertenece (`golosinas_norte`, `bebidas_sur`, `panificadora_la_espiga`) |
| `version`, `effective_date`, `owner` | versión, fecha de vigencia y responsable de mantenerlo actualizado |

Reglas de visibilidad (RBAC del PE1): costos, condiciones comerciales de los proveedores, política de
markup, punto de equilibrio y resultados son solo para la dueña. El vendedor ve precios de venta,
cantidades, entregas y procedimientos. Los documentos de un proveedor solo se recuperan cuando ese
proveedor está en contexto (la lista con la que se está trabajando), para no mezclar condiciones.
