# Building apps

The app loop from the human's side. What a handler must look like — the
verb functions, the request and response shapes, `test_app` — is
nontainer's, and is documented in
[nontainer's apps guide](https://github.com/ashenfad/nontainer/blob/main/docs/apps.md).

## Live preview

Anything the agent writes under `/workspace/app` serves live in the
preview pane as it takes shape. Nothing is built and nothing is
published to see it: the pane follows the agent's writes, and a handler
runs on the same declaration a published one will run on.

Below the request tier the agent has `ws-pytest` and `ws-vitest` — one
Python function or one frontend module under test, so a failing assertion
names the broken piece where a blank page does not. The `building-apps`
skill every session is given is what teaches the loop.

## Test environments

In a local session, ordinary Python, preview and unqualified `ws-curl`
use live data. Browser checks with `test_app`, Python checks with
`ws-pytest` and `ws-curl --env test` share a separate test environment.
The selection follows service calls across every hop. The current draft
is captured once per check, including pending edits. Scratch file changes
expire at the end of that check. Run `python tests/seed_dashboard.py`
in the copied dashboard project to create its example dataset.

Use `ws-env reset test` to start empty. Add `--copy-live` to copy
each database lazily on first access. Older `testdb` snippets still
work for the local database. A local substitution such as `--bind
db=testdb` by itself leaves downstream services live.

App jobs use elapsed intervals
(`"every": "7m"`), five-field cron or a one-shot `at` with an explicit offset.
On the local executor, committing `app/api/_cron.py` schedules the app
automatically. Publication is optional. Open **View runs** to inspect jobs.

The default minimum for `every` is `5s`. A deployment can run one
sub-minute interval. For a rotating counter, use a single job and
choose the counter from the nominal `req.cron.due` time. Draft tests
flag intervals below the [configured live minimum](configuration.md#app-schedule-intervals).
View runs shows per-job errors.
Check `ws-app-cron --help` for supported commands. List definitions
with `ws-app-cron list`. Preview nominal UTC
times with `ws-app-cron next ID -n 3` and dispatch the next occurrence
immediately with `ws-app-cron test ID --next`. For an exact time or
a past one-shot, use `ws-app-cron test ID DUE` with an ISO timestamp
and offset. This sets `req.cron.due` without advancing wall time.
Every command starts with fresh scheduling history and uses the shared
test environment. Inspect test data to verify the effect. Check
the live schedule separately in **View runs**.

Run a sequence with `ws-app-cron simulate catalog --from 2030-01-02T00:00Z --for 2d`.
Omit the ID to run all jobs. The simulator uses the same test database
as Studio's other checks. Inspect the rows after simulation. Jobs see
the simulated due time in `req.cron.due` even when time passes instantly.

For a complete example, copy the counter from
`skills/building-apps/starters/counter/ABOUT.md` in a fresh local workspace.
It increments one database row on each new scheduled POST. Verify the row
before visiting the read-only page. The guide includes a three-minute
sequence and a ten-second draft exercise.

## The app-building skill

Studio uses Nontainer’s `apps.skill_files` to build one read-only guide at
`/workspace/skills/building-apps/`. The SDK supplies the handler contract,
testing, debugging and publication guidance. Studio adds the files in
`skills/building-apps/` before caching the assembled guide with the other
starter skills.

- `base/` supplies the opening database checks, frontend guidance, local
  asset inventory, and the dashboard and scores starters.
- `local/` adds simulation guidance and the catalog and reminders
  starters when `ws-app-cron` is available. Other sessions get `remote/`
  with a brief explanation of the limitation.
- `tasks/` adds the pointer to agent tasks only for sessions granted them.

Each starter contains an `ABOUT.md` and a project in workspace layout.
The dashboard is the default. Tests live next to the app directory so
they stay out of publications. Host references appear under
`host/references/` within the guide. To change the vendor inventory,
update the assets and run `uv run python scripts/vendor_inventory.py`.

A custom `NONTAINER_STUDIO_SKILLS` directory can supply a complete
`building-apps/SKILL.md`. That file takes precedence over composition.

## What a handler returns

A handler returns pandas and numpy values as they are. Since nontainer
0.7.11 the response encoder, which runs inside the handler's sandbox,
turns numpy scalars and arrays into JSON numbers and lists, dates into
ISO 8601 strings, and NaN, infinity and `NaT` into `null`. A value it
cannot encode, such as a `set`, is a 500, and the handler's log names
the value's path (`BAD RETURN: $.rows[3].tags: ...`): `ws-curl` prints
that log on stderr, and test_app shows it under the failed request. So
the skill teaches no casts and no per-field NaN guard.

A DataFrame or Series can be the return itself. A plain `fetch` gets
JSON rows. A request whose `Accept` names
`application/vnd.apache.arrow.stream` gets an Arrow IPC stream, which
a page decodes with the vendored apache-arrow (below). Text responses
are capped at 10 MB and binary ones at 32 MB, so the skill steers an
agent to aggregate on the server, paginate, or use Arrow before a
response reaches either cap. The whole contract is in the skill's
`host/references/returns.md`, and its page-side helpers are the ones a
browser test in the suite runs.

## Publish

`publish` freezes `/workspace/app` as a **version** of an **app**: a
capability URL that keeps serving while your session keeps moving.
Publishing again adds `v2` under the same URL, and the pointer moves back
as easily as forward with **make current** in the version list — the link
you handed someone never changes.

A session has one app; a second app is a fork's. The publish button
refuses while a turn is running, since a version assembled out of half a
turn is a state no commit ever held.

What is not yet in a version is never a guess. The button counts the app
files that differ from the app's **newest** version — `publish · 3 files`
— and the `changes` tab lists them and diffs any one of them against it.
`app/logs/` and `app/screenshots/` are never counted, and a publish
leaves them out: they hold the handler logs and `test_app` captures
that older work wrote into the workspace (nothing writes them now).
When the link is serving an older version, the tab says so and offers to
diff against the version being served instead.

A version is `/workspace/app` and nothing else: the notes, the uploads
and the conversation stay behind. An app keeps serving over the session's
live `db`, so a session can be deleted without taking its app down. The
reasoning behind all of that is in [What owns what](design.md).

## Running scheduled apps

See the [published schedule workload](../benchmarks/app_schedules.md)
for measurements of visitor requests and job delays under load.

An app can consist of just `app/api/_cron.py` and its private POST handlers.
There is no need for a page or public endpoint. A version with both
`_cron.py` and `app/index.html` serves a dashboard as well. The
[app clock](https://github.com/ashenfad/nontainer/blob/main/docs/app-schedule-clock.md)
runs only in the Studio server. Previewing an app never starts the clock.

**Upgrade note.** When you start Studio, existing app schedules run
automatically, including apps previously disabled or paused in Studio.
Review committed `app/api/_cron.py` files before starting the upgraded
server. Jobs can write to the live database even with the browser closed.

- **Working** applies until publication. Jobs use the latest committed app.
  Write handlers before adding the schedule file. Test commands use separate
  data, but committing a file can also change live behavior.
- **Forks** run independently and share the original live database. Each
  can dispatch the same job. Use an idempotent database write keyed by the
  business event when sharing data. A delegate or curator session does
  not get a working app clock.
- **Published** takes precedence whenever a publication exists. Jobs use the
  version currently served, including after rollback. Test draft edits in the
  test environment. Publish them to put them into service.
- **Unpublishing** returns control to the committed working app. Studio warns
  when the switch changes the app that runs jobs, starts jobs or stops them.
  Deleting the session stops a private deployment. A published deployment
  survives session deletion and stops when the last publication is taken down.

To stop scheduling a job, remove its entry from the active version. Remove
`app/api/_cron.py` to clear all definitions. Publish the change if the app
is published. Both sources use frozen app files and the live database.
The deployment ID, claims and run history survive source changes and
restarts. Unchanged intervals retain their anchors.

When upgrading to compact claims, stop Studio and any other clocks using
the store, drain workers and take a consistent backup. Upgrade all readers
and writers together. The next registry change upgrades the document.
An older SDK cannot read it. App version switches on the upgraded SDK
keep the same claim history.

Studio uses the SDK clock's built-in workers. Embedders can instead
[submit jobs to host workers](https://github.com/ashenfad/nontainer/blob/9c84b66bc62155db19d70688bb03008f46dc0f2e/docs/app-schedule-clock.md#host-workers)
or drive the same registry with their own clock. The deployment ID,
active version and registry store must agree across clocks. The
[handoff test](../tests/test_app_schedules.py) runs one occurrence on a
host executor, then checks that Studio starts at the next slot and shows
both outcomes. Studio's server configuration and execution limits stay
the same.

On the local executor, discovery and scheduled POSTs run on separate
frozen workspaces under process or kernel isolation. Even with
`NONTAINER_STUDIO_ISOLATION=none`, scheduled work uses process isolation.
App schedules cannot run under `dud` or `dud-vm`, which cannot
enforce the required handler deadlines. Restarting there suspends
discovery until a supported executor is available.

- Discovery calls `_cron.get()` with read-only `db.query`. Keep the list
  within 1,000 entries and 1 MB. The wall deadline is three seconds.
- Scheduled handlers receive `req.cron`, `host.cron.changed()` and the
  deployment's writable `db`. They can use `query`, `execute` and
  `executemany`. Each write call commits independently. Both kinds of
  worker omit model, web, media and test database grants. Scheduled
  queries can return up to 10,000 rows and 4 MB of data per call
  (UTF-8 for text, with a minimum of eight bytes per value).
- One server admits up to two concurrent POSTs. Each has a 20-second
  execution budget, 40 million ticks and a 30-second wall deadline.
  SQLite calls have separate lock and progress timeouts. An admitted
  POST keeps its original code across a version switch. Retiring the
  deployment requests cancellation on the next tick. Already committed
  writes survive cancellation. Use a business key or `req.cron.fire`
  for deduplication. After a crash, an unresolved run keeps its claim.
- Sub-minute intervals and one-shots share a server-wide start allowance. Up to two
  can start immediately. One start becomes available each second, up to
  two. A busy batch leaves a worker for due cron and ordinary intervals
  when possible. The server never interrupts a POST to reclaim its slot.
  Busy jobs may skip slots. Use `req.cron.due` for the nominal time.
- Each poll reads at most two deployments in parallel and makes up to
  32 admission attempts. Deployments take turns, then IDs within each
  deployment rotate. When both POST workers are busy, runnable jobs wait
  without a claim. An interval uses its latest eligible slot when a
  worker becomes available. Starting many apps can take multiple polls.
- The clock polls once per second plus processing time. It checks
  SQLite's `data_version` for commits on other connections, including
  changes by a session, visitor or job. A visitor or job can also call
  `cron.changed()` after a change. A refresh is eligible every five minutes
  and the clock reads again before dispatch. After discovery fails, the
  retry delay doubles from one second up to one minute. Repeated hints
  coalesce during the wait. A short late window may expire before a refresh.

**View runs** reports the last wait observed by this server. Each schedule's
`deferred` field is null or an object containing the nominal Unix `due` and
a `reason`. The reasons are `rate_limit` (shared allowance), `reserved_worker`
(regular work waiting), `capacity` (workers busy) or `admission_limit`
(poll limit). The occurrence remains unclaimed. The clock checks eligibility
again before dispatch. Restarting the server clears this advisory status
and restores the initial allowance.

Use `GET /api/sessions/{session}/app/schedules` for a working app or
`GET /api/apps/{token}/schedules` for a published app. Both report the source,
current definitions, discovery errors, running jobs and latest 50 settled
decisions. Timestamps
are Unix seconds. The `coalesced` count on a run tells you how many
earlier interval slots were skipped in favor of that due time, for example
after an outage. Both endpoints are read-only. Keep the server private.
Studio assumes a trusted local user and has no login.

## Works offline

The libraries an agent's app uses are vendored into
`nontainer_studio/appassets/` and served from the app's own origin at
`vendor/`, so an app renders with no internet at all. That matters for a
locally-hosted model on an air-gapped machine, where a CDN
`<script src>` is a blank page.

What is in there: **MUI** (Material UI with `@mui/x-data-grid` and a
curated set of ~66 Material icons), **React**, **plotly**, **tailwind**,
**apache-arrow** (the decoder for a handler's Arrow response), a JSX
loader of ours, and this shell's palette as a MUI theme. That comes to
about 6.8 MB, of which plotly is 4.9. Every file, its source and its
checksum are listed in `nontainer_studio/appassets/README.md`. All of
it is MIT licensed except apache-arrow, which is Apache-2.0.

apache-arrow ships as its upstream UMD build, `vendor/arrow.min.js`,
which a plain page loads with a script tag to get `window.Arrow`. The
loader maps `import { tableFromIPC } from 'apache-arrow'` to
`vendor/arrow.mjs`, a small generated module that loads the UMD file
once and re-exports what it defines.

The served policy says the same thing the vendoring does: an app's
scripts may load from its own origin and nowhere else, under `test_app`
and when published alike. The config declares no script hosts at all, so
a stray CDN tag fails where the agent can see it rather than working in
the preview and failing offline.

Studio compiles the JSX entry in the browser with Sucrase. The default
is `app.jsx`. Setting `data-app="app.tsx"` also strips TypeScript syntax.
Stack traces still point at the original lines. Components are MUI because that is where a
model's training mass is: it writes `<Button variant="contained">` from
memory, and imports bare names (`@mui/material`, `react`) exactly as in
any React project.

The bytes are committed, like the frontend build, so nothing is fetched
at install or run time. They stay out of the workspace — no session, fork
or published version carries a copy — and the agent is told what it has
in the terminal tool's description rather than being left to guess.

`./scripts/fetch-appassets.sh` regenerates them (it needs node; users
never do). Swap the whole directory with `NONTAINER_STUDIO_APP_ASSETS` —
and if you do, update `FRONTEND_NOTES` in `nontainer_studio/prompts.py`
so the agent is told about *your* libraries. The bytes and the sentence
describing them are one decision.

## Under a dud executor

With `NONTAINER_STUDIO_EXECUTOR` set to `dud` or `dud-vm` (see
[Configuration](configuration.md)), the terminal is real bash — GNU
tools, command substitution — rather than the emulated shell.

The workspace's own verbs come along. `ws-curl`, `ws-git`, `ws-pytest`
and `ws-vitest` are relayed out of the guest and answered on the host, so
the apps loop, the session's git and the unit-test tier read the same on
every rung. They are spelled `ws-` for that reason: real `curl` is on the
guest's PATH and would reach the network, where `ws-curl` reaches the
app.

The live preview and `test_app` both drive dispatch host-side, so they
run under dud unchanged, and the handler pattern the apps guide
recommends — state in `cache` or an external store — crosses the
boundary cleanly. Absolute paths are the one thing that differs by
rung: `dud-vm` mounts the workspace at `/workspace`, so they mean what
they mean in the local sandbox, while `dud` keeps the workspace in a
temp directory of the subprocess's own, so an agent on that rung should
work in relative paths from its cwd.

## Testing the services integration locally

A normal sync installs Nontainer 0.29.0 or later. The agex harness
requires agex 0.18.2 or later.

```sh
uv sync --extra dev --extra dud
.venv/bin/python -m pytest tests/test_server.py tests/test_schedule_authoring.py
```

To try local changes, run
`uv pip install --no-deps -e /path/to/nontainer -e /path/to/agex`
after syncing. Use the virtual environment’s Python directly to keep those
editable installs.

## Schedule health in View runs

The per-ID summary survives the 50-entry history limit. It shows runs,
failed runs, late misses, overlaps, interval overruns and skipped slots.
Two failed runs without a success trigger a warning. Start lag runs from
nominal due time to admission. Waiting time is the observed portion of
that lag spent deferred. Removing an ID clears its summary.

The schedules response includes per-ID `stats`, `deferred.since` (Unix
seconds when first observed waiting), the encoded `claim_bytes` count
and `discovery` diagnostics for this watch. Durations are in seconds.
Discovery retry counters reset when the server replaces the watch.


### Checking a live job from the authoring session

Run `ws-app-cron status tick` in the local terminal. Replace `tick` with
one schedule ID. The command reads the same snapshot as **View runs**.
It never runs discovery, dispatches a POST or changes activation. There
is no app selector. A fork sharing the same database has its own
schedule scope.

The JSON response includes `id`, `state`, `source` (`working` or `published`),
`version`, `enabled` and `draft_differs`. The comparison uses the bound
working snapshot or the served version, even after rollback. It includes staged edits to app files
and browser exports. Authoring logs and screenshots are excluded.

Check `state` before interpreting the timing fields.
Pending discovery or a discovery error can leave the job
definition unknown. After discovery, an absent ID returns `unknown_id`.
Look for `invalid` with `error`, `paused` with `hold`, or `deferred`
with its reason and waiting slot. A scheduled job can have a failed
`last` result. Check that record's own version. `next_due` is the next
nominal time. Times use ISO 8601 UTC. A busy registry can return a
temporary error, in which case retry the read.
