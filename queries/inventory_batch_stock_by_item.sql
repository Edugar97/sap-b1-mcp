-- Batch quantities of ONE item per warehouse (OBTQ) with the batch number (OBTN).
-- Quantities only: no cost columns (costs come from the Items entity, which
-- applies the SAP user's authorizations). Batch details (status, dates,
-- attributes) come from the BatchNumberDetails entity, keyed by BatchEntry.
SELECT T0.ItemCode, T0.WhsCode, T0.MdAbsEntry AS BatchEntry, T1.DistNumber AS Batch,
       T0.Quantity, T0.CommitQty
FROM OBTQ T0
INNER JOIN OBTN T1 ON T1.AbsEntry = T0.MdAbsEntry
WHERE T0.ItemCode = :ItemCode
ORDER BY T1.DistNumber, T0.WhsCode
