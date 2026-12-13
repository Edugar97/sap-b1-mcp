"""Bonus reports (src/bonus.py) against the simulator, with invented data.

Period: 2031-03-01..2031-03-31. Expected figures are worked out by hand from
the formulas of the reference queries (see src/bonus.py)."""
import json
import shutil
from decimal import Decimal
from pathlib import Path

import pytest

from src import bonus
from src.bonus_rules import (BonusRules, BonusRulesError, BonusTable, Step, Window,
                             load_bonus_rules, rules_from_dict)
from src.service_layer import ServiceLayerClient
from src.simulator import SimulatedServiceLayer

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "sample_data"
RULES = load_bonus_rules(SAMPLE / "bonus_rules.example.toml")
PERIOD = {"date_from": "2031-03-01", "date_to": "2031-03-31"}

SUBJECTS = [{"Code": 901, "Description": "Transplant"}, {"Code": 902, "Description": "Cutting"},
            {"Code": 903, "Description": "Cleaning"},
            {"Code": 950, "Description": "Review one"},
            {"Code": 951, "Description": "Review two"},
            {"Code": 952, "Description": "Review three"}]
EMPLOYEES = [
    {"EmployeeID": 1, "EmployeeCode": "11", "ApplicationUserID": None, "FirstName": "Ana",
     "MiddleName": None, "LastName": "One", "U_Level": "LV-A"},
    {"EmployeeID": 2, "EmployeeCode": "12", "ApplicationUserID": None, "FirstName": "Beto",
     "MiddleName": None, "LastName": "Two", "U_Level": "LV-A"},
    {"EmployeeID": 3, "EmployeeCode": "21", "ApplicationUserID": None, "FirstName": "Caro",
     "MiddleName": None, "LastName": "Three", "U_Level": "LV-B"},
    {"EmployeeID": 4, "EmployeeCode": "31", "ApplicationUserID": None, "FirstName": "Dora",
     "MiddleName": None, "LastName": "Lead", "U_Level": None},
    {"EmployeeID": 5, "EmployeeCode": "22", "ApplicationUserID": 502, "FirstName": "Elio",
     "MiddleName": None, "LastName": "Five", "U_Level": "LV-B"},
]
ORDERS = [{"AbsoluteEntry": 1, "DocumentNumber": 7001, "ItemNo": "P-1", "U_Lot": "L1"},
          {"AbsoluteEntry": 2, "DocumentNumber": 7002, "ItemNo": "P-2", "U_Lot": None}]
ITEMS = [{"ItemCode": "P-1", "ItemName": "Product one", "U_Stage": "S1", "U_Weeks": 2},
         {"ItemCode": "P-2", "ItemName": "Product two", "U_Stage": None, "U_Weeks": None}]
USER_TABLES = {
    "U_TARGETS": [{"Code": "901", "Name": "901", "U_Counts": 1, "U_Target": 10},
                  {"Code": "902", "Name": "902", "U_Counts": 1, "U_Target": 1},
                  {"Code": "903", "Name": "903", "U_Counts": 1, "U_Target": 5},
                  {"Code": "952", "Name": "952", "U_Counts": 1, "U_Target": 0}],
    "U_WEEKS": [{"Code": "1", "Name": "1", "U_Product": "P-1", "U_Month": 3, "U_WeeksN": 3,
                 "U_WeeksMax": 4, "U_WeeksMin": 1}],
    "STAGES": [{"Code": "S1", "Name": "Stage One"}],
    "U_LEADS": [{"Code": "31", "Name": "Dora Lead"}, {"Code": "32", "Name": "Eva Lead"}],
}


def act(code, subject, day, *, emp=None, user=None, hours=0, final=None, doc=None,
        doc_type="202", state=None, lead=None, prev=None, loss_a=None, loss_b=None):
    return {"ActivityCode": code, "Activity": "cn_Task", "ActivityType": 1, "Subject": subject,
            "StartDate": f"{day}T00:00:00Z", "ActivityDate": f"{day}T00:00:00Z",
            "Duration": hours * 3600, "DurationType": "du_Seconds",
            "HandledByEmployee": emp, "HandledBy": user, "PreviousActivity": prev,
            "DocType": doc_type if doc else "-1", "DocEntry": "1" if doc else None,
            "DocNum": doc, "U_Final": final, "U_State": state, "U_Lead": lead,
            "U_LossA": loss_a, "U_LossB": loss_b}


