{#
  Language of the reconciliation result: English by default, Spanish only when asked for:
      .\run_dbt.ps1 -Target erp -Language es
  Column names stay as they are; only the values people read (results, criteria, labels) change.
#}
{% macro rpt_text(en, es) -%}
    N'{{ es if var('report_language', 'en') == 'es' else en }}'
{%- endmacro %}

{% macro rpt_column(en_column, es_column) -%}
    {{ es_column if var('report_language', 'en') == 'es' else en_column }}
{%- endmacro %}
