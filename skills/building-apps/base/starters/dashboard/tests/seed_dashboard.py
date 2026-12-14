"""Create sample dashboard data once. Keep any existing dataset intact."""

import os

import pandas as pd

DATA = "/workspace/app/data/records.parquet"

# Small and known, and deliberately not tidy: one row has a null value,
# which has to reach the page as null.
ROWS = [
    {"category": "a", "region": "north", "year": 2023, "value": 10.0},
    {"category": "a", "region": "south", "year": 2024, "value": 20.0},
    {"category": "b", "region": "north", "year": 2024, "value": 30.0},
    {"category": "b", "region": "south", "year": 2024, "value": None},
]


os.makedirs(os.path.dirname(DATA), exist_ok=True)
if not os.path.exists(DATA):
    pd.DataFrame(ROWS).to_parquet(DATA)
