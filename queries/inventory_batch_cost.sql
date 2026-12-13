-- Stock value per item and warehouse of the items valued by batch
-- (OITM.EvalSystem 'B'), from the warehouse journal (OINM): total quantity
-- (in - out) and total cost (TransValue, once per journal line). This is
-- the value SAP's stock audit report shows; it includes the value-only
-- lines without batch detail (e.g. production order costs), which a sum of
-- batch quantity x CalcPrice would miss. Unit cost = TransValue /
-- (InQty - OutQty), computed by the connector and applied to each batch.
-- CONTAINS COSTS: the connector runs it only for users that SAP lets see
-- item costs through the Items entity (see src/inventory.py).
-- Parameters (LIKE patterns, '%' = all): :ItemCode, :Warehouse.
SELECT
    T0.ItemCode,
    T0.Warehouse        AS WhsCode,
    SUM(T0.InQty)       AS InQty,
    SUM(T0.OutQty)      AS OutQty,
    SUM(T0.TransValue)  AS TransValue,
    COUNT(T0.TransNum)  AS Moves
FROM OINM T0
INNER JOIN OITM T1 ON T1.ItemCode = T0.ItemCode
WHERE T1.EvalSystem = 'B'
  AND T0.ItemCode LIKE :ItemCode
  AND T0.Warehouse LIKE :Warehouse
GROUP BY T0.ItemCode, T0.Warehouse
ORDER BY T0.ItemCode, T0.Warehouse
