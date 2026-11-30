# Gmail payment event flow

```mermaid
flowchart LR
    gmail["Gmail: messages + attachments"] --> validation["Autopilot validation<br/>sender, file type, antivirus, SHA-256"]
    validation -->|clean| blob[("Private Blob Storage<br/>raw-documents")]
    validation -->|rejected / duplicate| neon[("Neon · ignite_flow<br/>message + document metadata")]
    blob --> grid["Event Grid<br/>BlobCreated"]
    grid -->|delivery retries| function["Azure Function<br/>Flex Consumption · 2 GB"]
    grid -->|exhausted deliveries| dlq[("Event Grid dead-letter container")]
    function -->|recover stale lease/event| function
    function --> ignite["Ignite API extraction"]
    ignite --> neon
    function -->|service, event, attempt metadata| neon
    neon --> dbt["dbt reconciliation"]
    dbt --> foundry["Foundry review agent<br/>suggestions only; approval required"]
    foundry --> chat["Ignite Chat<br/>human review"]
    chat -->|approved reconciliation| neon

    classDef source fill:#FFF8E1,stroke:#F9A825,color:#5D4037
    classDef compute fill:#E3F2FD,stroke:#1E88E5,color:#0D47A1
    classDef cloud fill:#EDE7F6,stroke:#5E35B1,color:#311B92
    classDef data fill:#E0F2F1,stroke:#00897B,color:#004D40
    classDef review fill:#FFEBEE,stroke:#E53935,color:#7F1D1D
    class gmail,chat source
    class validation,ignite compute
    class grid,function,dbt,foundry cloud
    class blob,neon,dlq data
```

The repository changes implement the Gmail-to-Blob-to-Event-Grid-to-Function path and record its operational metadata
in Neon. The Foundry review-agent contract is designed in [foundry-reconciliation-agent.md](foundry-reconciliation-agent.md),
but its live call is not connected: automatic review blocked sending extracted financial fields and candidate evidence
to a Foundry destination that has not been explicitly approved. The existing deterministic reconciliation remains the
source of truth until that destination and payload are approved.
