"""operator_hours_report: rules with a fake client that ignores OData filters
(so the rules are enforced in Python too), and end to end on the simulator.
All names and data are invented."""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from mcp.server.mcpserver.exceptions import ToolError

import src.server as srv
from src.activity_fields import ActivityFields, fields_from_dict, load_activity_fields
from src.operator_hours import (NO_PRODUCTION_ORDER_PERMISSION, OperatorHoursError,
                                OperatorHoursSettings, duration_hours,
                                operator_hours_report, operator_name, settings_from_dict)
from src.service_layer import (ACCESS_DENIED_MESSAGE, AccessDeniedError, ServiceLayerClient,
                               UserSessionClient)
from src.simulator import SimulatedServiceLayer

DATA = Path(__file__).resolve().parents[1] / "sample_data"
BASE = "https://sl.invalid/b1s/v1"


def act(code, *, kind="cn_Task", day="2026-10-05", duration=2, unit="du_Hours", area=3,
        subject=20, emp=11, doc_type="-1", entry=None, num=None, start=100, end=90,
        entered=None, **extra):
    """``day`` is the start date (StartDate); ``entered`` the entry date (ActivityDate)."""
    row = {"ActivityCode": code, "StartDate": f"{day}T00:00:00Z",
           "ActivityDate": f"{entered or day}T00:00:00Z", "Activity": kind,
           "Duration": duration, "DurationType": unit, "ActivityType": area, "Subject": subject,
           "HandledByEmployee": emp, "DocType": doc_type, "DocTypeEx": doc_type,
           "DocEntry": entry, "DocNum": num, "U_Start": start, "U_End": end}
    row.update(extra)
    return row


class FakeClient:
    """Answers get_collection like the Service Layer, but ignores $filter."""

    def __init__(self, activities):
        self.activities = activities
        self.calls = []
        self.tables = {
            "ActivityTypes": [{"Code": 3, "Name": "Lab propagation"},
                              {"Code": 5, "Name": "Greenhouse"}],
            "ActivitySubjects": [{"Code": 20, "Description": "Subculture"},
                                 {"Code": 23, "Description": "Night shift transplant"}],
            "EmployeesInfo": [
                {"EmployeeID": 11, "FirstName": "Carmen", "MiddleName": "Elisa",
                 "LastName": "Aguilar"},
                {"EmployeeID": 12, "FirstName": "Rosa", "MiddleName": None,
                 "LastName": "07 Morales"},
                {"EmployeeID": 15, "FirstName": "Ernesto", "MiddleName": None,
                 "LastName": "Pineda"},
                {"EmployeeID": 16, "FirstName": "Julia", "MiddleName": None,
                 "LastName": "Pineda"}],
            "ProductionOrders": [{"AbsoluteEntry": 501, "DocumentNumber": 7001,
                                  "ItemNo": "SAMPLE-LAB-01",
                                  "ProductDescription": "Sample plantlet",
                                  "U_Lot": "LOT-1"}],
        }

    def get_collection(self, entity_set, fields, *, filter=None, orderby=None, max_rows=10000):
        self.calls.append(entity_set)
        rows = self.activities if entity_set == "Activities" else self.tables[entity_set]
        return [{f: r.get(f) for f in fields} for r in rows], False


SETTINGS = OperatorHoursSettings(initial_quantity_field="U_Start", final_quantity_field="U_End",
                                 lot_field="U_Lot", strip_last_name_number=True)


def report(rows, settings=SETTINGS, **kwargs):
    kwargs.setdefault("date_from", "2026-10-01")
    kwargs.setdefault("date_to", "2026-10-31")
    return operator_hours_report(FakeClient(rows), settings, **kwargs)


def detail(rows, settings=SETTINGS, **kwargs):
    return report(rows, settings, group_by="detail", **kwargs)["rows"]


# --------------------------------------------------------------------------- #
def test_non_task_excluded_with_and_without_document():
    rows = [act(1),
            act(2, kind="cn_Meeting"),                                        # no document
            act(3, kind="cn_Meeting", doc_type="202", entry="501", num="7001"),  # linked production order
            act(4, kind="cn_Note", doc_type="17", entry="9", num="1009")]
    assert [r["activity_code"] for r in detail(rows)] == [1]


def test_date_range_applies_to_linked_activities_too():
    rows = [act(1, day="2026-09-30", doc_type="202", entry="501", num="7001"),
            act(2, day="2026-10-01", doc_type="202", entry="501", num="7001"),
            act(3, day="2026-11-01")]
    assert [r["activity_code"] for r in detail(rows)] == [2]


