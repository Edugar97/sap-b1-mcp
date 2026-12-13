"""Scan a folder for forbidden terms.

A term is either a plain string, matched as a substring ignoring case and
accents, or a compiled regular expression (``re.compile(...)``), matched
as written against the original text: case-sensitive unless the pattern says
otherwise.

Used by tests/test_no_forbidden_terms.py on the repository and by
scripts/export_public.py on the exported copy. Text files are read as UTF-8;
Office files (.xlsx, .docx, ...) are zip archives, so every member inside them
is scanned too.
"""
from __future__ import annotations

import re
import unicodedata
import zipfile
from pathlib import Path
from typing import Iterable, Iterator

ZIP_SUFFIXES = {".xlsx", ".xlsm", ".docx", ".pptx", ".zip"}
MAX_BYTES = 20 * 1024 * 1024


def fold(text: str) -> str:
    """Lower case without accents, so matching ignores both."""
    text = unicodedata.normalize("NFKD", text)
    return "".join(c for c in text if not unicodedata.combining(c)).lower()


def _excluded(root: Path, path: Path, excluded_paths: Iterable[str],
              excluded_dir_names: Iterable[str]) -> bool:
    rel_parts = path.relative_to(root).parts
    if any(part in set(excluded_dir_names) for part in rel_parts):
        return True
    rel = path.relative_to(root).as_posix()
    return any(rel == p or rel.startswith(p.rstrip("/") + "/") for p in excluded_paths)


def list_files(root: Path, excluded_paths: Iterable[str] = (),
               excluded_dir_names: Iterable[str] = ()) -> list[Path]:
    root = Path(root)
    excluded_paths, excluded_dir_names = list(excluded_paths), list(excluded_dir_names)
    files, stack = [], [root]
    while stack:
        folder = stack.pop()
        for entry in folder.iterdir():
            if _excluded(root, entry, excluded_paths, excluded_dir_names):
                continue
            if entry.is_dir():
                stack.append(entry)
            elif entry.is_file():
                files.append(entry)
    return sorted(files)


def _texts(path: Path) -> Iterator[tuple[str, str]]:
    """(label, text) pairs to scan for one file."""
    data = path.read_bytes()[:MAX_BYTES]
    yield "", data.decode("utf-8", "ignore")
    if path.suffix.lower() in ZIP_SUFFIXES and zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as archive:
            for name in archive.namelist():
                yield f"!{name}", archive.read(name)[:MAX_BYTES].decode("utf-8", "ignore")


Term = str | re.Pattern[str]


def term_label(term: Term) -> str:
    return term.pattern if isinstance(term, re.Pattern) else term


def find_forbidden(root: Path, terms: Iterable[Term], excluded_paths: Iterable[str] = (),
                   excluded_dir_names: Iterable[str] = ()) -> list[str]:
    """``path[!member]:line: term`` for every forbidden term found."""
    root = Path(root)
    terms = list(terms)
    needles = [(t, fold(t)) for t in terms if isinstance(t, str) and t.strip()]
    patterns = [t for t in terms if isinstance(t, re.Pattern)]
    hits = []
    for path in list_files(root, excluded_paths, excluded_dir_names):
        rel = path.relative_to(root).as_posix()
        for label, text in _texts(path):
            low = fold(text)
            for term, needle in needles:
                if needle in low:
                    line = low[:low.index(needle)].count("\n") + 1
                    hits.append(f"{rel}{label}:{line}: {term}")
            for pattern in patterns:
                match = pattern.search(text)
                if match:
                    line = text[:match.start()].count("\n") + 1
                    hits.append(f"{rel}{label}:{line}: {pattern.pattern}")
    return hits
