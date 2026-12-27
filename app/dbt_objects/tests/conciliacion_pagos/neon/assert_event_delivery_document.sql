-- A document can have multiple deliveries, but its selected event must belong to it.
select d.id, d.eventgrid_event_id
from {{ source('ignite_flow', 'documents') }} d
where d.eventgrid_event_id <> ''
  and not exists (
      select 1
      from {{ source('ignite_flow', 'event_deliveries') }} e
      where e.event_id = d.eventgrid_event_id and e.document_id = d.id
  )
