-- A binding is provisioned by an administrator. Aliases for the same person share a principal.
create table if not exists ignite_flow.approval_identities (
    alias text primary key check (alias ~ '^[a-zA-Z0-9_-]{1,48}$' and alias not in ('desktop','system')),
    person_id uuid not null,
    approval_level text not null check (btrim(approval_level) <> ''),
    enabled boolean not null default true
);

alter table ignite_flow.reconciliation_runs
    add column if not exists start_mode text,
    add column if not exists initiated_by text,
    add column if not exists approval_log jsonb;

-- Technical waits have no owner proposal. Stop deployment if historical active duplicates need review.
create unique index if not exists one_open_payment_proposal
    on ignite_flow.reconciliation_runs(batch_id)
    where product='autopilot' and status='waiting' and not es_prueba and owner_proposal is not null;

-- Caller holds this transaction through settlement, workbook release and the final status update.
create or replace function ignite_flow.cast_payment_vote(
    run_key uuid, token text, voter text, accept_vote boolean, rationale text, practice boolean
) returns text language plpgsql as $vote$
declare
    r ignite_flow.reconciliation_runs%rowtype;
    person ignite_flow.approval_identities%rowtype;
    draft jsonb;
    ballot jsonb;
    next_token text;
begin
    select * into r from ignite_flow.reconciliation_runs
    where id=run_key and product='autopilot' and es_prueba=practice and status='waiting' for update;
    if not found then return 'stale'; end if;
    draft := case when practice then r.summary::jsonb else r.owner_proposal end;
    if token is null or token = '' or draft->>'approval_call' is distinct from token
       or (practice and draft->>'awaiting_owner' is distinct from 'true')
       or r.approval_log ? 'final' then return 'stale'; end if;
    select * into person from ignite_flow.approval_identities where alias=voter and enabled for share;
    if not found or nullif(btrim(rationale),'') is null then return 'unauthorized'; end if;
    ballot := jsonb_build_object('person',person.person_id,'alias',voter,'level',person.approval_level,
        'at',clock_timestamp(),'reason',rationale,'decision',case when accept_vote then 'approve' else 'reject' end);
    if accept_vote and r.approval_log->'first' is null then
        next_token := gen_random_uuid()::text;
        draft := jsonb_set(draft,'{approval_call}',to_jsonb(next_token));
        update ignite_flow.reconciliation_runs set approval_log=jsonb_build_object('first',ballot),
            summary=case when practice then draft::text else summary end,
            owner_proposal=case when practice then owner_proposal else draft end
        where id=run_key;
        return 'confirming';
    end if;
    if accept_vote and (r.approval_log#>>'{first,person}' = person.person_id::text
        or r.approval_log#>>'{first,level}' is distinct from person.approval_level) then
        return 'ineligible';
    end if;
    update ignite_flow.reconciliation_runs
    set approval_log=coalesce(approval_log,'{}'::jsonb)||jsonb_build_object('final',ballot)
    where id=run_key;
    return 'final';
end;
$vote$;

create or replace function ignite_flow.guard_payment_decision()
returns trigger language plpgsql as $guard$
declare
    prior jsonb;
    current_draft jsonb;
begin
    if old.product <> 'autopilot' then return new; end if;
    if old.status in ('done','failed') and (old.approval_log is not null or old.owner_proposal is not null
        or (old.es_prueba and old.summary::jsonb ? 'owner_decision')) then
        if (new.status,new.approval_log,new.owner_proposal,new.start_mode,new.initiated_by,new.report_ready,
            new.es_prueba,new.batch_id,new.finished_at,new.summary,new.product)
            is distinct from (old.status,old.approval_log,old.owner_proposal,old.start_mode,old.initiated_by,
            old.report_ready,old.es_prueba,old.batch_id,old.finished_at,old.summary,old.product)
            or (old.status='failed' and new.azure_mirror_pending) then
            raise exception 'Closed payment decision is immutable';
        end if;
        return new;
    end if;
    if old.status <> 'waiting' then return new; end if;
    prior := case when old.es_prueba then nullif(old.summary,'')::jsonb else old.owner_proposal end;
    if prior->>'approval_call' is null then return new; end if;
    if (new.start_mode,new.initiated_by,new.batch_id,new.product,new.es_prueba)
        is distinct from (old.start_mode,old.initiated_by,old.batch_id,old.product,old.es_prueba)
        or (old.approval_log is not null and not coalesce(new.approval_log @> old.approval_log,false)) then
        raise exception 'Payment evidence or vote history cannot be replaced';
    end if;
    current_draft := case when new.es_prueba then new.summary::jsonb else new.owner_proposal end;
    if new.status='waiting' then
        if new.report_ready or new.azure_mirror_pending or
           (prior-'approval_call') is distinct from (current_draft-'approval_call') then
            raise exception 'A waiting proposal must keep its evidence private and unchanged';
        end if;
    elsif new.status in ('done','failed') then
        if old.approval_log->'final' is null or new.approval_log is distinct from old.approval_log
           or current_draft->>'owner_actor' is distinct from old.approval_log#>>'{final,alias}'
           or current_draft->>'owner_reason' is distinct from old.approval_log#>>'{final,reason}'
           or current_draft->>'owner_decision' is distinct from old.approval_log#>>'{final,decision}'
           or (new.status='done' and (old.approval_log#>>'{final,decision}' <> 'approve'
               or old.approval_log#>>'{first,person}' is null
               or old.approval_log#>>'{first,person}' = old.approval_log#>>'{final,person}'
               or old.approval_log#>>'{first,level}' is distinct from old.approval_log#>>'{final,level}'
               or not new.report_ready))
           or (new.status='failed' and (old.approval_log#>>'{final,decision}' <> 'reject'
               or new.report_ready or new.azure_mirror_pending)) then
            raise exception 'Invalid payment decision';
        end if;
    else
        raise exception 'Unexpected payment state';
    end if;
    return new;
end;
$guard$;

create or replace trigger payment_decision_guard before update on ignite_flow.reconciliation_runs
for each row execute function ignite_flow.guard_payment_decision();
