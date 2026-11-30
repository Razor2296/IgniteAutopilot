{# Register the Neon-only synthetic dbt seeds as Autopilot reconciliation sources. #}
{% macro registrar_fuentes_e2e_neon() %}
    {% if target.name != 'neon' %}
        {{ exceptions.raise_compiler_error('Synthetic E2E reconciliation sources can only be registered on the neon target.') }}
    {% endif %}

    {% set sources = [
        ('neon:autopilot_e2e.e2e_facturas', 'E2E synthetic invoices', 'invoices'),
        ('neon:autopilot_e2e.e2e_pagos', 'E2E synthetic payments', 'payments')
    ] %}
    {% for location, label, role in sources %}
        {% set statement %}
            insert into ignite_flow.reconciliation_sources (kind, location, label, role, enabled)
            values ('database', '{{ location }}', '{{ label }}', '{{ role }}', false)
            on conflict (location) do update
            set kind = excluded.kind, label = excluded.label, role = excluded.role, enabled = false
        {% endset %}
        {% do run_query(statement) %}
    {% endfor %}
    {{ log('Registered the two synthetic E2E sources as disabled in ignite_flow.reconciliation_sources.', info=true) }}
{% endmacro %}
