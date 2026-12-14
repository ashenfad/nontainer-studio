def get():
    return [
        {
            "id": "catalog",
            "cron": "0 2 * * *",
            "tz": "UTC",
            "late": "6h",
            "route": "_rollup",
        }
    ]
