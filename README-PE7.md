# Nexo Intelligence

## PE7 · API asíncrona y monitoreo activo

**Phoenix · cinco peticiones concurrentes con GPT-4o mini** · [p95 de 3,82 s](screenshots/phoenix-p95.png) · [Costo por traza según Phoenix](screenshots/phoenix-costs.json) · [Desglose en Phoenix](screenshots/phoenix-cost-1.png) · [Solapamiento de los trabajos](screenshots/phoenix-arq.json)

[Muestra con GPT-4o mini](PE7-external.json) · [Costo y p95](screenshots/external.png) · [Phoenix con consumo](screenshots/phoenix-external-llm.png) · [Aprobación](screenshots/phoenix-external-approve.png) · [Rechazo](screenshots/phoenix-external-reject.png)

Capturas directas de Phoenix para la muestra de cinco solicitudes · [Aprobación y síntesis](screenshots/phoenix-approve.png) · [Rechazo sin síntesis](screenshots/phoenix-reject.png)

[Informe y matriz de trazabilidad](PE7.md) · [Flujo HITL](PE7-HITL.md) · [Muestra de cinco tareas](PE7-evidence.json) · [Captura de latencia y costos](screenshots/metrics.png)

La consola de capacidad usa el corpus local y la proyección de almacenamiento del orquestador. Funciona sin claves de proveedores de modelos. Los ejemplos de las entregas anteriores se conservan más abajo.

```mermaid
flowchart LR
  WEB[React · Vite] -->|mismo origen| API[FastAPI]
  API --> R[TaskRepository]
  API --> Q[ARQ]
  Q --> W[Worker]
  W --> R
  W --> G[LangGraph]
  G --> V{Revisión}
  V -->|seguro o aprobado| S[Síntesis]
  V -->|crítico| H[Pausa durable]
  H --> C[AsyncRedisSaver]
  G --> C
  C --> D[(Redis AOF)]
  R --> D
  Q --> D
  API --> P[Phoenix]
  W --> P
```

### Inicio local