def test_other_document_type_counts_without_production_order():
    rows = [act(1, doc_type="202", entry="501", num="7001"),
            act(2, doc_type="17", entry="501", num="7001")]   # same key, but a sales order
    by_code = {r["activity_code"]: r for r in detail(rows)}
    assert by_code[1]["production_order"] == {"doc_num": 7001, "item_code": "SAMPLE-LAB-01",
                                              "item_description": "Sample plantlet",
                                              "lot": "LOT-1"}
    assert by_code[2]["production_order"] is None          # counted, never matched to an production order
    totals = report(rows)["totals"]
    assert totals["activities"] == 2 and totals["hours"] == 4
    assert totals["with_production_order"] == 1 and totals["without_production_order"] == 1


@pytest.mark.parametrize("duration, unit, hours", [
    (5400, "du_Seconds", 1.5), (90, "du_Minuts", 1.5), (90, "du_Minutes", 1.5),
    (1.5, "du_Hours", 1.5), (0.5, "du_Days", 12)])
def test_duration_units(duration, unit, hours):
    assert duration_hours(duration, unit) == pytest.approx(hours)
    assert detail([act(1, duration=duration, unit=unit)])[0]["hours"] == hours


def test_days_follow_configured_hours_per_day_and_unknown_units_are_reported():
    assert duration_hours(1, "du_Days", hours_per_day=8) == 8
    assert duration_hours(1, "du_Weeks") is None
    result = report([act(1), act(2, unit="du_Weeks")])
    assert result["totals"]["activities"] == 1 and "unknown duration unit" in result["warnings"][0]


def test_subject_multiplier_from_config():
    settings = settings_from_dict({"subject_multipliers": {"NIGHT SHIFT  transplant": 1.5},
                                   "initial_quantity_field": "U_Start"})
    rows = [act(1, subject=23, duration=3), act(2, subject=20, duration=3)]
    by_code = {r["activity_code"]: r for r in detail(rows, settings)}
    assert by_code[1]["hours"] == 4.5 and by_code[1]["multiplier"] == 1.5
    assert by_code[2]["hours"] == 3 and by_code[2]["multiplier"] == 1


def test_zero_hours_excluded():
    rows = [act(1, duration=0), act(2, duration=None), act(3, duration=0, unit="du_Minuts"),
            act(4, duration=30, unit="du_Minuts")]
    assert [r["activity_code"] for r in detail(rows)] == [4]


def test_range_longer_than_maximum_refused():
    with pytest.raises(OperatorHoursError, match="maximum is 31"):
        report([act(1)], date_from="2026-10-01", date_to="2026-11-01")     # 32 days
    assert report([act(1)], date_from="2026-10-01", date_to="2026-10-31")["totals"]
    short = OperatorHoursSettings(max_range_days=7)
    with pytest.raises(OperatorHoursError, match="maximum is 7"):
        report([act(1)], short, date_from="2026-10-01", date_to="2026-10-08")
    with pytest.raises(OperatorHoursError):
        report([act(1)], date_from="2026-10-31", date_to="2026-10-01")
    with pytest.raises(OperatorHoursError):
        report([act(1)], date_from="31/10/2026", date_to="2026-10-31")


def test_strip_leading_number_from_last_name():
    row = {"FirstName": "Rosa", "MiddleName": None, "LastName": "07 Morales"}
    assert operator_name(row, True) == "Rosa Morales"
    assert operator_name(row, False) == "Rosa 07 Morales"
    assert operator_name({"FirstName": "Ana", "LastName": "12-Ruiz"}, True) == "Ana Ruiz"
    assert detail([act(1, emp=12)])[0]["operator"] == "Rosa Morales"
    kept = OperatorHoursSettings(strip_last_name_number=False)
    assert detail([act(1, emp=12)], kept)[0]["operator"] == "Rosa 07 Morales"


def test_operator_names_use_only_first_middle_and_last_name():
    assert detail([act(1, emp=11)])[0]["operator"] == "Carmen Elisa Aguilar"


def test_group_by_operator_and_operator_activity():
    rows = [act(1, emp=11, duration=2), act(2, emp=11, duration=3, subject=23, area=5),
            act(3, emp=12, duration=1, start=50, end=45)]
    by_op = report(rows)
    assert [(g["operator"], g["hours"], g["initial_quantity"], g["final_quantity"])
            for g in by_op["groups"]] == [("Carmen Elisa Aguilar", 5, 200, 180),
                                          ("Rosa Morales", 1, 50, 45)]
    assert by_op["totals"]["hours"] == 6 and by_op["totals"]["initial_quantity"] == 250
    by_act = report(rows, group_by="operator_activity")["groups"]
    assert [(g["operator"], g["area"], g["subject"], g["hours"]) for g in by_act] == [
        ("Carmen Elisa Aguilar", "Greenhouse", "Night shift transplant", 3),
        ("Carmen Elisa Aguilar", "Lab propagation", "Subculture", 2),
        ("Rosa Morales", "Lab propagation", "Subculture", 1)]


