"""Activities with names instead of codes, end to end on the simulator.
Invented data."""
from __future__ import annotations

import inspect
import json
from pathlib import Path

import pytest

from src.activity_fields import load_activity_fields
from src.activity_names import DOCUMENT_TYPES, present_activities
from src.operator_hours import OperatorHoursSettings
from src.readonly_tools import build_tools
from src.service_layer import ServiceLayerClient
from src.simulator import SimulatedServiceLayer

DATA = Path(__file__).resolve().parents[1] / "sample_data"
BASE = "https://sl.invalid/b1s/v1"
FIELDS = load_activity_fields(DATA / "activity_fields.example.toml")
ROWS = json.loads((DATA / "activities.json").read_text(encoding="utf-8"))
TYPES = {r["Code"]: r["Name"]
         for r in json.loads((DATA / "activity_types.json").read_text(encoding="utf-8"))}
SUBJECTS = {r["Code"]: r["Description"]
            for r in json.loads((DATA / "activity_subjects.json").read_text(encoding="utf-8"))}
PARTNERS = {r["CardCode"]: r["CardName"]
            for r in json.loads((DATA / "business_partners.json").read_text(encoding="utf-8"))}
USERS = {r["InternalKey"]: r["UserName"]
         for r in json.loads((DATA / "users.json").read_text(encoding="utf-8"))}


@pytest.fixture
def env():
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    tools = build_tools(lambda name, params, action: action(client),
                        activity_fields=lambda: FIELDS,
                        operator_hours_settings=lambda: OperatorHoursSettings(
                            strip_last_name_number=True))
    yield sim, client, tools
    client.close()


def served(sim, path):
    return sum(1 for _, _, p in sim.served if p == path)


def first(predicate):
    return next(r for r in ROWS if predicate(r))


def test_names_are_resolved(env):
    _, _, tools = env
    crm = first(lambda r: r.get("CardCode") and r.get("HandledBy"))
    out = tools["get_activity"](crm["ActivityCode"])
    assert out["ActivityType"] == TYPES[crm["ActivityType"]]
    assert out["Subject"] == SUBJECTS[crm["Subject"]]
    assert out["BusinessPartner"] == {"CardCode": crm["CardCode"],
                                      "CardName": PARTNERS[crm["CardCode"]]}
    assert out["AssignedToUser"] == USERS[crm["HandledBy"]]
    assert out["AssignedBy"] == USERS[crm["UserSignature"]]

    po_act = first(lambda r: r["DocType"] == "202" and r["HandledByEmployee"] == 12)
    task = tools["get_activity"](po_act["ActivityCode"])
    assert task["LinkedDocument"] == {"type": "Production order", "number": po_act["DocNum"]}
    assert task["AssignedEmployee"] == "Rosa Morales"      # last name "07 Morales", cleaned
    sales = first(lambda r: r["DocType"] == "17")
    assert tools["get_activity"](sales["ActivityCode"])["LinkedDocument"]["type"] == (
        "Sales order")
    none = first(lambda r: r["DocType"] == "-1")
    assert tools["get_activity"](none["ActivityCode"])["LinkedDocument"] is None
    assert DOCUMENT_TYPES["23"] == "Sales quotation"


def test_codes_hidden_by_default_and_shown_with_include_codes(env):
    _, _, tools = env
    po_act = first(lambda r: r["DocType"] == "202" and r["HandledByEmployee"] == 12)
    plain = tools["get_activity"](po_act["ActivityCode"])
    for key in ("HandledByEmployee", "HandledBy", "UserSignature", "CardCode", "DocType",
                "DocTypeEx", "DocEntry", "DocNum", "codes"):
        assert key not in plain
    assert isinstance(plain["ActivityType"], str) and isinstance(plain["Subject"], str)
    assert "07" not in plain["AssignedEmployee"] and "12" not in str(plain["AssignedEmployee"])
    coded = tools["get_activity"](po_act["ActivityCode"], include_codes=True)
    assert coded["codes"]["ActivityType"] == po_act["ActivityType"]
    assert coded["codes"]["Subject"] == po_act["Subject"]
    assert coded["codes"]["HandledByEmployee"] == 12
    assert coded["codes"]["DocEntry"] == po_act["DocEntry"]
    assert coded["ActivityType"] == plain["ActivityType"]   # names stay


def test_lookup_tables_are_read_once_per_session(env):
    sim, _, tools = env
    tools["list_recent_activities"](top=50)
    tools["list_recent_activities"](top=50)
    tools["get_activity"](ROWS[0]["ActivityCode"])
    assert served(sim, "/ActivityTypes") == 1
    assert served(sim, "/ActivitySubjects") == 1
    assert served(sim, "/EmployeesInfo") == 1
    partner_reads = served(sim, "/BusinessPartners")
    tools["list_recent_activities"](top=50)                 # same partners: cached
    assert served(sim, "/BusinessPartners") == partner_reads
    # A new session reads the tables again.
    other = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    present_activities(other, [dict(ROWS[0])], FIELDS)
    assert served(sim, "/ActivityTypes") == 2
    other.close()


