-- name: purge_legacy_requests
delete from ignite_flow.reconciliation_requests
where id in (
    select id from ignite_flow.reconciliation_requests
    where created_at < now() - make_interval(hours => %s, secs => %s)
    for update skip locked
)

-- name: evaluate_reconciliation
select case when not exists (
    select 1 from jsonb_each(ignite_rules_v1.contract()) as c
    where (%s::jsonb -> c.key) is distinct from c.value
)
            then ignite_rules_v1.evaluate(%s, %s::jsonb) end as result

-- name: configure_session
select set_config('search_path', 'ignite_flow,ignite,public,extensions', false)

-- name: read_only
set default_transaction_read_only = on

-- name: create_test
insert into ignite_flow.reconciliation_runs (id, product, status, es_prueba, summary, report_ready, start_mode, initiated_by)
values (%s, 'autopilot', 'waiting', true, %s, false, %s, %s) on conflict (id) do nothing

-- name: load_test
select started_at, status, matched, review, pending, unidentified, report_ready,
       summary::jsonb->>'input_fingerprint' as fingerprint,
       summary::jsonb->>'owner_decision' as owner_decision,
       coalesce(summary::jsonb->>'approval_call', id::text) as approval_call,
       coalesce(summary::jsonb->>'awaiting_owner', '') as awaiting_owner
from ignite_flow.reconciliation_runs where id = %s and es_prueba for update

-- name: resume_test
update ignite_flow.reconciliation_runs set status = 'waiting', finished_at = null where id = %s

-- name: stage_reconciliation_test
update ignite_flow.reconciliation_runs
set matched = %(matched)s, review = %(review)s, pending = %(pending)s, unidentified = %(unidentified)s,
    report_ready = false, azure_mirror_pending = false,
    summary = (summary::jsonb || jsonb_build_object(
        'awaiting_owner', true, 'report_path', %(report_path)s::text,
        'approval_call', gen_random_uuid(), 'artifact', %(artifact)s::jsonb,
        'invoice_inputs', %(invoice_inputs)s::jsonb, 'outcomes', %(outcomes)s::jsonb))::text
where id = %(run_id)s and product = 'autopilot' and es_prueba and status = 'waiting'
  and coalesce(summary::jsonb->>'awaiting_owner', '') <> 'true'
returning summary::jsonb->>'approval_call' as approval_call

-- name: staged_reconciliation_test
select started_at, summary::jsonb as summary from ignite_flow.reconciliation_runs
where id = %s and product = 'autopilot' and es_prueba and status = 'waiting'
  and coalesce(summary::jsonb->>'awaiting_owner', '') = 'true'

-- name: payment_vote
select ignite_flow.cast_payment_vote(%s, %s, %s, %s, %s, %s) as stage

-- name: reject_staged_reconciliation_test
update ignite_flow.reconciliation_runs
set status = 'failed', finished_at = now(), report_ready = false, azure_mirror_pending = false,
    summary = (summary::jsonb || jsonb_build_object(
        'awaiting_owner', false, 'owner_decision', 'reject', 'owner_reason', %(reason)s::text,
        'owner_actor', %(actor)s::text, 'decided_at', now()))::text
where id = %(run_id)s and product = 'autopilot' and es_prueba and status = 'waiting'
  and coalesce(summary::jsonb->>'awaiting_owner', '') = 'true'

-- name: finish_reconciliation_test
update ignite_flow.reconciliation_runs set status = %(status)s, finished_at = now(),
    matched = %(matched)s, review = %(review)s, pending = %(pending)s, unidentified = %(unidentified)s,
    azure_mirror_pending = %(ready)s, report_ready = %(ready)s, report_path = %(report_path)s,
    summary = (summary::jsonb || jsonb_build_object('test_status', %(test_status)s::text,
        'awaiting_owner', false, 'error_type', nullif(%(error_type)s, ''),
        'invoice_inputs', %(invoice_inputs)s::jsonb) ||
        case when %(actor)s::text <> '' then jsonb_build_object(
            'owner_decision', 'approve', 'owner_actor', %(actor)s::text,
            'owner_reason', %(reason)s::text, 'decided_at', now()) else '{}'::jsonb end)::text
