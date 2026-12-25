{{ config(
    materialized='view',
    alias='rpt_flow_resumen_vigente'
) }}

-- Count current business states, never sum amounts across currencies.
select c.motivo_estado_negocio as estado, count(*) as resultados
from {{ ref('rpt_flow_cruce_erp') }} c
join {{ ref('rpt_flow_resumen_historico') }} h using (corrida_id)
group by c.motivo_estado_negocio
