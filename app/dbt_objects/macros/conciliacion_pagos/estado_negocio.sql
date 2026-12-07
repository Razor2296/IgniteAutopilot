{% macro campo_extraccion_presente(value) %}
coalesce(upper(btrim({{ value }})), '') not in ('', 'NO_ENCONTRADO', 'N/A', 'NULL', 'NONE', '-')
{% endmacro %}

{% macro estado_negocio(motivo) %}
case
    when {{ motivo }} in ('awaiting_processing', 'awaiting_payment') then 'pending'
    when {{ motivo }} in ('matched', 'bank_charge_recognized', 'no_amount_due') then 'conciliated'
    when {{ motivo }} = 'invalid_extraction' then 'rejected'
    else 'review'
end
{% endmacro %}
