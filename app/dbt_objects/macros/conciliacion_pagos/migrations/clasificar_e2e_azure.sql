{% macro clasificar_e2e_azure(apply=false) %}
    {% if target.name != 'azure_mirror' %}
        {{ exceptions.raise_compiler_error('Expected azure_mirror') }}
    {% endif %}
    {% set runs = source('mirror', 'reconciliation_runs').include(database=false) %}
    {% set outcomes = ref('reconciliation_outcomes').include(database=false) %}
    {% set legacy_name = outcomes.schema ~ '.' ~ outcomes.identifier %}
    {% call statement('classify_azure', auto_begin=False) %}
    set nocount on;
    set xact_abort on;
    set lock_timeout 5000;
    begin transaction;
    declare @id uniqueidentifier='9b8c8b26-c8b7-4d15-975e-c7488b6b7c93',
            @keep uniqueidentifier='54c5d195-5d80-4371-8bed-87d4d47bfa98',
            @before nvarchar(max), @after nvarchar(max), @i int=0;
    select @before=outcomes from {{ runs }} with (updlock,holdlock)
    where run_id=@id and is_test=0 and mirror_version=0;
    if @before is null or (select count(*) from openjson(@before))<>5
        throw 50110, 'Unexpected mixed snapshot.', 1;
    declare @expected table (pos int primary key, extraction uniqueidentifier);
    insert into @expected values
        (0,'77597394-fb3a-45f4-a884-16b0f2652397'),(1,'fd1e2bf7-9940-4a70-9285-dcc4500ba035'),
        (2,'8534d1a7-fa02-4642-916f-64bb6c2cc3ef'),(3,'f579458c-59dc-45b1-a322-efbc73ff3bae'),(4,@keep);
    if exists (
        select pos, extraction, 'not_in_registry', case when pos=4 then '' else 'FAC-2026-001' end
        from @expected
        except
        select convert(int,j.[key]), convert(uniqueidentifier,json_value(j.value,'$.extraction_id')),
               json_value(j.value,'$.outcome'), json_value(j.value,'$.invoice_number')
        from openjson(@before) j where json_value(j.value,'$.superseded_by_run_id') is null
    ) throw 50111, 'Mixed run evidence changed.', 1;
    set @after=@before;
    while @i<4
    begin
        declare @path nvarchar(64)=concat('$[',@i,'].is_test');
        set @after=json_modify(@after,@path,cast(1 as bit));
        set @i+=1;
    end;
    if @before<>@after update {{ runs }} set outcomes=@after where run_id=@id;

    -- Patch only the two clauses from 04_neon_mirror.sql and retain existing grants.
    declare @view nvarchar(max)=object_definition(object_id(N'{{ outcomes }}'));
    if @view is null throw 50112, 'Missing outcomes view.', 1;
    if charindex('ISNULL(o.is_test, 0) = 0',@view)=0
    begin
        if charindex('extraction_id uniqueidentifier,',@view)=0
           or charindex('WHERE r.is_test = 0 AND o.superseded_by_run_id IS NULL',@view)=0
           or charindex('VIEW {{ legacy_name | replace("'", "''") }}',@view)=0
            throw 50113, 'Unexpected outcomes view definition.', 1;
        set @view=N'ALTER '+substring(@view,charindex('VIEW {{ legacy_name | replace("'", "''") }}',@view),len(@view));
        set @view=replace(@view,'extraction_id uniqueidentifier,','extraction_id uniqueidentifier, is_test bit,');
        set @view=replace(@view,'WHERE r.is_test = 0 AND o.superseded_by_run_id IS NULL',
                          'WHERE r.is_test = 0 AND ISNULL(o.is_test, 0) = 0 AND o.superseded_by_run_id IS NULL');
        exec sys.sp_executesql @view;
    end;
    if (select count(*) from {{ outcomes }} where run_id=@id)<>1
        or not exists (select 1 from {{ outcomes }} where run_id=@id and extraction_id=@keep)
        throw 50114, 'Unexpected operational visibility.', 1;
    {% if apply is sameas true %}commit{% else %}rollback{% endif %} transaction;
    {% endcall %}
{% endmacro %}