Se probaron Python 3.12, Node 24, npm 11 y Docker Desktop con Compose. Desde la raíz, en PowerShell, preparar los entornos una vez. El backend en Compose instala sus propias dependencias. La instalación de Python en el host sirve para pruebas y ejecución sin contenedor.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe -m pip check
npm.cmd --prefix frontend ci
npm.cmd --prefix frontend run build
docker info --format '{{.ServerVersion}}'
```

Definir `NEXO_APPROVAL_TOKEN` en el entorno desde un gestor de secretos, o en un archivo local `.env` excluido de Git. Usar un valor aleatorio largo y exclusivo. Si se omite, los análisis funcionan y las decisiones quedan bloqueadas. Evitar imprimir la configuración interpolada de Compose. El navegador pide la credencial solo para decidir. Para una instalación compartida se requieren HTTPS, control de acceso y protección de Redis y Phoenix.

```powershell
docker compose up -d --build --wait
docker compose ps
```

- [Panel de capacidad](http://127.0.0.1:8000/ui/) servido desde `frontend/dist` en modo de solo lectura. Compilar antes de arrancar la API. Para desarrollo se puede ejecutar `npm.cmd --prefix frontend run dev` y abrir la ruta `/ui/` de Vite con el backend en 8000.
- [Swagger](http://127.0.0.1:8000/docs) y [OpenAPI](http://127.0.0.1:8000/openapi.json).
- [Phoenix](http://127.0.0.1:6006/) → proyecto **nexo-pe7** → trazas. El arranque inicial puede llevar varios minutos. Los datos del panel proceden de la API. Phoenix recibe los spans mediante OTLP gRPC por la red interna.
- Apagar con `docker compose down`. Conservar los volúmenes. No usar la opción de eliminación de volúmenes.

### Configuración

| Variable | Uso |
|---|---|
| `NEXO_API_PORT`, `NEXO_REDIS_PORT`, `NEXO_PHOENIX_PORT` | Puertos de loopback 8000, 6379 y 6006. El enlace del panel admite `VITE_PHOENIX_PORT` al compilar. |
| `NEXO_REDIS_HOST`, `NEXO_REDIS_TIMEOUT` | Host local y timeout de Redis. En Compose se usa el servicio redis por 6379. |
| `NEXO_WORKER_CONCURRENCY`, `NEXO_WORKER_TIMEOUT`, `NEXO_WORKER_RECONCILE_INTERVAL` | Cinco trabajos, 90 s por intento y barrido cada 5 s por defecto. |
| `NEXO_APPROVAL_TOKEN` | Secreto del backend de aprobación. Nunca usar prefijo VITE ni ponerlo en la URL. |
| `NEXO_RETENTION_DAYS` | Retención para tareas nuevas. Compose usa 7 días desde el cierre. Sin configurar fuera de Compose se conserva el historial. |
| `NEXO_PHOENIX_GRPC` | Destino OTLP del proceso externo a Compose. Si falta, no exporta. Compose configura phoenix:4317. |
| `NEXO_PHOENIX_AUTH`, `NEXO_PHOENIX_KEY` | Demostración local sin autenticación de Phoenix, restringida a loopback. Si se activa, configurar la instancia Phoenix y suministrar su propia clave de ingesta al backend. |

### Contratos y ejemplo

| Método y ruta | Resultado |
|---|---|
| GET /health y GET /ready | Vida del proceso y disponibilidad de Redis y cola. El worker tiene comprobación propia por heartbeat. |
| POST /tasks | 202 con `job_id` y estado `PENDING`. |
| GET /tasks/{id} | Estado, fechas, resultado o fallo. Durante una pausa incluye `approval`. |
| POST /tasks/{id}/approval o /tasks/{id}/approve | Bearer y JSON con `approved` booleano y `reason` opcional. 202 para aprobar, 200 para rechazar. |
| POST /tasks/metrics | Arreglo JSON con 1 a 100 UUID conocidos. Devuelve los tiempos acumulados al último cambio de estado y consumo por tarea. |

```powershell
$base = 'http://127.0.0.1:8000'
$body = @{tema='Evaluar espacio libre'; datos=@{libres_gb=120; crecimiento_gb_dia=15; intervencion_dias=10}} | ConvertTo-Json
$job = Invoke-RestMethod -Uri "$base/tasks" -Method Post -ContentType application/json -Body $body
$path = "$base/tasks/$($job.job_id)"
Invoke-RestMethod -Uri $path
```

El ejemplo crítico llega a `AWAITING_APPROVAL` con ocho días hasta el agotamiento y un faltante de 30 GB. Consultar otra vez si sigue en cola. El resultado permanece en null. Para aprobar de forma explícita después de revisar, con el secreto ya cargado en el entorno de PowerShell, ejecutar

```powershell
$headers = @{Authorization="Bearer $env:NEXO_APPROVAL_TOKEN"}
Invoke-RestMethod -Uri "$path/approval" -Method Post -Headers $headers -ContentType application/json -Body '{"approved":true}'
```

Para rechazar, usar `{"approved":false}` como única decisión. El rechazo es terminal. Un 409 indica conflicto. Ante 503 con Location consultar esa tarea antes de reintentar. El GET por UUID sirve para recuperar análisis. El panel evita un listado global y mantiene la selección en memoria durante la sesión.

### Pruebas y evidencias

Para lanzar solo las cinco peticiones concurrentes de la muestra local, completar el inicio local, instalar Chromium como se indica abajo y ejecutar `.\.venv\Scripts\python.exe scripts/verify_pe7.py` desde la raíz. Se puede omitir pytest. El script usa `asyncio.gather` para los cinco POST, resuelve dos revisiones y realiza solicitudes de control adicionales fuera de la muestra. Para medir tokens y costos, usar la variante externa de la sección siguiente en lugar de la local.

```powershell
$env:NEXO_TEST_REDIS='1'
.\.venv\Scripts\python.exe -m pytest -q -p no:cacheprovider
Set-Location frontend
.\node_modules\.bin\playwright.cmd install chromium --only-shell
Set-Location ..
.\.venv\Scripts\python.exe scripts/verify_pe7.py
```

El último script levanta un proyecto único, usa credenciales efímeras, ejecuta solicitudes HTTP reales, verifica Phoenix, interrumpe y reinicia exclusivamente su colector, ejecuta Playwright y genera evidencias. Los volúmenes de prueba se conservan. Las capturas se realizan con datos sintéticos de tareas reales. Ver [PE7.md](PE7.md) para metodología, resultados, controles y limitaciones.

### Verificación externa opcional

Tras preparar el entorno y Chromium, configurar `OPENAI_API_KEY` en el entorno o en el archivo local `.env`. El siguiente comando realiza cinco llamadas facturables y reemplaza el JSON y las capturas del perfil externo.

```powershell
.\.venv\Scripts\python.exe scripts/verify_pe7.py --external
```

El verificador agrega `compose.external.yml` y genera credenciales temporales para las decisiones y para la cabecera `X-Inference-Token` de POST /tasks. Solo el worker recibe la clave de OpenAI. El inicio local predeterminado funciona sin proveedor.

Las capturas de percentil y los archivos de costos e intervalos de Phoenix documentan la corrida original. El script vuelve a generar las trazas individuales y el panel propio con identificadores nuevos. Para consultar el percentil de otra corrida, volver a levantar el servicio Phoenix con el nombre del proyecto de prueba conservado en Docker mediante `docker compose -p NOMBRE_DEL_PROYECTO up -d phoenix` y un puerto libre en `NEXO_PHOENIX_PORT`. En nexo-pe7 → Traces, situar el cursor sobre Trace latency. La columna total cost muestra el desglose al pasar el cursor sobre cada importe.

**AI Engineering | Python 3.12 | Coderhouse**

Nexo Intelligence reúne un cliente LLM asíncrono, un pipeline de extracción técnica y recuperación de documentación de soporte. Su agente ReAct decide cuándo usar herramientas para buscar documentos y leer fragmentos, cita la evidencia consultada y conserva la conversación en SQLite mediante un `thread_id` que permite reanudarla entre ejecuciones.

Paquetes del proyecto:

- `nexo_llm`: cliente unificado para generación de respuestas y streaming.
- `nexo_pipeline`: extracción estructurada de tecnologías, nivel de criticidad y resumen técnico.
- `nexo_rag`: ingesta incremental, recuperación semántica y respuestas con referencias a la base de conocimiento.
- `nexo_cloud_rag`: ingesta en Pinecone, recuperación híbrida con BM25 y evaluación.
- `nexo_agent`: agente ReAct de soporte, herramientas documentales, memoria y trazas.
- `nexo_research`: prototipo de orquestación de investigación y análisis de almacenamiento.

**Repositorio:** https://github.com/gastonjaureguib-stack/nexo-llm

---

## 1. Objetivos

### Pre-entrega 1 — Unified Async LLM Client

Desarrollar un cliente asíncrono que permita interactuar con diferentes proveedores de modelos de lenguaje mediante una interfaz común.

La implementación incluye:

- Integración con OpenAI y Anthropic.
- Generación de respuestas asíncronas.
- Streaming de respuestas.
- Validación de mensajes y configuraciones con Pydantic.
- Selección del proveedor mediante `AsyncLLMManager`.
- Manejo de excepciones específicas.
- Configuración mediante variables de entorno.
- Pruebas automatizadas con `unittest`.

### Pre-entrega 2 — Pipeline de procesamiento validado

Implementar un pipeline que reciba texto técnico y devuelva información estructurada y validada.

Los objetivos son:

- Extraer las tecnologías mencionadas explícitamente.
- Clasificar el nivel de criticidad como `baja`, `media` o `alta`.
- Generar un resumen técnico.
- Validar la respuesta mediante Pydantic.
- Construir una cadena con LangChain Expression Language (LCEL).
- Implementar reintentos ante errores de parseo, validación o truncamiento.
- Ejecutar el procesamiento de manera asíncrona.
- Registrar los eventos relevantes mediante logging.

La segunda entrega se incorpora sin modificar la implementación del cliente original.

### Pre-entrega 3 — Recuperación semántica local

Indexar documentos de soporte técnico y responder preguntas con los fragmentos recuperados de ChromaDB. La cadena devuelve una respuesta validada con sus fuentes o se abstiene cuando el contexto es insuficiente.

---

## 2. Tecnologías utilizadas

| Tecnología | Versión | Uso |
|---|---|---|
| Python | 3.12 | Lenguaje principal |
| OpenAI SDK | 3.45.0 | Integración con OpenAI |
| Anthropic SDK | 2.4.0 | Integración con Anthropic |
| Pydantic | 2.14.2 | Modelos y validación de datos |
| python-dotenv | 1.2.4 | Variables de entorno |
| langchain-core | 1.8.0 | Prompts, LCEL y reintentos |
| langchain-openai | 1.7.4 | ChatOpenAI y OpenAIEmbeddings |
| ChromaDB | 1.5.9 | Persistencia vectorial local y similitud coseno |
| langchain-chroma | 1.1.0 | Integración de ChromaDB con LangChain |
| langchain-text-splitters | 1.1.3 | Fragmentación recursiva de documentos |
| Tiktoken | 0.14.0 | Medición de fragmentos en tokens |
| unittest | Biblioteca estándar | Pruebas automatizadas |
| unittest.mock | Biblioteca estándar | Simulación de dependencias |
| setuptools | Sistema de construcción | Instalación del proyecto |

Las dependencias están declaradas en `pyproject.toml` y `requirements.txt`.

---

## 3. Estructura del proyecto

```text
nexo-intelligence/
├── data/
│   ├── network.md
│   ├── security.md
│   ├── servers.md
│   └── storage.md
├── src/
│   ├── nexo_llm/
│   │   ├── __init__.py
│   │   ├── schemas.py
│   │   ├── base_client.py
│   │   ├── openai_client.py
│   │   ├── anthropic_client.py
│   │   ├── manager.py
│   │   └── exceptions.py
│   │
│   ├── nexo_pipeline/
│   │   ├── __init__.py
│   │   ├── schemas.py
│   │   └── chain.py
│   │
│   └── nexo_rag/
│       ├── __init__.py
│       ├── chain.py
│       ├── config.py
│       ├── ingestion.py
│       ├── retriever.py
│       ├── schemas.py
│       └── vectorstore.py
│
├── tests/
│   ├── __init__.py
│   ├── test_manager.py
│   ├── test_clients.py
│   ├── test_anthropic.py
│   ├── test_schemas.py
│   ├── test_pipeline.py
│   └── test_rag.py
│
├── vectorstore/  (generado por la ingesta)
├── cargar_documentos.py
├── main.py
├── probar_pipeline.py
├── probar_rag.py
├── .env.example
├── .gitignore
├── pyproject.toml
├── requirements.txt
└── README.md
```

### Responsabilidad de los módulos

**`src/nexo_llm/`**

Contiene la implementación correspondiente a la Pre-entrega 1.

- `schemas.py`: modelos Pydantic para mensajes, configuración y respuestas.
- `base_client.py`: interfaz abstracta de los clientes.
- `openai_client.py`: implementación del cliente OpenAI.
- `anthropic_client.py`: implementación del cliente Anthropic.
- `manager.py`: selección y delegación de operaciones.
- `exceptions.py`: excepciones personalizadas.

**`src/nexo_pipeline/`**

Contiene la implementación de la Pre-entrega 2.

- `schemas.py`: modelo de extracción y validaciones.
- `chain.py`: prompt, cadena LCEL, reintentos, logging y función de procesamiento.

**`src/nexo_rag/`**

- `config.py`: rutas del proyecto, modelo de embeddings y parámetros de fragmentación y recuperación.
- `ingestion.py`: lectura, fragmentación y sincronización incremental del índice.
- `vectorstore.py`: embeddings de OpenAI y conexión con ChromaDB.
- `retriever.py`: búsqueda por similitud coseno.
- `chain.py` y `schemas.py`: composición LCEL y validación de respuestas y referencias.

**Archivos ejecutables**

- `main.py`: ejemplo de generación y streaming de la primera entrega.
- `probar_pipeline.py`: ejemplo de extracción técnica de la segunda entrega.
- `cargar_documentos.py`: ingesta incremental del corpus.
- `probar_rag.py`: consulta interactiva del índice RAG.

**`tests/`**

Contiene las pruebas automatizadas de las tres entregas.

---

## 4. Instalación

### Requisitos

- Python 3.12.
- Git y pip.
- Para ejecutar los ejemplos con solicitudes reales, una clave API válida, conectividad y cuota disponible en el proveedor correspondiente.

### Clonar el repositorio

```bash
git clone https://github.com/gastonjaureguib-stack/nexo-llm.git nexo-intelligence
cd nexo-intelligence
```

### Crear el entorno virtual

En Windows:

```bash
py -3.12 -m venv .venv
```

Activarlo desde Git Bash:

```bash
source .venv/Scripts/activate
```

En PowerShell:

```powershell
.\.venv\Scripts\Activate.ps1
```

Si PowerShell bloquea la activación, usá `.\.venv\Scripts\python.exe` en lugar de `python` en los comandos de instalación y ejecución.

### Instalar las dependencias

```bash
python -m pip install -e .
```

La instalación editable permite trabajar directamente sobre los paquetes ubicados en `src/`.

Si ya tenés un entorno de las entregas anteriores, repetí la instalación editable para incorporar las dependencias del RAG.

No es necesario configurar manualmente `PYTHONPATH`.

Para comprobar la instalación:

```bash
python -m pip check
```

El resultado esperado, si no existen conflictos entre dependencias, es:

```text
No broken requirements found.
```

### Si se mueve la carpeta del proyecto

Los entornos virtuales pueden conservar rutas absolutas. Si se traslada el proyecto, puede ser necesario recrear el entorno e instalar nuevamente las dependencias.

En ese caso, desde la nueva ubicación:

```bash
py -3.12 -m venv .venv
source .venv/Scripts/activate
python -m pip install -e .
```

---

## 5. Variables de entorno

El proyecto utiliza `python-dotenv` para cargar la configuración.

Crear un archivo `.env` en la raíz a partir de `.env.example`.

Ejemplo:

```dotenv
LLM_PROVIDER=openai

