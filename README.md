# Nexo Intelligence

Nexo ayuda a un equipo de operaciones a decidir si un volumen conservará espacio suficiente hasta la próxima intervención. Combina documentación técnica, una proyección verificable y revisión humana. Con 120 GB libres, crecimiento diario de 15 GB y una ventana de 10 días, el volumen se agotaría al día 8 y faltarían 30 GB. El sistema detiene la recomendación hasta recibir una decisión. No ejecuta cambios en servidores.

## Arranque local

Se requiere Git y Docker con Compose v2, contenedores Linux, conexión para descargar dependencias y puertos locales 8000, 6006 y 6379 libres. Desde la raíz del clon basta con ejecutar

```sh
docker compose up -d --build --wait
```

La imagen compila React con Node 24 y Vite, instala Python 3.12 y sirve la consola desde FastAPI. El perfil local usa BM25 y cálculo determinista. Funciona sin claves externas. Para habilitar decisiones, definir antes del arranque `NEXO_APPROVAL_TOKEN` con un secreto aleatorio largo en el entorno o en un archivo local `.env` basado en [.env.example](.env.example). Sin token, las tareas críticas permanecen en espera. Si se cambia el entorno, repetir el comando de arranque.

- [Consola](http://127.0.0.1:8000/ui/) · [Swagger](http://127.0.0.1:8000/docs) · [OpenAPI](http://127.0.0.1:8000/openapi.json)
- [Phoenix](http://127.0.0.1:6006/) → proyecto **nexo-pe7** → Traces. El nombre conserva la continuidad de las trazas.
- Consultar `docker compose ps`. Detener con `docker compose down` para conservar los volúmenes. Mantener el mismo nombre de proyecto al reiniciar.

## Arquitectura

```mermaid
flowchart TD
  UI[React o cliente HTTP] --> API[FastAPI y Pydantic]
  API -->|alta y consulta| R[(Redis AOF)]
  API -->|trabajo| Q[ARQ en Redis]
  Q --> W[Worker asíncrono]
  W -->|local| E[entrada]
  W -->|externo| L[Clasificar intención con OpenAI]
  L --> E
  E --> S[supervisor]
  S --> I[investigador]
  I -.-> B[BM25 o fusión BM25 y Pinecone]
  S --> A[analista]
  A -.-> P[Proyección de espacio]
  I --> V[Validation]
  A --> V
  V --> S
  S -->|fin de delegaciones| H{revision}
  H -->|sin riesgo o aprobado| F[sintesis]
  H -->|crítico| T[Pausa durable]
  T --> D[Decisión vía API]
  D -->|aprobar vía ARQ y Command| H
  D -->|rechazar| X[REJECTED sin síntesis]
  F --> Z[DONE]
  W -->|error terminal| Y[FAILED]
  W -.-> C[AsyncRedisSaver]
  C --> R
  W -.-> O[OpenTelemetry y Phoenix]
  API -.-> O
```

El [grafo](src/nexo_research/graph.py) alterna especialistas y validación. El Supervisor puede solicitar correcciones o evidencia de mitigación hasta tres delegaciones en la API. La síntesis distingue evidencia aceptada y faltantes. La [revisión](src/nexo_api/hitl.py) se activa si el agotamiento ocurre antes de la intervención o al llegar a ella, incluso con mitigación documentada. La decisión queda vinculada al trabajo, hilo, checkpoint e interrupción.

| Componente | Responsabilidad y decisión |
|---|---|
| [API](src/nexo_api/api/tasks.py) y [worker](src/nexo_api/worker.py) | La respuesta 202 confirma el encolado. El worker separa el procesamiento del servidor HTTP. El reconciliador revisa trabajos interrumpidos. |
| [Persistencia](src/nexo_api/graph.py) | Redis guarda estados versionados y la cola. LangGraph persiste mensajes y progreso por hilo con escritura durable. El identificador público es job_id. Cada trabajo tiene un hilo interno independiente. |
| [Recuperación](src/nexo_cloud_rag/rag_system.py) y [herramientas](src/nexo_agent/tools.py) | El modo híbrido combina clasificación por términos y similitud semántica con pesos iguales. Se consultan los fragmentos del corpus local por ID. Pydantic valida argumentos y resultados. |
| [Inferencia](src/nexo_api/services/inference.py) | HTTPX asíncrono y contratos de nexo_llm. El clasificador amplía la búsqueda. El cálculo y la autorización siguen reglas independientes del modelo. |
| [Observabilidad](src/nexo_api/telemetry.py) | Exportación OTLP por lotes y correlación entre procesos. Se omiten consultas, documentos y secretos. Se usa un hash del identificador de tarea. |

Los clientes asíncronos de OpenAI y Anthropic, la [cadena de extracción](src/nexo_pipeline/chain.py), la [cadena RAG](src/nexo_rag/chain.py) y el agente de soporte conservan sus interfaces independientes. La API de capacidad reutiliza las herramientas y la recuperación sin ejecutar extracciones o generaciones redundantes. Consultar la [guía histórica](README-PE7.md) para los comandos de estos módulos. La instalación actual de la consola se realiza dentro de Docker.

## API y ejemplo de uso

| Método | Ruta | Contrato |
|---|---|---|
| GET | /health y /ready | Vida del proceso y disponibilidad de Redis y cola |
| POST | /tasks | tema de hasta 600 caracteres y datos numéricos finitos no negativos. Devuelve 202 con job_id y PENDING |
| GET | /tasks/{id} | Estado, fechas, resultado, error y riesgo si espera revisión |
| POST | /tasks/{id}/approval o /tasks/{id}/approve | Bearer, approved booleano y reason opcional. Aprobación 202 o rechazo 200 |
| POST | /tasks/metrics | Lista JSON de 1 a 100 UUID conocidos. Devuelve tiempos, consumo y costo estimado por tarea |

Ejemplo en PowerShell para el perfil local. Cambiar la ventana a 5 para obtener una ejecución sin pausa.

```powershell
$base = 'http://127.0.0.1:8000'
$body = @{tema='Evaluar espacio libre'; datos=@{libres_gb=120; crecimiento_gb_dia=15; intervencion_dias=10}} | ConvertTo-Json
$job = Invoke-RestMethod "$base/tasks" -Method Post -ContentType application/json -Body $body
$path = "$base/tasks/$($job.job_id)"
do {
  Start-Sleep -Seconds 1
  $task = Invoke-RestMethod $path
} while ($task.status -in 'PENDING','RUNNING')
$task
```

Si el estado es `AWAITING_APPROVAL`, revisar el riesgo. Para aprobar, usar el mismo secreto del servidor en la variable de entorno de PowerShell. Para rechazar, sustituir true por false antes de enviar la única decisión.

```powershell
$headers = @{Authorization="Bearer $env:NEXO_APPROVAL_TOKEN"}
Invoke-RestMethod "$path/approval" -Method Post -Headers $headers -ContentType application/json -Body '{"approved":true}'
Invoke-RestMethod $path
```

Repetir el GET hasta obtener DONE, REJECTED o FAILED. Guardar el UUID para recuperar la conversación de análisis desde la consola o la API tras reiniciar. La consola solo mantiene la selección en memoria. Un 422 indica entrada inválida, 401 credencial inválida, 409 conflicto y 503 indisponibilidad. Si hay cabecera Location, consultar la tarea antes de reintentar.

## Configuración y proveedores opcionales

| Variables | Uso |
|---|---|
| NEXO_API_PORT, NEXO_REDIS_PORT, NEXO_PHOENIX_PORT | Puertos de loopback. Redis usa 6379 dentro de Compose |
| NEXO_REDIS_HOST, NEXO_REDIS_TIMEOUT | Host fuera de Compose y tiempo límite en segundos |
| NEXO_WORKER_CONCURRENCY, NEXO_WORKER_TIMEOUT, NEXO_WORKER_RECONCILE_INTERVAL | Por defecto 5 trabajos, 90 s por intento y barrido cada 5 s |
| NEXO_APPROVAL_TOKEN, NEXO_RETENTION_DAYS | Credencial de revisión y retención de tareas terminales durante 7 días en Compose |
| NEXO_PHOENIX_GRPC, NEXO_PHOENIX_AUTH, NEXO_PHOENIX_KEY | Colector OTLP, autenticación y clave de ingesta. Laboratorio local sin autenticación por defecto |
| OPENAI_API_KEY, OPENAI_MODEL, NEXO_INFERENCE_TOKEN | Clasificación externa y secreto independiente para autorizar consumo |
| NEXO_INPUT_RATE, NEXO_CACHE_RATE, NEXO_OUTPUT_RATE | Tarifas por millón de tokens en USD. Revisarlas si cambia el modelo |
| NEXO_HYBRID, EMBEDDING_MODEL, PINECONE_API_KEY, INDEX_NAME, PINECONE_NAMESPACE | Activar recuperación híbrida con 1 en el perfil externo. Requiere índice poblado y embeddings compatibles |
| LLM_PROVIDER, ANTHROPIC_API_KEY, ANTHROPIC_MODEL | Clientes independientes del flujo de capacidad |

El perfil externo es facturable. Configurar las variables en el entorno o en .env. Los modelos predeterminados están en .env.example. Para la recuperación híbrida se necesita un índice denso serverless AWS us-east-1 con 1536 dimensiones, similitud coseno y los documentos de data/ indexados con el mismo modelo. La [guía de ingesta](README-PE7.md) describe la preparación opcional. Usar un namespace exclusivo porque la sincronización modifica registros.

```sh
docker compose -f docker-compose.yml -f compose.external.yml up -d --build --wait
```

En este perfil agregar `-Headers @{'X-Inference-Token'=$env:NEXO_INFERENCE_TOKEN}` al POST de creación. Solo el worker recibe las claves de proveedores. La clasificación envía términos permitidos. La búsqueda híbrida transmite el texto de consulta al servicio de embeddings y el vector a Pinecone. Usar datos autorizados.

## Validación reproducible

El servidor solo necesita Docker. Para pruebas en el host se requieren Python 3.12, Node 24, npm y Docker activo. Ejecutar desde la raíz en PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
npm.cmd --prefix frontend ci
.\frontend\node_modules\.bin\playwright.cmd install chromium --only-shell
$env:NEXO_TEST_REDIS='1'
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe scripts/verify_final.py
```

El [verificador](scripts/verify_final.py) crea un proyecto Compose aislado, lanza cinco POST concurrentes, comprueba salud durante el procesamiento, aprueba un caso y rechaza otro por HTTP. Compara el estado, mensajes, hilo y checkpoint antes y después de detener API y worker y recrear Redis sobre el mismo volumen. Chromium abre Phoenix y guarda capturas. Los archivos final-* se reemplazan al repetir el ensayo. La variante `--hybrid` requiere las credenciales externas e incurre en costos de clasificación, embeddings y consultas. El ensayo automatiza las decisiones para reproducir la intervención por API.

### Evidencias

**Perfil híbrido con proveedores reales, 16 de diciembre de 2026.** El [dashboard de Phoenix](screenshots/final-hybrid-dashboard.png) muestra cinco trazas concurrentes sin errores y p95 de 7,55 s. Los [150 spans de la muestra, resumidos por traza](screenshots/final-hybrid.json) cubren cuatro cierres DONE y un rechazo. Se registraron 120 sondas HTTP de salud con un máximo de 132,252 ms. Los [intervalos de ARQ y recuperación](screenshots/final-hybrid-spans.json) acreditan cinco intentos iniciales solapados y siete consultas híbridas con BM25 y Pinecone en estado OK. Se verificó nuevamente la recuperación de los cinco hilos al reiniciar los servicios y recrear Redis sobre el mismo volumen.

[Árbol de clasificación](screenshots/final-phoenix-external-llm.png) · [Aprobación y síntesis](screenshots/final-phoenix-external-approve.png) · [Rechazo](screenshots/final-phoenix-external-reject.png)

La respuesta GraphQL de Phoenix se conserva en traces[].phoenix.costSummary del informe híbrido. Las cinco clasificaciones usaron 216 tokens de entrada y 10 de salida. Cuatro costaron USD 0,00000765 cada una y la aprobada USD 0,00000780. El total de USD 0,0000384 corresponde solo al clasificador. La medición no incluye los embeddings ni el servicio vectorial.

**Perfil local y pruebas automatizadas**

La [suite con Redis](screenshots/final-tests.json) registró 260 pruebas y 55 subpruebas sin fallos ni omisiones el 16 de diciembre de 2026. El JSON conserva los conteos por módulo del XML de pytest sin rutas privadas. Tres advertencias de obsolescencia corresponden a LangChain Community y ARQ.

El [dashboard de Phoenix](screenshots/final-dashboard.png) incluye seis trazas correctas. Cinco corresponden a la muestra concurrente y la sexta comprueba que el worker puede atender otro pedido mientras dos tareas esperan aprobación. El p95 de esa vista es 1,98 s. Las cinco tareas del informe suman 141 spans, cuatro DONE y un REJECTED. Su p95 de estado es 2003,603 ms. Las 20 consultas concurrentes de salud tuvieron un máximo de 17,425 ms en este ensayo local.

El verificador comprobó la igualdad de los cinco hilos y checkpoints tras el reinicio. El JSON conserva hashes de sus identificadores. Cuatro hilos recuperaron la consulta y la respuesta. El rechazado conservó solo la consulta. La prueba unitaria en tests/test_final.py usa un doble semántico. El ensayo de integración con --hybrid se ejecutó por separado con los proveedores reales.

- [Cinco análisis locales](screenshots/final-local.json) · [Phoenix con reanudación](screenshots/final-phoenix-approve.png) · [Phoenix con rechazo](screenshots/final-phoenix-reject.png). El perfil local no consume tokens de un proveedor.
- [Corrida externa de referencia](PE7-external.json) · [Árbol y tokens](screenshots/phoenix-external-llm.png) · [Costos de Phoenix por traza](screenshots/phoenix-costs.json) · [Percentil de Phoenix](screenshots/phoenix-p95.png). Estos costos de clasificación pertenecen exclusivamente a esa corrida previa con BM25.
- [Pruebas de recuperación](tests/test_redis_checkpoints.py), [decisiones](tests/test_hitl.py), [fallos y concurrencia](tests/test_worker.py) y [contratos e integración](tests/test_final.py).

## Límites operativos

Cada hilo corresponde a un análisis con posible reanudación. No se ofrece chat abierto entre trabajos. El costo del panel cubre la clasificación, excluye embeddings, almacenamiento e infraestructura y depende de las tarifas configuradas. El p95 del panel usa el rango más próximo sobre tiempos de estado. Phoenix mide la traza completa. Cinco tareas demuestran concurrencia, sin establecer un SLA.

El entorno está diseñado para uso local. El UUID permite consultar la tarea y el secreto de aprobación es compartido. Se requieren TLS, identidad individual, autorización por propietario y límites de consumo antes de exponerlo. La persistencia depende del volumen Redis. Las pausas activas no expiran y la recolección de tareas terminales es periódica. No se garantiza la recuperación de spans perdidos durante una caída del colector.
