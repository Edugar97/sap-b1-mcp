"""Activity field dictionary: labels, choices, ratings, hidden empty fields,
unclassified fields, follow-ups with losses, categories and multipliers,
start date vs entry date, and duration checks. Invented dictionary and data."""
from __future__ import annotations

from pathlib import Path

import pytest

from src.activity_fields import (UNCLASSIFIED, ActivityFields, ActivityFieldsError,
                                 fields_from_dict, has_value, load_activity_fields,
                                 load_activity_fields_from_config, parse_time)
from src.operator_hours import OperatorHoursError, OperatorHoursSettings, operator_hours_report
from src.readonly_tools import build_tools
from src.service_layer import ServiceLayerClient
from src.simulator import SimulatedServiceLayer
from tests.test_operator_hours import FakeClient, act

ROOT = Path(__file__).resolve().parents[1]
DATA = ROOT / "sample_data"
BASE = "https://sl.invalid/b1s/v1"

DICT = {
    "dates": {"activity_date_property": "StartDate", "start_time_property": "StartTime",
              "end_time_property": "EndTime", "entry_date_property": "ActivityDate"},
    "duration": {"storage": "seconds", "check_against_times": True, "tolerance_minutes": 2},
    "scales": {"rating_1_5": {"1": "Poor", "2": "Fair", "3": "Good", "4": "Very good",
                              "5": "Excellent"}},
    "groups": {"prod": "Production", "qa": "Quality", "check": "Inspection"},
    "field": [
        {"name": "U_Start", "label": "Initial quantity", "kind": "quantity", "group": "prod"},
        {"name": "U_End", "label": "Final quantity", "kind": "quantity", "group": "prod"},
        {"name": "U_Bench", "label": "Bench", "kind": "number", "group": "prod"},
        {"name": "U_Contam", "label": "Contaminated", "kind": "quantity", "group": "qa"},
        {"name": "U_Wilted", "label": "Wilted", "kind": "quantity", "group": "qa"},
        {"name": "U_Stunted", "label": "Stunted", "kind": "quantity", "group": "qa"},
        {"name": "U_Seal", "label": "Package seal", "kind": "choice", "group": "check",
         "values": {"Y": "Sealed", "N": "Damaged"}},
        {"name": "U_Labelled", "label": "Labelled", "kind": "choice", "group": "check",
         "values": {"1": "Labelled", "0": "Not labelled"}},
        {"name": "U_Clean", "label": "Cleanliness", "kind": "rating", "group": "check"},
        {"name": "U_Shipped", "label": "Ship date", "kind": "date", "group": "check"},
        {"name": "U_Inspector", "label": "Inspectors", "kind": "linked", "group": "check",
         "linked_table": "INSPECTORS"},
        {"name": "U_NotInThisDb", "label": "New field", "kind": "quantity", "group": "qa"},
    ],
    "subjects": {
        "operation_types": {"3": "Lab propagation", "5": "Greenhouse"},
        "follow_up_subjects": [40],
        "loss_fields": ["U_Contam", "U_Wilted", "U_Stunted", "U_NotInThisDb"],
        "hours_multiplier": {"NIGHT CREW": 1.5},
        "categories": {"absence": ["VACATION", "Sick LEAVE"], "training": ["Résumé workshop"]},
    },
}
FIELDS = fields_from_dict(DICT)


# --------------------------------------------------------------------------- #
# Presentation of user fields
# --------------------------------------------------------------------------- #
def test_labels_groups_choice_rating_and_empty_fields_hidden():
    row = {"ActivityCode": 1, "U_Start": 1200, "U_End": 0, "U_Bench": "", "U_Contam": None,
           "U_Seal": "y", "U_Labelled": "0", "U_Clean": 4, "U_Shipped": "2026-10-03T00:00:00Z",
           "U_Inspector": "R07"}
    shown = FIELDS.user_fields(row)
    assert shown == {
        "Production": {"Initial quantity": 1200},           # 0, "" and None hidden
        "Inspection": {"Package seal": "Sealed",          # choice, case-insensitive code
                       "Labelled": "Not labelled",           # a defined "0" code is shown
                       "Cleanliness": "Very good (4)",       # rating via scales.rating_1_5
                       "Ship date": "2026-10-03",
                       "Inspectors": "R07"},
    }
    assert list(shown) == ["Production", "Inspection"]         # [groups] order


