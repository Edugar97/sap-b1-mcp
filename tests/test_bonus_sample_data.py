"""The three bonus tools end to end with the bundled sample data: by stdio
(config.example.toml) and in organization mode (org.example.toml).

The bonus block of scripts/build_sample_data.py has its main activities in
May 2026 and the period to report in June 2026. Expected figures follow the
invented scale of sample_data/bonus_rules.example.toml:
- Nadia Fuentes (Level A): productivity 112, quality 97, factor 108.64 > 104,
  bonus 22 + 4.64 = 26.64.
- Tomas Orellana (Level A): quality 87.2, under 88: no bonus, with the reason.
- Irene Campos (Level B): factor 107.8 > 101, bonus 1 + 6.8 = 7.8.
- Hugo Serrano (Level B): factor 94.08, below the minimum: no bonus.
- Team lead Andrea Lemus: productivity 111.4 > 103 and quality 97.43 > 94,
  12 + 12. Team lead Oscar Villeda: quality 93.33 (from 88): 6.
"""
from __future__ import annotations

import json
from pathlib import Path

from starlette.testclient import TestClient

import src.server as srv
from src.org.app import build_server
from tests.test_org import call_tool, connect, mcp_session, tool_result
from tests.test_org_example import PUBLIC, example_copy
from tests.test_simulator import example_env  # noqa: F401  (fixture)

ROOT = Path(__file__).resolve().parents[1]
JUNE = {"date_from": "2026-06-01", "date_to": "2026-06-30"}


def by_code(report: dict) -> dict:
    return {o["code"]: o for o in report["operators"]}


def check_level_a(report: dict) -> None:
    ops = by_code(report)
    assert set(ops) == {401, 402}
    nadia, tomas = ops[401], ops[402]
    assert nadia["productivity"]["total"] == 112.0 and nadia["quality"]["total"] == 97.0
    assert nadia["factor"] == 108.64 and nadia["bonus"] == 26.64 and "reason" not in nadia
    assert tomas["quality"]["total"] == 87.2 and tomas["bonus"] == 0.0
    assert tomas["reason"] == "No bonus: a stage is under 88% quality"
    assert not report.get("warnings")


def check_level_b(report: dict) -> None:
    ops = by_code(report)
    assert ops[411]["factor"] == 107.8 and ops[411]["bonus"] == 7.8
    assert ops[412]["factor"] == 94.08 and ops[412]["bonus"] == 0.0 and ops[412]["reason"]
    lots = ops[411]["quality"]["by_stage"][0]["lots"]
    assert lots == [{"lot": "B-0603", "finals": 300.0, "quality": 98.0}]


def check_quality(report: dict) -> None:
    ops = by_code(report)
    assert set(ops) == {401, 402, 411, 412}
    nadia = ops[401]["groups"][0]
    assert nadia["stage"] == "Hardening" and nadia["quality"] == 97.0
    assert nadia["total_losses"] == 12.0 and nadia["follow_ups"] == 1


def check_leads(report: dict) -> None:
    rows = {r["responsible"]: r for r in report["responsibles"]}
    andrea, oscar = rows["Andrea Lemus"], rows["Oscar Villeda"]
    assert andrea["productivity"] == 111.4 and andrea["productivity_bonus"] == 12
    assert andrea["quality"] == 97.43 and andrea["quality_bonus"] == 12
    assert oscar["productivity"] == 97.0 and not oscar["productivity_bonus"]
    assert oscar["quality"] == 93.33 and oscar["quality_bonus"] == 6


def test_bonus_tools_by_stdio(example_env):  # noqa: F811
    check_level_a(srv.operator_bonus_report(level="LA", **JUNE))
    check_level_b(srv.operator_bonus_report(level="Level B", **JUNE))
    quality = srv.operator_quality_report(**JUNE)
    check_quality(quality)
    # Loss fields are shown with the labels of the sample activity dictionary.
    losses = by_code(quality)[401]["groups"][0]["losses"]
    assert losses == {"Rejected: weak roots": 8.0, "Rejected: leaf damage": 4.0}
    check_leads(srv.responsible_team_report(**JUNE))


def test_bonus_tools_in_organization_mode(tmp_path):
    server = build_server(example_copy(tmp_path))
    users = json.loads((ROOT / "sample_data" / "sim_users.json").read_text(encoding="utf-8"))
    password = next(u["Password"] for u in users if u["UserName"] == "luis.demo")
    with TestClient(server.org.app, base_url=PUBLIC, follow_redirects=False,
                    client=("127.0.0.1", 50000)) as http:
        token, _ = connect(http, "luis.demo", password, public=PUBLIC)
        sid = mcp_session(http, token)

        def run(name: str, **args) -> dict:
            _, body = call_tool(http, token, sid, name, {**JUNE, **args})
            return tool_result(body)

        check_level_a(run("operator_bonus_report", level="LA"))
        check_level_b(run("operator_bonus_report", level="LB"))
        check_quality(run("operator_quality_report"))
        check_leads(run("responsible_team_report"))
