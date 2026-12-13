"""Build tests/fixtures/price_list_sample.xlsx: an INVENTED price list for tests.

Run from the project root:  .venv\\Scripts\\python tests\\fixtures\\build_price_list_sample.py
"""
from datetime import datetime
from pathlib import Path

import openpyxl

OUT = Path(__file__).with_name("price_list_sample.xlsx")

LIST_PRICES = [
    ("valid_from", "stage", "product_name", "list_price_usd"),
    (datetime(2030, 1, 1), "nursery", "Demo plant", 4.0),
    (datetime(2030, 1, 1), "greenhouse", "Demo seedling", 2.0),
    (datetime(2030, 1, 1), "lab", "Demo plantlet", 1.0),
    (datetime(2030, 3, 1), "nursery", "Demo plant", 5.0),
    (datetime(2030, 3, 1), "greenhouse", "Demo seedling", 2.5),
    (datetime(2030, 3, 1), "lab", "Demo plantlet", 1.25),
]

DISCOUNT_BANDS = [
    ("contract_type", "min_qty", "max_qty", "discount_pct"),
    ("eventual", 1, 20000, 0.02),
    ("eventual", 20001, 50000, 0.04),
    ("eventual", 50001, 100000, 0.06),
    ("1_year", 1, 100000, 0.10),
    ("1_year", 100001, 300000, 0.12),
    ("1_year", 300001, None, 0.15),
    ("5_years", 1, 200000, 0.20),
    ("5_years", 200001, None, 0.25),
]

RULES = [
    ("key", "value", "note"),
    ("currency", "USD", "Invented test data."),
    ("eventual_to_annual_threshold", 100000, "Above this an eventual order uses 1_year."),
]


def build(path: Path = OUT) -> Path:
    wb = openpyxl.Workbook()
    about = wb.active
    about.title = "about"
    about.append(("Invented price list for automated tests. Must be ignored.",))
    for title, rows in (("list_prices", LIST_PRICES), ("discount_bands", DISCOUNT_BANDS),
                        ("rules", RULES)):
        ws = wb.create_sheet(title)
        for row in rows:
            ws.append(row)
    wb.save(path)
    return path


if __name__ == "__main__":
    print(build())
