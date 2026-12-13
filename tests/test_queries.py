from pathlib import Path

import pytest

from src.queries import (ApprovedQuery, QueryCatalogError, QueryParam, build_param_list,
                         load_catalog, sql_placeholders, validate_select_sql)

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- #
# SELECT-only validation
# --------------------------------------------------------------------------- #
def test_select_cleaned_of_comments_and_trailing_semicolon():
    sql = "-- header\nSELECT a, /* inline */ b\n\nFROM T0 -- tail\n;\n"
    assert validate_select_sql(sql) == "SELECT a,   b\nFROM T0"


@pytest.mark.parametrize("sql", [
    "SELECT 1 FROM T0; SELECT 2 FROM T0",
    "SELECT 1 FROM T0;;",
    "SELECT 1 FROM T0; DROP TABLE T0",
    "SELECT 1 FROM T0 /* x */ ; DELETE FROM T0",
])
def test_multiple_statements_are_rejected(sql):
    with pytest.raises(QueryCatalogError, match="one SQL statement"):
        validate_select_sql(sql)


@pytest.mark.parametrize("sql", [
    "DELETE FROM T0",
    "  /* looks harmless */ UPDATE T0 SET A = 1",
    "-- SELECT\nINSERT INTO T0 VALUES (1)",
    "WITH X AS (SELECT 1 FROM T0) SELECT * FROM X",
    "CALL SOME_PROCEDURE()",
    "(SELECT 1 FROM T0)",
])
def test_non_select_statements_are_rejected(sql):
    with pytest.raises(QueryCatalogError, match="Only SELECT"):
        validate_select_sql(sql)


@pytest.mark.parametrize("sql,keyword", [
    ("SELECT * INTO T1 FROM T0", "INTO"),
    ("SELECT * FROM T0 FOR UPDATE", "UPDATE"),
    ("SELECT (DELETE FROM T0) FROM T1", "DELETE"),
    ("select a from t0 where exists (select 1 from t1) union select drop from t2", "DROP"),
])
def test_forbidden_keywords_inside_select_are_rejected(sql, keyword):
    with pytest.raises(QueryCatalogError, match=keyword):
        validate_select_sql(sql)


@pytest.mark.parametrize("sql", [
    "SELECT ';' AS A FROM T0",
    "SELECT 'DELETE; DROP' AS A FROM T0",
    'SELECT T0."UpdateDate", T0.CreateDate FROM T0',
    "SELECT A FROM T0 -- ; DROP TABLE T0",
    "SELECT A FROM T0 /* ; DELETE FROM T0 */",
    "SELECT 'it''s' AS A FROM T0",
])
def test_harmless_text_in_literals_and_comments_allowed(sql):
    assert validate_select_sql(sql).startswith("SELECT")


@pytest.mark.parametrize("sql", ["", "  -- only a comment\n", "/* nothing */",
                                 "SELECT 'open", "SELECT 1 /* open"])
def test_empty_or_unterminated_sql_rejected(sql):
    with pytest.raises(QueryCatalogError):
        validate_select_sql(sql)


def test_placeholders_ignore_literals_comments_and_casts():
    sql = ("SELECT A::INT FROM T0 WHERE B = :First AND C = ':NotParam' "
           "-- :Comment\n AND D = :Second AND E = :First")
    assert sql_placeholders(sql) == ["First", "Second"]


# --------------------------------------------------------------------------- #
# Parameters
# --------------------------------------------------------------------------- #
def make_query(*params):
    return ApprovedQuery("MCP_TEST", "Test", "", "SELECT 1 FROM T0", tuple(params))


DATE = QueryParam("FromDate", "date")
NUM = QueryParam("Count", "int")
DEC = QueryParam("Amount", "decimal")
TXT = QueryParam("Code", "text", max_length=10)


def test_param_list_built_in_catalog_order_with_quoting():
    q = make_query(DATE, NUM, DEC, TXT)
    values = {"Code": "C-001", "Amount": 12.5, "Count": "7", "FromDate": "20240131"}
    assert build_param_list(q, values) == "FromDate='20240131'&Count=7&Amount=12.5&Code='C-001'"


def test_query_without_params_gives_empty_param_list():
    assert build_param_list(make_query(), None) == ""


@pytest.mark.parametrize("value", ["2024-01-31", "2024131", "20241331", "20240230",
                                   20240131, "", "20240131'&X='1"])
def test_bad_dates_are_rejected(value):
    with pytest.raises(QueryCatalogError, match="FromDate"):
        build_param_list(make_query(DATE), {"FromDate": value})


@pytest.mark.parametrize("value", ["1.5", "1e3", "abc", True, 1.0, "7 OR 1=1", "1" * 19])
def test_bad_ints_are_rejected(value):
    with pytest.raises(QueryCatalogError, match="Count"):
        build_param_list(make_query(NUM), {"Count": value})


@pytest.mark.parametrize("value,expected", [(3, "3"), (-2.25, "-2.25"), ("10.500000", "10.500000")])
def test_good_decimals(value, expected):
    assert build_param_list(make_query(DEC), {"Amount": value}) == f"Amount={expected}"