where id = %(run_id)s and product = 'autopilot' and es_prueba and status = 'waiting'
  and (coalesce(summary::jsonb->>'awaiting_owner', '') = 'true') = (%(actor)s::text <> '')

-- name: start_batch
insert into ignite_flow.batches (origin, product, label) values (%s, %s, %s) returning id

-- name: close_batch
update ignite_flow.batches set status = %s, closed_at = now() where id = %s

-- name: close_stale_batches
update ignite_flow.batches set status = 'processed', closed_at = now() where status = 'open' and created_at < now() - make_interval(mins => %s)

-- name: stalled_documents
select id, file_name, local_path, sha256, mime_type from ignite_flow.documents
where status in ('received', 'failed') and origin = 'email' and blob_name = '' and local_path <> ''
  and updated_at < now() - make_interval(mins => %s)
order by created_at limit %s

-- name: extraction_fields
select doc_kind, doc_number, doc_date, amount, currency, counterparty from ignite_flow.extractions where document_id = %s

-- name: message_seen
select 1 from ignite_flow.inbound_messages where message_id = %s

-- name: record_message
insert into ignite_flow.inbound_messages
    (message_id, mailbox, uid, sender, subject, received_at, status, reject_reason, batch_id)
values (%(message_id)s, %(mailbox)s, %(uid)s, %(sender)s, %(subject)s, %(received_at)s, %(status)s, %(reject_reason)s, %(batch_id)s)
on conflict (message_id) do update set status = excluded.status, reject_reason = excluded.reject_reason,
    batch_id = coalesce(ignite_flow.inbound_messages.batch_id, excluded.batch_id)
returning id

-- name: find_document
select id, status from ignite_flow.documents where sha256 = %s

-- name: refresh_document
update ignite_flow.documents set batch_id = coalesce(batch_id, %s), message_id = coalesce(message_id, %s),
local_path = coalesce(nullif(%s, ''), local_path), mime_type = coalesce(nullif(%s, ''), mime_type),
times_received = times_received + 1, last_received_at = now(), updated_at = now() where id = %s

-- name: insert_document
insert into ignite_flow.documents
    (sha256, file_name, mime_type, size_bytes, origin, product, message_id, batch_id, local_path, status, reject_reason,
     file_extension, media_category)
values (%(sha256)s, %(file_name)s, %(mime_type)s, %(size_bytes)s, %(origin)s, %(product)s, %(message_id)s, %(batch_id)s,
        %(local_path)s, %(status)s, %(reject_reason)s, %(file_extension)s, %(media_category)s)
returning id

-- name: save_processing_stats
insert into ignite_flow.processing_stats
    (document_id, product, step, service, provider, model, status, input_tokens, output_tokens, total_tokens,
     duration_ms, service_duration_ms, error)
values (%(document_id)s, %(product)s, %(step)s, %(service)s, %(provider)s, %(model)s, %(status)s, %(input_tokens)s,
        %(output_tokens)s, %(total_tokens)s, %(duration_ms)s, %(service_duration_ms)s, %(error)s)

-- name: set_document_status
update ignite_flow.documents set status = %s, reject_reason = %s, updated_at = now() where id = %s

-- name: set_blob_metadata
update ignite_flow.documents set blob_container=%s, blob_name=%s, blob_url=%s,
service_metadata = service_metadata || %s, updated_at=now() where id=%s

-- name: save_extraction
insert into ignite_flow.extractions
    (document_id, ignite_extraction_id, template, doc_kind, amount, currency, doc_date, counterparty, doc_number, via, rows, insights)
values (%(document_id)s, %(ignite_extraction_id)s, %(template)s, %(doc_kind)s, %(amount)s, %(currency)s, %(doc_date)s,
        %(counterparty)s, %(doc_number)s, %(via)s, %(rows)s, %(insights)s)
