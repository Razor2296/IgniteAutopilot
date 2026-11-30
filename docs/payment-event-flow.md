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
    neon --> reconcile["Autopilot deterministic reconciliation"]
    reconcile -->|review candidates only| foundry["Foundry reconciliation agent"]
    foundry -->|validated advisory| reconcile
    reconcile -->|run + advisory metadata| neon
    neon --> chat["Ignite Chat<br/>read-only human review"]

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

The repository implements the Gmail-to-Blob-to-Event-Grid-to-Function path and records operational metadata in Neon.
Autopilot sends only deterministic `review` candidates to the dedicated saved agent described in
[foundry-reconciliation-agent.md](foundry-reconciliation-agent.md). Its validated advisory and service metadata are
stored in Neon; Ignite Chat reads the result but does not write it. Deterministic reconciliation remains the source of
truth, and a human still decides whether to act on the recommendation.
