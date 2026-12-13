"""scripts/check_inventory.py: reports schema, counts and access, never data."""
import importlib.util
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_inventory",
                                               ROOT / "scripts" / "check_inventory.py")
probe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = probe
_spec.loader.exec_module(probe)

from src.simulator import SimulatedServiceLayer  # noqa: E402

DATA = ROOT / "sample_data"


def run(argv):
    lines = []
    sim = SimulatedServiceLayer(DATA)

    def factory(codes):
        return probe.ProbeClient("https://sl.test/b1s/v1", "DB", "tester",
                                 transport=sim, run_codes=codes)
    code = probe.main(["--user", "tester", *argv], client_factory=factory, out=lines.append,
                      ask=lambda prompt: "pw")
    return code, lines, sim


def test_sql_tables_names_only():
    sql = 'SELECT T0."A" FROM "SCH"."OBTQ" T0 INNER JOIN OBTN T1 ON 1=1 left join oitw T2 ON 1=1'
    assert probe.sql_tables(sql) == ["OBTN", "OBTQ", "OITW"]


def test_sql_columns_maps_aliases_to_tables():
    sql = ('SELECT T0."Quantity", T1.DistNumber, OITM."ItemName" FROM OBTQ T0 '
           'INNER JOIN "SCH"."OBTN" AS T1 ON T1."AbsEntry" = T0."MdAbsEntry" '
           'LEFT JOIN OITM ON OITM.ItemCode = T0.ItemCode WHERE T0."WhsCode" = \'X\'')
    cols = probe.sql_columns(sql)
    assert cols["OBTQ"] == {"Quantity", "MdAbsEntry", "ItemCode", "WhsCode"}
    assert cols["OBTN"] == {"DistNumber", "AbsEntry"}
    assert cols["OITM"] == {"ItemName", "ItemCode"}


def test_access_report_runs_catalog_queries_without_printing_data():
    code, lines, sim = run(["--access-only", "--run-query", "MCP_INV_BATCH_BY_ITEM",
                            "--run-query", "MCP_INV_BATCH_EXPIRING"])
    text = "\n".join(lines)
    assert code == 0
    assert "MCP_INV_BATCH_BY_ITEM List: OK" in text
    assert "batch sum equals the warehouse stock: yes" in text
    assert "MCP_INV_BATCH_EXPIRING List: OK" in text
    items = json.loads((DATA / "items.json").read_text("utf-8"))
    batches = json.loads((DATA / "batches.json").read_text("utf-8"))
    for value in [i["ItemCode"] for i in items] + [i["ItemName"] for i in items] + [
            b["Batch"] for b in batches]:
        assert value not in text, value
    # Only reads, plus the List action of the queries named on the command line.
    writes = {(m, p) for _, m, p in sim.served if m != "GET"}
    assert writes == {("POST", "/SQLQueries('MCP_INV_BATCH_BY_ITEM')/List"),
                      ("POST", "/SQLQueries('MCP_INV_BATCH_EXPIRING')/List")}


def test_validate_prints_the_tools_totals(tmp_path):
    config = tmp_path / "config.toml"
    config.write_text("[service_layer]\nmode = \"simulated\"\n", encoding="utf-8")
    code, lines, _ = run(["--config", str(config), "--validate", "2"])
    text = "\n".join(lines)
    assert code == 0
    assert text.count("Warehouse ") == 2
    assert "Warehouse LAB: 2 items with stock, quantity 227520" in text
    assert "SAMPLE-LAB-01 (Moving average): quantity 182400, value 21888.0" in text
    assert "Batch item SAMPLE-RGT-01: 4 batches with stock" in text and "equal: yes" in text
    assert "batch value 2114.0" in text
    assert "movement history COLD: net quantity 34.0, value 1410.0" in text
    assert "movement history complete: yes" in text


def test_user_query_columns_prints_names_only(monkeypatch):
    lines = []

    class Fake:
        def get_collection(self, entity_set, fields, **kw):
            return [{"InternalKey": 1, "Query": 'SELECT T0."Cost" FROM OBVL T0 WHERE '
                                                "T0.ItemCode = 'SECRET-1'"}], False
    probe.user_query_columns(Fake(), ("OBVL", "OBTW"), lines.append)
    assert lines == ["OBVL: columns used by 1 saved queries: ['Cost', 'ItemCode']",
                     "OBTW: columns used by 0 saved queries: []"]


def test_probe_client_refuses_other_writes():
    client = probe.ProbeClient("https://sl.test/b1s/v1", "DB", "u", run_codes=("X_1",))
    assert client._write_allowed("POST", "/SQLQueries('X_1')/List")
    assert not client._write_allowed("POST", "/SQLQueries('X_2')/List")
    assert not client._write_allowed("PATCH", "/Items('A')")
    assert not client._write_allowed("POST", "/SQLQueries")


def test_invalid_query_code_is_refused():
    import pytest
    with pytest.raises(SystemExit):
        run(["--run-query", "bad code"])
