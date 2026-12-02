{{ config(tags=['duplicate_monitor']) }}

select item_type, identity, matches, run_ids
from {{ ref('rpt_flow_duplicados_confirmados') }}
