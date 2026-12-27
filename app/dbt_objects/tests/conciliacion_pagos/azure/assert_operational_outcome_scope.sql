{{ config(enabled=target.name == 'azure_mirror', tags=['invoice_integrity']) }}

-- Mixed runs retain their full audit snapshot. Only active operational outcomes are visible.
select r.run_id
from {{ target.schema }}.reconciliation_runs r
cross apply (
    select count_big(*) as eligible
    from openjson(r.outcomes) with (is_test bit, superseded_by_run_id uniqueidentifier) o
    where r.is_test = 0 and isnull(o.is_test, 0) = 0 and o.superseded_by_run_id is null
) expected
cross apply (
    select count_big(*) as visible
    from {{ target.schema }}.reconciliation_outcomes v
    where v.run_id = r.run_id
) actual
where expected.eligible <> actual.visible
