# 🏗️ Arquitectura de Ignite Autopilot

**En una frase:** Ignite Autopilot es un agente que trabaja en tu PC (archivos, Office, ERP, correo, apps) a través de
**herramientas MCP**, con un **nodo en la nube** que hace el trabajo pesado del flujo de pagos; cada acción queda
registrada y lo que cambia algo importante pide tu aprobación.

> Los diagramas son Mermaid: se ven en GitHub, en la vista previa de Markdown del editor y en https://mermaid.live.
> Fuente de verdad: el código en `app/` y los skills `.agents/skills/autopilot-core` y `autopilot-coding`.
> El flujo event-driven de pagos (Gmail → Blob → Event Grid → Function → Ignite API/Neon) se detalla en [payment-event-flow.md](payment-event-flow.md).

## Conciliación de pagos y diagrama de referencia

**December 16, 2026 update.** The [end-to-end review](payment-e2e-review.md) covers ingestion paths, approval, publication, notification failures, and remaining tests. The table below summarizes the earlier environment review.

Revisión del 14 de diciembre de 2026. Se compararon el código, la configuración del contenedor y los recursos de Azure. La preparación anticipada de SQL y los nuevos correos corresponden al código local pendiente de despliegue.

| Etapa | Comportamiento comprobado | Diferencia o límite |
|---|---|---|
| Entrada | API Management publica los prefijos `/ignite`, `/autopilot`, `/chat` y `/website`. | El diagrama usa `/api` y `/agent`. El contenedor también admite entrada externa. No se verificó que todo el tráfico pase por la puerta de enlace. |
| Correo | Autopilot filtra los mensajes, registra el SHA-256 y evita reprocesar documentos conocidos. La nube tiene habilitada la carga en Blob Storage. Event Grid tiene una suscripción activa a una Azure Function. | Autopilot orquesta la entrada de Gmail. La función procesa el evento del archivo. No se comprobó una entrega nueva de extremo a extremo. |
| Archivos manuales | El servidor de documentos acepta rutas y usa la caché o Ignite API. Las pruebas requieren extracciones en caché y una tabla de pagos explícita. | Estos archivos no recorren siempre la ruta de Blob y Event Grid. |
| Preparación de informes | Al comenzar un trabajo se abre y cierra una conexión autenticada a Azure SQL en paralelo con el procesamiento. El sondeo sin trabajo no inicia una conexión. | No se cambia la pausa automática. Si la conexión falla, dbt aún intenta publicar al final. |
| Procesamiento | Ignite API extrae los datos. Neon conserva la evidencia y dbt aplica las reglas de conciliación. | Las capas del dibujo son conceptuales. Las pruebas y la operación usan rutas distintas para registrar los resultados. |
| Revisión | Foundry asesora sobre casos pendientes y una muestra de coincidencias. Autopilot registra las decisiones sobre sugerencias operativas. | Una sugerencia aprobada no ejecuta una transacción. Las coincidencias automáticas pueden registrarse sin aprobación individual. No se verificó una etapa obligatoria en Ignite Chat. |
| Publicación | Después del informe Excel y del registro en Neon, dbt actualiza y verifica las tablas de Azure SQL de facturas, partidas y resultados. | Añadir Azure SQL al diagrama como destino de informes. Un resultado guardado puede seguir pendiente de publicación. Para reintentar una prueba se reutiliza su identificador. |
| Avisos | El historial conserva el detalle técnico. El correo distingue los pasos pendientes de la cantidad de facturas sin pago. | Un fallo de publicación no justifica repetir la conciliación. |
| Infraestructura | GitHub Actions despliega en Container Apps. Se observaron identidad administrada, Key Vault, Application Insights y Log Analytics. | No se verificaron aislamiento por empresa, cobertura de red privada, trazas completas ni métricas de costo y retorno por operación. |

Las rutas principales se encuentran en [documents_server.py](../app/mcp_servers/business/documents_server.py),
[reconciliation_mirror.py](../app/mcp_servers/business/reconciliation_mirror.py) y
[la función de ingesta](../functions/payment_ingestion/function_app.py).

