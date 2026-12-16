# Published schedules under load

Studio now defaults to a five-second minimum for app intervals. Run
`PYTHONPATH=. python benchmarks/app_schedules.py --case default --jobs 1`
to measure a five-second job with a minute job and a visitor on a
default installation. The historical measurements below used a
one-minute live minimum and explicit ten-second overrides.

With a ten-second override, ten fast apps ahead of a minute app took
**16 of 60** and **14 of 60** fast slots. The minute job never started
in either sample. In one shared app the minute job started **9.55 s** and
**10.08 s** late. These results prompted the fairness work below. These short samples cannot establish a safe production limit.

## Two passes with a visitor

Each cell gives pass 1 / pass 2. The second pass ran the same cases
in reverse order with fresh stores. Each 69-second window includes
six slots per enabled fast job and a **single** minute slot. The minute
columns are individual observations. A dash means no admission or write.

| Workload | Fast writes out of 60 | Minute admission lag, s | Minute write lag, s | Median poll, ms | Visitor p95, ms | Visits |
|---|---:|---:|---:|---:|---:|---:|
| Minute alone | — | 1.09 / 1.24 | 1.74 / 1.90 | 0.20 / 0.13 | 618.05 / 928.94 | 69 / 68 |
| Default policy | Rejected | 1.81 / 1.45 | 2.79 / 2.38 | 0.31 / 0.15 | 1,052.51 / 1,057.59 | 66 / 68 |
| Shared app | 58 / 54 | 9.55 / 10.08 | 10.26 / 10.95 | 697.63 / 667.25 | 892.65 / 1,193.19 | 67 / 67 |
| Separate apps | 16 / 14 | — / — | — / — | 6,459.25 / 6,942.73 | 989.78 / 940.37 | 61 / 60 |

The default policy rejected each of the ten fast definitions while
allowing the minute job. Both override cases used the same worker limit.
All admitted fires had a corresponding SQLite row. There were no duplicate
slots, unmatched rows or visitor errors. The two baseline samples give
too little evidence for a reliable visitor latency target. Compare raw
latencies and request counts before attributing a difference to scheduling.

## Which jobs progressed?

Fast jobs are shown in registration order. Every job had six nominal slots.

| Layout and pass | 00 | 01 | 02 | 03 | 04 | 05 | 06 | 07 | 08 | 09 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| Shared app 1 | 6 | 6 | 6 | 6 | 6 | 6 | 6 | 6 | 5 | 5 |
| Shared app 2 | 6 | 6 | 6 | 6 | 6 | 6 | 5 | 5 | 4 | 4 |
| Separate apps 1 | 6 | 6 | 2 | 1 | 1 | 0 | 0 | 0 | 0 | 0 |
| Separate apps 2 | 6 | 5 | 2 | 0 | 1 | 0 | 0 | 0 | 0 | 0 |