on conflict (document_id) do update set
    ignite_extraction_id = coalesce(excluded.ignite_extraction_id, ignite_flow.extractions.ignite_extraction_id),
    template = excluded.template, doc_kind = excluded.doc_kind, amount = excluded.amount, currency = excluded.currency,
    doc_date = excluded.doc_date, counterparty = excluded.counterparty, doc_number = excluded.doc_number,
    via = excluded.via, rows = excluded.rows, insights = excluded.insights

-- name: invoice_reprocess_source
select e.template_used, e.extracted_info, x.xmin::text as expected_revision
from ignite.extractions e
join ignite_flow.extractions x on x.document_id = %s and x.doc_kind = 'factura'
where e.id = %s

-- name: lock_extraction
-- Lock the original before comparing the draft. A concurrent replacement changes xmin.
with original as (
    select x.*, x.xmin::text as revision
    from ignite_flow.extractions x
    where document_id = %(document)s and doc_kind = 'factura' for update
), evidence as (
    select o.*, old.ids as previous_ids, proposed.ids as next_ids,
           regexp_replace(upper(o.counterparty), '[[:punct:][:space:]]', '', 'g') as previous_name,
           regexp_replace(upper(%(issuer)s::text), '[[:punct:][:space:]]', '', 'g') as next_name
    from original o
    cross join lateral (
        select array_agg(distinct tax) filter (where tax ~ '^[A-Z0-9]*[0-9][A-Z0-9]*$') as ids
        from jsonb_array_elements(o.rows) line,
             lateral (select upper(trim(line->>'RFC_Emisor')) as tax) normalized
    ) old
    cross join lateral (
        select array_agg(distinct tax) filter (where tax ~ '^[A-Z0-9]*[0-9][A-Z0-9]*$') as ids
        from jsonb_array_elements(%(rows)s::jsonb) line,
             lateral (select upper(trim(line->>'RFC_Emisor')) as tax) normalized
    ) proposed
)
select ignite_extraction_id::text as source_id,
       %(source)s::uuid = any(superseded_ignite_ids) as retired,
       revision = %(revision)s as unchanged,
       upper(trim(doc_number)) = upper(trim(%(number)s)) and trim(doc_number) <> ''
       and case when previous_ids is not null or next_ids is not null
                then cardinality(previous_ids) = 1 and previous_ids = next_ids
                else previous_name not in ('', 'NOENCONTRADO', 'UNKNOWN', 'NA')
                     and previous_name = next_name end as same_invoice
from evidence

-- name: check_extraction
select 1 from ignite_flow.extractions
where ignite_extraction_id = %s or %s::uuid = any(superseded_ignite_ids)

-- name: replace_extraction
update ignite_flow.extractions
set superseded_ignite_ids = array_append(superseded_ignite_ids, %s::uuid)
where document_id = %s

-- name: has_extractions
select to_regclass('ignite.extractions') is not null as ok

-- name: link_pending_extractions
with candidates as (
    select fx.id as flow_id, ie.id,
           count(*) over (partition by fx.id) as sources,
           count(*) over (partition by ie.id) as documents
    from ignite_flow.extractions fx
    join ignite_flow.documents d on d.id = fx.document_id
    join ignite.extractions ie on ie.file_size_bytes = d.size_bytes and ie.template_used = fx.template
         and lower(substring(ie.file_name from '\.[^.]+$')) = lower(substring(d.file_name from '\.[^.]+$'))
         and ie.created_at between d.created_at - interval '5 minutes' and d.created_at + interval '1 minute' * %s
    where fx.ignite_extraction_id is null and fx.template <> ''
      and not exists (select 1 from ignite_flow.extractions taken
                      where taken.ignite_extraction_id = ie.id or ie.id = any(taken.superseded_ignite_ids))
)
update ignite_flow.extractions x set ignite_extraction_id = candidate.id
from candidates candidate
where x.id = candidate.flow_id and x.ignite_extraction_id is null
  and candidate.sources = 1 and candidate.documents = 1