## Responsabilidades por componente

| Componente | Responsabilidad |
|---|---|
| Ignite API | Extrae los campos y la evidencia de los documentos. |
| dbt | Aplica las reglas de negocio, calcula los resultados deterministas y publica las réplicas de Azure SQL. |
| Azure AI Foundry | Un agente por caso de uso interpreta los resultados de dbt y propone recomendaciones y próximos pasos al usuario. El usuario puede aprobar o rechazar una sugerencia con un motivo. |
| Neon | Almacena las extracciones, resultados, historial y decisiones, y aporta contexto de solo lectura para RAG. |
| Azure SQL | Almacena las réplicas verificadas de los resultados y las extracciones para su consulta y uso en reportes. |

## 🎨 Leyenda de colores (igual en todos los diagramas)

| Color | Significa | Ejemplos |
|---|---|---|
| 🟨 Amarillo | Personas y quien consume el resultado | Usuario, Ignite Chat |
| 🟦 Azul | Lo que corre en la PC del usuario | Ventana, motor local, servidores MCP locales |
| 🟪 Morado | Lo que corre en la nube (Azure) | Nodo en la nube, gateway MCP |
| 🟩 Verde | Familia Ignite (servicios propios) | Ignite API |
| 🟫 Turquesa | Datos y almacenamiento | Neon, SQL Server, Key Vault, archivos de configuración |
| 🟧 Naranja | Servicios externos | Gmail, modelos de IA, Microsoft Defender / ClamAV |
| 🟥 Rojo | Seguridad y decisiones | Token, aprobación, candado |

---

## 1. 🌐 Vista general: quién habla con quién

**Cómo leerlo:** cada caja es un componente; las flechas son llamadas. Lo azul vive en tu PC, lo morado en Azure,
lo turquesa son bases de datos, lo naranja son servicios de terceros.

```mermaid
flowchart LR
    user(["👤 Usuario"]):::persona

    subgraph PC["💻 PC del usuario (Windows)"]
        window["🪟 Ventana<br/>app/desktop + app/frontend"]:::local
        engine["🧠 Motor local<br/>FastAPI 127.0.0.1:8765"]:::local
        localmcp["🧰 Servidores MCP locales<br/>archivos · sistema · Office<br/>bases de datos · documentos<br/>correo · memoria · apps"]:::local
        erp[("🗄️ SQL Server<br/>ERP IgniteConciliacion")]:::datos
        defender["🛡️ Microsoft Defender"]:::externo
    end

    subgraph AZ["☁️ Azure"]
        apim["Azure API Management<br/>Suscripción por API"]:::seguridad
        cloud["☁️ Nodo en la nube<br/>Container App ignite-autopilot<br/>escala 0–1"]:::nube
        advisor["🤖 Foundry<br/>recomendaciones y siguientes pasos"]:::nube
        kv[("🔐 Key Vault")]:::seguridad
        igniteapi["📄 Ignite API<br/>extracción de documentos"]:::ignite
        foundry["🤖 Azure OpenAI"]:::externo
        azuresql[("🗄️ Azure SQL<br/>réplicas verificadas")]:::datos
    end

    subgraph EXT["🌍 Servicios externos"]
        neon[("🐘 Neon Postgres<br/>autopilot · ignite_flow · ignite")]:::datos
        gmail["📧 Gmail"]:::externo
        llms["🤖 Anthropic · Gemini<br/>xAI · DeepSeek"]:::externo
    end

    chat(["💬 Ignite Chat"]):::persona

    user --> window
    window -- "puente Python + token" --> engine
    engine -- "stdio" --> localmcp
    engine -- "MCP por HTTP + token" --> apim
    apim -- "/autopilot/mcp/documents y /autopilot/mcp/agent" --> cloud
    apim -- "/ignite/api/v1" --> igniteapi
    engine --> llms & foundry
    engine -- "secretos" --> kv
    localmcp --> erp & defender & neon & gmail & apim & advisor & azuresql
    cloud --> gmail & apim & neon & advisor & azuresql
    cloud -- "Key Vault refs" --> kv
    igniteapi --> neon
    chat -- "solo lectura" --> neon

    classDef persona fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    classDef local fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef nube fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef ignite fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef datos fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef externo fill:#FBE9E7,stroke:#F4511E,stroke-width:2px,color:#BF360C
    classDef seguridad fill:#FFEBEE,stroke:#E53935,stroke-width:2px,color:#B71C1C
    style PC fill:#F5FAFF,stroke:#1E88E5,stroke-width:2px
    style AZ fill:#F7F4FC,stroke:#5E35B1,stroke-width:2px
    style EXT fill:#FFF8F5,stroke:#F4511E,stroke-width:2px
```