@pytest.mark.parametrize("value", ["1,5", "1e3", float("nan"), float("inf"), "1.1234567",
                                   "5&Other=1", False])
def test_bad_decimals_are_rejected(value):
    with pytest.raises(QueryCatalogError, match="Amount"):
        build_param_list(make_query(DEC), {"Amount": value})


@pytest.mark.parametrize("value", [
    "x'&Other='y",          # break out of the quotes and add a parameter
    "abc' OR '1'='1",       # classic SQL injection
    "a&b",                  # parameter separator
    "a=b",                  # key/value separator
    "a\\'b",                # backslash escape attempt
    "line\nbreak",          # control character
    "tab\there",
])
def test_text_injection_attempts_are_rejected(value):
    wide = QueryParam("Code", "text", max_length=100)  # so the length check is not what stops it
    with pytest.raises(QueryCatalogError, match="not allowed"):
        build_param_list(make_query(wide), {"Code": value})


def test_text_length_and_type_are_checked():
    with pytest.raises(QueryCatalogError, match="longer than 10"):
        build_param_list(make_query(TXT), {"Code": "x" * 11})
    with pytest.raises(QueryCatalogError, match="expected text"):
        build_param_list(make_query(TXT), {"Code": 5})


def test_pattern_params_take_wildcards_but_not_empty_or_injection():
    pat = QueryParam("Code", "pattern", max_length=20)
    # The Service Layer URL-decodes ParamList: '%' travels as %25.
    assert build_param_list(make_query(pat), {"Code": "%"}) == "Code='%25'"
    assert build_param_list(make_query(pat), {"Code": "AB_%"}) == "Code='AB_%25'"
    with pytest.raises(QueryCatalogError, match="'%' for all"):
        build_param_list(make_query(pat), {"Code": ""})
    with pytest.raises(QueryCatalogError, match="not allowed"):
        build_param_list(make_query(pat), {"Code": "%' OR '1'='1"})
    assert make_query(pat).describe()["params"]["Code"]["max_length"] == 20


def test_unknown_and_missing_params_are_rejected():
    q = make_query(DATE, NUM)
    with pytest.raises(QueryCatalogError, match="Unknown parameter"):
        build_param_list(q, {"FromDate": "20240101", "Count": 1, "Extra": "1"})
    with pytest.raises(QueryCatalogError, match=r"Missing parameter.*Count"):
        build_param_list(q, {"FromDate": "20240101"})


# --------------------------------------------------------------------------- #
# Catalog
# --------------------------------------------------------------------------- #
def write_catalog(tmp_path, entry, sql="SELECT A FROM T0 WHERE B = :P1"):
    (tmp_path / "q.sql").write_text(sql, encoding="utf-8")
    (tmp_path / "catalog.toml").write_text(entry, encoding="utf-8")
    return tmp_path / "catalog.toml"


GOOD_ENTRY = """
[[query]]
code = "MCP_GOOD"
name = "Good"
description = "A test query."
file = "q.sql"
[query.params.P1]
type = "text"
max_length = 5
"""


def test_catalog_loads_valid_entry(tmp_path):
    q = load_catalog(write_catalog(tmp_path, GOOD_ENTRY))["MCP_GOOD"]
    assert q.param_names == "P1" and q.params[0].max_length == 5
    assert q.describe()["params"] == {"P1": {"type": "text", "description": "", "max_length": 5}}


@pytest.mark.parametrize("change,message", [
    (("MCP_GOOD", "LEGACY_X"), "must start with MCP_"),
    (("MCP_GOOD", "mcp_lower"), "must start with MCP_"),
    (("MCP_GOOD", "MCP_" + "X" * 27), "30 characters"),
    (('type = "text"', 'type = "sql"'), "expected one of"),
    (("max_length = 5", "max_length = 999"), "max_length"),
    (('file = "q.sql"', 'file = "../q.sql"'), "next to the catalog"),
    (('file = "q.sql"', 'file = "missing.sql"'), "SQL file not found"),
    (("[query.params.P1]", "[query.params.P2]"), "do not match"),
])
def test_catalog_rejects_bad_entries(tmp_path, change, message):
    with pytest.raises(QueryCatalogError, match=message):
        load_catalog(write_catalog(tmp_path, GOOD_ENTRY.replace(*change)))


def test_catalog_rejects_non_select_sql_and_duplicates(tmp_path):
    with pytest.raises(QueryCatalogError, match="Only SELECT"):
        load_catalog(write_catalog(tmp_path, GOOD_ENTRY, sql="DELETE FROM T0 WHERE B = :P1"))
    with pytest.raises(QueryCatalogError, match="Duplicate"):
        load_catalog(write_catalog(tmp_path, GOOD_ENTRY + GOOD_ENTRY))


def test_project_catalog_valid():
    catalog = load_catalog(ROOT / "queries" / "catalog.toml")
    assert catalog and all(code.startswith("MCP_") for code in catalog)
    sample = catalog["MCP_SO_OPEN_BY_DUE_MONTH"]
    assert sample.param_names == "FromDate,ToDate"
    assert "--" not in sample.sql and sample.sql.startswith("SELECT")
    assert "U_" not in sample.sql