returning x.id

-- name: external_extractions
select ie.id, ie.created_at, ie.template_used, ie.file_name, ie.file_type, ie.file_size_bytes, ie.extracted_info,
       ie.llm_provider, ie.model_used, ie.duration_seconds, ie.prompt_tokens, ie.completion_tokens, ie.total_tokens
from ignite.extractions ie
where not exists (select 1 from ignite_flow.extractions fx
                  where fx.ignite_extraction_id = ie.id or ie.id = any(fx.superseded_ignite_ids))
  -- Do not import a pending ambiguous local candidate as a new external document.
  and not exists (
      select 1 from ignite_flow.extractions fx
      join ignite_flow.documents d on d.id = fx.document_id
      where fx.ignite_extraction_id is null and fx.template <> '' and fx.template = ie.template_used
        and d.size_bytes = ie.file_size_bytes
        and lower(substring(ie.file_name from '\.[^.]+$')) = lower(substring(d.file_name from '\.[^.]+$'))
        and ie.created_at between d.created_at - interval '5 minutes' and d.created_at + interval '1 minute' * %s
  )
  and ie.created_at < now() - interval '1 minute' * %s
order by ie.created_at asc limit %s

-- name: invoice_reconciliation_scope
select active.documento_version_id as document_id, d.batch_id,
       (select array_agg(s.documento_version_id) from {{ runtime_view(invoice_versions) }} s
        where s.documento_original_id = active.documento_original_id) as document_ids
from {{ runtime_view(invoice_versions) }} requested
join {{ runtime_view(invoice_versions) }} active using (documento_original_id)
join ignite_flow.documents d on d.id = active.documento_version_id
where requested.documento_version_id = %s and active.es_version_vigente

-- name: invoice_corrections_enabled
select to_regclass('ignite_flow.active_matches_invoice_identity_uidx') is not null
and to_regclass('ignite_flow.active_matches_payment_identity_uidx') is not null
and to_regclass('ignite_flow.matches_invoice_identity_uidx') is null
and to_regclass('ignite_flow.matches_payment_identity_uidx') is null as enabled

-- name: reconcilable_documents
select d.id, d.sha256, d.file_name, d.local_path, d.batch_id, x.doc_kind, x.rows, x.template,
       (select created_at from ignite_flow.batches where id=d.batch_id) as batch_created_at,
       md5(jsonb_build_array(x.ignite_extraction_id, x.rows)::text) as extraction_revision,
       exists (
           select 1 from ignite_flow.reconciliation_matches m
           join ignite_flow.reconciliation_runs r on r.id = m.run_id
           where r.status = 'done' and m.outcome = 'matched' and not r.es_prueba
             and m.superseded_by_run_id is null
             and (m.invoice_document_id is null or not (m.invoice_document_id = any(%(scope)s::uuid[])))
             and (m.invoice_document_id = d.id
                  or (x.doc_kind = 'comprobante_pago' and m.payment_document_id = d.id
                      and jsonb_array_length(x.rows) = 1))
       ) as already_matched
from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
where x.doc_kind = any(%(kinds)s)
  and (
     (%(invoice)s::uuid is null and ((%(batch)s::uuid is null and d.status = 'extracted')
         or (d.batch_id = %(batch)s::uuid and d.status in ('extracted', 'reconciled'))))
     or (%(invoice)s::uuid is not null and d.status in ('extracted', 'reconciled') and (
         (d.id = %(invoice)s::uuid and x.doc_kind = 'factura')
         or (x.doc_kind <> 'factura' and (
             d.batch_id = (select batch_id from ignite_flow.documents where id = %(invoice)s::uuid)
             or exists (select 1 from ignite_flow.reconciliation_matches prior
                 join ignite_flow.reconciliation_runs prior_run on prior_run.id = prior.run_id
                 where prior.invoice_document_id = any(%(scope)s::uuid[]) and prior.payment_document_id = d.id
                   and prior_run.status = 'done' and not prior_run.es_prueba)
         ))
     ))
  )
