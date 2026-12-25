{{ config(
    materialized='view',
    alias='stg_flow__mensajes'
) }}

select
    id as mensaje_id,
    message_id,
    sender as remitente,
    subject as asunto,
    received_at as recibido_en,
    status as estado,
    reject_reason as motivo_rechazo,
    batch_id as lote_id
from {{ source('ignite_flow', 'inbound_messages') }}
