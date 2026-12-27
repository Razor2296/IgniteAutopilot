{# One-time correction. Preview rolls back both DDL and data. Keep each database atomic. #}
{% macro clasificar_e2e_historico(apply=false) %}
    {% if target.name == 'neon' %}
        {% call statement('classify_neon', auto_begin=False) %}
        begin;
        set local lock_timeout = '5s';
        set local statement_timeout = '45s';
        {% for name in ['stg_flow__cruces','int_flow_mirror_outcomes','rpt_flow_duplicados_confirmados'] %}
            {% set node = graph.nodes['model.' ~ project_name ~ '.' ~ name] %}
            create or replace view {{ ref(name) }} as
            {{ render(node.raw_code.split('}}', 1)[1]) }};
        {% endfor %}
        do $repair$
        declare
            item record;
            actual text;
            total integer;
        begin
            -- Fingerprints cover every match, including the two unrelated documents.
            for item in select * from (values
                ('7ba4f776-149d-4854-a04d-a54d92d9091d'::uuid,'ba73eee2ce67b9cb902df13a81716e51',null::uuid),
                ('cdf645ea-a818-4aa3-aed9-ed189c82e33b','b9ddcf31e1e049bb0479e740519a4ae4',null),
                ('fa8e6fc7-4941-498d-9ea3-f59316102454','c0649c7c96f7e52114b9753eb9b14012',null),
                ('fbc5b310-a834-4fec-a8f1-1da7333f4927','417197f36990af713f67a50094f615d0',null),
                ('d99d8bce-bd83-4cbf-932a-bf4b856079e5','04162d391055fa9b3bb7bae56985be55','221adfb6-720a-47ad-982f-c2af82e62b88'),
                ('9b8c8b26-c8b7-4d15-975e-c7488b6b7c93','9a170f99a6499312449f5b19ca18debe','df056268-29f1-4d8f-835a-5228165d8b6c')
            ) t(run_id, fingerprint, keep_id) order by run_id loop
                perform 1 from {{ source('ignite_flow', 'reconciliation_runs') }} r
                where r.id=item.run_id and r.status='done' and r.product='autopilot'
                  and r.report_ready and not r.azure_mirror_pending and r.mirror_version=0
                  and r.approval_log is null and r.owner_proposal is null
                  and (not r.es_prueba or item.keep_id is null) for update;
                if not found then raise exception 'Run changed: %', item.run_id; end if;
                perform 1 from {{ source('ignite_flow', 'reconciliation_matches') }} m where m.run_id=item.run_id for update;
                select md5(string_agg(
                    case when item.keep_id is not null and m.id<>item.keep_id and m.details->>'legacy_scope'='synthetic_e2e'
                         then jsonb_set(to_jsonb(m),'{details}',m.details - 'legacy_scope')
                         else to_jsonb(m) end::text, ',' order by m.id))
                into actual from {{ source('ignite_flow', 'reconciliation_matches') }} m where m.run_id=item.run_id;
                if actual is distinct from item.fingerprint or exists (
                    select 1 from {{ source('ignite_flow', 'reconciliation_matches') }} where superseded_by_run_id=item.run_id
                ) then raise exception 'Match evidence changed: %', item.run_id; end if;
                if item.keep_id is null then
                    update {{ source('ignite_flow', 'reconciliation_runs') }}
                    set es_prueba=true, summary=jsonb_build_object('legacy_summary',summary)::text
                    where id=item.run_id and not es_prueba and summary like 'Reconciliation%';
                    perform 1 from {{ source('ignite_flow', 'reconciliation_runs') }}
                    where id=item.run_id and es_prueba and summary::jsonb ? 'legacy_summary';
                    if not found then raise exception 'Unexpected summary: %', item.run_id; end if;
                else
                    update {{ source('ignite_flow', 'reconciliation_matches') }}
                    set details=details || '{"legacy_scope":"synthetic_e2e"}'::jsonb
                    where run_id=item.run_id and id<>item.keep_id and not (details ? 'legacy_scope');
                end if;
                select count(*) into total from {{ ref('stg_flow__cruces') }} where corrida_id=item.run_id;
                if total <> (case when item.keep_id is null then 0 else 1 end)
                   or (item.keep_id is not null and not exists (
                       select from {{ ref('stg_flow__cruces') }} where cruce_id=item.keep_id
                   )) then raise exception 'Unexpected visibility: %', item.run_id; end if;
            end loop;
        end $repair$;
        {% if apply is sameas true %}commit{% else %}rollback{% endif %};
        {% endcall %}
    {% elif target.name == 'azure_mirror' %}
        {{ clasificar_e2e_azure(apply) }}
    {% else %}
        {{ exceptions.raise_compiler_error('Expected neon or azure_mirror') }}
    {% endif %}
{% endmacro %}