order by d.created_at

-- name: matched_identities
select m.invoice_identity, m.payment_identity
 from ignite_flow.reconciliation_matches m
 join ignite_flow.reconciliation_runs r on r.id = m.run_id
where m.outcome = 'matched' and r.status = 'done' and not r.es_prueba
  and m.superseded_by_run_id is null
  and (m.invoice_document_id is null or not (m.invoice_document_id = any(%s::uuid[])))
  and ((m.invoice_identity is not null and m.invoice_identity = any(%s))
    or (m.payment_identity is not null and m.payment_identity = any(%s)))

-- name: matched_file_hashes
select distinct d.sha256
 from ignite_flow.documents d
 join ignite_flow.reconciliation_matches m on m.invoice_document_id = d.id or m.payment_document_id = d.id
 join ignite_flow.reconciliation_runs r on r.id = m.run_id
 join ignite_flow.extractions x on x.document_id = d.id
where d.sha256 = any(%s) and m.outcome = 'matched' and r.status = 'done' and not r.es_prueba
  and m.superseded_by_run_id is null
  and (m.invoice_document_id = d.id
       or (x.doc_kind = 'comprobante_pago' and jsonb_array_length(x.rows) = 1))

-- name: requested_batch
select b.id from ignite_flow.batches b where b.id = %s
and not exists (select 1 from ignite_flow.reconciliation_runs r where r.batch_id=b.id
                and r.product='autopilot' and r.owner_proposal is not null)
and exists (select 1 from ignite_flow.documents d where d.batch_id=b.id
            and d.status in ('received', 'failed', 'extracted'))

-- name: next_batch
select b.id from ignite_flow.batches b
where not exists (select 1 from ignite_flow.reconciliation_runs r where r.batch_id=b.id
                  and r.product='autopilot' and r.owner_proposal is not null)
  and ((not %(ready)s and exists (select 1 from ignite_flow.documents d where d.batch_id=b.id
              and d.status in ('received', 'failed', 'extracted')))
    or (%(ready)s and exists (select 1 from ignite_flow.documents d
         join ignite_flow.extractions x on x.document_id = d.id
         where d.batch_id=b.id and d.status='extracted' and x.doc_kind=any(%(kinds)s))
      and not exists (select 1 from ignite_flow.documents d where d.batch_id=b.id and d.status in ('received', 'failed'))))
  and not exists (
      select 1 from ignite_flow.documents d
      join lateral (
          select status from ignite_flow.event_deliveries e where e.document_id = d.id
          order by e.received_at desc limit 1
      ) delivery on delivery.status = 'dead_lettered'
      where d.batch_id = b.id and d.status in ('received', 'failed')
  )
order by exists (
    select 1 from ignite_flow.documents d where d.batch_id = b.id and d.status in ('received', 'failed')
), b.created_at limit 1

-- name: incomplete_batch_documents
select id, file_name, status from ignite_flow.documents
where batch_id = %s and status in ('received', 'failed') order by created_at

-- name: pending_blob_documents
select d.id, d.file_name, d.status,
       (select e.status from ignite_flow.event_deliveries e where e.document_id=d.id order by e.received_at desc limit 1) as event_status
from ignite_flow.documents d
where d.blob_name <> '' and d.status in ('received', 'failed')
  and (%(batch)s::uuid is null or d.batch_id = %(batch)s::uuid)
order by d.created_at

-- name: register_source
insert into ignite_flow.reconciliation_sources (kind, location, label, role) values (%s, %s, %s, %s)
on conflict (location) do update set kind = excluded.kind, label = excluded.label, role = excluded.role, enabled = true
returning id

-- name: disable_source
update ignite_flow.reconciliation_sources set enabled = false where location = %s and enabled returning id

-- name: list_sources
select id, kind, location, label, role, enabled from ignite_flow.reconciliation_sources where enabled or not %s order by created_at

-- name: lock_batch
select id from ignite_flow.batches where id=%s for update