def test_unknown_choice_code_and_rating_out_of_scale_are_kept_raw():
    row = {"U_Seal": "MAYBE", "U_Clean": 9}
    assert FIELDS.user_fields(row) == {"Inspection": {"Package seal": "MAYBE",
                                                      "Cleanliness": 9}}


def test_database_fields_missing_from_dictionary_go_unclassified():
    row = {"U_Start": 5, "U_LegacyCode": "AB-1", "U_Zero": 0, "U_Blank": "  "}
    shown = FIELDS.user_fields(row)
    assert shown[UNCLASSIFIED] == {"U_LegacyCode": "AB-1"}  # technical name, empties hidden
    assert list(shown)[-1] == UNCLASSIFIED


def test_dictionary_fields_missing_from_database_are_ignored():
    # U_NotInThisDb is in the dictionary (and in loss_fields) but not in the row.
    row = {"ActivityCode": 2, "Subject": 40, "U_Contam": 3, "U_Wilted": 1, "U_Stunted": 0}
    assert "New field" not in str(FIELDS.user_fields(row))
    follow = FIELDS.follow_up(row)
    assert follow["losses"] == {"Contaminated": 3, "Wilted": 1, "Stunted": 0}
    assert follow["total_losses"] == 4


def test_has_value():
    for empty in (None, "", "  ", 0, 0.0, "0", "0.00"):
        assert not has_value(empty)
    for full in (1, 0.5, "x", "Y", -2):
        assert has_value(full)


def test_present_hides_raw_user_fields_and_adds_hours():
    row = {"ActivityCode": 3, "StartDate": "2026-10-05T00:00:00Z", "StartTime": "07:00:00",
           "EndTime": "08:00:00", "Duration": 3600, "DurationType": "du_Seconds",
           "Subject": 1, "U_Start": 10}
    out = FIELDS.present(row, include_user_fields=False)
    assert out["hours"] == 1 and "duration_warning" not in out
    assert not any(k.startswith("U_") for k in out) and "user_fields" not in out
    assert FIELDS.present(row, True)["user_fields"] == {"Production": {"Initial quantity": 10}}


# --------------------------------------------------------------------------- #
# Follow-ups
# --------------------------------------------------------------------------- #
def test_follow_up_shows_losses_total_and_original_activity():
    row = {"ActivityCode": 9, "Subject": 40, "PreviousActivity": 7,
           "U_Contam": 12, "U_Wilted": 5, "U_Stunted": 2.5}
    out = FIELDS.present(row, include_user_fields=False)
    assert out["follow_up"] == {"losses": {"Contaminated": 12, "Wilted": 5, "Stunted": 2.5},
                                "total_losses": 19.5, "original_activity": 7}
    assert "follow_up" not in FIELDS.present({**row, "Subject": 41}, False)


# --------------------------------------------------------------------------- #
# Duration
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("value, minutes", [("07:00:00", 420), ("07:30", 450), (700, 420),
                                            ("0730", 450), ("16:05:00", 965)])
def test_parse_time(value, minutes):
    assert parse_time(value).total_seconds() / 60 == minutes


def test_duration_in_seconds_ignores_duration_type():
    row = {"Duration": 5400, "DurationType": "du_Hours"}      # stored in seconds anyway
    assert FIELDS.hours(row) == 1.5
    by_type = fields_from_dict({**DICT, "duration": {"storage": "by_type"}})
    assert by_type.hours({"Duration": 90, "DurationType": "du_Minuts"}) == 1.5
    assert by_type.hours({"Duration": 1, "DurationType": "du_Weeks"}) is None


