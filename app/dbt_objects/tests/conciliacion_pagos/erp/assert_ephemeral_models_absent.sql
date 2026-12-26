{{ config(tags=['invoice_integrity']) }}

-- dbt inlines ephemeral models but does not retire views from previous deployments.
-- Report leftover objects for review. Never drop objects from a test.
select s.name as schema_name, o.name as object_name, o.type_desc
from sys.objects o
join sys.schemas s on s.schema_id = o.schema_id
where o.type in ('V', 'U') and (1 = 0
{% if execute %}
    {% for node in graph.nodes.values() if node.resource_type == 'model'
        and node.package_name == project_name and node.config.materialized == 'ephemeral'
        and node.database == target.database %}
    or (s.name = N'{{ node.schema | replace("'", "''") }}'
        and o.name = N'{{ node.alias | replace("'", "''") }}')
    {% endfor %}
{% endif %}
)
