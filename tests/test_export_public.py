"""scripts/export_public.py copies only what can be published."""
import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("export_public", ROOT / "scripts" / "export_public.py")
export_public = importlib.util.module_from_spec(spec)
spec.loader.exec_module(export_public)


@pytest.mark.parametrize("rel", [
    "data/availability_snapshot.csv", "data/anything.txt", "config.toml",
    ".venv/Lib/site.py", "src/__pycache__/server.cpython-314.pyc", ".pytest_cache/x",
    ".git/HEAD", "server.log", "calls.jsonl", "notes.tmp", "backup.bak", ".env",
    "certs/server.pem", "demo_state/demo_usage.json", ".claude/settings.local.json",
    "scratchpad/test.py", "my_scratch_notes.md", "export.csv", "queries/result.json",
    "docs/prices.xlsx", "src/report.xlsx",
])
def test_private_and_generated_files_are_skipped(rel):
    assert export_public.skip_reason(rel) is not None


@pytest.mark.parametrize("rel", [
    "README.md", "LICENSE", "config.example.toml", "requirements.txt", "src/server.py",
    "sample_data/orders.json", "sample_data/price_list.xlsx",
    "sample_data/availability_snapshot.csv", "tests/fixtures/availability_sample.csv",
    "tests/fixtures/price_list_sample.xlsx", "queries/catalog.toml", ".gitignore",
])
def test_publishable_files_are_kept(rel):
    assert export_public.skip_reason(rel) is None


def test_export_copies_and_scans(tmp_path, capsys):
    dest = tmp_path / "public"
    assert export_public.main([str(dest)]) == 0
    out = capsys.readouterr().out
    assert "Forbidden-terms scan: clean" in out
    assert (dest / "README.md").is_file() and (dest / "sample_data" / "price_list.xlsx").is_file()
    assert not (dest / "config.toml").exists() and not (dest / "data").exists()
    assert not list(dest.rglob("__pycache__"))
    public_terms = (dest / "tests" / "forbidden_terms.py").read_text(encoding="utf-8")
    assert "FORBIDDEN_TERMS: list[str] = [\n]" in public_terms
    copied = [line.strip() for line in out.splitlines() if line.startswith("  ")]
    assert len(copied) == len([p for p in dest.rglob("*") if p.is_file()])


def test_export_fails_when_a_term_appears(tmp_path, monkeypatch):
    monkeypatch.setattr(export_public, "FORBIDDEN_TERMS", ["sap business one"])  # in README
    assert export_public.main([str(tmp_path / "public")]) == 1


def test_export_refuses_non_empty_or_inner_destination(tmp_path):
    (tmp_path / "busy").mkdir()
    (tmp_path / "busy" / "x.txt").write_text("x", encoding="utf-8")
    with pytest.raises(SystemExit, match="not empty"):
        export_public.export(tmp_path / "busy")
    with pytest.raises(SystemExit, match="outside the project"):
        export_public.export(ROOT / "exported")
