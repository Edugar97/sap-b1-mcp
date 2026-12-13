-- Stock movements of batch-managed items with their cost, one row per
-- movement line and batch (warehouse journal OINM + batch log OITL / ITL1).
-- A line that moves several batches gives one row per batch: its value is
-- BatchQty x CalcPrice (computed by the connector), never the line's
-- TransValue repeated on every batch. Lines without batch detail (e.g. a
-- revaluation) come with BatchQty empty and keep TransValue.
-- CONTAINS COSTS: the connector runs it only for users that SAP lets see
-- item costs through the Items entity (see src/inventory.py).
-- Parameters: :FromDate, :ToDate (YYYYMMDD, inclusive); LIKE patterns
-- ('%' = all): :ItemCode, :Warehouse, :Batch. Lines without batch detail
-- always come back (the Service Layer refuses IFNULL here); the connector
-- drops them when a batch is asked for.
SELECT
    T0.DocDate,
    T0.TransNum,
    T0.ItemCode,
    T0.Warehouse  AS WhsCode,
    T0.TransType,
    T0.BASE_REF   AS DocNum,
    T5.DocNum     AS ProductionOrder,
    T4.AbsEntry   AS BatchEntry,
    T4.DistNumber AS Batch,
    T0.InQty,
    T0.OutQty,
    T3.Quantity   AS BatchQty,
    T0.CalcPrice,
    T0.TransValue,
    T0.JrnlMemo
FROM OINM T0
INNER JOIN OITM T1 ON T1.ItemCode = T0.ItemCode
LEFT JOIN OITL T2 ON T2.DocType = T0.TransType AND T2.DocEntry = T0.CreatedBy
                 AND T2.DocLine = T0.DocLineNum AND T2.ItemCode = T0.ItemCode
                 AND T2.LocCode = T0.Warehouse AND T2.StockEff = 1
LEFT JOIN ITL1 T3 ON T3.LogEntry = T2.LogEntry
LEFT JOIN OBTN T4 ON T4.ItemCode = T3.ItemCode AND T4.SysNumber = T3.SysNumber
LEFT JOIN OWOR T5 ON T5.DocEntry = T0.AppObjAbs AND T0.ApplObj = 202
WHERE T1.ManBtchNum = 'Y'
  AND T0.DocDate >= :FromDate
  AND T0.DocDate <= :ToDate
  AND T0.ItemCode LIKE :ItemCode
  AND T0.Warehouse LIKE :Warehouse
  AND (T4.DistNumber LIKE :Batch OR T4.DistNumber IS NULL)
ORDER BY T0.ItemCode, T0.DocDate, T0.TransNum, T4.DistNumber
