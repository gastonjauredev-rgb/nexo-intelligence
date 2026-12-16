# PE7 · Etapa 7 · Revisión humana del riesgo de agotamiento

## Operación

La API lee `NEXO_APPROVAL_TOKEN` al iniciar. Configurarlo mediante un secreto de entorno, fuera del repositorio. Mantenerlo solo en la API, usar transporte protegido y evitar que los intermediarios registren encabezados. El token compartido autoriza decisiones, pero no identifica individualmente al aprobador. Si falta, el servicio devuelve 503 al intentar decidir. Una credencial ausente o inválida devuelve 401 cuando el servicio está configurado.

1. Enviar `POST /tasks` con un tema y los datos originales. La API devuelve 202 y un `job_id`.
2. Consultar `GET /tasks/{id}`. En `AWAITING_APPROVAL` se publica el motivo, los días hasta el agotamiento, la ventana y el faltante en GB. El resultado sigue vacío. La espera no vence.
3. Enviar `POST /tasks/{id}/approval` con el encabezado Authorization de tipo Bearer y un cuerpo JSON como `{"approved":true,"reason":"Ventana revisada"}` o `{"approved":false}`. El motivo es opcional. La aprobación autoriza emitir la recomendación. No ejecuta cambios en infraestructura.
4. Una aprobación devuelve 202 y deja la tarea pendiente para ARQ. Un rechazo devuelve 200 y cierra la tarea en `REJECTED`. Un 503 con `Location` indica encolado incierto. Consultar esa URL antes de reintentar. Una tarea inexistente devuelve 404, una decisión repetida o incompatible devuelve 409 y un cuerpo inválido devuelve 422.

## Criterio y recuperación

Con cero GB libres el agotamiento es inmediato, incluso con tasa cero. Con espacio disponible y crecimiento nulo no hay agotamiento. En el resto de los casos se divide el espacio libre entre el crecimiento diario. El límite incluye la igualdad con el día de intervención. El cálculo se contrasta con el análisis aceptado. Una mitigación documentada conserva el requisito de revisión. Si el análisis crítico falta o es contradictorio, la ejecución falla sin sintetizar.

El repositorio guarda el estado público, la versión y la decisión ligada a tarea, hilo, checkpoint e interrupción. ARQ transporta la identidad del trabajo. El saver conserva el historial, las escrituras pendientes y la pausa. El worker verifica la identidad vigente antes de enviar el comando de reanudación. Una segunda comprobación protege la entrada en síntesis.

El reconciliador reencola pendientes según su tipo. Tras el timeout del worker más diez segundos, adquiere por versión las ejecuciones huérfanas. Puede recuperar una pausa durable, continuar una revisión aprobada, completar una síntesis autorizada pendiente o publicar el resultado ya guardado. El rechazo se registra junto con la intención de cerrar el grafo y se completa sin sintetizar. Una ejecución sin progreso recuperable puede terminar en fallo. No hay transacción distribuida entre el repositorio, ARQ y LangGraph ni garantía de ejecución exactamente una vez.

## Validación reproducible

Desde la raíz, con Python 3.12, las dependencias de `requirements.txt`, el tokenizador disponible y Docker Engine operativo, ejecutar en PowerShell

```powershell
docker info --format '{{.ServerVersion}}'
python -m pip check
$env:NEXO_TEST_REDIS = '1'
python -m pytest -q -p no:cacheprovider --tb=short
```

La fixture crea proyectos Compose con UUID y puertos aleatorios de loopback. Conserva los volúmenes al retirar los contenedores. Los workers usan ARQ real y otro proceso Python. Las solicitudes de prueba usan FastAPI mediante transporte ASGI. La recreación de la aplicación comprueba el ciclo de vida de la API dentro del proceso de pruebas. La suite no despliega un servidor HTTP externo.

