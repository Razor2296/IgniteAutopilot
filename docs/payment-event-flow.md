# Gmail payment event flow

```mermaid
flowchart LR
    gmail["Gmail: messages + attachments"] --> validation["Autopilot validation<br/>sender, file type, antivirus, SHA-256"]
    validation -->|clean| blob[("Private Blob Storage<br/>raw-documents<br/>path = hash")]
    validation -->|rejected / duplicate| neon[("Neon · ignite_flow<br/>operations, history, decisions")]
    blob --> grid["Event Grid<br/>BlobCreated"]
    grid -->|delivery retries| function["Azure Function<br/>Flex Consumption · 2 GB"]
    grid -->|exhausted deliveries| dlq[("Event Grid dead-letter container")]
    function -->|recover stale lease/event| function
    function --> ignite["Ignite API<br/>document extraction"]
    ignite --> neon
    function -->|service, event, attempt metadata| neon
    neon --> dbt["dbt<br/>matching evidence and business rules"]
    dbt --> neon
    dbt --> azure[("Azure SQL<br/>verified reporting replica")]
    dbt -->|dbt outcome and scoped history| foundry["Foundry<br/>recommendations and next steps"]
    foundry --> review["Autopilot<br/>approve or reject with a reason"]
    review -->|decision recorded once| neon
    neon --> chat["Ignite Chat<br/>read only"]
    apim["API Management<br/>external MCP entry"] --> autopilot["Autopilot MCP<br/>Container App"]

    classDef source fill:#FFF8E1,stroke:#F9A825,color:#5D4037
    classDef compute fill:#E3F2FD,stroke:#1E88E5,color:#0D47A1
    classDef cloud fill:#EDE7F6,stroke:#5E35B1,color:#311B92
    classDef data fill:#E0F2F1,stroke:#00897B,color:#004D40
    classDef review fill:#FFEBEE,stroke:#E53935,color:#7F1D1D
    class gmail,chat source
    class validation,ignite,dbt compute
    class grid,function,foundry,apim,autopilot cloud
    class blob,neon,azure,dlq data
    class review review
```

The repository implements the Gmail-to-Blob-to-Event-Grid-to-Function path and records operational metadata in Neon.
A clean attachment is stored at `{sha256[:2]}/{sha256}` in `raw-documents`. The blob metadata carries the Neon
document ID and the hash. API Management is the external door for MCP clients. The desktop registry in this
repository calls the Container App at `/mcp/documents` directly, and the Gmail intake path does not pass through
API Management.

dbt reads the Neon inputs, decides the match, and Autopilot publishes the verified replica to Azure SQL. Foundry
receives that dbt outcome and a scoped Neon history, then recommends a next step. The owner approves or rejects
that suggestion with a reason. Neon records the decision and timestamp once per case. The approval leaves the dbt
outcome unchanged and does not execute the suggestion. A later correction that must change the match goes back
through dbt as a rerun. Ignite Chat can read the recorded result and does not write the decision. The saved agent
contract is in [foundry-reconciliation-agent.md](foundry-reconciliation-agent.md).
