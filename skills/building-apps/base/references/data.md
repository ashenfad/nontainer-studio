# Data for a dashboard

Prepare the dataset once with run_python. Create `app/data/` before
writing parquet and select only the columns the app needs. A published
app can read files in its app tree. Only put data there that users
of the app may download. Keep private rows in the database.

```python
# /workspace/app/api/summary.py  ->  serves GET /api/summary
import pandas as pd

def get(req):
    df = pd.read_parquet("/workspace/app/data/records.parquet")
    region = req.params.get("region") or ""      # optional filter
    if region:
        df = df[df["region"] == region]
    if df.empty:                                  # NOT an error
        return {"total": 0, "mean": None, "chart": {"x": [], "y": []}}
    by_year = df.groupby("year")["value"].sum().sort_index()
    return {
        "total": len(df),
        "mean": df["value"].mean(),               # all-null -> NaN -> null
        "chart": {"x": by_year.index.tolist(), "y": by_year.tolist()},
    }
```

See `host/references/returns.md` for table encoding and Arrow streams.

## Filters and missing data

- NaN in object columns: `sorted(df[col].unique())` dies comparing
  float NaN with str. Use `sorted(df[col].dropna().unique())`.
- "No data" is `None`, not `0.0`: a mean of nothing is not a mean of
  zero, and a real 0.0 would be indistinguishable from it. A NaN mean
  (rows exist, the column is all null) goes out as null by itself;
  render null frontend-side as a dash, since `null.toLocaleString()`
  throws and takes the render down with it.
- Error responses are JSON: `{"error": ...}` — your frontend's
  res.json() will parse them; check `res.ok` and show `data.error`.
- A filter combination matching NO rows is a normal outcome, not an
  error. Return the same shape with zeros/empty arrays so the page can
  render an empty state; erroring here is how a valid selection kills
  the UI. Compute options from the UNFILTERED frame too, or the
  dropdowns collapse as the user narrows.