La primera ejecución con la `.venv` del proyecto encontró cuatro errores de colección por dependencias ausentes. Se utilizó el entorno preexistente de PE7, con FastAPI 0.168.1, LangGraph 1.2.24, langgraph-checkpoint-redis 0.5.2, redis-py 5.3.1, ARQ 0.28.0 y pytest 9.2.0. `pip check` no encontró conflictos. Docker Engine informó 29.9.3. Redis 8.2.3 usa AOF y volumen persistente.

Antes de editar código se ejecutaron 240 casos con integraciones activas. Pasaron 218 y fallaron 22. Los 17 fallos de API y tres del worker coincidían con la construcción incompleta de TaskService. Dos pruebas del grafo aún esperaban terminación automática en casos críticos. Para la línea base se omitió en memoria la opción de borrado de volúmenes al finalizar la fixture. Los cambios permanentes de la fixture conservan esos volúmenes.

## Resolución de los hallazgos

| ID | Cambio y evidencia |
|---|---|
| H01 | El ciclo de vida de FastAPI pasa la configuración Redis a TaskService. Prueba `test_lifespan_health_docs_and_shutdown`. |
| H02 | El consumidor recibe y contrasta el identificador opcional de interrupción. Pruebas de worker con ARQ. |
| H03 | El worker distingue Review del resultado final. Prueba `test_real_flow_restart_and_races`. |
| H04 | Se agregó el endpoint de decisión y se actualizó el contrato OpenAPI. |
| H05 | La API valida el secreto en tiempo constante y bloquea decisiones sin configuración. Pruebas `test_disabled` y `test_real_flow_restart_and_races`. |
| H06 | El GET transforma la revisión en riesgo público solo durante la espera. |
| H07 | El reconciliador selecciona el encolado inicial o de reanudación. Prueba `test_recover_boundaries`. |
| H08 | El worker procesa cierres pendientes y conserva el historial rechazado sin respuesta del asistente. |
| H09 | El modelo valida revisión, estado, decisión y referencias cruzadas al leer y escribir. Pruebas de matriz, concurrencia y autorización implícita. |
| H10 | Se retiró el interruptor de desactivación del grafo persistente de PE7. PE6 conserva su constructor independiente. |
| H11 | Se calcula el riesgo desde StorageData y se bloquean discrepancias. Pruebas `test_risk` y `test_synthesis_rejects_forged_authorization`. |
| H12 | El worker reclama por versión las tareas huérfanas y consulta el grafo durable. Prueba `test_recover_boundaries`. |
| H13 | El presupuesto de recursión añade un paso cuando existe revisión. Prueba de historial con tres delegaciones y mitigación. |
| H14 | La matriz usa revisiones y decisiones válidas. Los escenarios críticos anteriores verifican la pausa y la aprobación previa al resultado. |

## Evidencias por criterio

| Nº | Criterio | Comprobación |
|---|---|---|
| 1 | Línea base | 240 casos ejecutados antes de los cambios. Se distingue el resultado observado del cierre histórico. |
| 2 | Suite completa | Ver balance final. |
| 3 | Interrupción obligatoria | `test_risk` cubre seis límites. `test_history_recreation_and_isolation` incluye mitigación y ausencia de evidencia suficiente. |
| 4 | Pausa antes de síntesis | `test_recover_boundaries` cuenta entradas al inicio de síntesis. Cero para las tres pausas iniciales. |
| 5 | Checkpoint durable | `test_real_flow_restart_and_races` compara cuatro pausas persistidas después de recrear Redis. |
| 6 | Espera por API | GET muestra ocho días hasta el agotamiento para 120 GB, 15 GB/día y ventana de diez días. Resultado nulo. |
| 7 | Aprobación autenticada | POST con booleano verdadero devuelve 202 y termina con un mensaje de respuesta. |
| 8 | Rechazo autenticado | POST con booleano falso devuelve 200. La tarea queda rechazada. |
| 9 | Mismo hilo y checkpoint | Se comprueban las referencias persistidas, el hilo final y la continuidad del historial. |
| 10 | Duplicados | Carreras aprobación/rechazo y aprobación/aprobación. Una decisión aceptada y un conflicto por par. |
| 11 | Reanudación no autorizada | Pruebas con credencial inválida, tarea ausente, identificadores alterados y trabajo inicial enviado tras aprobar. |
| 12 | Rechazo sin síntesis | El checkpoint cerrado carece de nodos pendientes, interrupciones y mensajes AIMessage. |
| 13 | Reinicios | Worker en proceso independiente, recreación de Redis conservando AOF, nueva instancia de API y salida abrupta de un proceso tras revisión. |
| 14 | Responsabilidades | El historial queda en el saver. La API no invoca el grafo. ARQ entrega trabajos y el repositorio protege la versión. |
| 15 | Compatibilidad | Suite anterior, incluida la ejecución de cinco casos seguros en paralelo con resultados de 125 a 129 GB. |
| 16 | Casos críticos sin autorización | Validación determinista, interrupción, control al entrar en síntesis y restricción de DONE. Pruebas de estado, historial y barrera de síntesis. |

