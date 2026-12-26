{% macro reconciliation_identifier(value) -%}
    {%- if value is not string or not modules.re.fullmatch('[a-z_][a-z0-9_]{0,62}', value) -%}
        {{ exceptions.raise_compiler_error('Invalid reconciliation identifier') }}
    {%- endif -%}
    {{- value -}}
{%- endmacro %}

{% macro reconciliation_function(role) -%}
    {%- set objects = var('reconciliation_objects') -%}
    {{- reconciliation_identifier(objects.schema) }}.{{ reconciliation_identifier(objects.functions[role]) -}}
{%- endmacro %}

{% macro instalar_reglas_flujo_neon_sql() %}
create or replace function {{ reconciliation_function('amounts') }}(extractions jsonb)
returns table(idx integer, amounts numeric[], lines integer, missing_required_fields boolean)
language sql immutable as $rules$
    with invoices as (
        select * from jsonb_to_recordset(extractions) as i(idx integer, rows jsonb, require_line_items boolean)
    ), evidence as (
        select i.idx, i.require_line_items,
               coalesce(array_agg(distinct round(r.stated_total, 2) order by round(r.stated_total, 2))
                   filter (where r.stated_total is not null), '{}'::numeric[]) as stated,
               (array_agg(r.subtotal order by x.ordinality) filter (where r.subtotal is not null))[1] as subtotal,
               (array_agg(r.tax order by x.ordinality) filter (where r.tax is not null))[1] as tax,
               sum(r.line_amount) filter (where line.is_item) as line_total,
               count(*) filter (where line.is_item)::integer as lines,
               bool_or(line.is_item and (not r.has_description or r.quantity is null
                   or r.unit_price is null or r.line_amount is null)) as incomplete_line
        from invoices i
        left join lateral jsonb_array_elements(i.rows) with ordinality as x(row_data, ordinality) on true
        cross join lateral jsonb_to_record(coalesce(x.row_data, '{}'::jsonb)) as r(
            stated_total numeric, subtotal numeric, tax numeric, line_amount numeric,
            has_description boolean, quantity numeric, unit_price numeric
        )
        cross join lateral (select coalesce(r.has_description, false) or r.line_amount is not null as is_item) line
        group by i.idx, i.require_line_items
    )
    select e.idx,
           case when cardinality(e.stated) > 0 then e.stated
                when cardinality(fallback.amounts) > 0 then fallback.amounts
                when e.line_total is not null or e.subtotal is not null then array[0::numeric]
                else '{}'::numeric[] end,
           e.lines,
           cardinality(e.stated) > 1
               or (e.require_line_items and (e.lines = 0 or coalesce(e.incomplete_line, false)))
    from evidence e
    cross join lateral (
        select array(select distinct amount from (
            select round(base, 2) as amount from unnest(array[e.line_total, e.subtotal]) base where base <> 0
            union all
            select round(round(base, 2) + e.tax, 2) from unnest(array[e.line_total, e.subtotal]) base
            where base <> 0 and e.tax <> 0 and e.tax < round(base, 2)
              and not coalesce(e.line_total <> 0 and e.subtotal <> 0
                   and abs(e.line_total - (e.subtotal + e.tax)) <= 0.01
                   and round(base, 2) = round(e.line_total, 2), false)
        ) candidates order by amount) as amounts
    ) fallback
    order by e.idx;
$rules$;

create or replace function {{ reconciliation_function('match') }}(
    invoices jsonb, payments jsonb, tolerance double precision, days_window integer,
    as_of date, allow_future boolean, bank_keywords text[], criteria jsonb
)
returns table(outcome text, invoice_index integer, payment_index integer, score integer, reasons text[], confidence text)
language plpgsql stable as $rules$
declare
    candidate record;
    used_invoices integer[] := '{}';
    used_payments integer[] := '{}';
