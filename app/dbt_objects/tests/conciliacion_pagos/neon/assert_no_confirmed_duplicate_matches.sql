-- Identity keys are recorded when the issuer or payment reference can be verified.
with confirmed as (
    select m.invoice_identity, m.payment_identity
    from {{ source('ignite_flow', 'reconciliation_matches') }} as m
    join {{ source('ignite_flow', 'reconciliation_runs') }} as r on r.id = m.run_id
    where m.outcome = 'matched'
      and r.status = 'done'
)
select 'invoice' as item_type, invoice_identity as identity, count(*) as matches
from confirmed
where invoice_identity is not null
group by invoice_identity
having count(*) > 1
union all
select 'payment' as item_type, payment_identity as identity, count(*) as matches
from confirmed
where payment_identity is not null
group by payment_identity
having count(*) > 1