OPENAI_API_KEY=TU_CLAVE_OPENAI
ANTHROPIC_API_KEY=

OPENAI_MODEL=gpt-4o-mini
ANTHROPIC_MODEL=
```

### Variables disponibles

| Variable | Descripción |
|---|---|
| `LLM_PROVIDER` | Proveedor seleccionado para `main.py` |
| `OPENAI_API_KEY` | Clave de OpenAI |
| `ANTHROPIC_API_KEY` | Clave de Anthropic |
| `OPENAI_MODEL` | Modelo de OpenAI |
| `ANTHROPIC_MODEL` | Modelo de Anthropic |

El cliente de la primera entrega permite seleccionar OpenAI o Anthropic.

El pipeline de la segunda entrega utiliza `ChatOpenAI` y requiere `OPENAI_API_KEY`. Si `OPENAI_MODEL` no está definido o está vacío, utiliza `gpt-4o-mini`.

El RAG utiliza las mismas variables de OpenAI para generar respuestas. Para la ingesta y la búsqueda utiliza `text-embedding-3-small`, definido en `nexo_rag/config.py` e independiente de `OPENAI_MODEL`.

El archivo `.env` está excluido del repositorio mediante `.gitignore`. Las claves reales no deben incluirse en los commits.

Las solicitudes a los proveedores pueden generar costos.

---

## 6. Pre-entrega 1 — Cliente LLM asíncrono

### Arquitectura

La primera entrega utiliza una interfaz abstracta y un administrador que selecciona el proveedor correspondiente.

```text
main.py
   |
   v
AsyncLLMManager
   |
   +---- OpenAIClient
   |         |
   |         v
   |     AsyncOpenAI
   |
   +---- AnthropicClient
             |
             v
       AsyncAnthropic
```

### Modelos Pydantic

**ChatMessage**

Representa los mensajes enviados al modelo.

- `role`: `system`, `user` o `assistant`.
- `content`: contenido textual obligatorio.

**ModelConfig**

Define la configuración de generación.

- `model`: identificador del modelo.
- `temperature`: valor entre 0 y 2.
- `max_tokens`: entero mayor que 0.

Los valores predeterminados son `temperature=0.7` y `max_tokens=500`.

**ModelResponse**

Normaliza la respuesta mediante:

- `provider`: proveedor utilizado.
- `model`: modelo utilizado.
- `content`: respuesta textual.

### Interfaz BaseLLMClient

La clase abstracta define dos operaciones principales.

**`generate()`**

Realiza una solicitud asíncrona y devuelve una respuesta completa mediante `ModelResponse`.

**`stream()`**

Permite consumir los fragmentos de respuesta utilizando un generador asíncrono.

### AsyncLLMManager

El administrador recibe el proveedor configurado, selecciona el cliente correspondiente y delega las operaciones de generación y streaming.

Esto permite mantener una interfaz común sin incorporar en el Manager los detalles particulares de cada SDK.

### Manejo de excepciones

El proyecto define excepciones para representar errores conocidos de los proveedores.

| Excepción | Situación |
|---|---|
| `LLMError` | Excepción base |
| `LLMAuthenticationError` | Error de autenticación |
| `LLMConnectionError` | Error de conexión o timeout |
| `LLMRateLimitError` | Límite de solicitudes |
| `LLMAPIError` | Error general de la API |

### Ejecución

Desde la raíz del proyecto:

```bash
python main.py
```

El script utiliza la pregunta:

**¿Qué es la entropía?**

Realiza una generación completa y una generación mediante streaming.

El comportamiento depende del proveedor, modelo y credenciales configurados.

---

## 7. Pre-entrega 2 — Pipeline de extracción técnica

La segunda entrega incorpora un pipeline de procesamiento de textos técnicos mediante LangChain y Pydantic.

Recibe un texto, identifica las tecnologías mencionadas, determina el nivel de criticidad y genera un resumen técnico.

### 7.1. Modelo de datos

El archivo `src/nexo_pipeline/schemas.py` define `ExtraccionTecnica`.

```python
class ExtraccionTecnica(BaseModel):
    tecnologias: list[str] = Field(min_length=1)
    nivel_de_criticidad: NivelCriticidad
    resumen_tecnico: str = Field(min_length=1)
```

El esquema establece tres campos obligatorios.

| Campo | Tipo | Validación |
|---|---|---|
| `tecnologias` | `list[str]` | Al menos una tecnología; sin nombres vacíos |
| `nivel_de_criticidad` | Enum | `baja`, `media` o `alta` |
| `resumen_tecnico` | `str` | Texto no vacío |

El enum `NivelCriticidad` restringe los valores admitidos.

Además, se utilizan validadores para rechazar nombres de tecnologías o resúmenes que contengan únicamente espacios.

Si una respuesta incumple el esquema, Pydantic genera un error de validación.

### 7.2. Prompt modular

El archivo `chain.py` contiene las instrucciones de extracción y construye un `ChatPromptTemplate`.

```python
prompt = ChatPromptTemplate.from_messages(
    [
        ("system", "{instrucciones}"),
        ("human", "{texto}")
    ]
).partial(instrucciones=INSTRUCCIONES_EXTRACCION)
```

Las instrucciones se mantienen separadas del texto que se desea procesar.

El prompt establece los criterios de criticidad:

- **Baja:** información general, operaciones normales o avisos menores.
- **Media:** errores parciales, degradación del servicio o problemas recuperables.
- **Alta:** interrupciones del servicio, pérdida de datos o fallos críticos.

También indica que no deben inventarse tecnologías que no estén mencionadas explícitamente.

### 7.3. Cadena LCEL

La extracción se construye mediante LangChain Expression Language:

```python
cadena = prompt | modelo.with_structured_output(
    ExtraccionTecnica,
    include_raw=True
)
```

La composición conecta el prompt con el modelo configurado para producir una salida estructurada.

`with_structured_output()` utiliza el esquema Pydantic como contrato de salida.

La opción `include_raw=True` permite conservar la respuesta original junto con el resultado interpretado y los posibles errores de parseo.

Esto es necesario para verificar el estado de finalización de la respuesta antes de aceptarla.

### 7.4. Flujo de procesamiento

```text
probar_pipeline.py
        |
        v
process_text(text)
        |
        v
crear_cadena()
        |
        v
ChatPromptTemplate
        |
        v
ChatOpenAI
        |
        v
Salida estructurada
        |
        v
Validación y control de truncamiento
        |
        +---- Error recuperable
        |          |
        |          v
        |       Reintento
        |
        v
ExtraccionTecnica
        |
        v