def test_duration_warning_beyond_tolerance_only():
    base = {"StartDate": "2026-10-05T00:00:00Z", "StartTime": "07:00:00",
            "EndDueDate": "2026-10-05T00:00:00Z"}
    ok = {**base, "EndTime": "08:00:30", "Duration": 3600}    # 30 s off: within 2 min
    bad = {**base, "EndTime": "08:30:00", "Duration": 3600}   # 30 min off
    assert FIELDS.duration_warning(ok, FIELDS.hours(ok)) is None
    assert "1.50 h" in FIELDS.duration_warning(bad, FIELDS.hours(bad))
    overnight = {"StartDate": "2026-10-05T00:00:00Z", "StartTime": "22:00:00",
                 "EndDueDate": "2026-10-06T00:00:00Z", "EndTime": "02:00:00",
                 "Duration": 4 * 3600}
    assert FIELDS.duration_warning(overnight, 4.0) is None
    unchecked = fields_from_dict({**DICT, "duration": {"storage": "seconds",
                                                       "check_against_times": False}})
    assert unchecked.duration_warning(bad, 1.0) is None
    assert FIELDS.duration_warning({**bad, "EndTime": None}, 1.0) is None   # no end time


# --------------------------------------------------------------------------- #
# operator_hours_report with the dictionary
# --------------------------------------------------------------------------- #
QTY = OperatorHoursSettings(initial_quantity_field="U_Start", final_quantity_field="U_End",
                            lot_field="U_Lot")


class SubjectClient(FakeClient):
    def __init__(self, activities):
        super().__init__(activities)
        self.tables["ActivityTypes"].append({"Code": 9, "Name": "IT support"})
        self.tables["ActivitySubjects"] += [
            {"Code": 30, "Description": "Night Crew"},
            {"Code": 31, "Description": "Vacation"},
            {"Code": 32, "Description": "resume WORKSHOP"},
            {"Code": 40, "Description": "Follow-ups"}]

    def list_recent_activities(self, top=1, include_user_fields=False, **_):
        return [{k: v for k, v in self.activities[0].items()}] if self.activities else []


def run(rows, settings=QTY, fields=FIELDS, **kwargs):
    kwargs.setdefault("date_from", "2026-10-01")
    kwargs.setdefault("date_to", "2026-10-31")
    return operator_hours_report(SubjectClient(rows), settings, fields=fields, **kwargs)


def test_categories_and_multiplier_ignore_accents_and_case():
    rows = [act(1, subject=30, duration=3 * 3600),          # "Night Crew" x1.5
            act(2, subject=31, duration=8 * 3600),          # "Vacation" -> absence
            act(3, subject=32, duration=2 * 3600),          # "resume WORKSHOP" -> training
            act(4, subject=20, duration=1 * 3600)]          # not listed -> operation
    result = run(rows, group_by="detail")
    by_code = {r["activity_code"]: r for r in result["rows"]}
    assert by_code[1]["multiplier"] == 1.5 and by_code[1]["hours"] == 4.5
    assert [by_code[c]["category"] for c in (1, 2, 3, 4)] == [
        "operation", "absence", "training", "operation"]
    assert result["totals"]["hours_by_category"] == {
        "absence": {"hours": 8, "activities": 1},
        "operation": {"hours": 5.5, "activities": 2},
        "training": {"hours": 2, "activities": 1}}
    grouped = run(rows)["groups"][0]
    assert grouped["hours_by_category"]["absence"]["hours"] == 8


def test_only_operation_types_by_default():
    rows = [act(1, area=3, duration=3600), act(2, area=5, duration=3600),
            act(3, area=9, duration=3600)]                  # IT support: not operation
    default = run(rows, group_by="detail")
    assert [r["activity_code"] for r in default["rows"]] == [1, 2]
    assert [t["code"] for t in default["activity_types"]] == [3, 5]
    every = run(rows, group_by="detail", include_all_types=True)
    assert [r["activity_code"] for r in every["rows"]] == [1, 2, 3]
    assert every["activity_types"] == "all"
    explicit = run(rows, group_by="detail", area="IT support")  # an explicit area wins
    assert [r["activity_code"] for r in explicit["rows"]] == [3]


