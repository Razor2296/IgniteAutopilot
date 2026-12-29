# 🏗️ Ignite Autopilot architecture

Ignite Autopilot uses **MCP tools** to work with files, Office, ERP data, email and applications on your PC. A cloud node handles intensive processing. Autopilot records each action and asks for approval before significant changes.

> View the Mermaid diagrams on GitHub, in your editor's Markdown preview or at https://mermaid.live.
> The references for this guide are the code in `app/` and the `autopilot-core` and `autopilot-coding` skills in `.agents/skills/`.
> See the [payment architecture](../use_cases/conciliacion_pagos/payment-architecture.md) and [event flow](../use_cases/conciliacion_pagos/payment-event-flow.md) for the Gmail → Blob → Event Grid → Function → Ignite API/Neon path.

## 🎨 Color legend

| Color | Meaning | Examples |
|---|---|---|
| 🟨 Yellow | People and result consumers | User, Ignite Chat |
| 🟦 Blue | Components on the user's PC | Window, local engine, local MCP servers |
| 🟪 Purple | Azure cloud components | Cloud node, MCP gateway |
| 🟩 Green | Ignite services | Ignite API |
| 🟫 Turquoise | Data and storage | Neon, SQL Server, Key Vault, configuration files |
| 🟧 Orange | External services | Gmail, AI models, Microsoft Defender / ClamAV |
| 🟥 Red | Security and decisions | Token, approval, lock |

---

## 1. 🌐 System overview

Boxes represent components and arrows represent calls. Blue shows the PC, purple shows Azure, turquoise shows databases and orange shows third-party services.

```mermaid
flowchart LR
    user(["👤 User"]):::persona

    subgraph PC["💻 User PC (Windows)"]
        window["🪟 Window<br/>app/desktop + app/frontend"]:::local
        engine["🧠 Local engine<br/>FastAPI 127.0.0.1:8765"]:::local
        localmcp["🧰 Local MCP servers<br/>files · system · Office<br/>databases · documents<br/>email · memory · apps"]:::local
        erp[("🗄️ SQL Server<br/>ERP IgniteConciliacion")]:::datos
        defender["🛡️ Microsoft Defender"]:::externo
    end

    subgraph AZ["☁️ Azure"]
        apim["Azure API Management<br/>Subscription per API"]:::seguridad
        cloud["☁️ Cloud node<br/>Container App ignite-autopilot<br/>scales from 0 to 1"]:::nube
        advisor["🤖 Foundry<br/>recommendations and next steps"]:::nube
        kv[("🔐 Key Vault")]:::seguridad
        igniteapi["📄 Ignite API<br/>document extraction"]:::ignite
        foundry["🤖 Azure OpenAI"]:::externo
        azuresql[("🗄️ Azure SQL<br/>verified replicas")]:::datos
    end

    subgraph EXT["🌍 External services"]
        neon[("🐘 Neon Postgres<br/>autopilot · ignite_flow · ignite")]:::datos
        gmail["📧 Gmail"]:::externo
        llms["🤖 Anthropic · Gemini<br/>xAI · DeepSeek"]:::externo
    end

    chat(["💬 Ignite Chat"]):::persona

    user --> window
    window -- "Python bridge + token" --> engine
    engine -- "stdio" --> localmcp
    engine -- "MCP over HTTP + token" --> apim
    apim -- "/autopilot/mcp/documents and /autopilot/mcp/agent" --> cloud
    apim -- "/ignite/api/v1" --> igniteapi
    engine --> llms & foundry
    engine -- "secrets" --> kv
    localmcp --> erp & defender & neon & gmail & apim & advisor & azuresql
    cloud --> gmail & apim & neon & advisor & azuresql
    cloud -- "Key Vault refs" --> kv
    igniteapi --> neon
    chat -- "read-only" --> neon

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

The desktop uses `https://ignite-autopilot-apim.azure-api.net/autopilot/mcp/documents`. Agents can use `/autopilot/mcp/agent`. Both routes accept POST and require the engine token and Autopilot subscription. Extraction and job queries use `/ignite/api/v1` with a separate subscription and the Ignite API key. Key Vault supplies the keys. Existing Chat clients retain the `/chat` prefix.