ACTIVITIES = [
    # productivity
    act(100, 901, "2031-03-02", emp=1, hours=2, final=30, doc="7001", lead="31"),   # 150 %
    act(101, 902, "2031-03-03", emp=1, hours=1),                                    # 100 %
    act(102, 901, "2031-03-04", emp=1, hours=5, final=1, state="9"),               # excluded
    act(103, 903, "2031-03-04", emp=1, hours=5, final=1),                          # excluded
    act(104, 901, "2031-03-06", emp=2, hours=4, final=36, doc="7001", doc_type="17",
        lead="31"),                                                                 # 90 %
    act(105, 901, "2031-03-07", emp=3, hours=2, final=22, doc="7002", lead="32"),  # 110 %
    act(106, 952, "2031-03-08", emp=3, hours=1),                                    # 100 %
    act(107, 901, "2031-03-08", emp=4, hours=3, final=3, lead="31"),               # by a lead
    # main activities and follow-ups
    act(200, 901, "2031-03-05", emp=1, final=100, doc="7001", lead="31"),
    act(300, 950, "2031-03-20", doc="7001", prev=200, loss_a=3, loss_b=2),
    act(301, 952, "2031-03-21", doc="7001", prev=200, loss_a=1),
    act(304, 951, "2031-03-22", doc="7001", prev=200, loss_b=1),
    act(201, 902, "2031-02-10", emp=2, final=50, doc="7001", lead="32"),
    act(302, 951, "2031-03-02", doc="7001", prev=201, loss_a=10),
    act(202, 901, "2031-02-03", user=502, final=40, doc="7002"),   # default 6 weeks
    act(303, 950, "2031-03-10", doc="7002", prev=202, loss_b=2),
    act(203, 901, "2031-03-28", emp=1, final=10, doc="7001"),                      # too late
    act(305, 950, "2031-03-29", doc="7001", prev=203, loss_a=10),
]


def make_data(tmp_path, activities=ACTIVITIES, employees=EMPLOYEES):
    data = tmp_path / "data"
    shutil.copytree(SAMPLE, data)
    for name, rows in (("activities.json", activities), ("employees.json", employees),
                       ("production_orders.json", ORDERS), ("items.json", ITEMS),
                       ("activity_subjects.json", SUBJECTS), ("user_tables.json", USER_TABLES)):
        (data / name).write_text(json.dumps(rows), encoding="utf-8")
    return data


@pytest.fixture
def sim(tmp_path):
    return SimulatedServiceLayer(make_data(tmp_path))


def client(sim):
    c = ServiceLayerClient("https://sl.test/b1s/v1", "DB", "tester", "pw", transport=sim)
    c.login()
    return c


def ops(report):
    return {o["code"]: o for o in report["operators"]}


# -- formulas ------------------------------------------------------------------ #
def test_round_half_up_and_double():
    assert bonus.round2(Decimal("1.005")) == Decimal("1.01")
    assert bonus.round2(Decimal("-1.005")) == Decimal("-1.01")
    assert bonus.round_double(133.33 * 93.0 / 100) == Decimal("124.00")


def test_real_efficiency_formula():
    two = Decimal(2)
    assert bonus.real_efficiency(30, two, 10) == Decimal(150)
    assert bonus.real_efficiency(30, two, 1) == Decimal(100)        # target not > 1
    assert bonus.real_efficiency(30, two, None) == Decimal(100)
    assert bonus.real_efficiency(None, two, 10) is None             # NULL final
    assert bonus.real_efficiency(30, Decimal(0), 10) is None        # NULLIF(hours, 0)


def test_ratio_skips_null_products_but_keeps_their_hours():
    weight, value = bonus.ratio([(Decimal(2), Decimal(150)), (Decimal(1), None)])
    assert weight == 3 and value == Decimal(100)


@pytest.mark.parametrize("factor,expected", [
    (None, 0), (91.99, 0), (92, 3), (93.99, 3), (94, 8), (100.99, 8), (101, 13), (102.99, 13),
    (103, 18), (104, 18), (104.5, 22.5), (107.37, 25.37), (110, 28), (130, 28)])
def test_level_a_bonus_steps(factor, expected):
    table = RULES.levels["LA"].bonus
    value = None if factor is None else Decimal(str(factor))
    assert bonus.bonus_value(table, value) == Decimal(str(expected))


@pytest.mark.parametrize("factor,expected", [
    (None, 0), (100.99, 0), (101, 0), (101.57, 1.57), (103.92, 3.92), (124, 24), (150, 24)])
def test_level_b_bonus_cap(factor, expected):
    table = RULES.levels["LB"].bonus
    value = None if factor is None else Decimal(str(factor))
    assert bonus.round2(bonus.bonus_value(table, value)) == bonus.round2(
        Decimal(str(expected)))


