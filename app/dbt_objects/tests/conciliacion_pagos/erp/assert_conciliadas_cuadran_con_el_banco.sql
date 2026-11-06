-- Every reconciled invoice is paid by a bank movement of exactly its total (fails = rows returned).
select factura, total, monto_banco
from {{ ref('rpt_conciliacion') }}
where resultado_codigo = 'MATCHED'
  and (monto_banco is null or monto_banco <> total)