def test_report_filters_on_start_date_not_entry_date():
    rows = [act(1, day="2026-09-30", entered="2026-10-01", duration=3600),  # started Sept
            act(2, day="2026-10-31", entered="2026-11-01", duration=3600),  # started Oct
            act(3, day="2026-10-10", duration=3600)]
    result = run(rows, group_by="detail")
    assert [r["activity_code"] for r in result["rows"]] == [2, 3]
    assert result["rows"][0]["date"] == "2026-10-31"
    assert result["rows"][0]["entry_date"] == "2026-11-01"     # shown when it differs
    assert "entry_date" not in result["rows"][1]
    assert result["date_basis"] == "start date (StartDate)"


def test_report_warns_about_inconsistent_duration():
    rows = [act(1, duration=3600, StartTime="07:00:00", EndTime="08:00:00"),
            act(2, duration=3600, StartTime="07:00:00", EndTime="09:00:00")]
    result = run(rows, group_by="detail")
    assert "duration_warning" in result["rows"][1] and "duration_warning" not in result["rows"][0]
    assert any("1 activities have a duration" in w and "2" in w for w in result["warnings"])
    assert result["totals"]["hours"] == 2                       # hours follow the duration


def test_quantity_fields_follow_config_and_use_dictionary_labels():
    result = run([act(1, duration=3600, start=100, end=95)])
    assert result["quantity_fields"] == {"initial": "Initial quantity",
                                         "final": "Final quantity"}
    assert result["totals"]["initial_quantity"] == 100
    with pytest.raises(OperatorHoursError, match="not a quantity"):
        run([act(1)], OperatorHoursSettings(initial_quantity_field="U_Seal"))
    with pytest.raises(OperatorHoursError, match="not a quantity"):
        run([act(1)], OperatorHoursSettings(final_quantity_field="U_Unknown"))


def test_quantity_field_missing_in_database_is_ignored_with_warning():
    rows = [{k: v for k, v in act(1, duration=3600).items() if k != "U_End"}]
    result = run(rows)
    assert result["quantity_fields"]["final"] is None
    assert result["totals"]["final_quantity"] is None
    assert any("U_End" in w for w in result["warnings"])


# --------------------------------------------------------------------------- #
# Loading and validation
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("change, message", [
    ({"duration": {"storage": "minutes"}}, "storage"),
    ({"field": [{"name": "Start", "label": "x", "kind": "text", "group": "prod"}]}, "user field"),
    ({"field": [{"name": "U_A", "label": "x", "kind": "money", "group": "prod"}]}, "kind"),
    ({"field": [{"name": "U_A", "label": "x", "kind": "text", "group": "nope"}]}, "group"),
    ({"field": [{"name": "U_A", "label": "x", "kind": "choice", "group": "prod"}]}, "values"),
    ({"field": [{"name": "U_A", "label": "x", "kind": "linked", "group": "prod"}]},
     "linked_table"),
    ({"dates": {"activity_date_property": "StartDate eq 1"}}, "property"),
    ({"subjects": {"hours_multiplier": {"X": 0}}}, "> 0"),
    ({"subjects": {"categories": {"a": ["X"], "b": ["x"]}}}, "two categories"),
    ({"subjects": {"follow_up_subjects": ["fifty"]}}, "numeric"),
])
def test_invalid_dictionary_is_refused(change, message):
    with pytest.raises(ActivityFieldsError, match=message):
        fields_from_dict({**DICT, **change})


def test_example_dictionary_loads_and_config_path_is_relative_to_root(tmp_path):
    example = load_activity_fields(DATA / "activity_fields.example.toml")
    assert example.storage == "seconds" and example.activity_date_property == "StartDate"
    assert example.fields["U_QtyStart"].label == "Initial quantity"
    config = tmp_path / "c.toml"
    config.write_text('[activities]\nactivity_fields_file = '
                      '"sample_data/activity_fields.example.toml"\n', encoding="utf-8")
    assert load_activity_fields_from_config(config, ROOT).fields == example.fields
    config.write_text("[service_layer]\n", encoding="utf-8")
    assert load_activity_fields_from_config(config, ROOT) == ActivityFields()
    config.write_text('[activities]\nactivity_fields_file = "missing.toml"\n', encoding="utf-8")
    with pytest.raises(ActivityFieldsError, match="not found"):
        load_activity_fields_from_config(config, tmp_path)


