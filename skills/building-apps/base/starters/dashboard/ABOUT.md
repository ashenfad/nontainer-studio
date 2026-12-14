---
description: Explore a dataset with a themed chart, filters and a table.
---

Run `python tests/seed_dashboard.py` once to create sample data. It keeps
existing data intact. Then run `ws-pytest -v` and `ws-vitest`.
In `test_app`, check the total is 4. Select category a and check for
two rows. Replace the sample fixture and assertions for your own data.
See `host/references/data.md` for preparing the parquet file.