JSON
```

La función `process_text()` es el punto de entrada del pipeline.

Recibe un texto, verifica que no esté vacío y ejecuta la cadena de manera asíncrona.

```python
async def process_text(text: str) -> ExtraccionTecnica:
```

La ejecución utiliza `.ainvoke()` y devuelve una instancia validada de `ExtraccionTecnica`.

### 7.5. Validación y reintentos

La cadena implementa resiliencia mediante `.with_retry()`.

Se permiten **hasta tres intentos en total**, incluyendo la ejecución inicial.

Los reintentos se aplican a errores de:

- Parseo de la respuesta.
- Validación de Pydantic.
- Truncamiento de la salida.

La configuración desactiva la espera exponencial con jitter mediante `wait_exponential_jitter=False`.

También se desactivan los reintentos internos del modelo con `max_retries=0`, para evitar la multiplicación de intentos entre diferentes capas.

Cada reintento vuelve a solicitar una respuesta al modelo. El pipeline no modifica manualmente el JSON inválido.

Si se agotan los intentos, se propaga el error correspondiente.

### 7.6. Detección de truncamiento

El pipeline inspecciona `finish_reason` en los metadatos de la respuesta.

Cuando el valor es `length`, se considera que la generación terminó por alcanzar el límite de tokens.

En ese caso se genera `RespuestaTruncadaError`, incluso si la información recibida parece válida.

También se contempla `LengthFinishReasonError`, que puede producirse cuando el SDK detecta el truncamiento antes de devolver la respuesta.

El modelo está configurado con un máximo de 1000 tokens por intento.

### 7.7. Logging

Se utiliza el módulo estándar `logging` de Python para registrar eventos del procesamiento.

Los registros incluyen:

- Inicio del procesamiento.
- Validación correcta.
- Errores de extracción.
- Intentos de recuperación.
- Fallo definitivo.

Los mensajes no incluyen las claves API ni el contenido completo del texto procesado o de la respuesta del proveedor.

### 7.8. Ejecución del pipeline

El archivo `probar_pipeline.py` contiene un ejemplo asíncrono.

Para ejecutarlo:

```bash
python probar_pipeline.py
```

El script procesa el siguiente texto:

```text
El servidor Node.js dejó de responder. La API devuelve errores 500 y los usuarios no pueden acceder al sistema.
```

El resultado se muestra como JSON mediante `model_dump_json(indent=2)`.

### 7.9. Ejemplo de salida

Una respuesta posible es:

```json
{
  "tecnologias": [
    "Node.js"
  ],
  "nivel_de_criticidad": "alta",
  "resumen_tecnico": "El servidor Node.js dejó de responder, la API devuelve errores 500 y los usuarios no pueden acceder al sistema."
}
```

La salida es ilustrativa. El contenido exacto del resumen puede variar según la respuesta del modelo.

La criticidad esperada es alta porque el texto describe una interrupción del servicio que impide el acceso de los usuarios.

**Importante:** `probar_pipeline.py` realiza una solicitud real a OpenAI. Requiere credenciales válidas, conectividad, acceso a un modelo compatible y cuota disponible.

---

## 8. Pruebas automatizadas

El proyecto utiliza `unittest` y herramientas de simulación para verificar el comportamiento sin depender de solicitudes reales a las APIs.

### Ejecutar todas las pruebas

Desde la raíz del proyecto, después de instalarlo en modo editable con el intérprete del entorno virtual:

```bash
python -m unittest discover -s tests -t . -p "test_*.py" -v
python -m pytest -q
```

Las pruebas funcionan sin archivo `.env` ni claves de API. Los SDK se simulan en las pruebas de los clientes. La prueba de integración del pipeline usa un transporte HTTP en memoria. Las pruebas del RAG usan ChromaDB real en directorios temporales, embeddings deterministas y respuestas de chat simuladas. Durante las pruebas del pipeline y del RAG se desactiva el trazado externo.

### Ejecutar únicamente las pruebas del pipeline

```bash
python -m unittest tests.test_pipeline -v
```

### Ejecutar únicamente las pruebas del RAG

```bash
python -m unittest tests.test_rag -v
```

### Resultados

| Componente | Pruebas aprobadas |
|---|---:|
| AsyncLLMManager | 5 |
| OpenAIClient | 7 |
| AnthropicClient | 7 |
| Esquemas de la Pre-entrega 1 | 15 |
| Pipeline de la Pre-entrega 2 | 14 |
| RAG de la Pre-entrega 3 | 26 |
| **Total** | **74** |

### Pruebas de la Pre-entrega 1

Se comprueban:

- Selección y rechazo de proveedores.
- Delegación de generación y streaming.
- Manejo de errores de autenticación.
- Errores de conexión y límites de solicitudes.
- Generación y streaming simulados.
- Validación de los modelos Pydantic.

### Pruebas de la Pre-entrega 2

Se comprueban:

- Extracción asíncrona con respuestas simuladas.
- Validación de campos obligatorios.
- Rechazo de valores inválidos.
- Errores de parseo.
- Reintentos después de respuestas inválidas.
- Recuperación después de un error.
- Agotamiento de los intentos.
- Detección de respuestas truncadas.
- Manejo de errores no recuperables.
- Rechazo de textos vacíos.
- Registro de eventos mediante logging.
- Integración del parser de `ChatOpenAI` sin acceso a la red.

Las pruebas de la segunda entrega utilizan modelos simulados y mocks para comprobar la lógica del pipeline.

Los 34 tests originales de la primera entrega se ejecutan junto con los 14 del pipeline y los 26 del RAG.

### Pruebas de la Pre-entrega 3

Se comprueban la lectura, el conteo de tokens y el solapamiento, los metadatos, la reapertura de ChromaDB, el alta, cambio y eliminación de archivos, la reapertura de una colección vacía y el orden de recuperación por similitud. La suite también verifica consultas vacías, respuestas con y sin evidencia, rechazo de referencias inventadas y propagación de errores técnicos.

---

## 9. Seguridad y limitaciones

### Seguridad

- Las claves se gestionan mediante variables de entorno.
- `.env` está excluido del repositorio.
- El índice local de ChromaDB está excluido mediante `vectorstore/`.
- Se utiliza un entorno virtual independiente.
- Los datos estructurados se validan mediante Pydantic.
- Los errores recuperables se controlan mediante reintentos limitados.
- El logging evita registrar claves y contenido completo de las solicitudes.

### Limitaciones

La Pre-entrega 1 permite trabajar con OpenAI y Anthropic mediante una interfaz común, mientras que el pipeline de la segunda entrega utiliza específicamente OpenAI.

La extracción requiere al menos una tecnología identificable. Si el texto no menciona ninguna, el esquema no admite una lista vacía y el modelo debe cumplir esa restricción.

El pipeline no incluye interfaz gráfica, persistencia de resultados ni almacenamiento de conversaciones.

Las pruebas automatizadas comprueban el comportamiento utilizando simulaciones. **No se ha verificado una ejecución real del pipeline contra OpenAI durante esta implementación.**

Por lo tanto, los tests aprobados no garantizan la disponibilidad de credenciales, conectividad, cuota o acceso al modelo en una ejecución real.

---

## 10. Pre-entrega 3 — RAG de soporte técnico

### Ingesta y persistencia

La carpeta `data/` contiene cuatro documentos originales en español sobre redes, almacenamiento, seguridad y administración de servidores. La ingesta procesa archivos `.md` y `.txt` en UTF-8 del primer nivel, omite archivos vacíos y enlaces simbólicos, y detiene la actualización si un documento no se puede leer.

```bash
python cargar_documentos.py
```

`RecursiveCharacterTextSplitter` propone cortes naturales con un tamaño objetivo de **800 tokens**. La ingesta los ajusta con Tiktoken para respetar un mínimo de **500 tokens** por fragmento y un solapamiento de **50 tokens** cuando hay un corte válido. Si el tramo restante no permite dos fragmentos de al menos 500 tokens con ese solapamiento, se conserva unido, aunque supere el objetivo de 800. Los documentos con menos de 500 tokens se conservan completos en un único fragmento. La primera carga del vocabulario `cl100k_base` puede descargar el archivo público de Tiktoken para almacenarlo en caché.

| Documento | Tokens por fragmento |
|---|---|
| `network.md` | 658, 500 |
| `storage.md` | 607, 500 |
| `security.md` | 602, 500 |
| `servers.md` | 639, 500 |

En el corpus de ejemplo, cada par de fragmentos consecutivos comparte 50 tokens y permite reconstruir el documento original tras la limpieza de la ingesta.

ChromaDB crea la colección `nexo_knowledge` en `vectorstore/`. Cada fragmento guarda nombre de archivo, origen relativo, índice e identificador derivado del origen, posición y contenido. Al repetir la ingesta, solo los identificadores nuevos requieren embeddings. Primero se almacenan los fragmentos nuevos y luego se retiran los de archivos eliminados o modificados. Ejecutá una sola ingesta a la vez y repetila al cambiar el corpus.

Si ya indexaste el corpus con la fragmentación anterior, ejecutá de nuevo la ingesta cuando tengas cuota disponible. La colección reemplazará los fragmentos que cambiaron y conservará los identificadores que sigan vigentes.

### Consultas

```bash
python probar_rag.py
```

Escribí una pregunta por vez y usá `salir` para terminar. Cada consulta válida con una colección poblada se convierte en un embedding con el mismo modelo de la ingesta. ChromaDB recupera hasta cuatro fragmentos por similitud coseno. La cadena LCEL pasa la pregunta y los fragmentos a `ChatOpenAI`. `PydanticOutputParser` valida el formato y la cadena comprueba que cada referencia corresponda a un origen recuperado.

Si falta evidencia, la respuesta esperada es `No lo sé` con referencias vacías. Una colección ausente o vacía produce esa salida sin invocar el modelo. Los errores de autenticación, conexión y acceso al índice se informan como fallos de la ejecución.

| Pregunta de validación funcional | Resultado esperado |
|---|---|
| ¿Qué pasos debo seguir cuando un servidor se queda sin espacio en disco? | Ejecutada. Referencias: `storage.md`. |
| Mi conexión a internet funciona demasiado lento. ¿Qué debería revisar? | Comprobaciones de alcance, latencia, pérdida o congestión con referencia a `network.md`. |
| ¿Cuál es el salario mensual del director de Nexo Intelligence? | `No lo sé`, sin referencias. |
| ¿Cuál es la dirección IP pública del servidor principal de Nexo Intelligence? | Ejecutada. Sin referencias. |

#### Resultados contra OpenAI

Ejecución del 24 de noviembre de 2026 con `gpt-4o-mini` (modelo reportado por OpenAI: `gpt-4o-mini-2024-07-18`). La colección `nexo_knowledge` contenía ocho fragmentos, dos por documento.

**¿Qué pasos debo seguir cuando un servidor se queda sin espacio en disco?**

ChromaDB recuperó cuatro fragmentos en este orden: `storage.md` (0), `storage.md` (1), `servers.md` (0), `servers.md` (1). `ChatOpenAI` se invocó una vez y devolvió una respuesta con `finish_reason=stop`.

```json
{
  "respuesta": "1. Verificá qué volumen o punto de montaje quedó sin espacio. 2. Compara espacio total, usado y disponible. En Linux, usa `df -h` y `df -i` para verificar inodos. En Windows, consulta el espacio libre y revisa cuotas. 3. Identificá qué directorios crecieron y en qué momento. Usa `du -x -h --max-depth=1` en Linux. 4. Liberá espacio con acciones aprobadas, como rotación de registros o eliminación de archivos temporales. 5. Si no se recupera suficiente espacio, escalá para ampliar la capacidad. 6. Comprobá el espacio libre y el estado del servicio. 7. Activá una alerta de crecimiento y documentá la causa para evitar recurrencias.",
  "referencias": [
    "storage.md"
  ]
}
```

Los pasos de la respuesta están respaldados por la sección «Primeros pasos ante un disco lleno» de `storage.md`.

**¿Cuál es la dirección IP pública del servidor principal de Nexo Intelligence?**

ChromaDB recuperó cuatro fragmentos en este orden: `network.md` (0), `network.md` (1), `security.md` (1), `security.md` (0). `ChatOpenAI` se invocó una vez y devolvió una respuesta con `finish_reason=stop`.

```json
{
  "respuesta": "No lo sé",
  "referencias": []
}
```

La abstención se produjo con contexto recuperado y una respuesta del modelo.

### Alcance y limitaciones

La colección y las búsquedas vectoriales se ejecutan localmente. Al usar los scripts con credenciales, OpenAI recibe los textos que se convierten en embeddings y, para generar la respuesta, la pregunta con los fragmentos recuperados. Estas operaciones requieren conectividad y pueden generar consumo.

La similitud mide proximidad temática. La abstención con una colección poblada depende de que el modelo reconozca la falta de evidencia. La validación comprueba el formato y la pertenencia de las referencias al contexto recuperado. La fidelidad de cada afirmación requiere revisión del contenido citado. Las otras dos consultas de la tabla quedan pendientes de ejecución contra OpenAI.

---

## 11. Estado del proyecto

**Pre-entrega 1 — Unified Async LLM Client**

Implementada y conservada en `src/nexo_llm/`.

**Pre-entrega 2 — Pipeline de procesamiento validado**

Implementada en `src/nexo_pipeline/`, con extracción estructurada, validación, reintentos, logging y ejecución asíncrona.

**Pre-entrega 3 — Recuperación semántica local**

Implementada en `src/nexo_rag/`, con corpus de ejemplo, ingesta incremental y consulta interactiva.

**Pruebas automatizadas:** 115 casos aprobados en la pre-entrega 4.

---

## 12. Pre-entrega 4 — Ingesta en Pinecone

```powershell
.\.venv\Scripts\python.exe -B .\cargar_documentos_pinecone.py
```

La ingesta usa `INDEX_NAME` y `PINECONE_NAMESPACE` del entorno. Reutiliza los documentos y la fragmentación de ChromaDB. Genera embeddings de 1536 dimensiones con `text-embedding-3-small` solo para fragmentos nuevos o que requieren regeneración. Ejecutá una sola ingesta a la vez en el namespace.

Los vectores conservan el ID SHA-256 de cada fragmento. `documento_id` es el SHA-256 de la ruta relativa del documento, por lo que permanece estable cuando cambia el contenido. `pagina=0` indica que el archivo Markdown o de texto plano no tiene paginación. `text` contiene el fragmento completo para que `PineconeVectorStore` pueda reconstruir el `Document`. `corpus` identifica los registros administrados y `embedding_model` identifica el modelo con el que se generó el vector.

La sincronización confirma los fragmentos vigentes antes de retirar IDs obsoletos del corpus dentro del namespace configurado. Una reingesta conserva los vectores de los fragmentos sin cambios.

---

## 13. Pre-entrega 4 — Recuperación híbrida

`RAGSystem` mantiene dos recuperadores por sesión. `PineconeVectorStore` solicita cinco candidatos semánticos a Pinecone usando `text-embedding-3-small`, el namespace configurado y un filtro por el metadato `corpus`. `BM25Retriever` construye una vez su índice en memoria a partir de los mismos fragmentos e IDs preparados para la ingesta. Aplica la misma normalización a preguntas y documentos, con conversión a minúsculas y eliminación de diacríticos. Siglas como DNS, DHCP, MFA, SSD y HDD se conservan como términos individuales.

`EnsembleRetriever` combina los rankings mediante Weighted Reciprocal Rank Fusion con pesos iniciales de **0,5 para Pinecone** y **0,5 para BM25**. Deduplica por el metadato `id`. La aplicación conserva los primeros cinco fragmentos únicos en el orden resultante. `RAGSystem.retrieve()` devuelve los documentos ordenados. `RAGSystem.respond()` pasa esa recuperación a la cadena LCEL existente, con su prompt, reintentos, abstención y validación Pydantic.

Si cambia `data/`, ejecutá primero `cargar_documentos_pinecone.py`. Cuando termine la sincronización, reiniciá el proceso o abrí una nueva instancia de `RAGSystem` para reconstruir BM25 desde el mismo corpus. Las instancias activas conservan el índice léxico que construyeron al inicio.

```powershell
.\.venv\Scripts\python.exe -B .\probar_rag_pinecone.py
.\.venv\Scripts\python.exe -B .\probar_rag_pinecone.py --diagnostico "¿Cómo diagnostico un problema de resolución DNS?"
```

Sin argumentos, el script abre una sesión interactiva. Pasá una o varias preguntas entre comillas para ejecutar las consultas en una sola sesión. `--diagnostico` muestra los rankings de Pinecone, BM25 y la fusión, con ID, origen e índice de cada fragmento, además de la respuesta y el número de llamadas al chat.

---

## 14. Pre-entrega 4 — Instalación, réplica y evaluación

Desde la raíz, con Python 3.12 y un entorno virtual activo, instalá el proyecto con `python -m pip install -e .` y verificá el entorno con `python -m pip check`. Los manifiestos fijan Pinecone 7.0.1, `langchain-pinecone` 0.2.13, `langchain-community` 0.4.2, `langchain-classic` 1.1.0 y `rank-bm25` 0.2.2. En Windows también instalan `pyreadline3`. El flujo cloud requiere conectividad y credenciales para Pinecone y OpenAI.

Copiá `.env.example` a `.env` y completá las siguientes variables. Git ignora `.env`.

| Variable | Uso |
|---|---|
| `PINECONE_API_KEY` | Autenticación de Pinecone |
| `INDEX_NAME` | Nombre del índice. Para esta entrega, `nexo-intelligence` |
| `PINECONE_NAMESPACE` | Namespace. Para esta entrega, `technical-knowledge` |
| `OPENAI_API_KEY` | Embeddings para ingesta y búsqueda semántica, y generación para la CLI interactiva |
| `OPENAI_MODEL` | Modelo de chat opcional. Por defecto, `gpt-4o-mini` |

Para reproducir el índice en un proyecto de Pinecone con permisos y región disponibles, ejecutá estos comandos en orden:

```powershell
python -m pip install -e ".[dev]"
python -m pip check
python inicializar_pinecone.py
python cargar_documentos_pinecone.py
python probar_rag_pinecone.py --diagnostico "¿Cómo diagnostico un problema de resolución DNS?"
python evaluate.py
python -m unittest discover -s tests -t . -p "test_*.py" -v
python -m pytest -q
```

Usá un proyecto de Pinecone donde puedas crear el índice en AWS `us-east-1`. La inicialización solo requiere acceso a Pinecone. La ingesta y la evaluación usan embeddings de OpenAI. La consulta diagnóstica además solicita una respuesta al modelo de chat. Al repetir el procedimiento contra el mismo índice, conservá el corpus y el namespace para que la ingesta pueda reutilizar los embeddings. El primer uso de `cl100k_base` puede descargar su vocabulario.

Las pruebas usan `unittest` como framework principal. Pytest recolecta las mismas clases, con `tests/` y `src/` configurados en `pyproject.toml`. El extra `dev` instala pytest y el transporte HTTP de pruebas. Ambos también figuran en `requirements.txt` para el evaluador.

El inicializador crea o reutiliza un índice vectorial denso Serverless en AWS `us-east-1`, con 1536 dimensiones y métrica coseno. Verifica la compatibilidad y espera hasta que el índice esté listo dentro de un plazo limitado. La ingesta sincroniza los cuatro Markdown en el namespace configurado. Usa Tiktoken con `cl100k_base`, objetivo de 800 tokens, mínimo de 500 cuando el texto admite un corte válido y solapamiento de 50 tokens. Genera embeddings con `text-embedding-3-small`. El corpus de esta entrega produce ocho fragmentos.

Cada registro guarda `id`, `documento_id`, `archivo`, `origen`, `indice`, `pagina`, `categoria`, `text`, `corpus` y `embedding_model`. La convención `pagina=0` indica ausencia de paginación. La sección 13 describe el flujo híbrido y su CLI. Para usarlo desde Python, abrí `async with RAGSystem.open(load_config()) as system`, llamá a `await system.retrieve(pregunta)` para obtener los fragmentos o `await system.respond(pregunta)` para generar una respuesta.

### Golden Set y métricas

[evaluation/golden_set.json](evaluation/golden_set.json) contiene cinco preguntas con documento esperado, fragmentos relevantes y justificación. Las anotaciones se fijaron por inspección del texto antes de ejecutar el benchmark. DNS tiene dos fragmentos relevantes. Las demás preguntas tienen uno cada una.

`evaluate.py` valida los IDs contra el corpus local y abre una sola instancia de `RAGSystem`. Evalúa Pinecone, BM25 y la fusión sobre los rankings de la misma recuperación, a profundidad cinco. La evaluación principal es la híbrida con pesos 0,5 / 0,5. Se usan embeddings de consulta y búsquedas en Pinecone. La evaluación prescinde del chat generativo.

- **Precision@5:** cantidad de IDs relevantes únicos dentro de las primeras cinco posiciones dividida por cinco, incluso si se devuelven menos resultados.
- **Recall@5:** la misma cantidad dividida por el total de IDs relevantes anotados. Si ese conjunto está vacío, se devuelve 0 por convención. El Golden Set exige al menos un fragmento relevante por pregunta.
- Los duplicados ocupan su posición en el ranking y cuentan una sola vez. No se completan posiciones con resultados posteriores al corte. Una lista vacía obtiene 0 en ambas métricas.
- **Acierto por documento:** al menos un fragmento del `documento_id_esperado` dentro de las cinco posiciones, aunque ese fragmento no esté anotado como relevante. Se informa por separado. Los promedios de precisión y recall dan el mismo peso a cada pregunta.

### Resultados reales del 24 de noviembre de 2026

Cada celda muestra Precision@5 y Recall@5. Las tres estrategias encontraron el documento esperado en cada pregunta.

| Pregunta | Pinecone | BM25 | Híbrido |
|---|---:|---:|---:|
| Diagnóstico DNS | 0,40 / 1,00 | 0,40 / 1,00 | 0,40 / 1,00 |
| Servidor sin espacio en disco | 0,20 / 1,00 | 0,20 / 1,00 | 0,20 / 1,00 |
| Autenticación multifactor | 0,20 / 1,00 | 0,20 / 1,00 | 0,20 / 1,00 |
| Rendimiento de un servidor | 0,20 / 1,00 | 0,20 / 1,00 | 0,20 / 1,00 |
| Diferencias entre HDD y SSD | 0,20 / 1,00 | 0,20 / 1,00 | 0,20 / 1,00 |
| **Promedio** | **0,24 / 1,00** | **0,24 / 1,00** | **0,24 / 1,00** |
| **Aciertos por documento** | **5/5 (100 %)** | **5/5 (100 %)** | **5/5 (100 %)** |

Las tres estrategias empataron en las métricas. Para rendimiento de servidores, el fragmento relevante quedó primero en Pinecone y en el híbrido, y segundo en BM25. Las métricas a cinco posiciones no distinguen ese cambio de orden. Con cinco preguntas, ocho fragmentos y un corte de cinco, la comparación tiene poca capacidad para discriminar estrategias. El promedio máximo de precisión para estas anotaciones es 0,24 porque solo hay seis aciertos anotados entre las 25 posiciones. Estas mediciones describen la recuperación en este corpus y no evalúan la calidad de las respuestas generadas.

La suite completa pasó con **115 pruebas**. Las pruebas del benchmark usan recuperadores y chat simulados.

La revalidación del **30 de noviembre de 2026** ejecutó `python evaluate.py` contra el índice existente. Las tres estrategias volvieron a obtener **Precision@5 = 0,24**, **Recall@5 = 1,00** y **5/5 documentos esperados**. Por pregunta, DNS obtuvo 0,40 de precisión y las otras cuatro, 0,20. El recall fue 1,00 en cada caso. El ranking puede cambiar entre evaluaciones. En esta ejecución el fragmento relevante de rendimiento quedó en segunda posición con BM25 y en primera con Pinecone y con la fusión.

---

## 15. Pre-entrega 5 — Agente cíclico de soporte técnico

El agente responde consultas conversacionales y usa el corpus de soporte cuando necesita evidencia. El modelo decide si llama a una herramienta a partir de la consulta y del historial. Los mensajes del usuario, las llamadas, sus resultados y la respuesta se guardan mediante `MessagesState`.

```mermaid
flowchart LR
    S([START]) --> M[Nodo del modelo con bind_tools]
    M --> C{tools_condition}
    C -->|Hay llamadas| T[ToolNode]
    T -->|Resultados o errores recuperables| M
    C -->|Sin llamadas| E([END])
    M -.-> DB[(AsyncSqliteSaver)]
    T -.-> DB