begin
    -- Confirm only a unique best match on both sides, then assign the remaining review pairs.
    for candidate in
        with evidence as (
            select i.idx as invoice_idx, p.idx as payment_idx,
                exists (select 1 from unnest(i.amounts) amount
                        where abs(amount - p.amount) <= greatest(tolerance, amount * {{ var('tolerancia_relativa_flujo') }})) as same_amount,
                p.rounded_amount = any(i.rounded_amounts) as exact_amount,
                length(i.number) >= 3 and strpos(p.search_reference, i.number) > 0 as same_number,
                exists (select 1 from unnest(i.parties) party
                        where length(party) >= 4 and party = any(p.words)) as same_party,
                i.issued is not null and p.paid is not null as has_dates,
                coalesce(p.paid between i.issued - {{ var('ventana_dias_antes') }} and i.issued + days_window, false) as same_date,
                not allow_future and coalesce(p.paid > as_of, false) as future,
                i.missing_required_fields or i.issued is null or p.paid is null
                    or i.currency = '' or p.currency = ''
                    or p.direction not in ('egreso', 'comprobante') as incomplete
            from jsonb_to_recordset(invoices) as i(
                idx integer, amounts double precision[], rounded_amounts double precision[], number text,
                parties text[], issued date, currency text, missing_required_fields boolean
            )
            cross join jsonb_to_recordset(payments) as p(
                idx integer, amount double precision, rounded_amount double precision, search_reference text,
                words text[], paid date, currency text, direction text
            )
            where cardinality(i.amounts) > 0
                and (i.missing_required_fields or (select max(amount) from unnest(i.amounts) amount) >= {{ var('umbral_sin_importe_flujo') }})
                and p.direction <> 'ingreso'
                and (i.currency = '' or p.currency = '' or i.currency = p.currency)
        ), scored as (
            select *,
                case when same_amount then (criteria->>'score_amount')::integer else 0 end
                + case when same_number then (criteria->>'score_reference')::integer else 0 end
                + case when same_party then (criteria->>'score_party')::integer else 0 end
                + case when same_date then (criteria->>'score_date')::integer
                       when has_dates then -(criteria->>'penalty_date')::integer else 0 end as points,
                array_remove(array[
                    case when same_amount then 'amount' end,
                    case when same_number then 'invoice number' end,
                    case when same_party then 'counterparty' end,
                    case when same_date then 'date' when has_dates then 'date outside the window' end,
                    case when future then 'future payment date' end,
                    case when incomplete then 'missing required fields' end
                ], null) as evidence_reasons
            from evidence
        ), eligible as (
            select *,
                points >= (criteria->>'match_threshold')::integer and exact_amount and same_amount
                    and (same_number or same_party) and not future and not incomplete as confirmable
            from scored
            where points >= (criteria->>'review_threshold')::integer
        ), ranked as (
            select *,
                rank() over (partition by invoice_idx, confirmable order by points desc) as invoice_rank,
                count(*) over (partition by invoice_idx, confirmable, points) as invoice_ties,
                rank() over (partition by payment_idx, confirmable order by points desc) as payment_rank,
                count(*) over (partition by payment_idx, confirmable, points) as payment_ties
            from eligible
        ), decided as (
            select *, confirmable and invoice_rank = 1 and invoice_ties = 1
                and payment_rank = 1 and payment_ties = 1 as confirmed
            from ranked
        )
        select * from decided order by confirmed desc, points desc, invoice_idx, payment_idx
    loop
        if candidate.invoice_idx = any(used_invoices) or candidate.payment_idx = any(used_payments) then
            continue;
        end if;
        used_invoices := array_append(used_invoices, candidate.invoice_idx);
        used_payments := array_append(used_payments, candidate.payment_idx);
        outcome := case when candidate.confirmed then 'matched' else 'review' end;
        invoice_index := candidate.invoice_idx;
        payment_index := candidate.payment_idx;
        score := candidate.points;
        reasons := candidate.evidence_reasons;
        if candidate.confirmable and not candidate.confirmed then
            reasons := array_append(reasons, 'ambiguous payment candidates');
        end if;
        confidence := case when candidate.confirmed then
            case when score >= (criteria->>'high_confidence')::integer then 'high' else 'medium' end
        end;
        return next;
    end loop;

    return query
    select case
            when i.missing_required_fields or cardinality(i.amounts) = 0 then 'incomplete'
            when (select max(amount) from unnest(i.amounts) amount) < {{ var('umbral_sin_importe_flujo') }} then 'no_charge'
            else 'pending'
        end, i.idx, null::integer, null::integer, null::text[], null::text
    from jsonb_to_recordset(invoices) as i(idx integer, amounts double precision[], missing_required_fields boolean)
    where not (i.idx = any(used_invoices))
    order by i.idx;

    return query
    select case
            when p.direction <> 'ingreso' and (p.paid is null or p.currency = '') then 'incomplete'
            when exists (select 1 from unnest(bank_keywords) keyword
                         where strpos(' ' || p.search_text, ' ' || keyword) > 0) then 'bank_charges'
            else 'unidentified'
        end, null::integer, p.idx, null::integer, null::text[], null::text
    from jsonb_to_recordset(payments) as p(idx integer, paid date, currency text, direction text, search_text text)
    where not (p.idx = any(used_payments))
    order by p.idx;