def test_validation_stage_rounded_vs_activity_unrounded():
    def main(quality, activity):
        return bonus.MainQuality(1, "Op", activity, 0, "S1", "Stage", None, Decimal(1),
                                 Decimal(quality), {}, set())
    mains = [main("87.99", "X"), main("88.00", "X")]      # average 87.995
    stage_level, activity_level = RULES.levels["LA"], RULES.levels["LB"]
    assert stage_level.threshold == activity_level.threshold == 88
    data = bonus.Data()
    a: dict = {}
    bonus.level_totals(a, mains, stage_level, data)
    assert a[1].invalid is False and a[1].quality == Decimal("88.00")
    b: dict = {}
    bonus.level_totals(b, mains, activity_level, data)
    assert b[1].invalid is True and b[1].quality == Decimal("88.00")


def test_window_max_min_weeks_then_weeks_then_default():
    data, start, end = bonus.Data(), bonus.date(2031, 3, 1), bonus.date(2031, 3, 31)
    w = Window()
    row = {"U_WeeksN": 3, "U_WeeksMax": 4, "U_WeeksMin": 1}
    check = lambda day, r, item, win=w: bonus.in_window(    # noqa: E731
        bonus.date.fromisoformat(day), start, end, r, item, win, RULES, data, "P")
    assert check("2031-02-01", row, None) and check("2031-03-24", row, None)
    assert not check("2031-01-31", row, None) and not check("2031-03-25", row, None)
    weeks_only = {"U_WeeksN": 3}
    assert check("2031-02-08", weeks_only, None) and not check("2031-03-11", weeks_only, None)
    assert check("2031-02-15", None, {"U_Weeks": 2}) and not check("2031-02-14", None,
                                                                    {"U_Weeks": 2})
    # default 6 weeks: 2031-01-18 .. 2031-02-17
    assert w.default_weeks == 6
    assert check("2031-01-18", None, {"ItemName": "No weeks"})
    assert check("2031-02-17", None, {"ItemName": "No weeks"})
    assert not check("2031-01-17", None, {"ItemName": "No weeks"})
    assert not check("2031-02-18", None, {"ItemName": "No weeks"})
    no_default = Window(month="activity", use_min_max_weeks=False, default_weeks=0)
    assert not check("2031-03-05", None, {"ItemName": "No weeks"}, no_default)
    assert any("No weeks" in w for w in data.warnings)


# -- levels -------------------------------------------------------------------- #
def test_level_a_report(sim):
    rep = bonus.operator_bonus_report(client(sim), RULES, level="LA", **PERIOD)
    o = ops(rep)
    assert set(o) == {11, 12}
    ana = o[11]
    assert ana["productivity"]["total"] == 133.33 and ana["productivity"]["hours"] == 3.0
    assert {a["activity"]: a["productivity"] for a in ana["productivity"]["by_activity"]
            } == {"Transplant": 150.0, "Cutting": 100.0}
    # 100 final, losses 3 + 2 + 1 + 1 from four follow-ups; activity 203 is out of window
    assert ana["quality"]["total"] == 93.0 and ana["quality"]["finals"] == 100.0
    assert ana["quality"]["by_stage"] == [{"stage": "Stage One", "finals": 100.0,
                                            "quality": 93.0}]
    # factor 124 > 104: 22 + min(124 - 104, 6) = 28
    assert ana["factor"] == 124.0 and ana["bonus"] == 28.0 and "reason" not in ana
    beto = o[12]
    assert beto["productivity"]["total"] == 90.0 and beto["quality"]["total"] == 80.0
    assert beto["bonus"] == 0.0 and beto["reason"] == "No bonus: a stage is under 88% quality"
    assert rep["summary"] == {"operators": 2, "hours": 7.0}


def test_level_b_report_operator_through_user_and_lots(sim):
    rep = bonus.operator_bonus_report(client(sim), RULES, level="Level B", **PERIOD)
    o = ops(rep)
    assert o[21]["productivity"]["total"] == 106.67
    assert o[21]["quality"]["total"] is None and o[21]["factor"] is None
    assert o[21]["bonus"] == 0.0 and "quality" in o[21]["reason"].lower()
    # main activity 202 has no employee: its SAP user's employee (code 22) counts
    assert o[22]["quality"]["total"] == 95.0 and o[22]["productivity"]["total"] is None
    assert o[22]["bonus"] is None
    stage = o[22]["quality"]["by_stage"][0]
    assert stage["stage"] is None and stage["lots"] == [
        {"lot": "(no lot)", "finals": 40.0, "quality": 95.0}]
    assert any("Product two" in w for w in rep["warnings"])       # default weeks used