-- name: existing_proposal
select 1 from ignite_flow.reconciliation_runs where batch_id=%s and product='autopilot'
and not es_prueba and owner_proposal is not null

-- name: stage_proposal
insert into ignite_flow.reconciliation_runs
(batch_id, product, status, matched, review, pending, unidentified, report_ready, azure_mirror_pending,
 owner_proposal, es_prueba, start_mode, initiated_by)
values (%s, 'autopilot', 'waiting', %s, %s, %s, %s, false, false, %s, false, %s, %s) returning id

-- name: lock_proposal
select owner_proposal, started_at from ignite_flow.reconciliation_runs
where id=%s and product='autopilot' and not es_prueba and status='waiting'
  and owner_proposal->>'approval_call'=%s for update

-- name: lock_decision
select pg_advisory_xact_lock(hashtext('ignite_flow.owner_decision'))

-- name: current_revision
select md5(jsonb_build_array(ignite_extraction_id, rows)::text) as revision
from ignite_flow.extractions where document_id=%s for share

-- name: record_decision
update ignite_flow.reconciliation_runs set finished_at=now(), status=%s, report_ready=%s,
azure_mirror_pending=%s, report_path=%s, summary=%s, source_snapshots=%s, foundry_reviews=%s,
owner_proposal=(owner_proposal - 'artifact' - 'run' - 'matches' - 'sources' - 'documents') ||
   jsonb_build_object('owner_decision', %s::text, 'owner_actor', %s::text,
                      'owner_reason', %s::text, 'decided_at', now())
where id=%s

-- name: insert_run
insert into ignite_flow.reconciliation_runs
    (batch_id, product, finished_at, status, matched, review, pending, unidentified, report_path, summary, azure_mirror_pending,
     source_snapshots, report_ready, foundry_reviews, start_mode, initiated_by)
values (%(batch_id)s, 'autopilot', now(), %(status)s, %(matched)s, %(review)s, %(pending)s, %(unidentified)s,
        %(report_path)s, %(summary)s, %(status)s = 'done' and %(report_ready)s, %(source_snapshots)s, %(report_ready)s,
        %(foundry_reviews)s, %(start_mode)s, %(initiated_by)s)
returning id

-- name: apply_outcomes_current_revision
select md5(jsonb_build_array(ignite_extraction_id, rows)::text) as revision
from ignite_flow.extractions where document_id = %s for share

-- name: supersede_matches
with superseded as (
    update ignite_flow.reconciliation_matches m set superseded_by_run_id = %s
    from ignite_flow.reconciliation_runs r
    where m.run_id = r.id and r.status = 'done' and not r.es_prueba
      and m.invoice_document_id = any(%s::uuid[]) and m.superseded_by_run_id is null
    returning m.run_id
)
update ignite_flow.reconciliation_runs set azure_mirror_pending = true, mirror_version = mirror_version + 1
where id in (select run_id from superseded)

-- name: link_source
insert into ignite_flow.run_sources (run_id, source_id) values (%s, %s) on conflict do nothing

-- name: complete_documents
update ignite_flow.documents set status = 'reconciled', updated_at = now() where id = any(%s)

-- name: insert_matches
insert into ignite_flow.reconciliation_matches
    (run_id, invoice_document_id, invoice_source_id, payment_document_id, payment_source_id, outcome, score,
     invoice_number, invoice_total, payment_amount, payment_reference, reasons, invoice_identity, payment_identity, details)
values (%(run_id)s, %(invoice_document_id)s, %(invoice_source_id)s, %(payment_document_id)s, %(payment_source_id)s,
        %(outcome)s, %(score)s, %(invoice_number)s, %(invoice_total)s, %(payment_amount)s, %(payment_reference)s, %(reasons)s,
        %(invoice_identity)s, %(payment_identity)s, %(details)s)

-- name: save_foundry_recommendations
update ignite_flow.extractions
set foundry_recommendation = %s, foundry_status = %s, foundry_agent = %s
where document_id = %s

