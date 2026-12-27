{{ config(enabled=target.name in ['neon', 'azure_mirror'], severity='warn', tags=['invoice_integrity']) }}

-- One alert per extraction. Compare original text without guessing decimal or date formats.
-- A spelling or formatting difference requires review, never automatic exclusion.
{% set fields = ['Numero_Factura', 'Emisor', 'Moneda', 'Total_Factura'] %}
select extraction_id
from (
    select extraction_id
    {% for field in fields %}
        {% if target.name == 'neon' %}
        , nullif(upper(trim(fields ->> '{{ field }}')), '') as {{ field }}
        {% else %}
        , nullif(upper(ltrim(rtrim({{ field }}))), '') as {{ field }}
        {% endif %}
    {% endfor %}
    {% if target.name == 'neon' %}
    from {{ ref('rpt_azure_invoice_extraction_items') }}
    {% else %}
    from {{ source('mirror', 'invoice_extraction_items') }}
    {% endif %}
) as lines
group by extraction_id
having {% for field in fields %}count(distinct {{ field }}) > 1{% if not loop.last %} or {% endif %}{% endfor %}
