{{ config(
    materialized='reconciliation_request',
    alias='int_ejecutar_conciliacion',
    tags=['conciliacion_documentos'],
    enabled=var('publish_reconciliation_rules', false)
) }}

-- The legacy queue stays in the graph for clients installed before the direct SQL interface.
{% set queue = var('reconciliation_objects').queue %}
-- depends_on: {{ source(queue.source, queue.table) }}
select case request.operation
    when 'check' then '[]'::jsonb
    when 'invoice_amounts' then (
        select coalesce(jsonb_agg(to_jsonb(row) || jsonb_build_object(
            'unreadable', jsonb_array_length(request.payload->'extractions'->row.idx->'rows') = 0
        )), '[]'::jsonb)
        from {{ reconciliation_function('amounts') }}(request.payload->'extractions') row
    )
    when 'validate' then (
        select coalesce(jsonb_agg(to_jsonb(row)), '[]'::jsonb)
        from {{ reconciliation_function('validate') }}(
            request.payload->'invoices', request.payload->'registered',
            coalesce((request.payload->>'tolerance')::double precision, {{ var('tolerancia_monto') }})
        ) row
    )
    when 'match' then (
        select coalesce(jsonb_agg(to_jsonb(row) || jsonb_build_object(
            'needs_attention', row.outcome in ('review', 'incomplete')
        )), '[]'::jsonb)
        from {{ reconciliation_function('match') }}(
            request.payload->'invoices', request.payload->'payments',
            coalesce((request.payload->>'tolerance')::double precision, {{ var('tolerancia_monto') }}),
            coalesce((request.payload->>'days_window')::integer, {{ var('ventana_dias_despues') }}),
            coalesce((request.payload->>'as_of')::date, current_date),
            coalesce((request.payload->>'allow_future')::boolean, false),
            array(select jsonb_array_elements_text(coalesce(
                nullif(request.payload->'bank_keywords', 'null'::jsonb), '{{ tojson(var("cargos_bancarios_flujo")) | replace("'", "''") }}'::jsonb
            ))),
            '{{ tojson(var("criterios_flujo")) }}'::jsonb
        ) row
    )
end
from (select $1 as operation, $2 as payload) request