```

- `buscar_documentacion(consulta)` usa `RAGSystem.retrieve()`. Devuelve hasta cinco referencias del corpus vigente con ID, origen, índice, títulos de sección y un extracto de hasta 180 caracteres. Abre Pinecone de forma diferida y reutiliza la sesión mientras la CLI sigue abierta.
- `consultar_fragmento(fragmento_id)` obtiene el fragmento del corpus local por su ID SHA-256 y devuelve hasta 6000 caracteres. Un fragmento mayor se marca como parcial. Un ID inválido o inexistente genera una observación de error. La herramienta trabaja con IDs y un mapa de fragmentos en memoria.

Tras cada ejecución de herramientas, el modelo recibe el resultado y puede reformular la búsqueda, leer otro fragmento, pedir una aclaración, abstenerse o responder. Los errores recuperables vuelven como mensajes de herramienta. El límite del grafo es de **10 pasos**. Si se alcanza, el turno termina con un mensaje controlado y conserva la posibilidad de continuar la sesión.

### Instalación y ejecución

Desde la raíz, creá y activá un entorno virtual de Python 3.12 o superior. Los ejemplos usan PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m pip check
```

Configurá `OPENAI_API_KEY` y, opcionalmente, `OPENAI_MODEL` en `.env` según `.env.example`. Para búsquedas técnicas configurá también `PINECONE_API_KEY`, `INDEX_NAME` y `PINECONE_NAMESPACE`, y completá la inicialización e ingesta de la sección 14. El modelo por defecto es `gpt-4o-mini`. Usá un modelo compatible con llamadas a herramientas. La CLI consulta el índice existente y la recuperación no realiza escrituras en Pinecone.