def test_live_config_without_technical_user_loads_for_org_mode(tmp_path):
    from src.config import load_config, load_settings
    config = tmp_path / "live.toml"
    config.write_text('[service_layer]\nmode = "live"\nbase_url = "https://sl.invalid/b1s/v1"\n'
                      'company_db = "TESTDB"\nverify_tls = true\n', encoding="utf-8")
    settings = load_settings(config)
    assert settings.company_db == "TESTDB" and settings.username == ""
    with pytest.raises(RuntimeError, match="username is required"):
        load_config(config)                 # stdio mode still needs the technical user


# --------------------------------------------------------------------------- #
# Tools end to end on the simulator with the example dictionary
# --------------------------------------------------------------------------- #
@pytest.fixture
def tools():
    sim = SimulatedServiceLayer(DATA)
    client = ServiceLayerClient(BASE, "SIMULATED", "tech", "", transport=sim)
    example = load_activity_fields(DATA / "activity_fields.example.toml")
    yield build_tools(lambda name, params, action: action(client),
                      activity_fields=lambda: example)
    client.close()


def test_tools_filter_activities_by_start_date(tools):
    import json
    rows = json.loads((DATA / "activities.json").read_text(encoding="utf-8"))
    late = [r for r in rows if r["StartDate"][:10] != r["ActivityDate"][:10]]
    assert late, "the sample data must have tasks entered after their start date"
    day = late[0]["StartDate"][:10]
    found = tools["list_recent_activities"](top=100, date_from=day, date_to=day)
    assert late[0]["ActivityCode"] in [r["ActivityCode"] for r in found]
    assert all(r["StartDate"][:10] == day for r in found)
    entered = late[0]["ActivityDate"][:10]
    by_entry_only = [r["ActivityCode"] for r in rows
                     if r["ActivityDate"][:10] == entered and r["StartDate"][:10] != entered]
    on_entry_day = [r["ActivityCode"] for r in tools["list_recent_activities"](
        top=100, date_from=entered, date_to=entered)]
    assert not set(by_entry_only) & set(on_entry_day)


def test_get_activity_with_labels_follow_up_and_unclassified(tools):
    import json
    rows = json.loads((DATA / "activities.json").read_text(encoding="utf-8"))
    follow = next(r for r in rows if r["Subject"] == 26 and r["Activity"] == "cn_Task")
    out = tools["get_activity"](follow["ActivityCode"], include_user_fields=True)
    assert out["follow_up"]["original_activity"] == follow["ActivityCode"] - 3
    assert out["follow_up"]["total_losses"] == (
        follow["U_LossContaminated"] + follow["U_LossWilted"] + follow["U_LossStunted"])
    assert "Quality follow-up" in out["user_fields"]
    assert not any(k.startswith("U_") for k in out)
    with_note = next(r for r in rows if r.get("U_BenchNote"))
    shown = tools["get_activity"](with_note["ActivityCode"], include_user_fields=True)
    assert shown["user_fields"][UNCLASSIFIED]["U_BenchNote"] == "Bench B"
    assert "Maintenance note" not in str(shown)       # dictionary field not in the database
    plain = tools["get_activity"](with_note["ActivityCode"])
    assert "user_fields" not in plain and plain["hours"] is not None


def test_simulator_duration_warning_and_categories(tools):
    report = tools["operator_hours_report"]("2026-10-01", "2026-10-30", group_by="detail",
                                            include_all_types=True)
    assert any("differs from" in w or "have a duration" in w for w in report.get("warnings", []))
    categories = report["totals"]["hours_by_category"]
    assert "absence" in categories and "operation" in categories
