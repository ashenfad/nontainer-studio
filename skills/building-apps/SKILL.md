---
name: building-apps
description: Build and test web apps and headless jobs that publish with an app (app/api/_cron.py, ws-app-cron). For chat reminders use scheduling instead.
description-no-commands: Build and test web apps. App schedules require the local executor. For chat reminders use scheduling instead.
---

# Building apps in this workspace

Read this page before building. Run every check that applies and fill in
the README (see **Done**).

- **Page** — use `test_app` to verify rendered data and interactions.
- **Handler** — test with `ws-pytest` and `testdb`. For HTTP endpoints
  you can also use `ws-curl --bind db=testdb`.
<!--if:commands-->
- **Scheduled app route** — read `references/schedules.md`. Preview has
  no clock. Check `app/api/_cron.py` with `ws-app-cron list`, simulate
  the due time with `ws-app-cron run ID DUE` and inspect rows in `testdb`.
  A headless job needs no browser check. An app with a page and a
  schedule needs both checks.
<!--endif-->

## Rules that cost turns when missed

**Tests and tools** (detail: `references/testing.md`,
`references/debugging.md`)

- Tests live in `tests/`, never under `app/`, which publishes.
  `ws-pytest -v` for Python, `ws-vitest` for JavaScript modules,
  test_app for the page.
- **There is no `node`**, nor `npm` or `npx`. JavaScript runs in the
  browser: through `ws-vitest`, or the page through test_app.
- `testdb` is an empty store beside the live `db`. A ws-pytest test runs
  `testdb.reset()`, then `call('scores', ..., db=testdb)` (`call` exists
  only there). For a browser check or trial write, copy the live data in
  with `testdb.reset(copy=True)`, then test_app `bind={"db": "testdb"}`
  or `ws-curl --bind db=testdb`. Never undo test writes on the live `db`.
- To seed sample rows, run `testdb.reset()` in run_python, then POST
  to the handler with `ws-curl --bind db=testdb`. Use the same binding
  for the page check. See the example in `references/testing.md`.
- A 500 carries its handler's traceback: `ws-curl $APP_ORIGIN/api/x`
  prints it on stderr, and test_app lists it under the failed request.
  Read it before changing code. `ws-curl` tries an endpoint without the
  page; never plain `curl`, which reaches the network.
- When file_edit fails, copy the lines it shows you and retry file_edit.
  Find code with `grep -n`, not a Python loop.

**Handlers** (detail: `references/handlers.md`)

- `app/api/<name>.py` serves `api/<name>` (never `.py` in a url). Its
  VERB functions (`get`, `post`, `put`, `delete`, `patch`) are the
  methods; a second endpoint is a second file. `Request`, `Response` and
  `HttpError` are in scope with no import.
- `req.params` is `dict[str, str]`: `.get()` for an optional filter.
  `req.require("n", int)` for a required field, which answers a 400 when
  it is missing or not that type. The type is `str` unless you pass one.
- Return chart-ready data. A filter that matches nothing is the same
  shape with zeros and empty arrays, not an error, and "no data" is
  `None`, not `0.0`.
- The handler source re-runs on every request, so module-level caching
  does nothing. Convert big data ONCE to parquet under
  `/workspace/app/data/` and read that.
- Only `app/` publishes. Shared backend code goes in
  `app/api/_shared.py`, imported as `from app.api._shared import fn`; a
  module outside `app/` imports in the preview and fails once published.
- `db` is LIVE: the published app, every later version and every
  delegate use the same store. `CREATE TABLE IF NOT EXISTS` creates a
  table but never changes one: a new column on a table that exists needs
  `ALTER TABLE ... ADD COLUMN`, run when `PRAGMA table_info` lacks it.
- If an endpoint returns more than a few thousand rows, a file download,
  or anything that isn't JSON, read `references/returns.md` first.

**Frontend** (detail: `references/frontend.md`)