def test_detail_is_capped_with_has_more():
    rows = [act(n) for n in range(1, 8)]
    capped = report(rows, OperatorHoursSettings(detail_max_rows=5), group_by="detail")
    assert capped["count"] == 5 and capped["has_more"] is True
    assert capped["totals"]["activities"] == 7           # totals cover every activity


def test_operator_filter_by_name_or_code_and_ambiguity():
    rows = [act(1, emp=11)]
    assert report(rows, operator="carmen aguilar")["operator"] == {
        "code": 11, "name": "Carmen Elisa Aguilar"}
    assert report(rows, operator="12")["operator"]["name"] == "Rosa Morales"
    assert report(rows, operator=12)["operator"]["code"] == 12
    with pytest.raises(OperatorHoursError, match="several employees"):
        report(rows, operator="Pineda")
    with pytest.raises(OperatorHoursError, match="No employee"):
        report(rows, operator="Nobody Here")
    assert report(rows, area="greenhouse")["area"] == {"code": 5, "name": "Greenhouse"}
    with pytest.raises(OperatorHoursError):
        report(rows, area="Unknown area")


def test_lookups_are_cached_per_session():
    client = FakeClient([act(1)])
    for _ in range(3):
        operator_hours_report(client, SETTINGS, date_from="2026-10-01", date_to="2026-10-31")
    assert client.calls.count("ActivityTypes") == 1
    assert client.calls.count("ActivitySubjects") == 1
    assert client.calls.count("EmployeesInfo") == 1
    assert client.calls.count("Activities") == 3
    other = FakeClient([act(1)])
    operator_hours_report(other, SETTINGS, date_from="2026-10-01", date_to="2026-10-31")
    assert other.calls.count("ActivityTypes") == 1       # a new session reads them again


def test_settings_validation():
    with pytest.raises(OperatorHoursError):
        settings_from_dict({"lot_field": "U_Lot; drop"})
    with pytest.raises(OperatorHoursError):
        settings_from_dict({"subject_multipliers": {"X": 0}})
    with pytest.raises(OperatorHoursError):
        settings_from_dict({"max_range_days": 0})


# --------------------------------------------------------------------------- #
# End to end on the simulator
# --------------------------------------------------------------------------- #
SIM_SETTINGS = OperatorHoursSettings(initial_quantity_field="U_QtyStart",
                                     final_quantity_field="U_QtyEnd",
                                     lot_field="U_LotReference", strip_last_name_number=True,
                                     subject_multipliers={"night shift transplant": 1.5})


@pytest.fixture
def sim_client():
    sim = SimulatedServiceLayer(DATA)
    with ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim) as client:
        yield client, sim


SAMPLE_FIELDS = load_activity_fields(DATA / "activity_fields.example.toml")


def expected_from_sample(date_from, date_to, types=None):
    """Hours (Duration in seconds) by START date, from the sample files."""
    rows = json.loads((DATA / "activities.json").read_text(encoding="utf-8"))
    subjects = {s["Code"]: s["Description"]
                for s in json.loads((DATA / "activity_subjects.json").read_text(encoding="utf-8"))}
    total = 0.0
    count = 0
    for r in rows:
        if (r["Activity"] == "cn_Task" and date_from <= r["StartDate"][:10] <= date_to
                and (r.get("Duration") or 0) > 0
                and (types is None or r["ActivityType"] in types)):
            factor = 1.5 if subjects.get(r["Subject"]) == "Night shift transplant" else 1
            total += r["Duration"] / 3600 * factor
            count += 1
    return round(total, 2), count


def test_simulator_totals_match_the_sample_data(sim_client):
    client, sim = sim_client
    result = operator_hours_report(client, SIM_SETTINGS, date_from="2026-10-01",
                                   date_to="2026-10-30", fields=SAMPLE_FIELDS)
    hours, count = expected_from_sample("2026-10-01", "2026-10-30", types={3, 5, 6})
    assert result["totals"]["activities"] == count and result["totals"]["hours"] == hours
    assert abs(sum(g["hours"] for g in result["groups"]) - hours) < 0.05
    names = {g["operator"] for g in result["groups"]}
    assert "Rosa Morales" in names and not any(n[0].isdigit() for n in names if n)
    rows = operator_hours_report(client, SIM_SETTINGS, date_from="2026-10-01",
                                 date_to="2026-10-30", group_by="detail",
                                 fields=SAMPLE_FIELDS)["rows"]
    linked = [r for r in rows if r["production_order"]]
    assert linked and all(r["production_order"]["lot"].startswith("LOT-") for r in linked)
    # Only GET requests reached SAP.
    assert {m for _, m, _ in sim.served} == {"GET"}


