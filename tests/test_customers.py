"""Customer identification by NRC or name. Invented data only."""
import logging
from pathlib import Path

import httpx
import pytest
from mcp.server.mcpserver.exceptions import ToolError

import src.server as srv
from src.customers import (GENERIC_NAME_WORDS, CustomerConfigError, load_nrc_field,
                           match_by_name, match_by_nrc, normalize_nrc, normalize_text,
                           search_word, significant_words)
from src.service_layer import ServiceLayerClient

FIELD = "TaxRegNo"
CUSTOMERS = [
    {"CardCode": "C001", "CardName": "AGRICOLA DEMO, S.A. DE C.V.", "CardType": "cCustomer",
     FIELD: "999123-4"},
    {"CardCode": "C002", "CardName": "ASOC. COOP. DE PRODUCCION AGROP. FINCA LOS ORBES DE R.L.",
     "CardType": "cCustomer", FIELD: " 999 876-5 "},
    {"CardCode": "C003", "CardName": "FINCA COMETA, S.A. DE C.V.", "CardType": "cCustomer",
     FIELD: "999555-1"},
    {"CardCode": "C004", "CardName": "Frutas Ficticias", "CardType": "cCustomer", FIELD: None},
    {"CardCode": "V001", "CardName": "PROVEEDOR INVENTADO SA DE CV", "CardType": "cSupplier",
     FIELD: "999777-7"},
]


class FakeClient:
    """Mimics the Service Layer: list_customers for NRC and a case-sensitive
    substring search for names (customers only)."""

    def __init__(self, rows=CUSTOMERS):
        self.rows = rows
        self.calls = []

    def list_customers(self, fields):
        self.calls.append(("list", fields))
        return [dict(c) for c in self.rows if c["CardType"] == "cCustomer"]

    def find_customers_by_word(self, word, limit):
        self.calls.append(("word", word))
        variants = {word.upper(), word.title(), word.lower()}
        found = [dict(c) for c in self.rows if c["CardType"] == "cCustomer"
                 and any(v in c["CardName"] for v in variants)]
        return found[:limit + 1]


@pytest.fixture
def env(monkeypatch, tmp_path):
    cfg = tmp_path / "config.toml"
    cfg.write_text(f'[customers]\nnrc_field = "{FIELD}"\n', encoding="utf-8")
    client = FakeClient()
    monkeypatch.setattr(srv, "CONFIG_PATH", cfg)
    monkeypatch.setattr(srv, "get_client", lambda: client)
    monkeypatch.setattr(srv, "_identified", {})
    monkeypatch.setattr(srv, "_customer_cache", {"field": None, "at": 0.0, "rows": None})
    return client


def assert_reveals_nothing(result):
    assert result == srv.NEEDS_NRC
    text = repr(result).upper()
    for c in CUSTOMERS:
        assert c["CardCode"] not in text
        assert not set(significant_words(c["CardName"])) & set(text.replace(".", " ").split())
    assert not any(ch.isdigit() for ch in text)


# -- normalization ---------------------------------------------------------- #
def test_normalize_nrc_ignores_hyphens_and_spaces():
    assert normalize_nrc("999123-4") == normalize_nrc("9991234") == normalize_nrc(" 999 12 3 - 4 ")


def test_normalize_text_accents_case_punctuation():
    assert normalize_text("Agrícola  Demo, S.A. de C.V.") == "AGRICOLA DEMO SA DE CV"


def test_generic_words_are_dropped_on_both_sides():
    assert significant_words("ASOC. COOP. DE PRODUCCION AGROP. FINCA LOS ORBES DE R.L.") == [
        "FINCA", "ORBES"]
    assert significant_words("Asociación Cooperativa Agropecuaria La Finca y El Orbe") == [
        "FINCA", "ORBE"]
    assert significant_words("S. A. de C. V.") == []
    assert {"SA", "CV", "RL", "DERL", "ASOC", "COOP", "AGROP", "DE", "Y"} <= GENERIC_NAME_WORDS


def test_search_word_the_longest_significant_word():
    assert search_word("Finca Los Orbes") == "FINCA"
    assert search_word("Agrícola Demo S.A.") == "AGRICOLA"
    assert search_word("Cooperativa de R.L.") is None