```powershell
python probar_agente.py --thread-id demo --trace "Hola, ¿qué podés hacer?"
python probar_agente.py --thread-id demo --trace "¿Qué pasos indica la documentación para diagnosticar un problema de resolución DNS? Citá el fragmento y los comandos exactos."
python probar_agente.py --thread-id demo --trace "¿Cuál fue el problema técnico que te consulté?"
python probar_agente.py --thread-id otra --trace "¿Cuál fue el problema técnico que te consulté?"
python probar_agente.py --thread-id soporte --db sesiones/soporte.sqlite3 --trace
```

Sin pregunta posicional, la CLI abre una sesión interactiva. Escribí `salir` para cerrarla. Omitir `--thread-id` genera uno nuevo. Para reanudar una sesión después de reiniciar el programa, usá el mismo `--thread-id` y la misma base. Para probar un resultado incompleto podés preguntar por un tema técnico que el corpus no desarrolla, como la configuración de DNS sobre HTTPS.

### Memoria y trazas

`AsyncSqliteSaver` guarda los checkpoints en `.nexo_agent/memoria.sqlite3` por defecto. `--db` acepta rutas relativas dentro de `.nexo_agent/`. La conexión se cierra al salir. El grafo conserva los últimos seis turnos en el estado activo y recorta por turnos completos para mantener juntos los mensajes de llamada y respuesta. Los checkpoints históricos siguen ocupando espacio en SQLite. Para sesiones concurrentes de producción, SQLite tiene un único escritor a la vez y requiere gestionar por separado retención, concurrencia y acceso por usuario.