- One stack: MUI with React and JSX, compiled in the browser by
  `vendor/jsx-loader.js`. Write bare imports (`react`, `@mui/material`,
  `house/theme`) as in any React project. Never rewrite them as vendor
  paths or CDN urls.
- `import theme from 'house/theme'` inside `<ThemeProvider>` with
  `<CssBaseline />`. Never `createTheme`: it gives stock Material purple.
- Icons come from the bare package, `import { Delete } from
  '@mui/icons-material'`, and only the names in `references/vendor.md`
  exist. There is no `@mui/lab`.
- ONE `.jsx` file: only the entry `data-app` names is compiled. Plain
  JavaScript (formatting, fetch helpers) splits into `.js` modules like
  `format.js`, which is also what `ws-vitest` can test.
- Give every control a stable `id` or `data-key`, and every dropdown
  `SelectProps={{ native: true }}`: test_app drives the page by selector,
  and cannot drive MUI's default Select.
- In test_app, fill inputs with its `type` and `select` actions, never by
  setting `.value` from `eval`: React does not see that change, and the
  form submits what it had before.
- Render data through JSX (`{row.name}`), never as an `innerHTML` string.
- Grow in verified steps (one endpoint and one number, then the rest),
  and keep `app.jsx` small enough to rewrite when an edit gets hairy.
- `vendor/` is served with your app but is not in your filesystem, so
  `ls` cannot see it. `references/vendor.md` is its listing: files and
  versions, the bare import names, the icon names, the theme's tokens.

## Start a dashboard from the working reference app

```sh
mkdir -p /workspace/app/api /workspace/tests
cp /workspace/skills/building-apps/references/app.html       /workspace/app/index.html
cp /workspace/skills/building-apps/references/app.jsx        /workspace/app/app.jsx
cp /workspace/skills/building-apps/references/format.js      /workspace/app/format.js
cp /workspace/skills/building-apps/references/api-handler.py /workspace/app/api/summary.py
cp /workspace/skills/building-apps/references/test-summary.py /workspace/tests/test_summary.py
cp /workspace/skills/building-apps/references/format.test.js  /workspace/tests/format.test.js
cp /workspace/skills/building-apps/references/README.md       /workspace/README.md
```

When the app's users CREATE or CHANGE things (a list they add to, a form
that saves), copy the `db`-backed pair too:

```sh
cp /workspace/skills/building-apps/references/api-scores.py  /workspace/app/api/scores.py
cp /workspace/skills/building-apps/references/test-scores.py /workspace/tests/test_scores.py
```

Then read what you copied and **cut it down to your data**: rename the
columns, delete what you don't need. The non-obvious parts already live
there: empty results, null aggregates, stable row keys, relative urls,
stable selectors, a themed chart, a testable dropdown.

## Done

Report the evidence for the checks that apply. Explain any skipped suite.

1. For a page, quote the data and interaction assertions that passed in
   `test_app`. Headless jobs skip page and frontend checks.
2. For Python handlers and JavaScript modules, run `ws-pytest -v` and
   `ws-vitest` respectively. Adapt or delete copied tests. Quote the
   passing count lines.
<!--if:commands-->
3. For a scheduled route, report discovery, simulated due time, POST
   status and resulting test rows.
<!--endif-->

Fill in `/workspace/README.md` from the reference, even for a two-file job.
Describe the app, its data, endpoints, tests and design decisions.

## Page verification

- Assert on DATA-BEARING elements: a count that isn't '0', a chart
  container with children — not just static text that renders even
  when every fetch failed.
- Exercise the interactive flow: click a filter, wait, assert the
  result region changed.
- If an assert fails, fix the app, not the assert. A weakened
  assertion (`x !== '0' || x === '0'`) verifies nothing.
- Screenshot at the end; the human sees the preview live either way.

<!--if:tasks-->
**Asking a model from a visitor handler:** `@agex.task` gets a typed answer
from a helper agent (classify, extract, summarize). Read the
`agent-tasks` skill first: it is slow, and needs a design for that.
<!--endif-->
