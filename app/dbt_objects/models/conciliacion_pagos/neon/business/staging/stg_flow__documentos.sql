{{ config(
    materialized='view',
    alias='stg_flow__documentos'
) }}

select
    id as documento_id,
    sha256,
    file_name as archivo,
    file_extension as extension,
    media_category as categoria_medio,
    mime_type,
    size_bytes,
    size_mb as peso_mb,
    origin as origen,
    product as producto,
    message_id as mensaje_id,
    batch_id as lote_id,
    status as estado,
    reject_reason as motivo_rechazo,
    times_received as veces_recibido,
    created_at as recibido_en,
    last_received_at as ultima_recepcion,
    updated_at as actualizado_en
from {{ source('ignite_flow', 'documents') }}