The review verified the MCP routes at the gateway. To activate the change for deployed clients, update the desktop, container image and Function with their Key Vault references. Direct service access remains available for older clients. The desktop sends matching work to dbt and requests advice from Foundry. Azure SQL receives the verified replica.

---

## 2. 🧱 Code layout (`app/`)

Read from the user interface down to the foundations. An arrow from A to B means A uses B. Lower layers do not depend on the layers above them.

```mermaid
flowchart TB
    subgraph UI["🪟 User interface"]
        frontend["🎨 frontend/<br/>index.html · css · js"]:::ui
        desktop["🖥️ desktop/<br/>launcher.py · autopilot.py (exe)"]:::ui
    end
    subgraph ENG["🧠 Engine"]
        server["🚪 server/main.py<br/>REST /api/* · MCP /mcp/agent · /mcp/<connector>"]:::motor
        processors["🤖 processors/<br/>agent · brains · runs<br/>attachments · voice"]:::motor
        integrations["⏰ integrations/<br/>watchers · scheduler · activity<br/>notifier · ignite_rows"]:::motor
        tools["🔌 tools/<br/>mcp_host · mcp_gateway · mcp_uploads<br/>memory · guardrails"]:::motor
        processes["📋 processes/<br/>contracts · registry<br/>conciliacion_pagos/<br/>handler · schemas · settings · email · gateway"]:::motor
    end
    subgraph MCP["🧰 mcp_servers/ (one process per server)"]
        mcpcore["core/<br/>workspace · system · email · memory"]:::mcp
        mcpbiz["business/<br/>documents · office · databases<br/>flow_store · payment_inbox · reconciliation"]:::mcp
        mcpapps["apps/ · media/<br/>steam · whatsapp · zoom · spotify · apple_music"]:::mcp
        shared["shared/<br/>common · secure_store"]:::mcp
    end
    subgraph BASE["🧩 Base"]
        core["⚙️ backend/core/<br/>settings · module_config · runtime · i18n<br/>policy · schemas · setup_check"]:::base
        config[("📁 config/<br/>autopilot.env · modules.json · i18n.json<br/>prompts · sql · templates · reports<br/>mcp_servers*.json")]:::datos
    end
    dbt[("📊 dbt_objects/<br/>business cases as code")]:::datos

    frontend -. "pywebview bridge" .-> desktop
    desktop --> server
    server --> processors & integrations & tools & processes
    processors --> integrations & processes & tools
    integrations --> processes & tools
    tools --> processes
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

| Layer | Depends on | Never depends on |
|---|---|---|
| `backend/core` | `config/` (via `runtime`, `settings`, `module_config`) | MCP servers, `server` |
| `backend/processors` | `core`, `tools`, `integrations`, `processes` | `server`, `desktop` |
| `backend/integrations` | `core`, `tools`, `processes` | `server`, `desktop` |
| `backend/processes` | `core` and the injected MCP host | `server`, `desktop`, dbt execution |
| `backend/tools` | `core`, `processors/attachments` for MCP uploads and the process registry for events | `server`, `desktop` |
| `server` | `backend` | `desktop` |
| `mcp_servers/*` | `shared`, `backend/core` and case settings | `server`, other servers (except calls within `business`) |
| `desktop` | `backend/core` (starts the engine) | `mcp_servers` |

---

## 3. 💬 A task from start to finish

Time runs down the page. Colored bands identify the stages — 🟦 preparation, 🟥 approval, 🟪 execution and 🟩 reporting.

```mermaid
sequenceDiagram
    autonumber
    box rgb(255,248,225) Person
        actor U as 👤 User
    end
    box rgb(227,242,253) User PC
        participant W as 🪟 Window
        participant S as 🚪 Engine
        participant A as 🤖 Agent
        participant H as 🔌 MCPHost
        participant M as 🧰 MCP server
    end
    box rgb(251,233,231) External
        participant B as 🧠 AI model
    end

    U->>W: Type or dictate a request
    W->>S: POST /api/runs (engine token)
    rect rgb(227,242,253)
        Note over S,A: 🟦 Prepare
        S->>A: Run the task
        A->>A: Neon memories + prompt (config/prompts)
    end
    loop Until the final answer
        A->>B: History + available tools
        B-->>A: Text or tool request + "plain_summary"
        rect rgb(255,235,238)
            Note over W,A: 🟥 Approve when required for changes or external actions
            A-->>W: Plain-language approval card
            U->>W: ✅ Approve / ❌ Deny
        end
        rect rgb(237,231,246)
            Note over A,M: 🟪 Execute
            A->>H: Call tool
            H->>M: tools/call
            M-->>H: Result
            H-->>A: Result text
        end
    end
    rect rgb(232,245,233)
        Note over W,A: 🟩 Report
        A-->>W: Chat response
        A->>A: Activity log + email according to policy
    end
```

### 🟥 When does Autopilot request approval?

```mermaid
flowchart TD
    start(["🤖 The agent requests a tool"]):::inicio
    q1{"Read-only?"}:::decision
    q2{"Reversible change<br/>on your PC?"}:::decision
    q3{"Is 'Approve for me'<br/>enabled?"}:::decision
    pay{"Does it involve payment?"}:::decision
    auto["✅ Run automatically<br/>and log the action"]:::ok
    ask["🟥 Plain-language<br/>approval card"]:::seguridad
    never["⛔ Never pay automatically<br/>Only open the page"]:::seguridad

    start --> pay
    pay -- "yes" --> never
    pay -- "no" --> q1
    q1 -- "yes" --> auto
    q1 -- "no" --> q2
    q2 -- "yes" --> auto
    q2 -- "no, destructive or external" --> q3
    q3 -- "yes" --> auto
    q3 -- "no" --> ask

    classDef inicio fill:#E3F2FD,stroke:#1E88E5,stroke-width:2px,color:#0D47A1
    classDef decision fill:#FFF8E1,stroke:#F9A825,stroke-width:2px,color:#5D4037
    classDef ok fill:#E8F5E9,stroke:#43A047,stroke-width:2px,color:#1B5E20
    classDef seguridad fill:#FFEBEE,stroke:#E53935,stroke-width:2px,color:#B71C1C
```

---

## 4. ⚙️ Configuration sources

The left side shows bundled settings. The right side shows what each PC can change without reinstalling. Tests check that configurable values come from these sources.

```mermaid
flowchart LR
    subgraph VER["📦 Bundled configuration · app/config"]
        env["📝 autopilot.env<br/>models · URLs · schedules · flags"]:::config
        modules["🧮 modules.json + use_cases/&lt;case&gt;/modules.json<br/>timeouts · limits · lists<br/>mappings · styles · scores"]:::config
        texts["📚 prompts · sql · templates<br/>reports · i18n.json"]:::config
        registry["🔌 mcp_servers.json<br/>(+ remote / cloud)"]:::config
    end
    subgraph PCC["💻 PC settings · data directory"]
        userenv["📝 User .env"]:::local
        usermodules["🧮 modules.json<br/>(known keys and matching types only)"]:::local
        userregistry["🔌 mcp_servers.json"]:::local
    end
    secrets[("🔐 Key Vault<br/>secrets")]:::seguridad
    cloudenv["☁️ Environment variables<br/>(cloud)"]:::nube

    settings["⚙️ settings.py"]:::motor
    mc["⚙️ module_config.py"]:::motor
    host["🔌 MCPHost"]:::motor
    code(["🧩 Documented constants<br/>below imports"]):::codigo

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

Code retains environment variable names and documented invariants such as protocols, data contracts, security lists and operating system requirements.

---

## 5. 🚀 From code to production

Work on `Develop`. A pull request to `main` publishes the cloud deployment. The installer ships from `Develop`.

```mermaid
flowchart LR
    dev["🌿 Develop"]:::rama
    checks{{"✅ CI<br/>ruff · pytest · container"}}:::ok
    installer["📦 installer-latest<br/>IgniteAutopilot_Setup.exe"]:::local
    main["🌳 main"]:::rama
    aca["☁️ Azure Container Apps<br/>ignite-autopilot · 0–1"]:::nube
    run["☁️ Google Cloud Run<br/>ignite-autopilot · no watchers"]:::nube
    pc["💻 User PC"]:::local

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

See the [repository README](../../README.md), [CI guide](../../.github/CI.md) and [dbt data model](../dbt/README.md).