El escritorio usa `https://ignite-autopilot-apim.azure-api.net/autopilot/mcp/documents`.
Los agentes pueden usar `/autopilot/mcp/agent`. Ambas rutas aceptan POST y requieren el token
del motor y la suscripción de Autopilot. Para la extracción y la consulta de trabajos se utiliza
`/ignite/api/v1` con una suscripción distinta y la clave de Ignite API. Las claves se resuelven desde
Key Vault. Los clientes existentes de Chat conservan el prefijo `/chat`.

Las rutas MCP se verificaron en la puerta de enlace. Para activar el cambio en los clientes
desplegados hay que actualizar el escritorio, la imagen del contenedor y la Function con sus referencias
a Key Vault. La entrada directa a los servicios permanece disponible para clientes anteriores.
El escritorio manda a dbt el cruce y a Foundry solo la
recomendación. Azure SQL recibe la réplica verificada.

---

## 2. 🧱 Estructura del código (`app/`)

**Cómo leerlo:** de arriba hacia abajo va de lo que ve el usuario a lo más básico. Una flecha "A → B" significa
"A usa a B". Nada de abajo depende de lo de arriba.

```mermaid
flowchart TB
    subgraph UI["🪟 Lo que ve el usuario"]
        frontend["🎨 frontend/<br/>index.html · css · js"]:::ui
        desktop["🖥️ desktop/<br/>launcher.py · autopilot.py (exe)"]:::ui
    end
    subgraph ENG["🧠 Motor"]
        server["🚪 server/main.py<br/>REST /api/* · MCP /mcp/agent · /mcp/<connector>"]:::motor
        processors["🤖 processors/<br/>agent · brains (5 proveedores)"]:::motor
        integrations["⏰ integrations/<br/>watchers · horarios · notifier"]:::motor
        tools["🔌 tools/<br/>mcp_host · mcp_gateway<br/>memory · guardrails"]:::motor
        voice["🎙️ voice/"]:::motor
    end
    subgraph MCP["🧰 mcp_servers/ (cada uno es un proceso)"]
        mcpcore["core/<br/>workspace · system · email · memory"]:::mcp
        mcpbiz["business/<br/>documents · office · databases<br/>flow_store · payment_inbox · reconciliation"]:::mcp
        mcpapps["apps/ · media/<br/>steam · whatsapp · zoom · spotify · apple_music"]:::mcp
        shared["shared/<br/>common · secure_store"]:::mcp
    end
    subgraph BASE["🧩 Base"]
        core["⚙️ backend/core/<br/>settings · module_config · paths · i18n<br/>policy · runs · activity · setup_check"]:::base
        config[("📁 config/<br/>autopilot.env · modules.json · i18n.json<br/>prompts · sql · templates · reports<br/>mcp_servers*.json")]:::datos
    end
    dbt[("📊 dbt_objects/<br/>casos de negocio como código")]:::datos

    frontend -. "puente pywebview" .-> desktop
    desktop --> server
    server --> processors & integrations & tools & voice
    processors --> tools
    integrations --> tools
    tools -- "stdio / HTTP" --> MCP
    mcpcore & mcpbiz & mcpapps --> shared
    ENG --> core
    shared --> core
    core --> config

    classDef ui fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    classDef motor fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef mcp fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef base fill:#ECEFF1,stroke:#546E7A,stroke-width:2px,color:#263238
    classDef datos fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    style UI fill:#FFFDF5,stroke:#F9A825
    style ENG fill:#F5FAFF,stroke:#1E88E5
    style MCP fill:#F7F4FC,stroke:#5E35B1
    style BASE fill:#F7F9FA,stroke:#546E7A
```