def test_simulator_access_denied():
    sim = SimulatedServiceLayer(DATA, users={"ana.demo": "pw-ana-1"})
    sim.denied["ana.demo"] = {"Activities"}
    client = UserSessionClient(BASE, "SIMULATED", "ana.demo", transport=sim)
    client.open("pw-ana-1")
    with pytest.raises(AccessDeniedError) as info:
        operator_hours_report(client, SIM_SETTINGS, date_from="2026-10-01",
                              date_to="2026-10-30")
    assert str(info.value) == ACCESS_DENIED_MESSAGE
    assert "-5006" not in str(info.value) and "object" not in str(info.value)


def test_stdio_tool_reports_denied_access_plainly(monkeypatch):
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    sim.denied["tech"] = {"Activities"}
    monkeypatch.setattr(srv, "get_client", lambda: client)
    monkeypatch.setattr(srv, "load_operator_hours_settings", lambda path: SIM_SETTINGS)
    monkeypatch.setattr(srv, "_activity_fields", lambda: SAMPLE_FIELDS)
    with pytest.raises(ToolError) as info:
        srv.operator_hours_report("2026-10-01", "2026-10-30")
    assert str(info.value) == ACCESS_DENIED_MESSAGE
    client.close()


@pytest.mark.parametrize("group_by", ["detail", "operator"])
def test_denied_production_orders_show_hours_without_order_data(sim_client, group_by):
    """No permission on production orders: the hours are the same, the linked
    rows keep only the activity's own document number, one warning."""
    client, sim = sim_client
    args = dict(date_from="2026-10-01", date_to="2026-10-30", group_by=group_by,
                fields=SAMPLE_FIELDS)
    allowed = operator_hours_report(client, SIM_SETTINGS, **args)
    sim.denied["tech"] = {"ProductionOrders"}
    denied = operator_hours_report(client, SIM_SETTINGS, **args)
    assert denied["warnings"].count(NO_PRODUCTION_ORDER_PERMISSION) == 1
    assert NO_PRODUCTION_ORDER_PERMISSION not in allowed.get("warnings", [])
    assert denied["totals"] == allowed["totals"]
    if group_by == "detail":
        linked = [r for r in denied["rows"] if r["production_order"]]
        assert linked
        for row in linked:
            order = row["production_order"]
            assert order["doc_num"] is not None
            assert order["item_code"] is order["item_description"] is order["lot"] is None
        assert [r["hours"] for r in denied["rows"]] == [r["hours"] for r in allowed["rows"]]
    else:
        assert denied["groups"] == allowed["groups"]
    assert ("tech", "GET", "/ProductionOrders") in sim.served    # it was tried, and refused


def test_denied_production_orders_through_the_tool(monkeypatch):
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    sim.denied["tech"] = {"ProductionOrders"}
    monkeypatch.setattr(srv, "get_client", lambda: client)
    monkeypatch.setattr(srv, "load_operator_hours_settings", lambda path: SIM_SETTINGS)
    monkeypatch.setattr(srv, "_activity_fields", lambda: SAMPLE_FIELDS)
    result = srv.operator_hours_report("2026-10-01", "2026-10-30", group_by="detail")
    assert result["rows"] and NO_PRODUCTION_ORDER_PERMISSION in result["warnings"]
    client.close()


def test_denied_name_lookup_falls_back_to_codes(monkeypatch):
    """No permission on subjects: the report still answers, subjects as codes."""
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    sim.denied["tech"] = {"ActivitySubjects"}
    monkeypatch.setattr(srv, "get_client", lambda: client)
    monkeypatch.setattr(srv, "load_operator_hours_settings", lambda path: SIM_SETTINGS)
    monkeypatch.setattr(srv, "_activity_fields", lambda: SAMPLE_FIELDS)
    result = srv.operator_hours_report("2026-10-01", "2026-10-30", group_by="detail")
    assert result["rows"] and all(r["subject"].endswith(" (code)") for r in result["rows"])
    assert all(not r["area"].endswith("(code)") for r in result["rows"])
    assert "subject_code" not in result["rows"][0]
    client.close()