## Balance final del 16 de diciembre de 2026

Los 16 criterios se verificaron dentro del alcance de PE7. La suite final aprobó 251 de 251 pruebas en 182,18 segundos, incluidas las 240 anteriores con las adaptaciones de contrato indicadas y 11 nuevas. Pasaron además 55 subpruebas. El XML temporal de pytest registró 306 entradas con cero omisiones, errores y fallos. Las tres advertencias corresponden a langchain-community y dos usos internos de close en ARQ.

| Grupo | Casos aprobados |
|---|---:|
| API anterior | 17 |
| Persistencia de tareas | 24 |
| Checkpoints Redis | 10 |
| Worker | 6 |
| Nuevas pruebas HITL | 11 |
| Resto de la suite, incluidas subpruebas | 238 |
| Total del XML | 306 |

Durante la implementación se corrigieron tres problemas de pruebas introducidos por los cambios de contrato y recuperación. La matriz preparaba una revisión para una transición inválida, el contrato OpenAPI esperaba las rutas anteriores y la prueba de recuperación omitía el incremento de versión al adquirir una tarea huérfana. También se corrigió una regresión de cancelación al detectar la capacidad de recuperar ejecuciones en el tipo del ejecutor. Los cuatro casos pasaron en la ejecución final.

### Archivos y Git

- Creados en esta etapa: `tests/test_hitl.py` y `PE7-HITL.md`.
- Modificados en `src/nexo_api/`: `api/tasks.py`, `graph.py`, `hitl.py`, `main.py`, `schemas/tasks.py`, `services/repository.py`, `services/runtime.py`, `services/task_service.py` y `worker.py`.
- Modificados en `src/nexo_research/`: `graph.py` y `state.py`.
- Adaptados en `tests/`: `test_api_tasks.py`, `test_redis_checkpoints.py`, `test_task_persistence.py` y `test_worker.py`.

La rama sigue en `main`, commit `3dc38d7`. Git muestra cinco archivos modificados y 28 sin seguimiento, incluidos los cambios que ya estaban en el directorio al iniciar. Se conservaron los cambios locales de dependencias, configuración e infraestructura. Sin cambios preparados, commits ni push. La comprobación `git diff --check` terminó sin errores.

## Límites

La pérdida de encolado se reproduce dejando la cola indisponible después de persistir la decisión y reiniciando el servicio con ARQ. La interrupción de proceso durante la reanudación sí es abrupta. La recuperación de un resultado ya persistido comprueba que no cambia el checkpoint final. Las pruebas no demuestran tolerancia a la pérdida del volumen ni a modificaciones maliciosas del propio servidor Redis. Los registros históricos críticos sin una decisión verificable no se publican como resultados válidos con el nuevo esquema. No se migraron ni eliminaron registros existentes.
