{# Repair the four summaries classified before JSON conversion was added.
   The decision guard reads OLD.summary as JSON. Adapt that read only for the
   verified plain-text rows inside this transaction and restore its definition.
   No trigger is disabled and no decision, proposal or vote is changed. #}
{% macro normalizar_resumen_e2e(apply=false) %}
    {% if target.name != 'neon' %}
        {{ exceptions.raise_compiler_error('Expected neon') }}
    {% endif %}
    {% call statement('normalize_legacy', auto_begin=False) %}
    begin;
    set local lock_timeout = '5s';
    set local statement_timeout = '20s';
    do $repair$
    declare
        guard_oid regprocedure := format('%I.guard_payment_decision()',
            '{{ source("ignite_flow", "reconciliation_runs").schema | replace("'", "''") }}')::regprocedure;
        original text := pg_get_functiondef(guard_oid);
        adapted text;
        item record;
        saved text;
        current_summary text;
    begin
        for item in select * from (values
            ('7ba4f776-149d-4854-a04d-a54d92d9091d'::uuid,'54313c8cb07e4aa8c00c246690391cdb'),
            ('cdf645ea-a818-4aa3-aed9-ed189c82e33b','ceb3c34655d80e8af2dbbb798cfa71da'),
            ('fa8e6fc7-4941-498d-9ea3-f59316102454','1db3d697743f1c9b0e148e5f0387c17c'),
            ('fbc5b310-a834-4fec-a8f1-1da7333f4927','30a1d0a9f26207c3f6a12d2da2df7dcc')
        ) t(id, fingerprint) order by id loop
            select summary into strict saved from {{ source('ignite_flow', 'reconciliation_runs') }}
            where id=item.id and product='autopilot' and status='done' and es_prueba
              and approval_log is null and owner_proposal is null and not azure_mirror_pending
              and mirror_version=0 for update;
            if saved like 'Reconciliation%' and md5(saved)=item.fingerprint then
                adapted := replace(original, 'old.summary::jsonb', format(
                    '(case when old.id=%L::uuid and md5(old.summary)=%L then jsonb_build_object(''legacy_summary'',old.summary) else old.summary::jsonb end)',
                    item.id, item.fingerprint));
                if adapted=original then raise exception 'Unknown guard definition'; end if;
                execute adapted;
                update {{ source('ignite_flow', 'reconciliation_runs') }} set summary=jsonb_build_object('legacy_summary',saved)::text
                where id=item.id returning summary into strict current_summary;
                execute original;
                if current_summary::jsonb->>'legacy_summary' is distinct from saved then
                    raise exception 'Summary mismatch';
                end if;
            elsif md5(saved::jsonb->>'legacy_summary') is distinct from item.fingerprint then
                raise exception 'Unrecognized summary: %', item.id;
            end if;
        end loop;
        if pg_get_functiondef(guard_oid) is distinct from original then
            raise exception 'Decision guard changed';
        end if;
    end $repair$;
    {% if apply is sameas true %}commit{% else %}rollback{% endif %};
    {% endcall %}
{% endmacro %}