end;
$rules$;

create or replace function {{ reconciliation_function('validate') }}(
    extracted jsonb, registered jsonb, tolerance double precision
)
returns table(extracted_index integer, registered_index integer, reasons text[])
language plpgsql stable as $rules$
declare
    invoice record;
    used integer[] := '{}';
begin
    for invoice in
        select * from jsonb_to_recordset(extracted) as i(
            idx integer, number text, tax_id text, has_tax_id boolean,
            currency text, has_currency boolean, amounts double precision[]
        ) order by i.idx
    loop
        with comparisons as (
            select r.idx,
                length(invoice.number) >= 3 and invoice.number = r.number as same_number,
                invoice.has_tax_id and invoice.tax_id = r.tax_id as same_tax_id,
                exists (select 1 from unnest(invoice.amounts) a cross join unnest(r.amounts) b
                        where abs(a - b) <= tolerance) as same_amount
            from jsonb_to_recordset(registered) as r(
                idx integer, number text, tax_id text, has_tax_id boolean,
                currency text, has_currency boolean, amounts double precision[]
            )
            where not (r.idx = any(used))
                and (not invoice.has_currency or not r.has_currency or invoice.currency = r.currency)
                and (not invoice.has_tax_id or not r.has_tax_id or invoice.tax_id = r.tax_id)
        ), candidates as (
            select idx, array_remove(array[
                case when same_number then 'invoice number' end,
                case when same_amount then 'amount' end,
                case when same_tax_id then 'tax ID' end
            ], null) as candidate_reasons
            from comparisons
            where (same_number and (same_amount or same_tax_id)) or (same_amount and same_tax_id)
        )
        select c.idx, c.candidate_reasons into registered_index, reasons
        from candidates c
        order by cardinality(c.candidate_reasons) desc, c.idx
        limit 1;

        extracted_index := invoice.idx;
        if registered_index is not null then
            used := array_append(used, registered_index);
        end if;
        return next;
    end loop;
end;
$rules$;
{% endmacro %}

{% macro publicar_reglas_sql(query, legacy, legacy_schema, legacy_identifier) %}
{% set objects = var('reconciliation_objects') %}
{% set check_name = reconciliation_identifier(objects.operation_check) %}
set local lock_timeout = '15s';
select pg_advisory_xact_lock(hashtext('{{ legacy_schema }}.{{ reconciliation_identifier(legacy_identifier) }}'));
create schema if not exists {{ reconciliation_identifier(objects.schema) }};
create schema if not exists {{ reconciliation_identifier(legacy_schema) }};

