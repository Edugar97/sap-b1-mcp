"""Copy the publishable part of the project to a new folder.

    .venv\\Scripts\\python scripts\\export_public.py C:\\path\\to\\sap-b1-mcp-public

Left out: private data and configuration (data/, config.toml, .env, keys and
certificates), environments and caches (.venv/, __pycache__/, .pytest_cache/,
.git/), logs, temporary and scratchpad files, local demo state, and every
.csv / .xlsx / .json file outside sample_data/ and tests/fixtures/.

tests/forbidden_terms.py holds the private terms themselves, so it is NOT
copied as is: the export gets a generic version with an empty list. The private
list of this project is then used to scan every exported file; the script
exits with status 1 if any term is found.
"""
from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests import forbidden_scan  # noqa: E402
from tests.forbidden_terms import FORBIDDEN_TERMS  # noqa: E402

# Folder names skipped wherever they appear.
EXCLUDED_DIR_NAMES = {
    ".venv", "venv", ".git", "__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache",
    ".idea", ".vscode", ".claude", "scratchpad", "demo_state", "node_modules", "logs",
}
# Paths relative to the project root (forward slashes).
EXCLUDED_PATHS = {"data", "config.toml"}
EXCLUDED_NAMES = {".env", "Thumbs.db", ".DS_Store", "desktop.ini"}
EXCLUDED_SUFFIXES = {".log", ".jsonl", ".tmp", ".temp", ".bak", ".swp", ".swo", ".pyc",
                     ".pyo", ".pem", ".crt", ".key", ".pfx", ".p12"}
DATA_SUFFIXES = {".csv", ".xlsx", ".xlsm", ".xls", ".json"}
DATA_FOLDERS = ("sample_data/", "tests/fixtures/")

PUBLIC_FORBIDDEN_TERMS = '''"""Terms that must never appear in the repository.

test_no_forbidden_terms.py fails if any of these appears in a file of the
repository, except the paths listed in EXCLUDED_PATHS. Matching ignores case
and accents. Add your private names here (company, customers, internal codes,
hosts, database names...), one per line, in your private copy.
"""

FORBIDDEN_TERMS: list[str] = [
]

# Paths (relative to the project root, forward slashes) that are private or
# generated and therefore not scanned. A folder excludes everything inside it.
EXCLUDED_PATHS = [
    "data",             # real exports, git-ignored
    "config.toml",      # real configuration, git-ignored
    "demo_state",       # local demo state, git-ignored
    ".venv",
    ".git",
    ".pytest_cache",
    "tests/forbidden_terms.py",   # this list itself
]

# Folder names skipped wherever they appear.
EXCLUDED_DIR_NAMES = ["__pycache__"]
'''


def skip_reason(rel: str) -> str | None:
    """Why the file at ``rel`` (relative, forward slashes) is not published."""
    parts = rel.split("/")
    name = parts[-1]
    if any(p in EXCLUDED_DIR_NAMES for p in parts[:-1]):
        return "excluded folder"
    if any(rel == p or rel.startswith(p + "/") for p in EXCLUDED_PATHS):
        return "private data or configuration"
    if name in EXCLUDED_NAMES or name.endswith("~") or name.startswith(".#"):
        return "temporary or private file"
    suffix = Path(name).suffix.lower()
    if suffix in EXCLUDED_SUFFIXES:
        return "log, temporary file, cache or key"
    if "scratch" in name.lower():
        return "scratchpad file"
    if suffix in DATA_SUFFIXES and not rel.startswith(DATA_FOLDERS):
        return "data file outside sample_data/ and tests/fixtures/"
    return None


def publishable_files(root: Path = ROOT) -> list[str]:
    out = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if skip_reason(rel) is None:
            out.append(rel)
    return out


def export(dest: Path, root: Path = ROOT) -> list[str]:
    dest = dest.resolve()
    if dest == root or root in dest.parents:
        raise SystemExit(f"Destination must be outside the project: {dest}")
    if dest.exists() and any(dest.iterdir()):
        raise SystemExit(f"Destination exists and is not empty: {dest}")
    copied = []
    for rel in publishable_files(root):
        target = dest / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        if rel == "tests/forbidden_terms.py":
            target.write_text(PUBLIC_FORBIDDEN_TERMS, encoding="utf-8")
        else:
            shutil.copy2(root / rel, target)
        copied.append(rel)
    return copied


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("destination", help="new (or empty) folder for the public copy")
    args = parser.parse_args(argv)
    dest = Path(args.destination)

    copied = export(dest)
    print(f"Copied {len(copied)} files to {dest.resolve()}:")
    for rel in copied:
        note = "  (generic version: private terms removed)" if rel == "tests/forbidden_terms.py" else ""
        print(f"  {rel}{note}")

    # Scan EVERYTHING exported with the private list of this project.
    hits = forbidden_scan.find_forbidden(dest, FORBIDDEN_TERMS)
    if hits:
        print(f"\nForbidden terms found in the export ({len(hits)}):", file=sys.stderr)
        for hit in hits:
            print(f"  {hit}", file=sys.stderr)
        return 1
    print(f"\nForbidden-terms scan: clean ({len(FORBIDDEN_TERMS)} terms, "
          f"{len(copied)} files, .xlsx contents included).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
