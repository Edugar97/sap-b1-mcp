"""The repository must not contain any forbidden term (see forbidden_terms.py).

Matching ignores case and accents; .xlsx and other zip-based files are
scanned inside as well (see forbidden_scan.py).
"""
import re
from pathlib import Path

from tests import forbidden_scan
from tests.forbidden_terms import EXCLUDED_DIR_NAMES, EXCLUDED_PATHS, FORBIDDEN_TERMS

ROOT = Path(__file__).resolve().parents[1]
PROBE = ROOT / "tests" / "fixtures" / "_forbidden_probe.tmp"


def repo_files() -> list[Path]:
    return forbidden_scan.list_files(ROOT, EXCLUDED_PATHS, EXCLUDED_DIR_NAMES)


def find_forbidden(terms=FORBIDDEN_TERMS) -> list[str]:
    return forbidden_scan.find_forbidden(ROOT, terms, EXCLUDED_PATHS, EXCLUDED_DIR_NAMES)


def test_no_forbidden_terms_in_repository():
    hits = find_forbidden()
    assert not hits, "Forbidden terms found:\n" + "\n".join(hits)


def test_the_scan_really_finds_terms():
    """Guard against a scan that silently checks nothing."""
    assert len(repo_files()) > 20
    PROBE.write_text("token: SECRETWORD-xyz\n", encoding="utf-8")
    try:
        assert any("_forbidden_probe.tmp:1: secretword" in h.lower()
                   for h in find_forbidden(["secretword"]))
    finally:
        PROBE.unlink()


def test_matching_ignores_case_and_accents():
    PROBE.write_text("Customer: Finca Ñandú Café\n", encoding="utf-8")   # invented name
    try:
        assert any("_forbidden_probe.tmp:1:" in h for h in find_forbidden(["FINCA NANDU CAFE"]))
        assert any("_forbidden_probe.tmp:1:" in h for h in find_forbidden(["ñandú café"]))
    finally:
        PROBE.unlink()


def test_xlsx_contents_are_scanned(tmp_path):
    import openpyxl
    wb = openpyxl.Workbook()
    wb.active["A1"] = "Hidden ZQWERTY name"
    wb.save(tmp_path / "book.xlsx")
    hits = forbidden_scan.find_forbidden(tmp_path, ["zqwerty"])
    assert hits and all(h.startswith("book.xlsx!") for h in hits)


def test_excluded_paths_are_not_scanned():
    names = {p.relative_to(ROOT).as_posix() for p in repo_files()}
    assert "config.toml" not in names
    assert not any(n.startswith(("data/", ".venv/", "tests/forbidden_terms.py")) for n in names)
    assert "config.example.toml" in names and "sample_data/price_list.xlsx" in names


def test_regex_terms_are_case_sensitive():
    pattern = re.compile(r"_IS_[A-Z]")
    PROBE.write_text("def test_token_is_valid(): pass\nX_IS_ok\n", encoding="utf-8")
    try:
        assert not any("_forbidden_probe.tmp" in h for h in find_forbidden([pattern]))
    finally:
        PROBE.unlink()
    sample = "VALUE" + "_IS" + "_REAL"   # built here so this file never contains it
    PROBE.write_text(f"first line\n{sample}\n", encoding="utf-8")
    try:
        assert any("_forbidden_probe.tmp:2: _IS_[A-Z]" in h for h in find_forbidden([pattern]))
    finally:
        PROBE.unlink()


def test_plain_terms_still_ignore_case_next_to_regex_terms():
    PROBE.write_text("hidden zqwerty word\n", encoding="utf-8")
    try:
        assert any("_forbidden_probe.tmp:1:" in h
                   for h in find_forbidden(["ZQWERTY", re.compile(r"_IS_[A-Z]")]))
    finally:
        PROBE.unlink()


def test_terms_are_not_empty():
    # One test for the whole list, so the public export (whose private list is
    # an empty template) runs the same number of tests, with nothing skipped.
    empty = [i for i, term in enumerate(FORBIDDEN_TERMS)
             if not forbidden_scan.term_label(term).strip()]
    assert not empty, f"empty forbidden terms at positions {empty}"