def test_operator_filter(sim):
    rep = bonus.operator_bonus_report(client(sim), RULES, level="LA", operator="Beto", **PERIOD)
    assert set(ops(rep)) == {12}
    rep = bonus.operator_bonus_report(client(sim), RULES, level="LA", operator=11, **PERIOD)
    assert set(ops(rep)) == {11}


def test_quality_report_groups_and_losses(sim):
    rep = bonus.operator_quality_report(client(sim), RULES, group_by="activity", **PERIOD)
    o = ops(rep)
    assert set(o) == {11, 12, 22}
    group = o[11]["groups"][0]
    assert group["activity"] == "Transplant" and group["quality"] == 93.0
    assert group["losses"] == {"U_LossA": 4.0, "U_LossB": 3.0}
    assert group["follow_ups"] == 3 and group["main_activities"] == 1
    lots = bonus.operator_quality_report(client(sim), RULES, level="LA", group_by="lot",
                                         **PERIOD)
    assert ops(lots)[11]["groups"][0]["lot"] == "L1"


# -- corrections ------------------------------------------------------------------ #
def test_corrections_off_by_default_and_compared(sim):
    rep = bonus.operator_bonus_report(client(sim), RULES, level="LA", compare_corrections=True,
                                      **PERIOD)
    assert ops(rep)[12]["productivity"]["total"] == 90.0          # official unchanged
    comp = {c["correction"]: c for c in rep["correction_comparison"]}
    doctype = comp["require_production_order_doctype"]["changes"]
    assert doctype == [{"operator": "Beto Two (12)",
                        "bonus": {"official": 0.0, "with_correction": None},
                        "factor": {"official": 72.0, "with_correction": None},
                        "productivity": {"official": 90.0, "with_correction": None}}]
    assert comp["exclude_extra_subjects_from_productivity"]["changes"] == []


def test_doctype_correction_on(sim):
    rules = RULES.with_correction("require_production_order_doctype")
    rep = bonus.operator_bonus_report(client(sim), rules, level="LA", **PERIOD)
    assert ops(rep)[12]["productivity"]["total"] is None


def test_extra_subjects_correction(sim):
    on = RULES.with_correction("exclude_extra_subjects_from_productivity")
    assert ops(bonus.operator_bonus_report(client(sim), on, level="LB", **PERIOD)
               )[21]["productivity"]["total"] == 110.0


# -- responsibles ------------------------------------------------------------------ #
def test_responsible_report_official(sim):
    rep = bonus.responsible_team_report(client(sim), RULES, **PERIOD)
    rows = {r["responsible"]: r for r in rep["responsibles"]}
    dora, eva = rows["Dora Lead"], rows["Eva Lead"]
    # activity 107 was done by a responsible: not counted
    assert dora["productivity"] == 110.0 and dora["hours"] == 6.0
    assert dora["productivity_bonus"] == 12                  # 110 > 103
    # final counted once per follow-up: (200 - 6) / 200
    assert dora["quality"] == 97.0 and dora["quality_bonus"] == 12   # 97 > 94
    assert eva["productivity"] == 110.0 and eva["quality"] is None
    assert eva["quality_bonus"] is None


@pytest.mark.parametrize("name,who,key,value", [
    ("leads_quality_dedupe", "Dora Lead", "quality", 94.0),
    ("leads_window_like_levels", "Eva Lead", "quality", 80.0),
    ("require_production_order_doctype", "Dora Lead", "productivity", 150.0),
])
def test_responsible_corrections(sim, name, who, key, value):
    off = {r["responsible"]: r for r in bonus.responsible_team_report(
        client(sim), RULES, **PERIOD)["responsibles"]}
    on = {r["responsible"]: r for r in bonus.responsible_team_report(
        client(sim), RULES.with_correction(name), **PERIOD)["responsibles"]}
    assert on[who][key] == value and off[who][key] != value


def test_responsible_compare_lists_every_correction(sim):
    rep = bonus.responsible_team_report(client(sim), RULES, compare_corrections=True, **PERIOD)
    comp = {c["correction"]: c for c in rep["correction_comparison"]}
    assert set(comp) == set(bonus.CORRECTIONS)
    dedupe = comp["leads_quality_dedupe"]["changes"][0]
    assert dedupe["quality"] == {"official": 97.0, "with_correction": 94.0}
    # 94 is not above 94: the second step (from 88) applies
    assert dedupe["quality_bonus"] == {"official": 12, "with_correction": 6}