In separate apps, the first two jobs accounted for 12 of 16 and 11 of 14
writes. With a median poll of over six seconds, one pass can consume much
of a ten-second interval. The [clock](https://github.com/ashenfad/nontainer/blob/20142db79ef51eeab72ea5bb727aa8b78594e495/nontainer/apps/clock.py#L146-L228)
reaps completed workers at the start of a pass, polls deployments in
registration order and checks capacity after synchronous discovery.
[Studio](../nontainer_studio/app_schedules.py) waits another second
between polls. The pattern warrants measuring fair rotation and bounded
discovery separately. The experiment does not isolate their individual
contributions.

The `coalesced` field only counts earlier slots folded into an admitted
run. A job that never starts cannot report them. A missing write at cutoff
could also still be eligible on a later poll. The tables use committed
rows and nominal slots independently of the 50-record history.

## Control without visitors

With one ten-second job and no page requests, all three slots in
35 seconds reached SQLite. Maximum admission lag was 1.49 s and maximum
write lag was 2.18 s. This is a short functional control.

## Reproduce

Run in the Studio development environment with the local executor.
The [workload](app_schedules.py) does not contact a model provider.
Each case uses a new temporary directory, published handlers and the
normal two-worker clock. The override is local to the disposable registry.

```sh
PYTHONPATH=. python benchmarks/app_schedules.py > first.jsonl
PYTHONPATH=. python benchmarks/app_schedules.py \
  --case split --case aligned --case default --case baseline > reverse.jsonl
PYTHONPATH=. python benchmarks/app_schedules.py \
  --case aligned --jobs 1 --seconds 35 --visits-per-second 0 > headless.jsonl
python -m pytest tests/test_schedule_benchmark.py
```

- `baseline` publishes the minute job alone. `default` now adds five-second
  jobs under the configured minimum and the one-fast-job limit.
  `aligned` permits ten-second jobs in that same publication.
  `split` gives each fast job its own publication and database, then
  registers the minute app last.
- A fixed initial discovery timestamp aligns the grids. The timed
  window includes this first read. Subsequent ticks use real time.
  The poll distribution excludes initial discovery. Shutdown finishes
  an in-flight poll and drains workers, so a slot due inside the window
  can be admitted or written after it ends.
- A serial in-process HTTP client warms the minute app, then targets
  one read per second after initial discovery. Slow responses reduce
  the visit count. Percentiles use nearest rank. The no-visitor case
  also omits the warm-up.
- Admission lag uses registry start time minus nominal due time. Write
  lag uses the timestamp SQLite samples inside the scheduled INSERT.
  The benchmark reads committed rows directly after draining. This
  measures through the INSERT, excluding the subsequent commit latency.

Measured 2026-12-15 on an Apple M4 with 24 GiB, macOS 26.5 arm64, Python
3.12.3, Starlette 1.10.0 and kvgit 0.5.3. Studio `22bdeb1` and Nontainer
`20142db` supplied the runtime. The [raw observations](app_schedules.jsonl)
are ordered first pass, reverse pass, then control. The first pass preceded
the final reporting edits. It records the configured job count even for
the baseline and lacks the later `after_window` counter. The reverse pass
and control used the committed harness at `6318f69`.

The [SDK registry workload](https://github.com/ashenfad/nontainer/pull/505)
measures retained history independently. Here the stores start empty.
A 24-hour soak and long-term starvation tests remain separate follow-ups.

## Cost of retained claims

Run `PYTHONPATH=. python benchmarks/app_schedules.py --retention` with the
chosen SDK installed. The [paired measurements](app_schedules_retention.jsonl)
use the same Studio harness with the flat SDK at `a95496f` and the compact
SDK pinned in this branch. Each pair below gives flat then compact.

| Period | Exact retained slots | Registry bytes | Status CPU, ms | Idle tick CPU, ms |
|---|---:|---:|---:|---:|
| 60 s | 14,400 | 229,026 / 13,290 | 0.912 / 0.16 | 0.866 / 0.115 |
| 10 s | 86,400 | 1,309,026 / 13,290 | 4.444 / 0.163 | 4.388 / 0.118 |

The fixture publishes one app with ten intervals in a fresh SQLite store.
It seeds one day through the real registry recorder, advances scheduler
time to the last settled slot and checks that every status shows the
next slot and no tick launches work. Only the ten-second fixture lowers
the live minimum. Timings are median process CPU over 25 samples after
one warm-up. Bytes measure the registry payload, excluding SQLite overhead.

The smaller document helps polling and viewing status after a day of
regular decisions. This test excludes workers, visitor traffic and the
time to seed history. The launch delays in the visitor workload above
remain a separate concern. Studio still requires at least one minute.

## Fair dispatch under load

With two concurrent discovery reads and two POST workers, the minute job
ran in both layouts. Every fast job reached SQLite. The earlier separate-app
runs missed the minute job entirely and left most fast jobs with no writes.

These are 69-second samples with a visitor making up to one request per
second on the same local machine as the baseline. Each row contains just
one minute slot. The [raw results](app_schedules_fairness.jsonl) include
the number of writes for each ID.

| Layout | Fast writes out of 60 | Minute admission lag, s | Minute write lag, s | Median poll, ms | Visitor p95, ms |
|---|---:|---:|---:|---:|---:|
| Shared app | 60 | 1.44 | 2.15 | 668.04 | 759.13 |
| Separate apps | 43 | 1.81 | 2.90 | 735.86 | 1312.91 |

No visitor errors, duplicate slots or unmatched writes occurred. The
ten-second jobs still saw p95 admission lags of 8.26 and 8.52 seconds.
In separate apps, each fast job committed four or five times. Seven slots
were coalesced. A turn does not guarantee an on-time start. These short
runs cannot establish a minute-job p95 or a safe production limit.
The live floor was 60 seconds during these tests.

Run the following in a Studio development environment with the matching SDK.

```sh
PYTHONPATH=. python benchmarks/app_schedules.py --case aligned --case split
python -m pytest tests/test_schedule_benchmark.py
```

First discovery now spans multiple bounded ticks at a common activation
time. As before, the measurement window includes startup and visitor
requests begin after initial discovery. The fixed-time tests separately
force five jobs to compete for two slots on each of five polls, with
every ID due again on every poll. Each ID must commit twice in each layout.

## Shared start budget

The original runs used a one-minute minimum. These disposable
69-second runs lower the floor to ten seconds and publish ten fast
definitions alongside one minute job. A visitor requests the counter
once a second when the previous request has finished. All cases use
two POST workers and the same shared budget of one start per second
with a burst of two.

| Case | Rejected IDs | Fast writes | Minute admission lag, s | Fast admission p95, s | Visitor p95, ms | Due reads | Idle reads |
|---|---:|---:|---:|---:|---:|---:|---:|
| limited | 9 | 6 | 1.55 | 1.55 | 709.79 | 6 | 6 |
| split | 0 | 49 | 2.45 | 8.93 | 846.46 | 63 | 5 |
| aligned | 0 | 54 | 1.56 | 9.89 | 747.96 | 36 | 0 |

- `limited` keeps the one-fast-interval quota on a shared deployment.
  The accepted interval has six nominal slots. Each excess ID has its
  own error. The minute job remains eligible.
- `split` publishes the fast jobs in separate apps. All 60 fast slots
  compete for the same allowance.
- `aligned` raises the quota to ten on one deployment to test contention
  among IDs. Only the benchmark changes the quota.

The [raw samples](app_schedules_budget.jsonl) show no duplicate slots,
unmatched writes or visitor errors. Each case has just one minute slot.
The measurement run preceded two final SDK fixes for sub-second polling
between refills and settlement racing an overlap check. Fixed-time SDK
tests cover those cases. These samples cannot establish a production
minimum or a minute-job p95.

Reads count reconciliations after initial discovery. An idle read had
no due candidate at reconciliation time. These windows are shorter than
periodic refresh, the handlers write once per POST and visitors only read.
The limited case observed six idle reads for seven writes. A data-version
change may represent multiple commits and may coincide with a due read.
A real handler can change schedule definitions, so Studio continues to
monitor SQLite commits.

```sh
PYTHONPATH=. python benchmarks/app_schedules.py --case limited --case split --case aligned
```


## Recovery and the live soak

In the [short recovery runs](app_schedules_recovery.jsonl)
with a ten-second override, the single allowed fast counter committed
6/6 slots and Studio rejected the other nine definitions individually.
Across ten separate publications all ten progressed, committing 47/60
slots with 10 coalesced and three outstanding at shutdown. The minute
job started 1.69 s and 1.43 s late respectively. Fast start lag p95 was
1.69 s and 9.59 s. The two 69-second samples had zero duplicate writes,
uncommitted admissions or visitor errors. Visitor p95 was 753 and 892 ms.
One minute occurrence per run cannot establish a percentile.

The 49-second fault run held a SQLite write lock through one failed
POST, made discovery read a missing table twice, and wrote to a healthy
peer before each poll. It delayed the first slow dispatch for 25 s inside
the worker before entering application code, keeping sandbox deadlines
unchanged. Two overlapping occurrences were skipped. The healthy peer
committed four times, all four jobs ended with a success and the locked
POST was the sole uncommitted admission. Pause, resume and disable on a
separate publication each returned within 1.3 ms. These are observations
on macOS arm64 with Python 3.12.3, not CI latency assertions.

From the Studio checkout with test dependencies and the pinned SDK,
use the local executor and a fresh disposable disk store per run.

```sh
PYTHONPATH=. python benchmarks/app_schedules.py --case limited --case split --seconds 69
PYTHONPATH=. python benchmarks/app_schedules.py --faults --seconds 49
```

For the **24-hour soak**, keep the machine awake. Each invocation below
is independent and includes nine extra seconds to observe the last due
minute. The harness keeps samples in memory and emits JSON after drain.
Run the split workload and compare with a matched baseline on the same
machine. Also check an isolated fast counter without visitors and a
single app with the definition limit overridden.

```sh
export PYTHONPATH=.
python benchmarks/app_schedules.py --case split --seconds 86409 --jobs 10 --visits-per-second 1 > split.jsonl
python benchmarks/app_schedules.py --case baseline --seconds 86409 > baseline.jsonl
python benchmarks/app_schedules.py --case limited --seconds 86409 --jobs 1 --visits-per-second 0 > counter.jsonl
python benchmarks/app_schedules.py --case aligned --seconds 86409 > aligned.jsonl
```

Compare committed counts with expected slots, including the minute job.
Require zero duplicates, unexpected writes, uncommitted admissions and
visitor errors. Check coalescing and lag separately. Look for every
isolated counter slot with p95 admission lag below two seconds, less
than two seconds added minute p95 and less than 20% added visitor p95
under load. The short runs above do not clear this gate.
