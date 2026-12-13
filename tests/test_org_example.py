"""org.example.toml (organization mode on 127.0.0.1:8790 with the simulator)
keeps loading, and a demo user of sample_data/sim_users.json can sign in."""
from __future__ import annotations

import json
from pathlib import Path

from starlette.testclient import TestClient

from src.org.app import build_server
from src.org.config import ELIGIBLE_TOOLS
from tests.test_org import call_tool, connect, mcp_post, mcp_session, tool_names, tool_result

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "org.example.toml"
PUBLIC = "http://127.0.0.1:8790"


def example_copy(tmp_path: Path) -> Path:
    """The example with its local state folders moved into tmp_path."""
    text = EXAMPLE.read_text(encoding="utf-8")
    for key in ("audit_dir", "data_dir"):
        line = next(l for l in text.splitlines() if l.startswith(f"{key} ="))
        text = text.replace(line, f'{key} = "{(tmp_path / key).as_posix()}"')
    path = tmp_path / "org.toml"
    path.write_text(text, encoding="utf-8")
    return path


def test_example_settings():
    import tomllib
    org = tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))["org"]
    assert org["port"] == 8790 and org["public_url"] == PUBLIC     # never the service port
    assert sorted(org["tools"]) == sorted(ELIGIBLE_TOOLS)
    assert org["allow_localhost_redirects"] is True
    for key in ("audit_dir", "data_dir"):
        assert org[key].startswith("demo_state/")                   # git-ignored folder


def test_example_builds_and_a_demo_user_signs_in(tmp_path):
    server = build_server(example_copy(tmp_path))
    assert (server.config.host, server.config.port) == ("127.0.0.1", 8790)
    users = json.loads((ROOT / "sample_data" / "sim_users.json").read_text(encoding="utf-8"))
    password = next(u["Password"] for u in users if u["UserName"] == "ana.demo")
    with TestClient(server.org.app, base_url=PUBLIC, follow_redirects=False,
                    client=("127.0.0.1", 50000)) as http:
        meta = http.get("/.well-known/oauth-authorization-server")
        assert meta.status_code == 200 and meta.json()["issuer"].rstrip("/") == PUBLIC
        assert mcp_post(http, None, {"jsonrpc": "2.0", "id": 1,
                                     "method": "tools/list"}).status_code == 401
        token, _ = connect(http, "ana.demo", password, public=PUBLIC)
        sid = mcp_session(http, token)
        assert tool_names(http, token, sid) == sorted(ELIGIBLE_TOOLS)
        _, body = call_tool(http, token, sid, "list_production_orders", {"max_results": 2})
        assert tool_result(body)["count"] >= 1
