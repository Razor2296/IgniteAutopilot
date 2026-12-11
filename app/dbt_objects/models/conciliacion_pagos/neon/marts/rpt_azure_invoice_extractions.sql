select
    id as extraction_id,
    jsonb_build_object(
        'extraction_id', id,
        'file_name', file_name,
        'processed_at', created_at,
        'template_used', template_used,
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
