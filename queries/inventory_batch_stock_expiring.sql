-- Batch quantities per warehouse (with stock) of the batches whose expiration
-- date (OBTN.ExpDate) is between FromDate and ToDate inclusive, earliest
-- first. Quantities only: no costs.
SELECT T0.ItemCode, T0.WhsCode, T0.MdAbsEntry AS BatchEntry, T1.DistNumber AS Batch,
       T1.ExpDate, T0.Quantity, T0.CommitQty
FROM OBTQ T0
INNER JOIN OBTN T1 ON T1.AbsEntry = T0.MdAbsEntry
WHERE T1.ExpDate >= :FromDate AND T1.ExpDate <= :ToDate AND T0.Quantity > 0
ORDER BY T1.ExpDate, T0.ItemCode, T1.DistNumber, T0.WhsCode
