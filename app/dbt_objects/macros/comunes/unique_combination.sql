{#
  Generic test: a natural (business) key made of several columns is unique (fails = duplicated keys returned).
      data_tests:
        - unique_combination:
            arguments:
              columns: [proveedor_id, numero]
#}
{% test unique_combination(model, columns) %}
select {{ columns | join(', ') }}, count(*) as veces
from {{ model }}
group by {{ columns | join(', ') }}
having count(*) > 1
{% endtest %}
