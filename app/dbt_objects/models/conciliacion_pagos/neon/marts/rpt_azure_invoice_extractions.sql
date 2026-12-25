{{ config(
    materialized='view',
    alias='rpt_azure_invoice_extractions'
) }}

select
    id as extraction_id,
    jsonb_build_object(
        'extraction_id', id,
        'file_name', file_name,
        'processed_at', created_at,
        'template_used', template_used,
        'item_projection', case
            when lower(trim(template_used)) not in ('invoice_standard', 'factura', 'invoice_custom') then 'unsupported_template'
            when extracted_info::jsonb in ('[]'::jsonb, '{}'::jsonb) then 'empty_items'
            when jsonb_typeof(extracted_info::jsonb) in ('array','object') then 'projected_items'
            else 'incomplete_items' end,
        'file_type', file_type,
        'file_size_bytes', file_size_bytes,
        'llm_provider', llm_provider,
        'model_used', model_used,
        'duration_seconds', duration_seconds,
        'prompt_tokens', prompt_tokens,
        'completion_tokens', completion_tokens,
        'total_tokens', total_tokens,
        'extracted_info', extracted_info
    )::text as payload
from {{ source('ignite', 'extractions') }}
where template_used ilike '%invoice%' or template_used ilike '%factura%'