@pytest.mark.parametrize("denied, key, check", [
    ("Users", "AssignedBy", lambda v, r: v == f"{r['UserSignature']} (code)"),
    ("BusinessPartners", "BusinessPartner",
     lambda v, r: v == {"CardCode": r["CardCode"], "CardName": f"{r['CardCode']} (code)"}),
    ("EmployeesInfo", "AssignedEmployee",
     lambda v, r: v == f"{r['HandledByEmployee']} (code)"),
    ("ActivityTypes", "ActivityType", lambda v, r: v == f"{r['ActivityType']} (code)"),
    ("ActivitySubjects", "Subject", lambda v, r: v == f"{r['Subject']} (code)"),
])
def test_denied_name_falls_back_to_code_without_failing(env, denied, key, check):
    sim, _, tools = env
    sim.denied["tech"] = {denied}
    row = first(lambda r: r.get("CardCode") and r.get("HandledByEmployee")
                and r.get("UserSignature"))
    out = tools["get_activity"](row["ActivityCode"])
    assert check(out[key], row)
    assert out["ActivityCode"] == row["ActivityCode"]       # the rest still answers
    listed = tools["list_recent_activities"](top=10)
    assert len(listed) == 10


def test_unknown_names_fall_back_to_code(env):
    _, client, _ = env
    row = dict(ROWS[0], Subject=999, ActivityType=77, CardCode="NOPE-1", UserSignature=999,
               HandledByEmployee=4242, DocType="999999", DocTypeEx="999999", DocNum="5")
    [out] = present_activities(client, [row], FIELDS)
    assert out["Subject"] == "999 (code)" and out["ActivityType"] == "77 (code)"
    assert out["BusinessPartner"]["CardName"] == "NOPE-1 (code)"
    assert out["AssignedBy"] == "999 (code)"
    assert out["AssignedEmployee"] == "4242 (code)"
    assert out["LinkedDocument"] == {"type": "999999 (code)", "number": "5"}
    empty = dict(ROWS[0], HandledBy=None, HandledByEmployee=None, CardCode=None, Subject=-1)
    [out] = present_activities(client, [empty], FIELDS)
    assert out["AssignedToUser"] is None and out["AssignedEmployee"] is None
    assert out["BusinessPartner"] is None and out["Subject"] is None


@pytest.mark.parametrize("strip, expected", [(True, "Rosa Morales"), (False, "Rosa 07 Morales")])
def test_employee_name_follows_the_same_option_as_the_report(strip, expected):
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    tools = build_tools(lambda name, params, action: action(client),
                        activity_fields=lambda: FIELDS,
                        operator_hours_settings=lambda: OperatorHoursSettings(
                            strip_last_name_number=strip))
    po_act = first(lambda r: r["HandledByEmployee"] == 12 and r["Activity"] == "cn_Task")
    assert tools["get_activity"](po_act["ActivityCode"])["AssignedEmployee"] == expected
    report = tools["operator_hours_report"]("2026-10-01", "2026-10-30", operator=12)
    assert report["operator"] == expected
    client.close()


def test_notes_hide_configured_patterns():
    fields = load_activity_fields(DATA / "activity_fields.example.toml")
    tag = "#ticket-" + "4821"
    assert fields.present({"Notes": f"{tag} checked trays"}, False)["Notes"] == "checked trays"
    assert "Notes" not in fields.present({"Notes": f"  {tag} "}, False)   # empty: hidden
    assert "Notes" not in fields.present({"Notes": None}, False)
    assert fields.present({"Notes": "plain note"}, False)["Notes"] == "plain note"
    from src.activity_fields import ActivityFieldsError, fields_from_dict
    with pytest.raises(ActivityFieldsError, match="invalid regex"):
        fields_from_dict({"notes": {"hide_patterns": ["[unclosed"]}})


def test_every_tool_answer_names_the_database(tmp_path):
    from src.config import load_settings
    from src.readonly_tools import attach_database, with_database
    config = tmp_path / "c.toml"
    config.write_text('[service_layer]\nmode = "live"\nbase_url = "https://sl.invalid/b1s/v1"\n'
                      'company_db = "TEST_DB"\ncompany_label = "TEST_DB (test copy)"\n'
                      'test_database = true\n', encoding="utf-8")
    info = load_settings(config).database_info()
    assert info == {"company_db": "TEST_DB", "label": "TEST_DB (test copy)",
                    "test_database": True}
    assert attach_database([1, 2], info) == {"database": info, "results": [1, 2], "count": 2}
    assert attach_database({"a": 1}, info) == {"database": info, "a": 1}

    def sample(top: int = 3) -> list[int]:
        return list(range(top))
    wrapped = with_database(sample, lambda: info)
    assert wrapped(top=2) == {"database": info, "results": [0, 1], "count": 2}
    assert list(inspect.signature(wrapped).parameters) == ["top"]
    assert sample(top=2) == [0, 1]                       # the original is unchanged


@pytest.mark.anyio
async def test_stdio_tools_answer_with_database(monkeypatch):
    import src.server as srv
    monkeypatch.setattr(srv, "_database", lambda: {"company_db": "X", "label": "X (test)",
                                                   "test_database": True})
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    monkeypatch.setattr(srv, "get_client", lambda: client)
    result = await srv.server.call_tool("search_items", {"text": "a", "top": 2})
    assert '"database"' in str(result) and "X (test)" in str(result)
    client.close()


def test_operator_hours_codes_only_on_request(env):
    _, _, tools = env
    plain = tools["operator_hours_report"]("2026-10-01", "2026-10-30", group_by="detail",
                                           operator="Rosa")
    assert plain["operator"] == "Rosa Morales"
    assert all(k not in row for row in plain["rows"]
               for k in ("operator_code", "area_code", "subject_code"))
    assert all(isinstance(t, str) for t in plain["activity_types"])
    coded = tools["operator_hours_report"]("2026-10-01", "2026-10-30", group_by="detail",
                                           operator="Rosa", include_codes=True)
    assert coded["operator"] == {"code": 12, "name": "Rosa Morales"}
    assert all(row["operator_code"] == 12 for row in coded["rows"])
    grouped = tools["operator_hours_report"]("2026-10-01", "2026-10-30")
    assert all("operator_code" not in g for g in grouped["groups"])
