# Workspace schedule costs

Run from the checkout with the test dependencies installed.

```sh
PYTHONPATH=. python benchmarks/workspace_schedules.py --rounds 10
```

The harness uses the local executor and a scripted Agno model in a
temporary Studio. It times one resident workspace from clock tick to
worker completion. When the worker sends a note it waits for the parent
turn to finish, polling at 5 ms intervals. The delegate case opts in to
one scheduled ask per fire and waits for the answer inside the command.

## Local sample

[Raw measurements](workspace_schedules.jsonl) on macOS-26.5-arm64-arm-64bit
with Python 3.12.3. Each case runs 10 sequential fires
against a fresh disk store. The clock advances in synthetic one-minute
steps. Durations are wall time, excluding time between scheduled slots.

| Workload | Median ms | p95 ms | Parent turns | Daily reservations |
|---|---:|---:|---:|---:|
| Read-only shell | 3.77 | 4.58 | 0 | 0 |
| Append and land | 5.92 | 7.49 | 0 | 0 |
| Repeated identical failure | 4.05 | 171.63 | 1 | 1 |
| Explicit wake and turn | 10.63 | 25.68 | 10 | 10 |
| Wait for one delegate | 620.12 | 655.98 | 0 | 0 |

The ten identical failures used one scheduled turn. Each explicit
wake spent one reservation. The ten synchronous delegate calls spent
no parent wake credits, so a wake limit alone cannot bound delegation.
Keep scheduled delegation opt-in and keep the one-minute interval floor.

The sample includes cold starts. With ten observations, p95 is the
maximum. Scripted turns exclude real provider latency and cost.