# -- matching --------------------------------------------------------------- #
@pytest.mark.parametrize("nrc", ["999123-4", "9991234", "999123 4", " 999123-4 "])
def test_nrc_with_and_without_hyphens(nrc):
    assert [c["CardCode"] for c in match_by_nrc(CUSTOMERS, FIELD, nrc)] == ["C001"]


def test_nrc_stored_with_spaces_matches():
    assert [c["CardCode"] for c in match_by_nrc(CUSTOMERS, FIELD, "9998765")] == ["C002"]


def test_nrc_must_match_exactly():
    assert match_by_nrc(CUSTOMERS, FIELD, "999123") == []
    assert match_by_nrc(CUSTOMERS, FIELD, "99912345") == []


def test_accented_input_matches_unaccented_name():
    assert [c["CardCode"] for c in match_by_name(CUSTOMERS, "Agrícola Demo")] == ["C001"]


def test_partial_name_inside_long_cooperative_name():
    assert [c["CardCode"] for c in match_by_name(CUSTOMERS, "Finca Los Orbes")] == ["C002"]
    assert [c["CardCode"] for c in match_by_name(CUSTOMERS, "orbes")] == ["C002"]


def test_shared_word_matches_several():
    assert len(match_by_name(CUSTOMERS, "Finca")) == 2


def test_words_match_whole_words_only():
    assert match_by_name(CUSTOMERS, "Orbe") == []


def test_vendor_excluded_by_nrc_and_name():
    assert match_by_nrc(CUSTOMERS, FIELD, "999777-7") == []
    assert match_by_name(CUSTOMERS, "Proveedor Inventado") == []


# -- tool ------------------------------------------------------------------- #
def test_tool_identifies_by_nrc(env):
    result = srv.identify_customer(nrc="9991234")
    assert result["status"] == "identified" and result["name"] == CUSTOMERS[0]["CardName"]
    assert set(result) == {"status", "customer_id", "name"}
    assert "C001" not in repr(result)
    assert srv._identified[result["customer_id"]]["card_code"] == "C001"


def test_tool_accented_input_identifies(env):
    result = srv.identify_customer(name="Agrícola Demo")
    assert result["status"] == "identified" and result["name"] == CUSTOMERS[0]["CardName"]
    assert env.calls == [("word", "AGRICOLA")]


def test_tool_partial_cooperative_name_returns_full_name(env):
    result = srv.identify_customer(name="Finca Los Orbes")
    assert result["status"] == "identified"
    assert result["name"] == "ASOC. COOP. DE PRODUCCION AGROP. FINCA LOS ORBES DE R.L."


def test_tool_shared_word_asks_for_nrc_and_logs_count(env, caplog):
    with caplog.at_level(logging.WARNING, logger="sap_b1_mcp"):
        result = srv.identify_customer(name="Finca")
    assert_reveals_nothing(result)
    assert "2 customers" in caplog.text
    assert "C002" not in caplog.text and "PINOS" not in caplog.text


def test_tool_only_generic_words_asks_for_nrc_without_querying(env, caplog):
    with caplog.at_level(logging.WARNING, logger="sap_b1_mcp"):
        result = srv.identify_customer(name="Asociación Cooperativa S.A. de C.V.")
    assert_reveals_nothing(result)
    assert env.calls == []
    assert "only generic words" in caplog.text


def test_tool_unknown_logs_no_customer(env, caplog):
    with caplog.at_level(logging.WARNING, logger="sap_b1_mcp"):
        result = srv.identify_customer(nrc="999000-0", name="Nobody Here")
    assert_reveals_nothing(result)
    assert caplog.text.count("no customer") == 2


def test_tool_too_many_candidates_asks_for_nrc(env, monkeypatch, caplog):
    many = [{"CardCode": f"C{i}", "CardName": f"FINCA NUMERO {i}", "CardType": "cCustomer"}
            for i in range(srv.NAME_CANDIDATE_LIMIT + 5)]
    monkeypatch.setattr(srv, "get_client", lambda: FakeClient(many))
    with caplog.at_level(logging.WARNING, logger="sap_b1_mcp"):
        assert srv.identify_customer(name="Finca")["status"] == "needs_nrc"
    assert "more than" in caplog.text


def test_tool_vendor_reveals_nothing(env):
    assert_reveals_nothing(srv.identify_customer(nrc="999777-7"))
    assert_reveals_nothing(srv.identify_customer(name="Proveedor Inventado"))


