# PE7 · API de producción y monitoreo activo

## 1. Resumen ejecutivo

El sistema ejecuta análisis de capacidad desde FastAPI en un worker ARQ independiente. Conserva el historial en Redis, suspende las recomendaciones críticas hasta recibir una decisión explícita y exporta trazas a Phoenix. Se validó la ejecución con Docker Compose, HTTP real, Redis, ARQ, Phoenix y Chromium. Se validaron los perfiles local y externo.

## 2. Estado de las etapas

| Componente | Estado | Evidencia |
|---|---|---|
| API, contratos y aislamiento | PASS | tests/test_api_tasks.py y tests/test_production.py |
| Procesamiento asíncrono y concurrencia | PASS | tests/test_worker.py y scripts/verify_pe7.py |
| Estado, checkpoint y recuperación | PASS | tests/test_task_persistence.py y tests/test_redis_checkpoints.py |
| HITL previamente aprobado | PASS | [Cierre detallado](PE7-HITL.md) y tests/test_hitl.py |
| Telemetría y tolerancia a fallos | PASS | [Spans y resultados](PE7-evidence.json) |
| Métricas y retención | PASS | Capturas y prueba de limpieza con Redis real |
| Cliente web complementario | PASS | frontend/console.spec.js |
| Inferencia externa | PASS | [Consumo](PE7-external.json) |

## 3. Matriz de trazabilidad académica

La auditoría de 1d2dd12 se realizó contra los cinco criterios de la rúbrica oficial. La evidencia adicional procede de la base original de Phoenix, consultada desde una copia aislada.