-- Short-lived payloads shared by the MCP process and the dbt model.
create table if not exists {{ legacy }} (
    id uuid primary key,
    operation text not null constraint {{ check_name }} check (operation in ('match', 'validate', 'invoice_amounts')),
    payload jsonb not null,
    result jsonb,
    created_at timestamptz not null default now()
);

do $migration$
begin
    if exists (
        select 1 from pg_constraint
        where conrelid = '{{ legacy }}'::regclass
          and conname = '{{ check_name }}'
          and pg_get_constraintdef(oid) not like '%invoice_amounts%'
    ) then
        alter table {{ legacy }}
            drop constraint {{ check_name }},
            add constraint {{ check_name }}
                check (operation in ('match', 'validate', 'invoice_amounts'));
    end if;
end
$migration$;

{{ instalar_reglas_flujo_neon_sql() }}

-- Keep the client-side field mapping and workbook labels in sync with the deployed rules.
{% set contract = {} %}
{% for key in ['invoice_extraction_fields','criterios_flujo','ventana_dias_antes','ventana_dias_despues','tolerancia_monto','tolerancia_relativa_flujo'] %}
    {% do contract.update({key: var(key)}) %}
{% endfor %}
create or replace function {{ reconciliation_function('settings') }}() returns jsonb
language sql immutable as $contract$
    select '{{ tojson(contract) | replace("'", "''") }}'::jsonb
$contract$;

-- Older clients cannot send their workbook contract. Pin the version at cutover.
do $cutover$
begin
    if to_regprocedure('{{ reconciliation_function('baseline') }}()') is null then
        execute format(
            'create function {{ reconciliation_function('baseline') }}() returns jsonb language sql immutable as %L',
            format('select %L::jsonb', {{ reconciliation_function('settings') }}()::text)
        );
    end if;
end
$cutover$;

create or replace function {{ reconciliation_function('dispatch') }}(text, jsonb) returns jsonb
language sql stable set search_path = pg_catalog as $evaluate$
{{ query }}
$evaluate$;

-- Old clients only update rows where result is null. Resolve them on insert first.
create or replace function {{ reconciliation_function('on_insert') }}() returns trigger
language plpgsql set search_path = pg_catalog as $legacy$
begin
    if {{ reconciliation_function('baseline') }}() is distinct from {{ reconciliation_function('settings') }}() then
        raise exception 'Reconciliation client upgrade required';
    end if;
    new.result := {{ reconciliation_function('dispatch') }}(new.operation, new.payload);
    if new.result is null then
        raise exception 'Unsupported reconciliation operation';
    end if;
    return new;
end;
$legacy$;
create or replace trigger {{ reconciliation_identifier(objects.trigger) }}
before insert on {{ legacy }} for each row execute function {{ reconciliation_function('on_insert') }}();

-- Abort the whole publication if any operation fails to resolve its dependencies.
do $verify$
declare
    operation text;
begin
    foreach operation in array array['check', 'invoice_amounts', 'validate', 'match'] loop
        if {{ reconciliation_function('dispatch') }}(operation, '{"extractions":[],"invoices":[],"registered":[],"payments":[]}') is distinct from '[]'::jsonb then
            raise exception 'Unexpected response for %', operation;
        end if;
    end loop;
end
$verify$;
{% endmacro %}

{% materialization reconciliation_request, adapter='postgres' %}
  {% if target.name != 'neon' or not var('publish_reconciliation_rules', false) %}
      {{ exceptions.raise_compiler_error('Rule publication requires an explicit Neon deployment') }}
  {% endif %}
  {% call statement('main') %}
      {% set queue = var('reconciliation_objects').queue %}
      {% set legacy = source(queue.source, queue.table) %}
      {{ publicar_reglas_sql(sql, legacy, legacy.schema, legacy.identifier) }}
  {% endcall %}
  {{ adapter.commit() }}
  {{ return({'relations': []}) }}
{% endmaterialization %}