def test_tool_needs_some_input(env):
    with pytest.raises(ToolError, match="NRC or the company name"):
        srv.identify_customer()


def test_tool_caches_the_customer_list_for_nrc(env):
    srv.identify_customer(nrc="9991234")
    srv.identify_customer(nrc="9998765")
    assert [c for c in env.calls if c[0] == "list"] == [("list", [FIELD])]


@pytest.mark.anyio
async def test_customer_tools_say_to_reply_in_customer_language():
    tools = {t.name: t for t in await srv.server.list_tools()}
    for name in ("identify_customer", "preview_sales_quotation",
                 "check_availability_for_customer"):
        assert "language the customer writes in" in tools[name].description


def test_nrc_field_comes_from_config(tmp_path):
    cfg = tmp_path / "c.toml"
    cfg.write_text("[service_layer]\n", encoding="utf-8")
    with pytest.raises(CustomerConfigError, match="nrc_field"):
        load_nrc_field(cfg)
    cfg.write_text('[customers]\nnrc_field = "Bad Field;"\n', encoding="utf-8")
    with pytest.raises(CustomerConfigError, match="not a valid"):
        load_nrc_field(cfg)


def test_example_config_has_generic_nrc_field():
    assert load_nrc_field(Path(srv.ROOT, "config.example.toml")) == "AdditionalID"


# -- Service Layer ---------------------------------------------------------- #
def make_client(handler, seen):
    def wrapped(req):
        path = req.url.path
        if path.endswith("/Login"):
            return httpx.Response(200, json={"SessionId": "x", "SessionTimeout": 30})
        if path.endswith("/Logout"):
            return httpx.Response(204)
        seen.append((req.method, str(req.url)))
        return handler(req)
    return ServiceLayerClient("https://sl.test/b1s/v1", "DEMO_DB", "u", "p",
                              transport=httpx.MockTransport(wrapped))


def test_list_customers_filters_customers_and_follows_pages():
    seen = []

    def handler(req):
        if "skip" in str(req.url):
            return httpx.Response(200, json={"value": [
                {"CardCode": "C2", "CardName": "B", "CardType": "cCustomer", FIELD: "2"}]})
        return httpx.Response(200, json={
            "value": [{"CardCode": "C1", "CardName": "A", "CardType": "cCustomer",
                       FIELD: "1", "Other": "x"}],
            "odata.nextLink": "BusinessPartners?$skip=1"})

    client = make_client(handler, seen)
    rows = client.list_customers([FIELD])
    client.close()
    assert [r["CardCode"] for r in rows] == ["C1", "C2"]
    assert all(set(r) == {"CardCode", "CardName", "CardType", FIELD} for r in rows)
    assert all(m == "GET" for m, _ in seen)
    first = httpx.URL(seen[0][1]).params
    assert first["$filter"] == "CardType eq 'cCustomer'"


def test_find_customers_by_word_query():
    seen = []
    client = make_client(lambda req: httpx.Response(200, json={"value": [
        {"CardCode": "C1", "CardName": "FINCA X", "CardType": "cCustomer"}]}), seen)
    rows = client.find_customers_by_word("FINCA", limit=10)
    client.close()
    assert rows == [{"CardCode": "C1", "CardName": "FINCA X", "CardType": "cCustomer"}]
    params = httpx.URL(seen[0][1]).params
    assert params["$filter"] == ("CardType eq 'cCustomer' and (substringof('FINCA', CardName) "
                                 "or substringof('Finca', CardName) "
                                 "or substringof('finca', CardName))")
    assert params["$top"] == "11"
    assert seen[0][0] == "GET"


def test_find_customers_by_word_escapes_quotes():
    seen = []
    client = make_client(lambda req: httpx.Response(200, json={"value": []}), seen)
    client.find_customers_by_word("O'NEIL")
    client.close()
    assert "'O''NEIL'" in httpx.URL(seen[0][1]).params["$filter"]


def test_list_customers_rejects_bad_field_names():
    client = ServiceLayerClient("https://sl.test/b1s/v1", "DEMO_DB", "u", "p",
                                transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    with pytest.raises(Exception, match="Invalid field name"):
        client.list_customers(["CardCode,Password"])