| Requisito comunicado | Resultado y comprobación | Acción pendiente |
|---|---|---|
| Repositorio público | GitHub respondió 200 sin autenticación y visibilidad public para [nexo-llm](https://github.com/gastonjaureguib-stack/nexo-llm) | Ver historial de main |
| API asíncrona FastAPI | PASS. Uvicorn respondió en HTTP, POST devolvió 202 y el procesamiento ocurrió fuera de la API | Ninguna para la demostración local |
| Redis | PASS. Redis 8.2.3, AOF, ARQ y pools separados | Mantener el volumen |
| Estado persistente | PASS. Recreación de Redis y verificación del historial tras reinicios | No se probó pérdida de disco |
| Observabilidad activa | PASS. Se consultaron spans por la API REST de Phoenix, con correlación de cinco trazas | Proteger el colector antes de exponerlo |
| Human in the Loop | PASS. Pausa, autenticación, aprobación, rechazo y recuperación | El secreto compartido no identifica personas |
| Cinco solicitudes concurrentes | PASS. Cinco envíos simultáneos y medición de solapamiento en ARQ | No extrapolar a carga sostenida |
| Capturas de costo y latencia p95 | PASS para el modo local. [Escritorio](screenshots/metrics.png) y [móvil](screenshots/mobile.png) | [Consumo externo](screenshots/external.png) |

## 4. Arquitectura definitiva

Ver el [diagrama y el contrato HTTP](README.md). La API valida entradas y decisiones. TaskRepository hace transiciones por versión. ARQ entrega intentos iniciales o reanudaciones identificadas. El worker ejecuta y reconcilia. LangGraph organiza Supervisor, Investigación, Análisis, Validation, revisión y síntesis. ResearchSaver extiende AsyncRedisSaver. El estado de negocio y los checkpoints conservan ciclos independientes.

Una proyección crítica bloquea la síntesis aun con mitigación documentada. La decisión se asocia a la tarea, hilo, checkpoint e interrupción. Al rechazar se cierra la ejecución sin recomendación. Al aprobar se reencola el intento y se verifica la pausa durable antes de reanudar. Se protege la entrada a síntesis. Las explicaciones, los estados y los fallos inyectados están en [PE7-HITL.md](PE7-HITL.md).

## 5. Cambios respecto del cierre HITL

- Se añadieron `src/nexo_api/telemetry.py`, `tests/test_production.py`, `scripts/verify_pe7.py`, `PE7.md`, `PE7-evidence.json` y capturas en `screenshots/`.
- El proyecto `frontend/` incluye package.json, package-lock.json, index.html, src.jsx, style.css, vite.config.js, console.spec.js y phoenix.mjs.
- Se actualizaron README.md, .env.example, .gitignore, pyproject.toml, requirements.txt, docker-compose.yml y tests/test_api_tasks.py.
- Bajo `src/nexo_api/` se modificaron main.py, api/tasks.py, schemas/tasks.py, services/repository.py, services/runtime.py, services/task_service.py y worker.py.
- Se mantuvieron Dockerfile, el resto de los componentes HITL y los cambios locales de PE1 a PE6. El agregado al contrato OpenAPI comprueba el endpoint nuevo además de las rutas anteriores.

## 6. Validación y regresión

La línea base fue de 251 pruebas y 55 subpruebas. La ejecución integral previa al perfil externo de pytest en la .venv reparada, con NEXO_TEST_REDIS=1, pasó 254 pruebas y 55 subpruebas en 190,95 segundos, sin fallos ni omisiones. Las tres incorporaciones verifican filtrado de callbacks, controles HTTP del navegador y métricas con retención real. El XML de pytest contiene 309 entradas incluidas las subpruebas.

Playwright ejecutó tres casos adicionales con Chromium. Pasaron la recuperación de cinco tareas en escritorio y móvil, la aprobación y el rechazo. Ambas decisiones probaron primero una credencial incorrecta y comprobaron la ausencia de datos persistidos en localStorage y sessionStorage. El proceso integral terminó correctamente en un proyecto Compose independiente.

Las pruebas de errores de proveedor, adaptadores, timeouts y fallos de red incluyen dobles controlados. Los casos de persistencia, carreras, reinicios y concurrencia utilizan Redis y ARQ reales. La suite de navegador utiliza un proceso Uvicorn y servicios Compose reales. Los proveedores externos de inferencia y embeddings no participaron en esa regresión. Las tres advertencias de pytest se deben a langchain-community y dos llamadas internas de ARQ a close. Se mantuvieron versiones compatibles para evitar una migración ajena a PE7.

## 7. Integraciones y recuperación

Se levantaron proyectos Compose independientes con puertos aleatorios y volúmenes propios. Redis usa AOF con appendfsync always y noeviction. API, worker, Redis y Phoenix respondieron a sus comprobaciones de salud. La prueba de caída detuvo exclusivamente el Phoenix del proyecto de prueba. La solicitud de control terminó en DONE durante la interrupción. Tras reiniciar se redescubrió el puerto y se verificó una traza nueva. No se garantiza el reenvío de todos los spans perdidos durante la caída. Los servicios se retiraron con down sin eliminar volúmenes.

Durante la implementación se corrigieron el rechazo de OTLP por autenticación predeterminada de Phoenix en la red de laboratorio, la correlación incompleta de dos tipos de span, el cambio de puerto al reiniciar y la importación de la tipografía. Se verificó el resultado después de cada corrección.

## 8. Observabilidad

Se volvió a abrir el volumen aislado de Phoenix y se cotejaron las cinco trazas con el JSON conservado. Coincidieron los conteos y los nombres de las operaciones de los 161 spans. El verificador ejecuta `frontend/phoenix.mjs` antes de retirar los servicios para guardar estas dos capturas de la interfaz de Phoenix.

- [Caso aprobado](screenshots/phoenix-approve.png) · 36 spans. Después de la interrupción aparecen HITL.approve, ARQ.resume y sintesis.
- [Caso rechazado](screenshots/phoenix-reject.png) · 32 spans. La traza incluye HITL.reject y no contiene ARQ.resume ni sintesis.

La latencia que muestra cada captura de Phoenix corresponde a una traza individual. El p95 de las cinco tareas se calcula a partir del registro de estados y aparece en la [captura del panel](screenshots/metrics.png).

Se envía OTLP gRPC por lotes a Phoenix, proyecto nexo-pe7. El servidor produce el contexto de traza y el repositorio lo conserva para los otros procesos. La etiqueta de sesión es el SHA-256 del UUID aleatorio. El verificador exige que el identificador de consulta, el tema sintético y el token de prueba estén ausentes de las respuestas de spans. Comprueba un trace_id por tarea y cinco trace_id distintos. El [JSON](PE7-evidence.json) contiene identificadores de traza, conteos y nodos observados. Esos identificadores corresponden al proyecto aislado de la ejecución. Una nueva prueba genera otros.

Se registran envío, intento del worker, orquestador, nodos, BM25, herramientas, interrupción, aprobación, rechazo y reanudación. La instrumentación usa nombres permitidos y omite textos y excepciones originales. No se instrumentan como operaciones de IA el sondeo periódico del frontend ni las rutas de salud. El callback para modelos admite conteos de uso cuando se suministran. La ruta local no invoca modelos.

## 9 y 10. Concurrencia, rendimiento y costos

Muestra del 2026-12-16. Hubo 5 intentos iniciales simultáneos, 5 trazas independientes y 161 spans correlacionados en la consulta. La tasa DONE fue del 80 %, la de rechazo explícito del 20 % y la de fallos técnicos del 0 %. Las cinco tareas alcanzaron el estado esperado.

| Caso | Cierre | Cola ms | Proceso ms | Espera humana ms | Latencia ms | Spans |
|---|---|---:|---:|---:|---:|---:|
| Normal 1 | DONE | 187,672 | 765,143 | 0,000 | 952,815 | 31 |
| Normal 2 | DONE | 233,052 | 729,648 | 0,000 | 962,700 | 31 |
| Normal 3 | DONE | 230,638 | 696,210 | 0,000 | 926,848 | 31 |
| Crítico aprobado | DONE | 349,629 | 739,670 | 428,511 | 1517,810 | 36 |
| Crítico rechazado | REJECTED | 263,473 | 712,397 | 574,567 | 1550,437 | 32 |
| Media | — | 252,893 | 728,614 | 200,616 | 1182,122 | — |
| p95 | — | 349,629 | 765,143 | 574,567 | 1550,437 | — |

![Muestra real de cinco análisis](screenshots/metrics.png)

El script envía cinco POST con asyncio.gather. La concurrencia efectiva se calcula mediante los intervalos de inicio y fin de ARQ.initial recibidos en Phoenix. Se comparan saldos para las tres solicitudes normales y faltantes para dos críticas. Se aprueba una y se rechaza la otra. Otra solicitud finaliza con ambas pausadas. Las solicitudes de control, las de navegador y las de recuperación no entran en la muestra. La prueba separada de cinco consumidores verifica independencia y tratamiento de excepción y timeout.

La latencia individual abarca desde creación del registro hasta la transición terminal. No incluye el transporte HTTP previo ni el tiempo hasta que el usuario observa el sondeo. Las duraciones suman intervalos PENDING, RUNNING y AWAITING_APPROVAL. Un nuevo encolado suma otro intervalo. El tiempo de proceso mide ocupación de la ejecución, incluidas esperas de E/S. Las pausas se resuelven automáticamente en el ensayo mediante el mismo contrato protegido que usa un operador. No representan tiempos humanos típicos. La media es aritmética. El p95 usa rango más próximo, posición ceil(0,95 × n), que con cinco observaciones corresponde al máximo. Las cifras no estiman un SLA ni una distribución de producción.

El 16 de diciembre de 2026 el modo evaluado utilizó BM25, selección determinista y una herramienta aritmética local. No hubo invocaciones facturables. Entrada y salida fueron cero tokens de proveedor por tarea y en total. El costo estimado de inferencia fue USD 0,00 individual y agregado. No hay tarifa de modelo aplicable ni comprobante de facturación. No se estiman electricidad, infraestructura o trabajo humano. Un modo que incorpore modelos requerirá sustituir el contrato de consumo local por medición de uso y tarifas fechadas antes de usar estas cifras.

### Muestra independiente con GPT-4o mini

**Evidencia de Phoenix para la rúbrica.** La [vista Traces](screenshots/phoenix-p95.png) muestra cinco trazas y un p95 de **3,82 s**. Es el percentil de las duraciones completas de Phoenix. La columna de la operación raíz POST mide solo el envío. El p95 de 3838,133 ms del panel propio usa transiciones del trabajo y rango más próximo. Son mediciones distintas de la misma corrida.

La tabla nativa redondea a menos de USD 0,01 por traza. Ver los desgloses de [45 tokens](screenshots/phoenix-cost-0.png) y [46 tokens](screenshots/phoenix-cost-1.png). Para ver los importes exactos se incluye la [captura de la respuesta formateada](screenshots/phoenix-costs.png) y el [JSON de Phoenix](screenshots/phoenix-costs.json). El campo GraphQL `costSummary` de cada traza proviene de Phoenix. Se cotejó con la tabla `span_costs` de la plataforma, modelo interno 207. Cuatro trazas consumieron 43 tokens de entrada y 2 de salida por USD 0,00000765 cada una. La aprobada consumió 44 y 2 por USD 0,00000780.

Los alias job1 a job5 siguen el orden de PE7-external.json. Los [intervalos ARQ.initial](screenshots/phoenix-arq.json) extraídos de los spans comparten los mismos traceId. Las cinco ejecuciones coincidieron desde las 10:55:31,445757 hasta las 10:55:34,209019 UTC. Los nombres y conteos de los 136 spans coinciden con el informe.

El 16 de diciembre de 2026 se procesaron cinco tareas simultáneas. El modelo clasifica términos permitidos para ampliar la búsqueda. La revisión crítica sigue a cargo del operador. Phoenix registró cinco trazas y 136 spans. Cuatro tareas terminaron en DONE y una en REJECTED, sin fallos técnicos. La latencia media fue de 3379,299 ms y el p95 de 3838,133 ms.

Los 216 tokens de entrada sin caché y 10 de salida suman USD 0,0000384 estimados con las tarifas configuradas de USD 0,15 y USD 0,60 por millón respectivamente. El cálculo usa el consumo informado por el proveedor y no acredita el importe de una factura.

[Muestra con GPT-4o mini](PE7-external.json) · [Costo y p95](screenshots/external.png) · [Phoenix con consumo](screenshots/phoenix-external-llm.png) · [Aprobación](screenshots/phoenix-external-approve.png) · [Rechazo](screenshots/phoenix-external-reject.png)

## 11. Retención de Redis

El valor predeterminado de Compose es siete días para conservar resultados durante una semana de revisión sin crecimiento indefinido del historial terminal. La tarea toma la política al crearse. Fuera de Compose, si no se define la variable, no se programa eliminación. Las tareas históricas sin política quedan intactas. No se aplican TTL a hilos vivos. La espera de aprobación no caduca. Un índice ordenado registra el vencimiento al cerrar. El reconciliador procesa hasta cien candidatos por barrido, excluye rechazos cuyo cierre sigue pendiente, verifica identidad y borra el hilo mediante el saver antes de retirar el registro por comparación de versión. Un corte intermedio admite reintento. No existe transacción distribuida entre estos pasos.

La prueba usa Redis y el saver reales y adelanta la fecha de corte pasada al limpiador. Al día seis conserva el terminal y al día ocho verifica que registro y checkpoint desaparecieron. La tarea pendiente, la activa y la que espera aprobación sobreviven. Esto comprueba la política sin esperar ocho días reales.

## 12. Interfaz

React, Vite, Manrope local y acentos verdes. El panel permite crear análisis, recuperar identificadores conocidos, filtrar estados, consultar tiempos y resultados, revisar el riesgo y decidir. La selección de hasta cien tareas vive en memoria. El operador debe conservar los UUID para recuperarlas después de recargar. No existe un directorio público de resultados. El panel utiliza los cierres de la vista para el p95 y el costo. [Revisión crítica](screenshots/review.png).

## 13. Seguridad

- Entradas Pydantic, campos adicionales prohibidos, decisión booleana estricta y errores HTTP sanitizados. Rechazo de hosts ajenos, sin CORS permisivo, política de contenido para el panel, respuestas de tareas sin caché y bloqueo de marcos externos.
- La credencial se introduce en un campo de contraseña en contexto seguro, se limpia antes de la solicitud y viaja en Authorization. La consola no la persiste en almacenamiento del navegador ni la recibe al compilar. La prueba usa un secreto aleatorio y verifica su ausencia en logs de API y worker y en spans.
- Sin credencial o ante divergencia de estado se bloquea la decisión. Las pruebas cubren replay, concurrencia e identificadores cruzados. El secreto compartido no acredita identidad individual. No se promete ejecución exactamente una vez.
- Los puertos de Compose se publican solo en loopback. El laboratorio usa Phoenix sin autenticación y gRPC interno sin TLS. No exponer estos servicios en una red compartida. En un entorno multiusuario se requieren TLS, autenticación de lectura, permisos por propietario, límites de solicitudes y gestión de claves. El UUID permite leer la tarea a quien lo conozca.
- Revisión de archivos versionables mediante patrones de claves y comprobación de secretos configurados. Un análisis de patrones no demuestra ausencia absoluta de secretos. La auditoría de npm incluye desarrollo y producción. No constituye una auditoría externa de infraestructura.

## 14 a 16. Compatibilidad, instalación y Git

Se conserva el flujo independiente de PE1 a PE6. La regresión incluye agentes, clientes, pipeline, RAG, evaluaciones y orquestador. Se reparó la .venv existente con las dependencias fijadas y se verificó pip check. Compose instaló Python 3.12 en una imagen aislada. npm ci y la compilación se repitieron en una carpeta temporal nueva usando package-lock.json. npm audit informó cero vulnerabilidades conocidas. Las instrucciones están en [README.md](README.md). Las dependencias Python directas están fijadas. La resolución transitiva de pip puede cambiar.

El cierre parte del commit 3dc38d7 de PE6. PE7-HITL.md conserva el estado histórico de esa etapa.

## 17 y 18. Límites y dictamen

La revisión de la rúbrica cubre API asíncrona, persistencia, observabilidad, revisión humana y documentación. Se comprobó el clon público limpio de 1d2dd12 sin credenciales. El ensayo automatiza las decisiones por HTTP para reproducir el flujo de un operador.
