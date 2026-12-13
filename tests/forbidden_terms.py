"""Terms that must never appear in the repository.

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
