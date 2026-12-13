"""Identify a customer by tax registration number (NRC) or by name.

The customer never gives an SAP code. Only customers (CardType cCustomer) are
considered, and an ambiguous or unknown answer reveals nothing about other
business partners: no names, codes or number of matches (the reason is only
logged on the server).
"""
from __future__ import annotations

import re
import tomllib
import unicodedata
from pathlib import Path
from typing import Any

NEEDS_NRC = {
    "status": "needs_nrc",
    "message": "The customer could not be identified. Ask for the NRC (tax "
               "registration number) of the company.",
}

# Generic words ignored in names, both in what the customer writes and in the
# names in SAP: legal forms, cooperative / association words and connectors.
# Written as they look after normalize_text (upper case, no accents, no dots:
# "S.A." -> "SA", "AGROP." -> "AGROP"). Single letters are always ignored too.
GENERIC_NAME_WORDS = frozenset({
    # legal forms
    "SA", "CV", "SADECV", "RL", "DERL", "SC", "SAS", "LTDA", "INC", "LLC", "CORP",
    "SOCIEDAD", "ANONIMA", "CAPITAL", "VARIABLE", "RESPONSABILIDAD", "LIMITADA",
    # associations and cooperatives
    "ASOC", "ASOCIACION", "COOP", "COOPERATIVA", "PRODUCCION",
    "AGROP", "AGROPECUARIA",
    # connectors
    "DE", "DEL", "LA", "LAS", "EL", "LOS", "Y", "E",
})

_FIELD_NAME = re.compile(r"[A-Za-z0-9_]+")


class CustomerConfigError(ValueError):
    """Missing or invalid [customers] configuration."""


def load_nrc_field(config_path: str | Path) -> str:
    """Service Layer field of the business partner that holds the NRC."""
    with open(config_path, "rb") as fh:
        section = tomllib.load(fh).get("customers") or {}
    name = str(section.get("nrc_field") or "").strip()
    if not name:
        raise CustomerConfigError(
            f"No [customers] nrc_field in {config_path}: see config.example.toml")
    if not _FIELD_NAME.fullmatch(name):
        raise CustomerConfigError(f"nrc_field {name!r} is not a valid field name")
    return name


# -- NRC --------------------------------------------------------------------- #
def normalize_nrc(value: Any) -> str:
    """Remove hyphens and spaces (and compare case-insensitively)."""
    return re.sub(r"[\s\-]+", "", str(value or "")).upper()


def match_by_nrc(customers: list[dict[str, Any]], nrc_field: str,
                 nrc: str | None) -> list[dict[str, Any]]:
    """Customers whose NRC equals ``nrc`` after normalization."""
    wanted = normalize_nrc(nrc)
    if not wanted:
        return []
    return [c for c in customers if c.get("CardType", "cCustomer") == "cCustomer"
            and normalize_nrc(c.get(nrc_field)) == wanted]


# -- Name -------------------------------------------------------------------- #
def normalize_text(value: Any) -> str:
    """Upper case, no accents, no punctuation. Dots are removed without a
    space so abbreviations stay one word ("S.A." -> "SA")."""
    text = unicodedata.normalize("NFKD", str(value or ""))
    text = "".join(c for c in text if not unicodedata.combining(c)).upper()
    text = text.replace(".", "")
    text = re.sub(r"[^A-Z0-9&]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def significant_words(value: Any) -> list[str]:
    """Words of a name without generic words or single letters, in order."""
    return [w for w in normalize_text(value).split()
            if len(w) > 1 and w not in GENERIC_NAME_WORDS]


def search_word(name: Any) -> str | None:
    """The longest significant word, used to ask SAP for candidates."""
    words = significant_words(name)
    return max(words, key=len) if words else None


def match_by_name(candidates: list[dict[str, Any]], name: Any) -> list[dict[str, Any]]:
    """Customers whose name contains EVERY significant word of ``name`` (as
    whole words, after normalization)."""
    wanted = set(significant_words(name))
    if not wanted:
        return []
    return [c for c in candidates if c.get("CardType", "cCustomer") == "cCustomer"
            and wanted <= set(significant_words(c.get("CardName")))]