| Capa | Depende de | Nunca depende de |
|---|---|---|
| `backend/core` | `config/` (vía `paths`, `settings`, `module_config`) | servidores MCP, `server` |
| `backend/processors`, `tools`, `integrations`, `voice` | `core` | `server`, `desktop` |
| `server` | `backend` | `desktop` |
| `mcp_servers/*` | `shared`, `backend/core` | `server`, otros servidores (salvo `business` entre sí) |
| `desktop` | `backend/core` (arranca el motor) | `mcp_servers` |

---

## 3. 💬 Una tarea de principio a fin

**Cómo leerlo:** el tiempo corre hacia abajo. Las franjas de color marcan las etapas: 🟦 preparar, 🟥 aprobar,
🟪 ejecutar, 🟩 informar.

```mermaid
sequenceDiagram
    autonumber
    box rgb(255,248,225) Persona
        actor U as 👤 Usuario
    end
    box rgb(227,242,253) PC del usuario
        participant W as 🪟 Ventana
        participant S as 🚪 Motor
        participant A as 🤖 Agente
        participant H as 🔌 MCPHost
        participant M as 🧰 Servidor MCP
    end
    box rgb(251,233,231) Externo
        participant B as 🧠 Modelo de IA
    end

    U->>W: Escribe o dicta un pedido
    W->>S: POST /api/runs (token del motor)
    rect rgb(227,242,253)
        Note over S,A: 🟦 Preparar
        S->>A: ejecutar tarea
        A->>A: recuerdos de Neon + prompt (config/prompts)
    end
    loop hasta tener la respuesta final
        A->>B: historial + herramientas disponibles
        B-->>A: texto o pedido de herramienta + "plain_summary"
        rect rgb(255,235,238)
            Note over W,A: 🟥 Aprobar (solo si la acción cambia algo o sale de la PC)
            A-->>W: tarjeta en lenguaje simple
            U->>W: ✅ Aprobar / ❌ Denegar
        end
        rect rgb(237,231,246)
            Note over A,M: 🟪 Ejecutar
            A->>H: llamar herramienta
            H->>M: tools/call
            M-->>H: resultado
            H-->>A: texto del resultado
        end
    end
    rect rgb(232,245,233)
        Note over W,A: 🟩 Informar
        A-->>W: respuesta en el chat
        A->>A: registro de actividad + correo según la política
    end
```

### 🟥 ¿Cuándo pide aprobación?

```mermaid
flowchart TD
    start(["🤖 El agente quiere usar una herramienta"]):::inicio
    q1{"¿Solo lee?"}:::decision
    q2{"¿Cambia algo<br/>reversible en tu PC?"}:::decision
    q3{"¿Está activo<br/>'Aprobar por mí'?"}:::decision
    pay{"¿Implica pagar?"}:::decision
    auto["✅ Corre solo<br/>(queda registrado)"]:::ok
    ask["🟥 Tarjeta de aprobación<br/>en lenguaje simple"]:::seguridad
    never["⛔ Nunca automático:<br/>solo abre la página"]:::seguridad

    start --> pay
    pay -- "sí" --> never
    pay -- "no" --> q1
    q1 -- "sí" --> auto
    q1 -- "no" --> q2
    q2 -- "sí" --> auto
    q2 -- "no: destructivo o externo" --> q3
    q3 -- "sí" --> auto
    q3 -- "no" --> ask

    classDef inicio fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef decision fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    classDef ok fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef seguridad fill:#FFEBEE,stroke:#E53935,stroke-width:2px,color:#B71C1C
```

