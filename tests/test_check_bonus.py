"""scripts/check_bonus.py: schema, counts and access only; --validate prints
codes and figures, never employee names."""
import importlib.util
import sys
from pathlib import Path

from src.service_layer import UserSessionClient
from src.simulator import SimulatedServiceLayer
from tests.test_bonus import make_data

ROOT = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("check_bonus", ROOT / "scripts" / "check_bonus.py")
probe = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = probe
_spec.loader.exec_module(probe)


def run(tmp_path, argv, sim=None):
    sim = sim or SimulatedServiceLayer(make_data(tmp_path))
    lines = []
    code = probe.main(["--user", "tester", *argv], client_factory=lambda: UserSessionClient(
        "https://sl.test/b1s/v1", "DB", "tester", transport=sim), out=lines.append,
        ask=lambda prompt: "pw")
    return code, lines


def test_access_lists_field_names_not_values(tmp_path):
    code, lines = run(tmp_path, ["--access-only", "--table", "TARGETS", "--table", "NOPE",
                                 "--level-field", "U_Level"])
    text = "\n".join(lines)
    assert code == 0
    assert "@TARGETS as U_TARGETS: readable" in text and "'U_Target'" in text
    assert "@NOPE as U_NOPE: error" in text
    assert "'U_Level'" in text and "Ana" not in text and "LV-A" not in text


def test_level_counts_give_values_and_counts_only(tmp_path):
    code, lines = run(tmp_path, ["--table", "TARGETS", "--level-field", "U_Level"])
    text = "\n".join(lines)
    assert "EmployeesInfo per U_Level: (empty): 1, LV-A: 2, LV-B: 2" in text
    assert "Ana" not in text


def test_no_hr_permission_is_reported(tmp_path):
    sim = SimulatedServiceLayer(make_data(tmp_path))
    sim.denied["tester"] = {"EmployeesInfo"}
    _, lines = run(tmp_path, ["--access-only", "--level-field", "U_Level"], sim)
    assert any(line.startswith("EmployeesInfo (") and "no permission" in line for line in lines)


def test_validate_prints_codes_and_figures(tmp_path):
    config = tmp_path / "config.toml"
    rules = (ROOT / "sample_data" / "bonus_rules.example.toml").as_posix()
    config.write_text(f'[bonus]\nrules_file = "{rules}"\n', encoding="utf-8")
    code, lines = run(tmp_path, ["--config", str(config), "--validate", "2031-03-01",
                                 "2031-03-31"])
    text = "\n".join(lines)
    assert code == 0
    assert "== Level LA: 2 operators, hours 7.0" in text
    assert "  11: productivity 133.33, quality 93.0, factor 124.0, bonus 28.0" in text
    assert "  31: productivity 110.0 (bonus 12.0), quality 97.0 (bonus 12.0)" in text
    assert "Ana" not in text and "Dora" not in text


def test_invalid_names_rejected(tmp_path):
    import pytest
    never_used = object()       # the arguments are refused before any sign-in
    with pytest.raises(SystemExit):
        run(tmp_path, ["--table", "bad name"], never_used)
    with pytest.raises(SystemExit):
        run(tmp_path, ["--level-field", "Level"], never_used)
