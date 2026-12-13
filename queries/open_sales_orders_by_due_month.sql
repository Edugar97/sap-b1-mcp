-- Open sales orders per delivery date (ORDR.DocDueDate) within a date range.
-- The Service Layer refuses functions in GROUP BY (YEAR / MONTH), so SAP
-- groups per day and the connector adds the days up per month (see
-- [query.month_rollup] in catalog.toml).
-- Parameters: :FromDate and :ToDate (inclusive, YYYYMMDD).
SELECT
    T0.DocDueDate        AS DueDate,
    COUNT(T0.DocEntry)   AS OpenOrders,
    SUM(T0.DocTotal)     AS OpenTotal
FROM ORDR T0
WHERE T0.DocStatus = 'O'
  AND T0.DocDueDate >= :FromDate
  AND T0.DocDueDate <= :ToDate
GROUP BY T0.DocDueDate
ORDER BY T0.DocDueDate
