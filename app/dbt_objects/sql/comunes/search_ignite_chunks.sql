select ie.id, ie.file_name, ie.template_used, ie.created_at, c.content, 1 - (c.embedding <=> %s::vector) as score
from ignite.extraction_chunks c join ignite.extractions ie on ie.id = c.extraction_id
order by c.embedding <=> %s::vector limit %s