---

## 4. 💳 Flujo de pagos: por horario y a pedido

**Cómo leerlo:** a las horas programadas (o cuando le pides "concilia ahora") la PC despierta la nube, la nube lee el
correo y extrae los documentos, y después la PC concilia contra tu ERP. 🟪 es la nube, 🟦 la PC, 🟫 los datos.

```mermaid
sequenceDiagram
    autonumber
    box rgb(227,242,253) User PC
        participant WM as ⏰ Scheduler
        participant DL as 📊 Desktop reconciliation
        participant ERP as 🗄️ ERP SQL Server
    end
    box rgb(237,231,246) Azure cloud
        participant D as ☁️ Payment workflow
        participant FY as 🤖 Foundry
    end
    box rgb(251,233,231) External services
        participant GM as 📧 Gmail
        participant AV as 🛡️ ClamAV
        participant IA as 📄 Ignite API
    end
    box rgb(224,242,241) Data
        participant N as 🐘 Neon ignite_flow
        participant AZ as 🗄️ Azure SQL
    end
    actor Owner as Owner

    Note over WM: 03:00 · 08:00 · 12:00 · 16:00 · 19:00 · 00:00<br/>or "reconcile now"
    rect rgb(237,231,246)
        Note over WM,D: 🟪 1 · Cloud ingestion
        WM->>D: Process email and wake the cloud node if needed
        D->>N: 🔒 Acquire the lease and read the mailbox checkpoint
        D->>GM: Fetch new messages
        D->>D: Skip spam, messages without attachments, and unrelated email
        D->>AV: Scan attachments
        D->>IA: Extract invoices and payment receipts
        D->>N: Save batches, documents, and extracted data
        D-->>WM: Return the summary
    end
    rect rgb(227,242,253)
        Note over WM,ERP: 🟦 2 · Desktop reconciliation
        WM->>DL: Start reconciliation
        DL->>N: Retrieve extracted documents
        DL->>ERP: Read invoices and outgoing payments from ERP reporting views
        DL->>DL: Run dbt matching rules
        opt Cases selected for advisory review
            DL->>FY: Send dbt results and limited Neon history
            FY-->>DL: Return recommendations
        end
        DL->>N: Save the pending proposal and draft reference
        DL-->>WM: Return the proposal for owner review
        Owner->>DL: Submit a decision on the saved proposal
        opt First approval
            DL->>N: Record the first vote and rotate the decision token
            DL-->>Owner: Await confirmation without releasing Excel
        end
        alt A different person at the same level confirms
            DL->>N: Verify evidence and record results and decision
            DL-->>Owner: Release the Excel workbook
            DL->>AZ: Request publication through dbt
            AZ-->>DL: Confirm publication or report a pending update
        else Owner rejects
            DL->>N: Record rejection without releasing Excel or publishing results
        end
    end
    Note over WM,N: Reviewing a Foundry recommendation is independent of approving the proposal.
```

Si la PC estuvo apagada a una hora programada, la corrida se hace una sola vez al prenderla. Cada paso se reintenta
hasta 3 veces (por ejemplo, mientras la nube despierta). El detalle de Blob, Event Grid y la Function está en
[payment-event-flow.md](payment-event-flow.md): el archivo limpio se guarda por hash y los metadatos llevan el
documento de Neon.

### 📄 Ciclo de vida de un documento

**Cómo leerlo:** cada adjunto que llega pasa por estos estados (se guardan en `ignite_flow.documents.status`).

```mermaid
stateDiagram-v2
    direction LR
    [*] --> received: 📥 llega por correo,<br/>chat o carpeta
    received --> rejected: 🚫 spam · dañado · virus<br/>no es de pago
    received --> extracted: 📄 Ignite API / Gemini<br/>extrajo los datos
    received --> failed: ⚠️ la extracción falló
    extracted --> reconciled: ✅ coincidió con un pago
    extracted --> extracted: ⏳ pendiente o a revisar<br/>(se vuelve a cruzar en la próxima corrida)
    rejected --> [*]
    failed --> [*]
    reconciled --> [*]

    classDef ok fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef bad fill:#FFEBEE,stroke:#E53935,stroke-width:2px,color:#B71C1C
    classDef wip fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    class reconciled ok
    class rejected, failed bad
    class received, extracted wip
```