-- name: save_service_resource
insert into ignite_flow.service_resources(service_name, resource_id, region, sku, configuration)
values (%(service_name)s, %(resource_id)s, %(region)s, %(sku)s, %(configuration)s)
on conflict(service_name) do update set resource_id=excluded.resource_id, region=excluded.region,
  sku=excluded.sku, configuration=excluded.configuration, updated_at=now()

-- name: load_mailbox_state
select uidvalidity, last_uid from ignite_flow.mailbox_state where mailbox = %s

-- name: save_mailbox_state
insert into ignite_flow.mailbox_state (mailbox, uidvalidity, last_uid) values (%s, %s, %s)
on conflict (mailbox) do update set uidvalidity = excluded.uidvalidity, last_uid = excluded.last_uid, updated_at = now()

-- name: acquire_lease
insert into ignite_flow.flow_leases (name, holder, expires_at) values (%(name)s, %(holder)s, now() + make_interval(secs => %(secs)s))
on conflict (name) do update set holder = excluded.holder, expires_at = excluded.expires_at
where ignite_flow.flow_leases.expires_at < now() or ignite_flow.flow_leases.holder = excluded.holder
returning holder

-- name: lease_holder
select holder from ignite_flow.flow_leases where name = %s and expires_at >= now()

-- name: release_lease
delete from ignite_flow.flow_leases where name = %s and holder = %s

-- name: needs_reconciliation
select exists (
    select 1 from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
    where d.status = 'extracted' and d.batch_id is not null and x.doc_kind = any(%s)
      and not exists (select 1 from ignite_flow.documents waiting
          where waiting.batch_id = d.batch_id and waiting.status in ('received', 'failed'))
) as pending

-- name: cached_document
select x.rows, d.id as document_id, x.id as autopilot_extraction_id, x.ignite_extraction_id
from ignite_flow.documents d join ignite_flow.extractions x on x.document_id = d.id
where d.sha256 = %s and d.status in ('extracted', 'reconciled')
  and x.doc_kind = 'factura' and x.template = 'Invoice_Standard'

-- name: has_test_cache
select to_regclass('autopilot_e2e.invoice_extraction_cache') is not null as present

-- name: cached_extraction
select e.id as ignite_extraction_id, e.extracted_info
from autopilot_e2e.invoice_extraction_cache cache
join ignite.extractions e on e.id = cache.extraction_id
where cache.sha256 = %s and e.template_used = 'Invoice_Standard'

-- name: find_flow_invoice
select d.id as document_id, x.id as autopilot_extraction_id, x.ignite_extraction_id,
       x.doc_number, x.counterparty, x.amount, x.currency, d.status
from ignite_flow.extractions x join ignite_flow.documents d on d.id = x.document_id
where x.doc_kind = 'factura'
  and lower(regexp_replace(x.doc_number, '[[:space:]]+', '', 'g')) = lower(%s)
order by x.created_at desc, x.id limit 20

-- name: reconciliation_history
select id, batch_id, started_at, finished_at, status, matched, review,
       start_mode, initiated_by, approval_log#>>'{first,alias}' as first_approver,
       approval_log#>>'{first,level}' as approval_level,
       approval_log#>>'{final,alias}' as decided_by,
       coalesce((owner_proposal->>'started_at')::timestamptz, started_at) as process_start,
       pending, unidentified, report_ready, es_prueba as is_test, azure_mirror_pending,
       replace(report_path, chr(92), '/') as report_path,
       case when es_prueba then nullif(summary, '')::jsonb->>'owner_decision'
            else owner_proposal->>'owner_decision' end as owner_decision,
       case when es_prueba then nullif(summary, '')::jsonb->'outcomes'
            else owner_proposal->'items' end as decision_items,
       case when es_prueba and status = 'waiting' then
           case when summary::jsonb->>'awaiting_owner' = 'true'
                then coalesce(summary::jsonb->>'approval_call', id::text) end
       when not es_prueba and status='waiting' then owner_proposal->>'approval_call'
       end as approval_call, outstanding.cases as review_cases,
       (select jsonb_agg(m.details->'foundry' order by m.id)
          from ignite_flow.reconciliation_matches m
         where m.run_id = reconciliation_runs.id and m.details ? 'foundry') as foundry_results,
       case when es_prueba and %s::uuid is not null
            then nullif(summary, '')::jsonb->'invoice_inputs' end as invoice_inputs