# -- permission ------------------------------------------------------------------- #
@pytest.mark.parametrize("how", ["denied", "hidden"])
def test_no_hr_permission(sim, how):
    if how == "denied":
        sim.denied["tester"] = {"EmployeesInfo"}
    else:
        sim.hidden_fields["tester"] = {"U_Level"}
    c = client(sim)
    for call in (lambda: bonus.operator_bonus_report(c, RULES, level="LA", **PERIOD),
                 lambda: bonus.operator_quality_report(c, RULES, **PERIOD),
                 lambda: bonus.responsible_team_report(c, RULES, **PERIOD)):
        with pytest.raises(bonus.BonusError, match="No permission to see bonuses"):
            call()


def test_not_configured(sim):
    with pytest.raises(bonus.BonusError, match="not configured"):
        bonus.operator_bonus_report(client(sim), BonusRules(), level="LA", **PERIOD)


def test_only_code_and_name_of_employees(sim):
    rep = bonus.operator_bonus_report(client(sim), RULES, level="LB", **PERIOD)
    text = json.dumps(rep)
    assert "ApplicationUserID" not in text and "502" not in text and "LV-B" not in text


def test_period_limits(sim):
    with pytest.raises(bonus.BonusError, match="maximum"):
        bonus.operator_bonus_report(client(sim), RULES, level="LA", date_from="2031-01-01",
                                    date_to="2031-03-31")
    with pytest.raises(bonus.BonusError, match="Unknown level"):
        bonus.operator_bonus_report(client(sim), RULES, level="ZZ", **PERIOD)


# -- follow-ups in get_activity ----------------------------------------------------- #
def test_activity_links(sim):
    c = client(sim)
    from src.activity_fields import ActivityFields
    main = bonus.activity_links(c, c.get_activity(200, True), RULES, ActivityFields())
    assert [f["code"] for f in main["follow_ups"]] == [300, 301, 304]
    assert main["follow_ups"][0]["losses"] == {"U_LossA": 3.0, "U_LossB": 2.0}
    assert main["follow_ups"][0]["total_losses"] == 5.0
    follow = bonus.activity_links(c, c.get_activity(300, True), RULES, ActivityFields())
    assert follow["main_activity"]["code"] == 200
    assert follow["main_activity"]["final_quantity"] == 100.0
    assert "follow_ups" not in follow


def test_tools_end_to_end(sim):
    from mcp.server.mcpserver.exceptions import ToolError
    from src.readonly_tools import build_tools
    c = client(sim)
    tools = build_tools(lambda name, params, action: action(c), employee_name_only=True,
                        bonus_rules=lambda: RULES)
    rep = tools["operator_bonus_report"](level="LA", compare_corrections=True, **PERIOD)
    assert ops(rep)[11]["bonus"] == 28.0 and rep["correction_comparison"]
    assert tools["operator_quality_report"](**PERIOD)["group_by"] == "stage"
    assert tools["responsible_team_report"](**PERIOD)["responsibles"]
    shown = tools["get_activity"](activity_code=200)
    assert [f["code"] for f in shown["follow_ups"]] == [300, 301, 304]
    assert not any(k.startswith("U_") for k in shown)
    broken = build_tools(lambda name, params, action: action(c),
                         bonus_rules=lambda: (_ for _ in ()).throw(BonusRulesError("x")))
    with pytest.raises(ToolError, match="Bonus rules problem"):
        broken["operator_bonus_report"](level="LA", **PERIOD)
    assert broken["get_activity"](activity_code=300)["main_activity"]["code"] == 200


# -- rules file -------------------------------------------------------------------- #
def test_rules_validation():
    raw = json.loads(json.dumps(_raw_example()))
    raw["corrections"]["unknown_fix"] = True
    with pytest.raises(BonusRulesError, match="unknown correction"):
        rules_from_dict(raw)
    raw = _raw_example()
    raw["levels"]["LA"]["validation"]["scope"] = "lot"
    with pytest.raises(BonusRulesError, match="scope"):
        rules_from_dict(raw)
    raw = _raw_example()
    raw["responsibles"]["quality_bonus"] = [{"bonus": 5}]
    with pytest.raises(BonusRulesError, match="from / above"):
        rules_from_dict(raw)
    assert all(v is False for v in RULES.corrections.values())
    assert RULES.levels["LA"].bonus.steps[0] == Step(103, False, 18)
    assert RULES.levels["LB"].bonus == BonusTable(above=101, above_base=1, above_cap=23)
    assert RULES.responsibles.follow_up_lookback_days == 112
    assert RULES.responsibles.window.default_weeks == 0      # left out: no default
    assert RULES.excluded_states == (9.0,)


def _raw_example():
    import tomllib
    with open(SAMPLE / "bonus_rules.example.toml", "rb") as fh:
        return tomllib.load(fh)