---

## 5. ⚙️ Dónde vive cada valor (configuración)

**Cómo leerlo:** a la izquierda, lo que viene con el producto; a la derecha, lo que cada PC puede ajustar sin reinstalar.
El código solo lee de aquí: no tiene valores fijos (lo verifican los tests).

```mermaid
flowchart LR
    subgraph VER["📦 Viene con el producto · app/config"]
        env["📝 autopilot.env<br/>modelos · URLs · horarios · banderas"]:::config
        modules["🧮 modules.json<br/>timeouts · límites · listas<br/>mapeos · estilos · puntajes"]:::config
        texts["📚 prompts · sql · templates<br/>reports · i18n.json"]:::config
        registry["🔌 mcp_servers.json<br/>(+ remote / cloud)"]:::config
    end
    subgraph PCC["💻 Ajustes de esta PC · carpeta de datos"]
        userenv["📝 .env del usuario"]:::local
        usermodules["🧮 modules.json<br/>(solo claves conocidas, mismo tipo)"]:::local
        userregistry["🔌 mcp_servers.json"]:::local
    end
    secrets[("🔐 Key Vault<br/>secretos")]:::seguridad
    cloudenv["☁️ Variables de entorno<br/>(nube)"]:::nube

    settings["⚙️ settings.py"]:::motor
    mc["⚙️ module_config.py"]:::motor
    host["🔌 MCPHost"]:::motor
    code(["🧩 Constantes documentadas<br/>debajo de los imports"]):::codigo

    env & userenv & cloudenv --> settings
    secrets -- "get_secret" --> settings
    modules & usermodules & texts --> mc
    registry & userregistry --> host
    settings & mc --> code

    classDef config fill:#E0F2F1,stroke:#00897B,stroke-width:2px,color:#004D40
    classDef local fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef seguridad fill:#FFEBEE,stroke:#E53935,stroke-width:2px,color:#B71C1C
    classDef nube fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
    classDef motor fill:#ECEFF1,stroke:#546E7A,stroke-width:2px,color:#263238
    classDef codigo fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    style VER fill:#F2FBFA,stroke:#00897B,stroke-width:2px
    style PCC fill:#F5FAFF,stroke:#1E88E5,stroke-width:2px
```

En el código solo quedan los nombres de variables de entorno y los invariantes documentados (protocolos, contratos de
datos, listas de seguridad, hechos del sistema operativo).

---

## 6. 🚀 Del código a producción

**Cómo leerlo:** todo se trabaja en `Develop`; un PR a `main` publica la nube. El instalador se publica desde `Develop`.

```mermaid
flowchart LR
    dev["🌿 Develop"]:::rama
    checks{{"✅ CI<br/>ruff · pytest · contenedor"}}:::ok
    installer["📦 installer-latest<br/>IgniteAutopilot_Setup.exe"]:::local
    main["🌳 main"]:::rama
    aca["☁️ Azure Container Apps<br/>ignite-autopilot · 0–1"]:::nube
    run["☁️ Google Cloud Run<br/>ignite-autopilot · sin vigilantes"]:::nube
    pc["💻 PC del usuario"]:::local

    dev --> checks
    dev -- "PyInstaller + Inno Setup" --> installer --> pc
    dev -- "PR" --> main
    main -- "deploy-aca.yml" --> aca
    main -- "deploy-cloudrun.yml" --> run

    classDef rama fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    classDef ok fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef local fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef nube fill:#EDE7F6,stroke:#5E35B1,stroke-width:2px,color:#311B92
```

Más detalle: `README.md`, `.github/CI.md` y el modelo de datos de dbt en [`docs/dbt`](dbt/README.md).
