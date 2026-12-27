{# Register the Neon-only synthetic dbt seeds as Autopilot reconciliation sources. #}
{% macro registrar_fuentes_e2e_neon() %}
    {% if target.name != 'neon' %}
        {{ exceptions.raise_compiler_error('Synthetic E2E reconciliation sources can only be registered on the neon target.') }}
    {% endif %}

    {% set sources = [
        (ref('e2e_facturas'), 'E2E synthetic invoices', 'invoices'),
        (ref('e2e_pagos'), 'E2E synthetic payments', 'payments')
    ] %}
    {% for seed, label, role in sources %}
        {% set location = 'neon:' ~ seed.schema ~ '.' ~ seed.identifier %}
        {% set statement %}
            insert into {{ source('ignite_flow', 'reconciliation_sources') }} (kind, location, label, role, enabled)
            values ('database', '{{ location | replace("'", "''") }}', '{{ label }}', '{{ role }}', false)
            on conflict (location) do update
            set kind = excluded.kind, label = excluded.label, role = excluded.role, enabled = false
        {% endset %}
        {% do run_query(statement) %}
    {% endfor %}
    {{ log('Registered both synthetic E2E sources as disabled.', info=true) }}
{% endmacro %}
