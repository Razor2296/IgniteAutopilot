select
    id as documento_id,
    sha256,
    file_name as archivo,
    mime_type,
    size_bytes,
    origin as origen,
    product as producto,
    message_id as mensaje_id,
    batch_id as lote_id,
    status as estado,
    reject_reason as motivo_rechazo,
    created_at as recibido_en,
    updated_at as actualizado_en
from {{ source('ignite_flow', 'documents') }}