from ignite_flow.reconciliation_runs
left join lateral (
    select jsonb_object_agg(key, value) as cases
    from jsonb_each(foundry_reviews)
    where not es_prueba and status = 'done' and report_ready and value->'decision' is null
) outstanding on true
where product = 'autopilot' and (%s::uuid is null or id = %s::uuid)
  and (not %s or outstanding.cases is not null or (status='waiting' and owner_proposal is not null)
       or case when es_prueba and status = 'waiting'
                      then summary::jsonb->>'awaiting_owner' = 'true' else false end)
order by started_at desc, id desc limit %s

-- name: reconciliation_reviews
select foundry_reviews from ignite_flow.reconciliation_runs
where id = %s and product = 'autopilot' and status = 'done' and report_ready and not es_prueba

-- name: record_review_decision
update ignite_flow.reconciliation_runs
set foundry_reviews = jsonb_set(foundry_reviews, array[%s::text, 'decision'],
    jsonb_build_object('value', %s::text, 'reason', %s::text, 'actor', %s::text, 'decided_at', now()), true)
where id = %s and product = 'autopilot' and status = 'done' and report_ready and not es_prueba
  and foundry_reviews ? %s and foundry_reviews->%s::text->'decision' is null
returning coalesce((owner_proposal->>'started_at')::timestamptz, started_at) as process_start

-- name: advisory_history
select k.case_id, h.outcome, h.finished_on, h.score, h.superseded, h.payment_matches
from jsonb_to_recordset(%s) as k(
    case_id text, invoice_document_id uuid, invoice_sha256 text,
    payment_document_id uuid, payment_sha256 text, payment_identity text
)
left join ignite_flow.documents d on d.sha256 = k.invoice_sha256
left join ignite_flow.documents p on p.sha256 = k.payment_sha256
cross join lateral (
    select m.outcome, (r.finished_at at time zone 'UTC')::date as finished_on,
           m.score, m.superseded_by_run_id is not null as superseded,
           coalesce(m.payment_document_id = coalesce(k.payment_document_id, p.id)
                    and m.payment_identity = k.payment_identity, false) as payment_matches
    from ignite_flow.reconciliation_matches m
    join ignite_flow.reconciliation_runs r on r.id = m.run_id
    where r.product = 'autopilot' and r.status = 'done' and r.report_ready and not r.es_prueba
      and m.outcome in ('matched', 'review', 'pending', 'unidentified', 'not_in_registry', 'unusable', 'no_charge')
      and (m.invoice_document_id = coalesce(k.invoice_document_id, d.id)
           or (m.payment_document_id = coalesce(k.payment_document_id, p.id)
               and m.payment_identity = k.payment_identity))
    order by r.finished_at desc nulls last, m.id desc limit %s
) h

-- name: batch_summaries
select * from ignite_flow.v_batch_summary order by created_at desc limit %s

-- name: batch_rejections
select reject_reason, count(*) as n from (
    select reject_reason from ignite_flow.inbound_messages where batch_id = %(b)s and status = 'rejected'
    union all select reject_reason from ignite_flow.documents where batch_id = %(b)s and status = 'rejected'
) r group by reject_reason

-- name: search_ignite_chunks_has_extractions
select to_regclass('ignite.extraction_chunks') is not null as ok

-- name: search_ignite_chunks
select ie.id, ie.file_name, ie.template_used, ie.created_at, c.content, 1 - (c.embedding <=> %s::vector) as score
from ignite.extraction_chunks c join ignite.extractions ie on ie.id = c.extraction_id
order by c.embedding <=> %s::vector limit %s
