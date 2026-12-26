{{ config(
    materialized='reconciliation_request',
    alias='int_ejecutar_conciliacion',
    tags=['conciliacion_documentos'],
    enabled=var('reconciliation_request_id', none) is not none
) }}

{% set request_id = var('reconciliation_request_id', none) %}
{% if request_id %}
{% if not modules.re.fullmatch('[0-9a-f]{32}', request_id) %}
    {{ exceptions.raise_compiler_error('Invalid reconciliation request ID') }}
{% endif %}

update {{ source('ignite_flow', 'reconciliation_requests') }} request
set result = case request.operation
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
where request.id = '{{ request_id }}'::uuid and request.result is null
{% endif %}