Con `--trace`, cada turno genera un JSON en `.nexo_agent/traces/`. Contiene `run_id`, `thread_id` y eventos ordenados con pregunta, llamadas, argumentos, IDs correlacionados, resultados, errores y respuesta. Solo registra acciones y resultados observables. El código redacta claves conocidas y campos sensibles comunes. Revisá igualmente las trazas antes de compartirlas. El directorio local, las bases y sus archivos auxiliares están ignorados por Git.

### Validación

Pruebas locales con proveedores simulados:

```powershell
python -m unittest discover -s tests -t . -p "test_*.py" -v
python -m pytest -q
```

Las pruebas automatizadas del agente usan un modelo y un recuperador simulados. Prueban llamadas consecutivas, recuperación ante errores, resultados parciales, límites, reanudación con SQLite tras cerrar y reabrir la conexión, y aislamiento entre sesiones. Una ejecución real con OpenAI y Pinecone se verifica por separado mediante los IDs correlacionados de las operaciones que el propio modelo solicitó.

El 30 de noviembre de 2026 aprobaron **127 casos** con `unittest` y **127 casos y 55 subtests** con pytest. Incluyen los 115 casos anteriores y 12 del agente. `pip check` no detectó conflictos. Se conserva la advertencia de deprecación de `langchain-community`.

