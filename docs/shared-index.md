# Shared index experiment

[The offline test](../tests/test_shared_index.py) asks whether two workers
can learn about the same search service while only one can use it. Both
take the same published `skills/search/SKILL.md` and read the search handler
with `ws-git show`. The authoring session is already gone. Both workers run
the same Python lookup in process-isolated workspaces. Only `reader` can
import `search` from `host`. The second worker fails at import, before the
host receives a query.

## What each participant can do

| Participant | Host grant | Observed result |
| --- | --- | --- |
| Schedule discovery | None | Reads the daily 02:00 UTC definition. An ordinary POST to `_refresh` gets 404. |
| Private scheduled POST | Studio's `JobDb` | Indexes words from shared titles into a SQLite snapshot. Replaying a due time leaves its snapshot intact. |
| Frozen search handler | A single read of the latest snapshot through `index.latest()` | Reads terms and revision together. Returns matching IDs and the revision. |
| Reader | `search.lookup(word)` | Can ask for one alphabetic keyword of up to 40 characters. Cannot select a route or import either database grant. |
| Other worker | None | Can inspect the app code and skill but cannot invoke the binding. |

This host mounts no web server. It dispatches the ordinary `/api/search`
route locally on a freshly opened publication. Exposing that route through
a visitor server with the index grant would create another access path.
The scheduled handler alone gets the source database. Its reviewed code
excludes the private document even when the title contains a matching word.

## Distinguishing changes

Each successful lookup returns a receipt with the worker, resolved
version, immutable publication ref and index revision. Before the first
refresh, the revision is null and the result is empty. A real snapshot
with no matches still returns its revision. The host keeps a copy of each
receipt without the keyword or matches. The test changes one thing at a
time.

| Action | Query | Version | Revision | Matching IDs |
| --- | --- | --- | --- | --- |
| First refresh | orchid | v1 | 1 | 1 |
| Add a shared document and replay the first fire | orchid | v1 | 1 | 1 |
| Next day's refresh | orchid | v1 | 2 | 1, 3 |
| Change the query's case | Orchid | v1 | 2 | none |
| Promote the case-insensitive handler | Orchid | v2 | 2 | 1, 3 |

The host checks the reader grant on each call and resolves the current
publication against two reviewed refs before granting access to either
handler. The same worker loses access after revocation or unpublish.
Reusing the original name and version for other code also fails.

## Decision and limits

Keep this binding local to the host. A skill can explain result handling
and a vendored library can parse a title with the caller's grants. Neither
needs to ship the source database to workers. Workers share one snapshot
per due time. A replay repeats the indexing work but cannot replace that
snapshot. The service can disclose facts about documents callers cannot
read directly. Review the released code, sharing filter and permitted
outputs together. Even a list of IDs can reveal membership.

This is a sequential experiment. It dispatches fixed due times directly,
keeps receipts in memory and checks revocation on the next invocation.
It does not cancel in-flight requests or test concurrent publication changes.
Workers in the same store can read each other's committed files. A reader
could save or relay results. The test establishes who can call the service,
without claiming confidentiality once results have been returned.
No Studio routes, grants, catalog or defaults change.

## Repeat offline

From the repository root with Studio dependencies and nontainer 0.23.0,
run either command. No provider keys or running Studio instance are needed.

```sh
python -m pytest -q tests/test_shared_index.py
python -m unittest discover -s tests -p test_shared_index.py
```
