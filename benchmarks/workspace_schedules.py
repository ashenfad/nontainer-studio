"""Exercise the Studio schedule clock with local workers and scripted Agno turns."""

import argparse
import json
import math
import os
import platform
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from statistics import median
from unittest.mock import patch

from starlette.testclient import TestClient

from nontainer_studio.dummy import DummyModel
from nontainer_studio.server import build_app
from nontainer_studio.sessions import Registry

CASES = {
    "read": "echo ready",
    "write": "echo $CRON_DUE >> ticks",
    "failure": "echo offline && false",
    "wake": "ws-wake ready",
    "delegate": "ws-sessions ask --wait '!text Ready.'",
}


def measure(case, rounds):
    settings = {
        "NONTAINER_STUDIO_LOOP": "agno",
        "NONTAINER_STUDIO_SESSIONS": "on",
        "NONTAINER_STUDIO_SCHEDULED_SESSIONS": "1",
        "NONTAINER_STUDIO_DELEGATE_WAKES": "32",
        "NONTAINER_STUDIO_EXECUTOR": "local",
        "NONTAINER_STUDIO_CURATOR": "off",
    }
    with patch.dict(os.environ, settings), tempfile.TemporaryDirectory() as path:
        reg = Registry(
            store=Path(path),
            model_factory=lambda *_: DummyModel(),
            default_model="dummy",
        )
        with TestClient(build_app(reg)) as client:
            home = reg.open("bench")
            clock = client.app.state.schedules.clock
            start = int(time.time()) + 3600
            anchor = datetime.fromtimestamp(start, UTC).isoformat()
            writes = case in ("write", "delegate")
            home.ws.files.write(
                "cron/check.cron",
                f"# home=bench since={anchor} writes={str(writes).lower()} notify=fail\n@every 1m {CASES[case]}\n",
            )
            if clock.tick(now=start):
                raise RuntimeError("unexpected activation")
            elapsed = []
            turns = 0
            for i in range(1, rounds + 1):
                before = time.perf_counter()
                (work,) = clock.tick(now=start + i * 60)
                result = work.result(timeout=30)
                if result.state != ("failed" if case == "failure" else "ok"):
                    raise RuntimeError(result)
                if result.wake:
                    turns += 1
                    while sum(e["type"] == "done" for e in home.events) < turns:
                        if time.perf_counter() - before > 30:
                            raise RuntimeError("scripted wake did not finish")
                        time.sleep(0.005)
                elapsed.append(1000 * (time.perf_counter() - before))
            if any(e["type"] == "error" for e in home.events):
                raise RuntimeError("scripted turn failed")
            if (
                case == "write"
                and len(home.ws.files.read("ticks").splitlines()) != rounds
            ):
                raise RuntimeError("missing landing")
            expected = {"failure": 1, "wake": rounds}.get(case, 0)
            if turns != expected or len(home.scheduled_budget.starts) != expected:
                raise RuntimeError("incorrect wake delivery or reservation count")
            return dict(
                case=case,
                rounds=rounds,
                turns=turns,
                reservations=len(home.scheduled_budget.starts),
                median_ms=round(median(elapsed), 3),
                p95_ms=round(sorted(elapsed)[math.ceil(rounds * 0.95) - 1], 3),
                system=platform.platform(),
                python=platform.python_version(),
            )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rounds", type=int, default=10)
    args = parser.parse_args()
    if not 1 <= args.rounds <= 32:
        parser.error("use 1 to 32 rounds")
    for case in CASES:
        print(json.dumps(measure(case, args.rounds), sort_keys=True), flush=True)