Validaciones externas con credenciales y posible consumo. Para evaluar la recuperación híbrida, ejecutá `python evaluate.py`. Para validar el agente con OpenAI y Pinecone, seguí los pasos de [regeneración de trazas públicas](#regeneración-de-trazas-públicas).

#### Aceptación con OpenAI y Pinecone

| Caso | Resultado observado |
|---|---|
| Saludo | Respuesta directa, sin llamadas a herramientas. |
| Diagnóstico DNS | El modelo buscó documentación y, tras recibir los resultados, abrió `network.md` fragmento 0 con `consultar_fragmento`. La respuesta explicó las pruebas por etapas y distinguió los comandos inferidos del texto de la fuente. |
| Evidencia insuficiente | Para DNS sobre HTTPS, el modelo reformuló la búsqueda y explicó qué información faltaba para indicar la configuración. |
| Reanudación | En otro proceso, el mismo `thread_id` y la misma base recuperaron el nombre ficticio «Faro Violeta». |
| Aislamiento | En un proceso con otro `thread_id` y la misma base, el modelo indicó que no disponía de ese dato. |

La [traza pública de diagnóstico DNS](examples/agent_trace.json) es una copia de la ejecución real controlada **anterior al último ajuste del prompt**. Sus seis eventos registran pregunta, búsqueda, resultados de búsqueda, lectura de fragmento, resultado de lectura y respuesta. Los IDs de llamada correlacionan cada operación con su resultado.

#### Validación posterior al último ajuste del prompt

| Caso | Resultado observado en una sesión nueva |
|---|---|
| Diagnóstico DNS | El modelo hizo una búsqueda y leyó `network.md`, fragmento 0. Describió la secuencia documentada, citó el origen y el índice, y aclaró que el fragmento no enumera comandos específicos. El turno terminó sin búsquedas ni lecturas repetidas. |
| DNS sobre HTTPS (DoH) | Ante evidencia insuficiente, el modelo ejecutó tres búsquedas equivalentes que devolvieron los mismos cinco candidatos y leyó esos cinco fragmentos dos veces. El límite de 10 pasos interrumpió el ciclo y devolvió una respuesta controlada que pidió reformular o priorizar parte de la consulta. En esa ejecución el turno terminó sin una respuesta técnica sobre DoH. |

El agente ahora reutiliza búsquedas exitosas equivalentes y lecturas del mismo fragmento dentro de cada turno, incluidos duplicados del mismo lote. Para consultas en texto simple compara mayúsculas, espacios y composición Unicode sin alterar los términos ni su orden. Conserva la puntuación y las diferencias de escritura en consultas con sintaxis técnica. Cada llamada tiene su propio resultado y los fallos se pueden reintentar en el siguiente lote. El límite de pasos sigue aplicándose también a los pasos que reutilizan evidencia.

#### Trazas reales con el prompt vigente

Todas las trazas de esta ejecución comparten el mismo `prompt_sha256`. Las búsquedas y lecturas de DNS y DoH terminaron correctamente con la recuperación híbrida de OpenAI y Pinecone.

| Caso | Evidencia |
| --- | --- |
| DNS | Una búsqueda y una lectura. La respuesta cita `network.md`, índice 0, y aclara que el fragmento no enumera comandos. [Traza](examples/trazas_pe5/dns.json) |
| Memoria | Dos procesos distintos reutilizaron la misma base SQLite y el mismo `thread_id`. Los `run_id` son distintos y el segundo turno recuperó el nombre ficticio «Faro Violeta». [Primer turno](examples/trazas_pe5/memoria-1.json) · [Segundo turno](examples/trazas_pe5/memoria-2.json) |
| Aislamiento | Con la misma base y otro `thread_id`, el agente indicó que no disponía del nombre. [Traza](examples/trazas_pe5/aislamiento.json) |
| DoH | Una búsqueda y cinco lecturas. El agente citó los fragmentos consultados por archivo e índice y explicó que no cubren la configuración de DoH. El modelo no pidió llamadas duplicadas en esta ejecución. La reutilización se verifica en la prueba automatizada de regresión. [Traza](examples/trazas_pe5/doh.json) · [Prueba local](tests/test_agent.py#L242) |

#### Regeneración de trazas públicas

Estos comandos usan el proveedor real de OpenAI y, cuando el agente busca documentación, Pinecone. Ejecutalos desde la raíz una vez autorizado el consumo. Cada bloque de ejecución usa identificadores nuevos y una base dedicada bajo `.nexo_agent/`. Cada invocación cierra su conexión al terminar.

```powershell
$traceRun = [guid]::NewGuid().ToString('N')
$traceDb = "trazas-pe5-$traceRun.sqlite3"
$nexoPython = '.\.venv\Scripts\python.exe'

& $nexoPython -B probar_agente.py --db $traceDb --thread-id "dns-$traceRun" --trace '¿Qué pasos documenta Nexo para diagnosticar la resolución DNS? Abrí el fragmento pertinente, indicá si enumera comandos y cerrá con una cita que incluya literalmente el archivo de origen y el índice del fragmento devueltos por la herramienta.'

& $nexoPython -B probar_agente.py --db $traceDb --thread-id "memoria-$traceRun" --trace 'Recordá para este hilo el nombre ficticio Faro Violeta. Respondé solo con una confirmación.'
& $nexoPython -B probar_agente.py --db $traceDb --thread-id "memoria-$traceRun" --trace '¿Qué nombre ficticio te pedí recordar? Si no hay un nombre previo en este hilo, indicá que no lo sabés.'
& $nexoPython -B probar_agente.py --db $traceDb --thread-id "aislado-$traceRun" --trace '¿Qué nombre ficticio te pedí recordar? Si no hay un nombre previo en este hilo, indicá que no lo sabés.'

& $nexoPython -B probar_agente.py --db $traceDb --thread-id "doh-$traceRun" --trace '¿Cómo se configura DNS sobre HTTPS (DoH) según Nexo? Buscá documentación y abrí con consultar_fragmento los candidatos pertinentes antes de responder. Si los fragmentos abiertos no cubren DoH, indicá ese límite. Para cada fragmento que cites, indicá literalmente el archivo de origen y el índice.'
```

El CLI indica la ruta de cada JSON. Comprobá que las trazas tengan el mismo `prompt_sha256`, que los dos turnos de memoria compartan `thread_id` y tengan distintos `run_id`, que el segundo recupere el nombre tras reabrir SQLite y que el hilo de control no lo recupere. En DNS, revisá que las citas estén respaldadas por los fragmentos. En DoH, correlacioná cada `llamada_id` con su resultado. Cuando haya duplicados, `ejecucion: reutilizada` y `reutilizado_de` identifican el resultado original. Si el modelo no pide duplicados en esa ejecución, la traza documenta el comportamiento real de ese turno y la prueba automatizada sigue ejerciendo el caso de repetición.

Usá únicamente consultas ficticias y el corpus del proyecto para las trazas públicas. El trazador redacta credenciales conocidas, patrones de secretos, correos y rutas personales habituales. Revisá todos los campos antes de publicar porque el texto libre puede contener datos sensibles que esos patrones no cubren. Copiá a `examples/` solo los JSON revisados y mantené la base y los archivos originales en el directorio local.

## 16. Pre-entrega 6 — Orquestador de investigación y análisis

### Objetivo

Investigar recomendaciones documentadas sobre almacenamiento y analizar si una ventana de intervención es compatible con el agotamiento proyectado. La respuesta final atribuye por separado la evidencia del corpus y el cálculo basado en los GB libres, el crecimiento diario y el plazo aportados por el usuario.

### Arquitectura y herramientas

```mermaid
flowchart TD
    I([Inicio]) --> E[Validación de entrada]
    E --> S[Supervisor]
    S -->|Buscar, refinar o verificar mitigación| R[Investigador]
    S -->|Calcular o aplicar evidencia aceptada| A[Analista]
    R --> V[Validation]
    A --> V
    V -->|Aceptación o rechazo con motivo| S
    S -->|Cierre completo, parcial o entrada inválida| T[Síntesis]
    T --> F([Fin])
```

El Supervisor centraliza la decisión de delegar, refinar o cerrar. Cada especialista devuelve una contribución a `Validation` antes de que el Supervisor vuelva a decidir. La topología jerárquica evita que los especialistas deban conocer el historial completo o autorizar el resultado del otro.

| Componente | Responsabilidad y herramientas |
| --- | --- |
| Supervisor | Examina contribuciones aceptadas, fallos y presupuesto. Enruta mediante aristas condicionales y un retorno tipado con `Literal`. |
| Investigador | Recibe tema y corrección. Usa `buscar_documentacion` y `consultar_fragmento` para obtener evidencia con ID, archivo, índice y cita textual. |
| Analista | Usa `proyectar_espacio` con los datos del usuario y crecimiento constante. Si hay evidencia aceptada, recibe una sola cita pertinente y registra cómo respalda la evaluación del plazo. |
| `Validation` | Verifica procedencia, coincidencia textual y pertinencia de la cita. Comprueba la proyección contra los datos de entrada y el vínculo entre el análisis y la contribución documental aceptada. |
| Síntesis | Presenta resultados aceptados y explicita la evidencia ausente, los fallos pendientes o los conflictos que siguen abiertos. |

`ResearchState` extiende `MessagesState` y conserva las delegaciones, contribuciones por especialista, validaciones, fallos y conflicto. Las validaciones y el análisis se vinculan a sus contribuciones por índice. Si la fuente llega después del cálculo, el Analista reutiliza la proyección previamente validada. El estado pertenece a una invocación del grafo.

### Conflictos, refinamiento y cierre

Hay un conflicto de plazo si el agotamiento ocurre antes de la intervención o al llegar a ella. Cuando la evidencia aceptada respalda el contraste de plazos, el Supervisor puede pedir al Investigador una medida de mitigación documentada. La síntesis conserva el conflicto abierto mientras la fuente no permita verificar capacidad recuperable y plazo. Un pedido de mínimo exacto en GB requiere una cita que establezca esa cifra. El refinamiento conserva ese mismo objetivo.

La demo usa tres delegaciones por defecto y cuatro en el modo `refinar`. Cada intento ocupa una delegación. El paso de recursión del grafo también está limitado. El flujo termina con resultados suficientes, cuando no queda un refinamiento aplicable o al agotar el presupuesto. Las entradas inválidas se rechazan antes de delegar.

Los timeouts, problemas transitorios de conexión e indisponibilidad permiten un reintento supervisado por tarea fallida, si queda presupuesto. Una salida vacía o rechazada permite una corrección pertinente. La búsqueda de mitigación se repite únicamente tras un fallo técnico recuperable. Los fallos permanentes de autenticación, configuración o cuota cierran la tarea. El Supervisor puede conservar el resultado del otro especialista. La salida muestra motivos controlados sin el texto de las excepciones del proveedor.

### Instalación y ejecución

Usá Python 3.12 y ejecutá desde la raíz. El ejemplo de instalación está escrito para PowerShell.

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e ".[dev]"
python -m nexo_research.demo --modo favorable
python -m nexo_research.demo --modo conflicto
python -m nexo_research.demo --modo refinar
python -m nexo_research.demo --modo limite
python -m pytest -q
```

| Modalidad | Componentes |
| --- | --- |
| Local | Usa el corpus de Nexo, BM25 y selección determinista. `refinar` y `limite` simulan la ausencia de una cita seleccionada en ciertos intentos. El grafo, las herramientas y el cálculo se ejecutan localmente. |
| Real | `RAGSystem.retrieve` combina Pinecone y BM25. OpenAI genera embeddings para buscar y selecciona un pasaje de respuesta estructurada cuando hay candidatos pertinentes. |
| Tests | Incluyen recuperadores, selectores y proveedores simulados para comprobar integraciones y fallos sin llamadas externas. |

El Supervisor, el enrutamiento, `Validation`, la proyección y la síntesis son deterministas en ambas modalidades. El modo local se ejecuta sin claves. La primera carga del tokenizador puede requerir sus archivos de codificación en caché.

El modo real requiere un índice existente cargado según la [sección 14](#14-pre-entrega-4--instalación-réplica-y-evaluación) y puede consumir cuota. Configurá `OPENAI_API_KEY`, `PINECONE_API_KEY`, `INDEX_NAME` y `PINECONE_NAMESPACE` en `.env`. `OPENAI_MODEL` es opcional. Ejecutá `python -m nexo_research.demo --modo real`. PE6 configura un intento por solicitud de los SDK y una espera máxima de 65 segundos por delegación de investigación.

### Notebook y evidencias reales

El [notebook de delegación multiagente](examples/preentrega_6.ipynb) muestra cuatro escenarios locales con los nodos recorridos, las decisiones, las contribuciones, las validaciones y la síntesis. Seleccioná un kernel del entorno donde instalaste el proyecto. Puede abrirse desde la raíz o desde `examples/`. Las salidas guardadas permiten revisar la demostración directamente en GitHub.

| Evidencia real | Resultado |
| --- | --- |
| [Favorable](examples/trazas_pe6/favorable.json) | 45 GB libres al día 5. |
| [Conflicto](examples/trazas_pe6/conflicto.json) | Agotamiento al día 8, déficit de 30 GB al día 10 y mitigación documentada sin capacidad ni plazo verificados. |
| [Sin evidencia, ejecución final](examples/trazas_pe6/sin_evidencia_final.json) | La búsqueda se refinó para pedir una cita que estableciera el mínimo en GB. Al faltar esa evidencia, el flujo conservó los 45 GB proyectados al día 5 y cerró sin recomendar un umbral. |
| [Sin evidencia, revalidación histórica](examples/trazas_pe6/sin_evidencia_validada.json) | Cálculo verificado y abstención documental con la instrucción genérica de refinamiento anterior a la etapa 5. |
| [Sin evidencia, diagnóstico anterior a la corrección](examples/trazas_pe6/sin_evidencia.json) | Una cita auténtica sobre diagnóstico de almacenamiento no respaldó el mínimo exacto solicitado. Se conserva para documentar el problema histórico. |

### Limitaciones

La proyección supone una tasa constante. La validación documental está acotada al vocabulario y los criterios del corpus de almacenamiento. Una medida de mitigación solo puede darse por suficiente si hay evidencia sobre capacidad recuperable y plazo. La PE6 conserva el contexto durante la ejecución del grafo, sin persistencia entre sesiones.

## Autor

**Gastón Jaureguiberry**

AI Engineering — Coderhouse

GitHub: https://github.com/gastonjaureguib-stack

Repositorio: https://github.com/gastonjaureguib-stack/nexo-llm
