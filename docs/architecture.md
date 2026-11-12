# Arquitectura de Ignite Autopilot

Ignite Autopilot es el **agente** de la familia Ignite: una ventana de escritorio con un motor local que actúa en la PC del
usuario a través de servidores **MCP**, y un **nodo en la nube** que hace el trabajo pesado del flujo de pagos.
Todo lo que el agente puede hacer es una herramienta MCP; toda acción queda registrada y las que cambian algo pasan por la
política de aprobación.

> Diagramas en Mermaid (se ven en GitHub, en el editor con la vista previa de Markdown y en https://mermaid.live).
> Fuente de verdad: el código en `app/` y los skills `.agents/skills/autopilot-core` y `autopilot-coding`.

## 1. Vista general

```mermaid
flowchart LR
    user(["Usuario"])

    subgraph pc["PC del usuario (Windows)"]
        window["Ventana<br/>app/desktop + app/frontend"]
        engine["Motor local<br/>FastAPI 127.0.0.1:8765<br/>app/server + app/backend"]
        localmcp["Servidores MCP locales<br/>archivos, sistema, Office,<br/>bases de datos, documentos,<br/>correo, memoria, Steam, Spotify..."]
        erp[("SQL Server local<br/>ERP IgniteConciliacion")]
        defender["Microsoft Defender"]
    end

    subgraph azure["Azure"]
        cloud["Nodo en la nube<br/>Container App ignite-autopilot<br/>escala 0-1"]
        kv[("Key Vault<br/>kvigniteautopilot")]
        igniteapi["Ignite API<br/>extracción de documentos"]
        foundry["Azure OpenAI<br/>Foundry"]
    end

    subgraph saas["Servicios externos"]
        neon[("Neon Postgres<br/>autopilot · ignite_flow · ignite")]
        gmail["Gmail<br/>IMAP / SMTP"]
        llms["Anthropic · Gemini ·<br/>xAI · DeepSeek"]
    end

    chat["Ignite Chat<br/>servidor compartido"]

    user --> window
    window -- "puente Python<br/>token del motor" --> engine
    engine -- "stdio" --> localmcp
    engine -- "MCP por HTTP<br/>/mcp/documents + token" --> cloud
    engine --> llms
    engine --> foundry
    engine -- "secretos (az CLI)" --> kv
    localmcp --> erp
    localmcp --> defender
    localmcp --> neon
    localmcp --> gmail
    localmcp --> igniteapi
    cloud --> gmail
    cloud --> igniteapi
    cloud --> neon
    cloud -- "Key Vault refs" --> kv
    igniteapi --> neon
    chat -- "solo lectura" --> neon
```

## 2. Estructura del código

```mermaid
flowchart TB
    subgraph app["app/ (solo carpetas, sin módulos sueltos)"]
        direction TB
        desktop["desktop/<br/>launcher.py (ventana pywebview)<br/>autopilot.py (exe)"]
        frontend["frontend/<br/>index.html · css · js (i18n, app)"]
        server["server/main.py<br/>FastAPI · token · rutas /api/* · /mcp/*"]
        subgraph backend["backend/"]
            core["core/<br/>settings · module_config · paths · i18n<br/>policy · runs · activity · attachments<br/>setup_check · runtime · logging_setup"]
            processors["processors/<br/>agent (ciclo de herramientas)<br/>brains (Anthropic, OpenAI, Gemini, Grok, DeepSeek)"]
            tools["tools/<br/>mcp_host · mcp_gateway<br/>memory · guardrails"]
            integrations["integrations/<br/>watchers (vigilantes + horarios)<br/>notifier (correo)"]
            voice["voice/<br/>voice_processor"]
        end
        subgraph mcp["mcp_servers/"]
            mcpcore["core/<br/>workspace · system · email · memory"]
            mcpbiz["business/<br/>documents · office · databases<br/>flow_store · payment_inbox<br/>reconciliation · ignite_client · vision"]
            mcpapps["apps/ steam · whatsapp · zoom"]
            mcpmedia["media/ spotify · apple_music"]
            shared["shared/ common · secure_store"]
        end
        config["config/<br/>autopilot.env · modules.json · i18n.json<br/>prompts/ · sql/ · templates/ · reports/<br/>mcp_servers*.json"]
        dbt["dbt_objects/<br/>conciliación como código"]
        tests["tests/unit/&lt;capa&gt;"]
    end

    desktop --> server
    frontend -. "puente pywebview" .-> desktop
    server --> processors
    server --> tools
    server --> integrations
    server --> voice
    processors --> tools
    integrations --> tools
    tools -- "stdio / HTTP" --> mcp
    backend --> core
    mcp --> shared
    shared --> core
    core --> config
```

Capas y dependencias:

| Capa | Depende de | Nunca depende de |
|---|---|---|
| `backend/core` | `config/` (vía `paths`, `settings`, `module_config`) | servidores MCP, `server` |
| `backend/processors`, `tools`, `integrations`, `voice` | `core` | `server`, `desktop` |
| `server` | `backend` | `desktop` |
| `mcp_servers/*` | `shared`, `backend/core` | `server`, otros servidores (salvo `business` entre sí) |
| `desktop` | `backend/core` (arranca el motor) | `mcp_servers` |

## 3. Motor local: una tarea del usuario

```mermaid
sequenceDiagram
    autonumber
    actor U as Usuario
    participant W as Ventana
    participant S as server/main.py
    participant A as AgentRunner
    participant B as Brain (modelo)
    participant H as MCPHost
    participant M as Servidor MCP
    participant L as ActivityLog

    U->>W: mensaje (+ adjuntos, voz)
    W->>S: POST /api/runs (token del motor)
    S->>A: execute(run)
    A->>A: memoria Neon (recall) + prompt (config/prompts)
    loop hasta respuesta final (max_steps)
        A->>B: historial + herramientas
        B-->>A: texto y/o tool_use (+ plain_summary)
        alt herramienta que pide aprobación
            A-->>W: approval_required (frase simple, código en "Detalles técnicos")
            U->>W: Aprobar / Denegar
            W->>S: POST /approvals
        end
        A->>H: call(herramienta, argumentos sin plain_summary)
        H->>M: tools/call
        M-->>H: resultado
        H-->>A: texto
        A->>L: registro de la acción (correo según política)
    end
    A-->>W: eventos (respuesta, estado)
    A->>L: resumen de la tarea
```

Política de riesgo (`backend/core/policy.py`): lectura y escritura reversible corren solas; destructivo y externo esperan
aprobación salvo "Aprobar por mí". Pagar nunca es automático.

## 4. Flujo de pagos: horario y a pedido

```mermaid
sequenceDiagram
    autonumber
    participant WM as WatcherManager (PC)
    participant H as MCPHost (PC)
    participant G as Gateway /mcp/documents (nube)
    participant D as documents_server (nube)
    participant GM as Gmail
    participant AV as ClamAV
    participant IA as Ignite API
    participant N as Neon ignite_flow
    participant DL as documents_server (PC)
    participant ERP as SQL Server (ERP)

    Note over WM: 03:00 · 08:00 · 12:00 · 16:00 · 19:00 · 00:00<br/>(AUTOPILOT_RECONCILE_TIMES) o "concilia ahora"
    WM->>H: payments__process_payment_inbox
    H->>G: tools/call (despierta la nube si está en cero)
    G->>D: process_payment_inbox
    D->>N: candado flow_leases + cursor mailbox_state
    D->>GM: correos nuevos (IMAP)
    D->>AV: escaneo de adjuntos
    D->>IA: extracción (Gemini si falta un dato)
    D->>N: lotes, mensajes, documentos, extracciones
    D-->>WM: resumen de la pasada
    WM->>DL: documents__reconcile_flow
    DL->>N: documentos extraídos
    DL->>ERP: rpt.rpt_facturas_para_conciliar / rpt_movimientos_para_conciliar
    DL->>DL: puntaje fijo (modules.json → reconciliation)
    DL->>N: reconciliation_runs + reconciliation_matches
    DL-->>WM: resumen + Excel en la PC
```

Si la PC estuvo apagada a una hora programada, la corrida se hace una sola vez al prenderla. El nodo en la nube escala a
cero; el escritorio se conecta a él en segundo plano y reintenta mientras despierta.

## 5. Dónde vive cada valor (configuración)

```mermaid
flowchart LR
    subgraph versioned["app/config (versionado, va en el instalador y en la imagen)"]
        env["autopilot.env<br/>modelos, URLs, horarios, banderas"]
        modules["modules.json<br/>timeouts, límites, listas, mapeos,<br/>estilos, patrones, puntajes"]
        texts["prompts/*.md · sql/*.sql<br/>templates/*.html · reports/*.json · i18n.json"]
        registry["mcp_servers.json<br/>(+ .remote / .cloud)"]
    end
    subgraph machine["Por máquina (carpeta de datos)"]
        userenv[".env del usuario"]
        usermodules["modules.json<br/>(solo claves conocidas, mismo tipo)"]
        userregistry["mcp_servers.json"]
    end
    secrets[("Key Vault<br/>secretos")]

    env --> settings["backend/core/settings.py<br/>Settings"]
    userenv --> settings
    processenv["variables de entorno<br/>(nube)"] --> settings
    modules --> mc["backend/core/module_config.py<br/>module_value · config_text · config_json"]
    usermodules --> mc
    texts --> mc
    registry --> host["load_mcp_registry → MCPHost"]
    userregistry --> host
    secrets -- "get_secret (env, luego az CLI)" --> settings
    settings --> code["constantes documentadas<br/>debajo de los imports"]
    mc --> code
```

En el código solo quedan los nombres de variables de entorno y los invariantes documentados (protocolos, contratos de
datos, listas de seguridad, hechos del sistema operativo); los tests de política fallan con cualquier otro valor fijo.

## 6. Despliegue

```mermaid
flowchart LR
    dev["Rama Develop"] -- "PR" --> main["main"]
    dev -- "CI: ruff + pytest + smoke del contenedor" --> checks{{"Checks"}}
    dev -- "CI: PyInstaller + Inno Setup" --> installer["Release installer-latest<br/>IgniteAutopilot_Setup.exe"]
    main -- "deploy-aca.yml" --> aca["Azure Container Apps<br/>ignite-autopilot (0-1, 1 vCPU, 2 GiB)"]
    main -- "deploy-cloudrun.yml" --> run["Google Cloud Run<br/>ignite-autopilot (sin vigilantes)"]
    installer --> pc["PC del usuario<br/>%LOCALAPPDATA%\Programs\Ignite Autopilot"]
```

Más detalle: `README.md`, `.github/CI.md` y el modelo de datos de dbt en [`docs/dbt`](dbt/README.md).
