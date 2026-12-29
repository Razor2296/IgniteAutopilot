# Payment reconciliation architecture

See the [shared architecture and color legend](../../shared/architecture.md).

## Payment reconciliation and reference diagram

**December 16, 2026 update.** The [end-to-end review](payment-e2e-review.md) covers ingestion paths, approval, publication, notification failures, and remaining tests. The table below summarizes the earlier environment review.

**December 14, 2026 review.** The review compared the code, container configuration and Azure resources. SQL connection warm-up and the revised emails were local changes awaiting deployment.

| Stage | Verified behavior | Difference or limitation |
|---|---|---|
| Ingress | API Management publishes the prefixes `/ignite`, `/autopilot`, `/chat` and `/website`. | The diagram uses `/api` and `/agent`. The container also accepts external traffic. The review did not establish whether all traffic passes through the gateway. |
| Email | Autopilot filters messages, records SHA-256 hashes and skips known documents. Cloud uploads to Blob Storage are enabled. Event Grid has an active subscription to an Azure Function. | Autopilot coordinates Gmail intake. The function processes the file event. The review did not verify a fresh end-to-end delivery. |
| Manual files | The document server accepts paths and uses the cache or Ignite API. Tests require cached extractions and an explicit payment table. | These files can bypass Blob and Event Grid. |
| Report preparation | At job start, Autopilot opens and closes an authenticated Azure SQL connection in parallel with processing. Idle polls open no connection. | Auto-pause settings stay unchanged. If the connection fails, dbt still attempts publication at the end. |
| Processing | Ignite API extracts data. Neon retains evidence. dbt applies reconciliation rules. | The diagram shows conceptual layers. Tests and operations record results through different paths. |
| Review | Foundry advises on pending cases and a sample of matches. Autopilot records decisions on operational recommendations. | Approving advice executes no transaction. Automatic matches can be recorded without individual approval. The review did not establish a mandatory Ignite Chat step. |
| Publication | After Excel generation and Neon recording, dbt updates and verifies Azure SQL invoice, line and result tables. | Add Azure SQL as a reporting destination in the reference diagram. A saved result may still await publication. Reuse the existing ID when retrying a test. |
| Notifications | History retains technical details. Email distinguishes pending steps from the number of unpaid invoices. | A publication failure does not warrant rerunning reconciliation. |
| Infrastructure | GitHub Actions deploys to Container Apps. The review identified managed identity, Key Vault, Application Insights and Log Analytics. | Tenant isolation, private network coverage, complete traces and per-operation cost and return metrics remain unverified. |

See [documents_server.py](../../../app/mcp_servers/business/documents_server.py), [reconciliation_mirror.py](../../../app/mcp_servers/business/conciliacion_pagos/reconciliation_mirror.py) and the [ingestion function](../../../functions/payment_ingestion/function_app.py) for the main paths.

## Component responsibilities

| Component | Responsibility |
|---|---|
| Ignite API | Extracts document fields and supporting evidence. |
| dbt | Applies business rules, calculates deterministic results and publishes Azure SQL replicas. |
| Azure AI Foundry | One agent per use case interprets dbt results and recommends next steps. Users can approve or reject a recommendation with a reason. |
| Neon | Stores extractions, results, history and decisions and supplies read-only RAG context. |
| Azure SQL | Stores verified replicas of results and extractions for queries and reports. |

## Scheduled and on-demand payment flow

At the scheduled times or when you ask to reconcile now, the PC wakes the cloud node. The cloud node reads email and extracts documents. The PC then matches them against your ERP. 🟪 indicates cloud processing, 🟦 the PC and 🟫 data.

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

If the PC was off at a scheduled time, the run catches up once at startup. Each step allows up to three attempts, for example while the cloud node wakes. The [payment event flow](payment-event-flow.md) describes Blob Storage, Event Grid and the Function. The clean file is stored by hash, and the metadata identifies its Neon document.

### 📄 Document lifecycle

Each incoming attachment passes through these states, stored in `ignite_flow.documents.status`.

```mermaid
stateDiagram-v2
    direction LR
    [*] --> received: 📥 Arrives by email,<br/>chat or folder
    received --> rejected: 🚫 Spam · damaged · virus<br/>unrelated to payments
    received --> extracted: 📄 Ignite API / Gemini<br/>extracted the data
    received --> failed: ⚠️ Extraction failed
    extracted --> reconciled: ✅ Matched a payment
    extracted --> extracted: ⏳ Pending or awaiting review<br/>(retry matching on the next run)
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
