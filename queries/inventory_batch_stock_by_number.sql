-- Quantities per item and warehouse of the batches with ONE batch number
-- (the same number may exist for several items). Quantities only: no costs.
SELECT T0.ItemCode, T0.WhsCode, T0.MdAbsEntry AS BatchEntry, T1.DistNumber AS Batch,
       T0.Quantity, T0.CommitQty
FROM OBTQ T0
INNER JOIN OBTN T1 ON T1.AbsEntry = T0.MdAbsEntry
WHERE T1.DistNumber = :BatchNumber
ORDER BY T0.ItemCode, T0.WhsCode
