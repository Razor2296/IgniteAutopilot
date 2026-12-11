-- Synthetic fixtures link verified input bytes to an existing Ignite extraction.
-- This table is outside the operational document queue.
create schema if not exists autopilot_e2e;

create table if not exists autopilot_e2e.invoice_extraction_cache (
    sha256 text primary key check (sha256 ~ '^[0-9a-f]{64}$'),
    extraction_id uuid not null references ignite.extractions(id) on delete cascade
);
