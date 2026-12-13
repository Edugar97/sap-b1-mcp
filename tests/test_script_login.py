"""Sign-in rules of the scripts that talk to SAP: --user mandatory, password
always typed (getpass), stored passwords never read, no retry after a
rejected login."""
from __future__ import annotations

import importlib.util
import io
import re
from pathlib import Path

import pytest

from src import script_login
from src.config import Settings
from src.simulator import SimulatedServiceLayer

ROOT = Path(__file__).resolve().parents[1]
SAP_SCRIPTS = ("register_queries.py", "check_connection.py", "check_inventory.py",
               "check_bonus.py", "check_sessions.py", "check_metadata.py")


def load(name):
    spec = importlib.util.spec_from_file_location(name[:-3], ROOT / "scripts" / name)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_every_script_that_talks_to_sap_uses_the_rules():
    talking = {p.name for p in (ROOT / "scripts").glob("*.py")
               if re.search(r"ServiceLayerClient|UserSessionClient|make_client",
                            p.read_text(encoding="utf-8"))}
    assert talking == set(SAP_SCRIPTS)
    for name in SAP_SCRIPTS:
        text = (ROOT / "scripts" / name).read_text(encoding="utf-8")
        assert "keyring" not in text and "load_config" not in text, name
        assert "add_user_argument(parser)" in text and "ask_password(" in text, name


def test_password_needs_a_console(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    with pytest.raises(SystemExit) as exc:
        script_login.ask_password("manager")
    assert "separate PowerShell window" in str(exc.value)


def test_rejected_login_stops_and_says_why():
    sim = SimulatedServiceLayer(ROOT / "sample_data", users={"ops.demo": "right"})
    settings = Settings(base_url="https://sl.invalid/b1s/v1", company_db="DB", username="",
                        verify=True, timeout=5)
    client = script_login.UserSessionClient(settings.base_url, settings.company_db,
                                            "ops.demo", transport=sim)
    lines = []
    assert script_login.sign_in(client, "wrong", lines.append) is False
    assert lines[0].startswith(script_login.LOGIN_REJECTED)
    assert sim.login_attempts == ["ops.demo"]


@pytest.mark.parametrize("name", ["check_connection.py", "check_metadata.py"])
def test_user_is_mandatory(name):
    with pytest.raises(SystemExit):
        load(name).main(["--config", str(ROOT / "config.example.toml")],
                        ask=lambda prompt: "x")


def test_check_connection_signs_in_once(tmp_path, capsys):
    config = tmp_path / "c.toml"
    config.write_text('[service_layer]\nmode = "simulated"\n', encoding="utf-8")
    module = load("check_connection.py")
    assert module.main(["--config", str(config), "--user", "tester"],
                       ask=lambda prompt: "pw") == 0
    assert "Login OK (simulated mode" in capsys.readouterr().out
