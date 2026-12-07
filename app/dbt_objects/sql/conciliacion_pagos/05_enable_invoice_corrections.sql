-- Run only after applying the current flow schema and upgrading every flow writer.
-- Until this migration, the old indexes continue to protect the mixed deployment.
begin;
do $$
begin
    if to_regclass('ignite_flow.active_matches_invoice_identity_uidx') is null
       or to_regclass('ignite_flow.active_matches_payment_identity_uidx') is null then
        raise exception 'Apply the active settlement indexes before enabling invoice corrections';
    end if;
end
$$;
drop index if exists ignite_flow.matches_invoice_identity_uidx;
drop index if exists ignite_flow.matches_payment_identity_uidx;
commit;
