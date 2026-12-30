# Configuration

Everything the studio reads from the environment, grouped by what it
decides. A `.env` file next to where you launch is loaded at startup and
the real environment always wins, so `KEY=VALUE` lines there are
defaults rather than overrides — see `.env.example`.

## App schedule intervals

`NONTAINER_STUDIO_APP_MIN_INTERVAL` sets the shortest live `every` interval
for [app routes](apps.md#running-scheduled-apps). The default is `5s`.
Use a positive whole-second duration such as `30s` or `1m`. Studio reads
it at startup and rejects invalid values. Raising it marks shorter jobs
invalid without changing app files. Lowering it can start existing jobs.

One interval under a minute can run per deployment. Draft tests allow
intervals down to `5s` or the configured minimum, whichever is shorter.
`ws-app-cron --help` reports both limits. Five-field calendar cron,
one-shot times and workspace `ws-cron` schedules are unaffected.

## Local curator experiment

Shared memory is off by default. To enable it on the local executor
after installing Studio, run

```sh
NONTAINER_STUDIO_COMMONS=on NONTAINER_STUDIO_DIRECTORY=on \
NONTAINER_STUDIO_WSGIT=on NONTAINER_STUDIO_CURATOR=on \
.venv/bin/nontainer-studio
```

Enable this only for a store whose top-level conversations may be sent
to the review model and summarized for other sessions. That includes
existing and hidden conversations. Delegates and the curator itself are
excluded. The recipe requires no paid delegation grant and publishes no skills.

Studio creates one hidden `.memory` session. A pre-existing session of
that name blocks startup with the recipe enabled. Open `/?session=.memory`
to inspect it. Edit `instructions.md`, `shared/memory/MEMORY.md` and the
timing in `cron/review.cron` there. Keep the command intact. The poll
runs `ws-sessions directory --jsonl | python check.py | ws-wake -` without
a model. Studio combines queued wakes, pins new work and only starts a
review turn for eligible changes. It verifies the committed response
against trace mounts before updating the host's review records.
Leave `cursors.json` and `waiting.json` to Studio.

| Setting | Default | Effect |
|---|---|---|
| `NONTAINER_STUDIO_CURATOR_MODEL` | session model | Model spec used when opening the curator |
| `NONTAINER_STUDIO_CURATOR_CRON` | `*/5 * * * *` | Initial five-field UTC schedule, seeded once |
| `NONTAINER_STUDIO_CURATOR_MAX_SOURCES` | 4 | Sessions per review |
| `NONTAINER_STUDIO_CURATOR_TOOL_CALLS` | 20 | Tool calls per curator turn |
| `NONTAINER_STUDIO_CURATOR_WAKES` | 32 | Maximum review attempts per rolling 24 hours, positive integer |

Automatic reviews can cost money on both Agno and agex. The curator
uses a [rolling allowance](#scheduled-wake-budgets) for reviews.
Automatic wakes must be enabled (`NONTAINER_STUDIO_DELEGATE_WAKES` above
zero). Restart with `NONTAINER_STUDIO_CURATOR=off`
to stop automatic reviews and enrollment while keeping the workspace
and existing watches.

Each new top-level session starts with a passive additions watch. Forks
and delegates keep their inherited declarations. To enroll an existing
session, run `ws-watch add --mode additions .memory:shared/memory/MEMORY.md`
in its terminal. Remove the watch with
`ws-watch rm .memory:shared/memory/MEMORY.md`. Removing a watch stops
delivery to that session. The curator can still review its work.

## Scheduled wake budgets

By default each top-level session can start up to 32 automatic
scheduled turns per rolling 24 hours. `NONTAINER_STUDIO_DELEGATE_WAKES`
sets this ceiling and the shared allowance for reports between human
messages. A scheduled turn needs room under both limits. Set it to
zero to disable automatic turns. Polls and quiet commands cost no wakes.

Studio records one start for an entire batch of scheduled reports.
A new scheduled retry spends another wake. Resuming a provider request
inside the same turn costs no extra wake. The allowance limits turns.
Each turn can make multiple model requests.

Each start expires exactly 24 hours later. A review started at 09:15 UTC
returns one credit at 09:15 UTC the next day. Studio keeps the timestamps
in its session manifest. Human messages, rewinds and restarts leave the
rolling count intact. When capacity runs out, the pending report waits
and repeated fires from the same schedule coalesce. Studio checks again
when capacity returns. A stopped session stays stopped until the user
speaks.

The curator has a separate daily allowance. Hosts can give another
session an independent allowance with `scheduled_wake_limits={"briefing": 8}`
on `Registry`. This permits eight scheduled starts per rolling day in
`briefing`. Only delegate answers and detached calls spend that session's
human-refilled allowance. Scheduled delegation can itself make model
calls before any wake and has its own opt-in and per-fire limit.

For sessions with automatic wakes enabled, `GET /api/sessions/{name}/schedules`
includes `scheduled_wake_budget` with the rolling `limit`, `remaining` and
`next_eligible_at` (Unix seconds when full, otherwise `null`). When
`shared_remaining` is present, it must also be positive to wake.

Repeated identical automatic workspace failures send at most one
notification per 24 hours of nominal time until recovery or a changed
definition. Use `ws-cron log NAME --failed` to inspect subsequent fires.
Explicit `ws-wake` notes still enter the inbox.

## Model and providers

| name | default | what it does |
|---|---|---|
| `ANTHROPIC_API_KEY` | unset | offers the `anthropic` provider (default model `claude-sonnet-5-5`) |
| `OPENAI_API_KEY` | unset | offers `openai` (default `gpt-5.6-sol`) |
| `OPENROUTER_API_KEY` | unset | offers `openrouter` (default `anthropic/claude-sonnet-5.5`), over the `openai` SDK |
| `GOOGLE_API_KEY` | unset | offers `google` (default `gemini-2.5-pro`); needs `google-genai` installed |
| `OLLAMA_HOST` | unset | offers `ollama` (default `llama3.3`); needs `ollama` installed. Point it at your daemon, usually `:11434` |
| `NONTAINER_STUDIO_MODEL` | first available provider | the default model spec for new sessions |
| `NONTAINER_STUDIO_SUMMARY_MODEL` | Luna for OpenAI, otherwise the session model | generates titles, session and publication descriptions, and voice recaps |
| `NONTAINER_STUDIO_EFFORT` | `medium` | reasoning effort for Claude models that take it, direct or via OpenRouter |

Availability is **detected, not configured**: a provider is offered when
its key is present and its SDK is importable, and the keys stay in the
server's environment — the browser picks models and never touches
credentials. With nothing configured the first available of anthropic →
openai → openrouter → google → ollama wins, and a server with no
provider at all exits at startup with a message naming the five keys.

A model spec is `provider:model` (`openrouter:deepseek/deepseek-v4-flash`).
A bare provider (`openrouter`) means that provider's default model, a
bare model id rides the default provider, and `dummy` selects the
scripted test model (see [Hacking](hacking.md)). Each session has its own
model, switchable mid-conversation from the picker; chat memory is keyed
by session, so the new model inherits the whole conversation.

The picker opens with a short list of suggestions. **Browse** searches
a provider’s catalog, fetched by Studio when you open that provider.
Only model IDs and the list’s source reach the browser. OpenRouter
lists models advertising tools and text output. OpenAI and Google use
model families and available metadata to filter out specialized endpoints.
Ollama lists installed models. A listing cannot guarantee tool support
or access for your account. Use **custom…** for any other model ID.

Studio caches each catalog in memory for a day, or a minute for Ollama.
A failed refresh shows the previous list, or the suggestions if the
provider has never responded. Reopen Browse after a minute to retry.
The catalog never changes the model of a running session.

OpenRouter specs take an optional `@slug[/quant]` tag that pins the
upstream provider: `openrouter:qwen/qwen3.6-35b-a3b@wandb/fp8` routes to
Weights & Biases at fp8 with fallbacks off. `@slug` alone pins the
provider; the `/quant` half pins the quantization. The tag is routing,
not identity — it is stripped before the model id is looked up — and it
works anywhere a spec does, including the picker's `custom…` field.

Set `NONTAINER_STUDIO_SUMMARY_MODEL=openai:gpt-6-luna` to use Luna even
when another provider runs the session. This sends the summary input to
OpenAI. Without an override Studio keeps summaries with the session's provider.

Studio generates a title and an optional description together after the first
exchange with an answer, then every five user turns. It skips delegates.
One call receives the previous generated pair and up to 6,000 characters
from the end of the visible transcript. This includes user messages, queued
interjections, assistant text and tool names with up to 80 characters of
arguments each. Tool results stay out. A manual title continues to control
what you see. Rewinding restores the earlier generated pair.

The session list and detail APIs return the cached `description` or `null`.
Generating a description does not list the session in Commons or expose routes.

`NONTAINER_STUDIO_EFFORT` takes `low`, `medium`, `high`, `xhigh` or
`max`. On the `anthropic` provider it reaches only models whose capability
lookup reports adaptive thinking with effort support; a model on the older
`enabled` thinking shape, or with no extended thinking at all, ignores it.
On `openrouter` every `anthropic/` model is sent it as `reasoning.effort`,
which OpenRouter translates for the model underneath.

Effort is the only lever on how long Claude thinks: adaptive thinking
takes no token budget. So one Claude response may generate up to 64,000
tokens, thinking included, or the model's own output limit if that is
lower. The limit comes from the same lookup directly and from OpenRouter's
model catalog; when it can't be learned the cap is 16,384. A smaller cap
risks a turn that spends it all thinking and ends before its tool call.

## Server and store

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_PORT` | `8321` | the port uvicorn binds on `127.0.0.1` |
| `NONTAINER_STUDIO_STORE` | `~/.nontainer-studio` | where sessions, apps and the manifest live |
| `NONTAINER_STUDIO_SKILLS` | Studio’s bundled skills | directory of starter skills every session is given, read-only |
| `NONTAINER_STUDIO_APP_ASSETS` | `nontainer_studio/appassets/` | the browser libraries served to agent-authored apps at `vendor/` |
| `NONTAINER_STUDIO_CSP` | derived | the content-security policy published apps carry; `none` drops it |
| `NONTAINER_STUDIO_COMPACT_TOKENS` | per-model | the request size at which earlier turns are compacted into one summary; `off` never compacts |
| `AGNO_TELEMETRY` | `false` | whether agno reports each run to its makers: the model, the session's id and the features in use. Set it in the real environment, since `.env` is read too late |

A store written by nontainer 0.16 or earlier is moved onto the current
disk format the first time the studio opens it. The old files stay
beside the new database, unread; once the moved store works, remove
them with `python -m nontainer.store_upgrade ~/.nontainer-studio
--remove-old`.

`NONTAINER_STUDIO_COMPACT_TOKENS` overrides a budget otherwise computed
per model: 60% of its context window, clamped to 32k–250k and kept under
a window smaller than that, or 100k when the window is unknown. `0`,
`off`, `none` or `false` turns compaction off; any other number is
floored at 1,000, which is low enough to watch it happen. Compaction
changes only what the agent is sent: the transcript keeps every turn.

A skill is any child directory of the skills root holding a `SKILL.md`.
Starter skills are mounted read-only at `/workspace/skills/<name>`, not
copied in. They are not the session's files: no write lands, ws-git
never lists them, and no commit, delegate or fork carries a copy, so
every session reads the text this server ships. A skill the agent writes
is its own file under `/workspace/skills` beside them. Each set a
session can be given (by executor, delegation and ws-git) is resolved
once into `<store>/.skills/<hash>/`, named by a hash of what it holds,
so a changed set is a directory of its own and an older one is never
rewritten under a session that has it mounted.

A skill whose workflow needs a knob that is off is not given: the
`starting-from-published` skill needs the `ws-git` verb to read an origin
tag, so a session without it never sees the skill.

Within a `SKILL.md`, text between `<!--if:KEY-->` and `<!--endif-->` is
kept only in sessions where KEY holds, and `<!--if:no-KEY-->` marks the
other side. The keys are `commands`, for a terminal that is termish
rather than a real shell, and `delegation`, for a session with the
`sessions` tool and `ws-git`. The mounted set holds the resolved text,
so an agent never reads a marker or a section it cannot follow. Blocks
do not nest.

One skill is partly generated: `nontainer-ecosystem` ships only its
`SKILL.md` overview, and its `references/` are the READMEs of the stack's
packages, read from the metadata of the copies installed here. They
describe the versions this server runs, and a package that is not
installed (dud is an extra) has no file. An upgrade reaches the next
session opened, because the new READMEs hash to a new set.

The app-assets directory and the notes that describe it are one decision.
Swapping the directory means updating `FRONTEND_NOTES` in
`nontainer_studio/prompts.py` too, so the agent is told about *your*
libraries — see [Apps](apps.md).

`NONTAINER_STUDIO_CSP` is set on the apps config rather than on the
router, so `test_app` verifies an app under the same policy that serves
it. An explicit policy is used verbatim and therefore has to carry its
own script hosts (and `'wasm-unsafe-eval'` if a vendored library has a
wasm core); unset, the policy is derived from the config's `script_hosts`,
which is empty.

## Where agent code runs

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_ISOLATION` | `process` | how the in-process backend contains agent code: `none`, `process` or `kernel` |
| `NONTAINER_STUDIO_EXECUTOR` | unset | swaps the in-process backend for dud: `dud` or `dud-vm` |
| `NONTAINER_STUDIO_VM_WARM` | `1` | VMs to pre-boot at startup under `dud-vm` |
| `NONTAINER_STUDIO_VM_MEDIUM` | `auto` | the guest rootfs medium under `dud-vm` |
| `NONTAINER_STUDIO_VIEW_WORKERS` | `0` | app-handler workers kept warm per view |
| `NONTAINER_STUDIO_DETACH` | nontainer's 1.5 | seconds a message waits before a tool call it arrived during comes back still running; `0` or `off` makes it wait for the call to end |
| `DUD_VM_MAX_TOTAL` | `4` | dud's cap on running VMs; the studio only supplies the default |
| `DUD_KERNEL` | `~/.dud/kernels/<arch>` | dud's kernel lookup; the studio never reads it |

By default agent code runs **in a worker process of its own**, gated by
[sandtrap](https://github.com/ashenfad/sandtrap) — a walled garden for
cooperative code — with the workspace files, the cache and the `db`
staying host-side and bridged over RPC. That is what `ISOLATION=process`
buys: a segfault or an OOM in C-extension guts costs the turn rather than
the server. `kernel` adds syscall and network lockdown on top; `none`
runs agent code in the server process. An unrecognized value falls back
to `process` rather than raising.

`NONTAINER_STUDIO_EXECUTOR` steps off that model entirely, onto
[dud](https://github.com/ashenfad/dud) (needs the `dud` extra):

| value | what runs the code | isolation |
|---|---|---|
| unset (default) | the in-process sandbox | sandtrap's gates, under `ISOLATION` |
| `dud-vm` | a disposable microVM — vfkit on macOS, firecracker on Linux/KVM | real |
| `dud` | a host process — real bash, real files; the workspace lives in a temp directory of its own, not at `/workspace` | **none** |

```sh
uv sync --extra dud
NONTAINER_STUDIO_EXECUTOR=dud-vm uv run nontainer-studio
```

Take `=dud` seriously: it is real bash and real files with no containment
at all, running as your user with your network. It buys fidelity for
development, not a boundary, and the server warns about it at startup.

`dud-vm` boots a `python:slim` guest matched to your interpreter with the
data stack layered in at this venv's pinned versions — cache values are
pickles, and a session authored on one executor gets read on the other.
The first run builds and caches the image; later runs and restarts reuse
it. `NONTAINER_STUDIO_VM_MEDIUM=auto` lets dud resolve an erofs root,
which is demand-paged, so guest RAM is the pages touched rather than a
RAM-resident initramfs; `initramfs` is the fallback. `VM_WARM=0` still
bakes the image in a background thread, so a first session open pays boot
and never build-plus-boot.

`DUD_VM_MAX_TOTAL` and `DUD_KERNEL` are **dud's** variables, not the
studio's. The studio only defaults the first to `4` before anything can
build the pool, because it never closes sessions during a run and every
session ever touched would otherwise hold a VM for the process lifetime;
past the cap dud reclaims the longest-quiet VM and its owner recovers
transparently on its next call. Your own value always wins. `DUD_KERNEL`
is read by dud itself, which looks for an explicit argument, then
`$DUD_KERNEL`, then `~/.dud/kernels/<arch>`, and fails closed without
one.

`NONTAINER_STUDIO_VIEW_WORKERS` is a cache size, not a limit — nothing
here caps how many workers a burst of concurrent requests creates. Studio
preloads the granted data stack into sandtrap's forkserver broker, which
puts a pristine worker at roughly 12ms, so the default of 0 buys clean
per-request process state for about the price of reusing one. Raise it
only if a published app serves real concurrency. An unparseable or
negative value falls back to 0.

## What the agent is allowed to do

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_WSGIT` | off | gives the agent the `ws-git` terminal verb |
| `NONTAINER_STUDIO_SESSIONS` | off | `on` offers `ws-sessions` in the terminal. Set `tool` for the dedicated `sessions` tool. Both enable `ws-git` |
| `NONTAINER_STUDIO_DIRECTORY` | follows terminal delegation | gives top-level sessions and their schedules read-only access to `ws-sessions directory` |
| `NONTAINER_STUDIO_COMMONS` | off | [share committed contributions](#commons) on the local executor |

The flags above accept `1`, `true`, `yes` or `on` in any case. Only
`NONTAINER_STUDIO_SESSIONS` also accepts `terminal` (same as `on`) and `tool`. Other values
leave the flag off. An unset directory flag follows terminal delegation.

`ws-git` is the agent's own git over its session — status, commit, log,
diff, branch, merge, checkout. It is off for now while the app-building
path is polished. The workspace is versioned either way: every mutating
tool call still commits, and the human's rewind, fork, publish and
restore are host-side verbs over that history. This decides what the
*agent* can type, nothing about what the studio can do.

If you previously enabled delegation with a truthy value, Agno and agex
now use [terminal delegation](delegation.md#terminal-delegation).
Set `NONTAINER_STUDIO_SESSIONS=tool` to retain the previous interface.
Restart Studio to apply the setting. Earlier conversations
keep their history. With delegation disabled, Studio still builds the
helper for retention and the delegates listing. `NONTAINER_STUDIO_WSGIT`
by itself enables versioning without delegation.

Set `NONTAINER_STUDIO_DIRECTORY=on` to enable discovery without granting
delegation or versioning. Set it to `off` to withhold this command even with
terminal delegation enabled. `ws-sessions directory --jsonl` lists the
top-level sessions in this Studio store, including user forks and hidden
sessions. Each row carries the ID, title, description, commit and an activity
token for detecting changes in the conversation's run IDs. Workspace
schedules can read this directory even with scheduled delegation off.
With terminal delegation, `ws-sessions list` still reports the caller's own delegate jobs.

A leading dot on a session ID, as in `.memory`, hides its row by default.
Use **Show hidden** in the session rail to inspect it. The browser remembers
this preference. A direct link can still open the session and its row stays
visible while selected. Hiding a session has no effect on permissions,
schedules, Commons or the API. The normal **New** button creates visible
sessions.

**Unattended delegation is a separate opt-in.** With terminal delegation
enabled, set `NONTAINER_STUDIO_SCHEDULED_SESSIONS=1` to allow every workspace
schedule one `ws-sessions ask` per run. A positive integer sets the limit,
including resumes. `on`, `yes` and `true` mean one. Unset, zero, negative
and invalid values disable the grant. Restart Studio after changing it.
Review [scheduled delegation](delegation.md#scheduled-delegation) for
upgrade requirements, independent costs such as agex tasks in scheduled
Python scripts, and cancellation behavior.

With `ws-git` on, an agent can read another session's conversation as
well as its files: `ws-git worktree add <dir> <session> --trace` mounts
the conversation at `<dir>/.trace`, as markdown, whichever loop wrote
it. Every session in the store is readable from every other; the store
is the boundary.

## Shared skills

Both loops can browse committed procedures on the local executor. This is
off by default and works independently of Commons, delegation and the
curator. Start Studio with a comma-separated list of author session IDs.

```sh
NONTAINER_STUDIO_SKILL_AUTHORS=inventory,planning uv run nontainer-studio
```

Only named top-level sessions can contribute. This includes a hidden
session if named explicitly. Forks need their own entry. Restart with a
changed list to withdraw an author or unset it to disable sharing.
Check each author's existing `shared-skills/` tree first. **The entire
directory under each valid skill name, including hidden files, becomes
readable by other sessions.** Keep drafts under `skills/`.

For example, in `inventory` commit `shared-skills/count/stock.csv` and
`shared-skills/count/SKILL.md` with the following text.

```markdown
---
name: count
description: Count units on hand by item.
---
Sum the quantity column in stock.csv for each item.
```

Other agents get a static hint to run `ls /shared-skills`. Use the listed
name to read `/shared-skills/count/SKILL.md` and the adjacent CSV. The mount
is read-only and refreshes on the next turn. Inspect files before using
them. Nothing is installed or executed automatically.

Optionally set `NONTAINER_STUDIO_SHARED_SKILL_CATALOG=on` to send the model
a short index with each turn. Studio labels it as untrusted peer content
in the user context. It includes source IDs and paths, up to eight entries,
160 characters per description and 2,048 characters overall. Descriptions
can remain in conversation history after sharing is disabled.

## Commons

Start Studio with `NONTAINER_STUDIO_COMMONS=on uv run nontainer-studio`.
Both Agno and agex use the existing terminal on the local executor.
Use `ws-watch add /commons/memory/MEMORY.md` to follow a shared note. The first
preview and later changes arrive with the next turn on either loop. They
never start a turn. Use `ws-watch ls` for the stable source path and
`ws-watch rm PATH` to stop following it.

Dud and Dud VM leave Commons off. No delegation or `ws-git` setting is
required. Before enabling it on an existing store, check for these paths.

- A nonempty `shared/NAME/ABOUT.md` offers **the entire directory**, including
  hidden files, to other sessions in this Studio. Keep private files outside it.
- Python can import from `shared/` and `vendor/`. Studio reserves `vendor/` and
  `ws-libs.toml` for installs and `ws-services.toml` for bindings. Move
  unrelated files first.

For example, give one session a `shared/slots/ABOUT.md` explaining a calendar
helper and a `shared/slots/__init__.py` that defines `normalize`. Once committed,
another session can inspect and install it from the terminal.

```sh
ws-commons search calendar
cat /commons/slots/ABOUT.md
cat /commons/slots/__init__.py
ws-lib install slots
```

Both sessions can now use `from slots import normalize`. Inspect shared code
before running it. It runs with the caller's permissions. The author can
check `ws-lib consumers slots` for sessions that pinned the package. When
the source changes, the consumer gets a notice on its next turn. This
starts no model work. The copy stays pinned until `ws-lib update slots`.

The read-only catalog covers top-level sessions in this store, including
user forks. Delegates can read it. Their contributions become visible
through a parent after a merge. A view refreshes on the next turn, and
each workspace schedule gets its own view. Enabling Commons grants
neither direct messaging nor a database handle.

Services share live app behavior. A committed `shared/NAME/service.toml`
lists the public routes under `[service]` in `routes`. **All visible peers
can bind the listed routes, including writes.** Inspect `ws-commons info
NAME` and bind with `ws-service use NAME`. Use the local alias in Python,
for example `from host import services` and
`services.get("calendar", "/api/events")`. A service can call its own
dependencies. Inspect direct dependencies with `ws-service ls` and
`ws-service consumers NAME`. Published links do not inherit these bindings.
See [testing apps](apps.md#test-environments) before exercising a write.

Once sessions share a service or an installed library, each one gets a
**connections** tab listing what it uses and what uses it. Service routes
that can write, meaning any method but `GET`, are marked. The × in the
session list names the sessions that rely on one before you confirm the
delete. Both read committed `ws-services.toml` and `ws-libs.toml` files, so
they work with Commons off too, and they say so when a file can't be read.
A provider deleted while something used it stays in the tab, marked
"session deleted". A library copied by hand with `ws-git` never appears.

Browser libraries use `shared/NAME/dist/index.js`. Include
`<script src="_libs/imports.js"></script>` before any module or JSX loader
in `app/index.html`. Both the author and an installing peer import from
`"NAME"`. Only peers run `ws-lib install NAME`. For a typed component,
write `shared/NAME/src/index.tsx` and run `ws-lib build NAME` after editing.
Studio uses its local Sucrase bundle. No npm install is needed.

Treat the dist directories of browser libraries under both `shared/` and
`vendor/` as public. Publishing includes browser exports even for unused
libraries and local libraries without an ABOUT file. The preview and
publication expose these under `_libs/`. Source trees, descriptions and
pins stay out of that URL space. Keep private data elsewhere. Keep
Commons enabled when serving publications that depend on these URLs.

See [Nontainer's Commons guide](https://github.com/ashenfad/nontainer/blob/v0.29.0/docs/commons.md)
for package versions, duplicate names and update checks.

## The web

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_WEB` | on when `OPENROUTER_API_KEY` is set | gives agent sessions the `web` host object; `0`, `false`, `no` or `off` withholds it |

`web` lets the agent's Python search and read the web through
OpenRouter, on the operator's key:

- `web.search(query, deep=False)` answers from a Perplexity search
  (`perplexity/sonar`, or `perplexity/sonar-pro-search` with `deep=True`)
  and lists the numbered sources. A list of queries runs concurrently.
- `web.fetch(url, question)` reads one page and answers a question from
  it. A small model (`google/gemini-3.5-flash-lite`) reads the page
  through OpenRouter's `web_fetch` tool, which extracts its main content
  with Parallel. It returns an extract, never the page itself: OpenRouter
  hands fetched content only to a model, and a model asked to relay a page
  verbatim abridges it. The fetch happens at OpenRouter, so it cannot
  reach this machine or its network. A list of URLs is read concurrently,
  with one question for every page or one per page.

Only agent sessions get it. A published app serves anyone holding its
link, so its snapshot is built without `web`, and app code in the
session's own preview should not call it either. A session with `web`
also gets a 180-second Python timeout in place of 30, because time spent
waiting on a host call counts against it and a deep search alone takes
20–40 seconds. Measured costs: about half a cent for a search, 3–4 cents
for a deep one, and a tenth of a cent for a fetch.

## Media

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_MEDIA` | on when `OPENROUTER_API_KEY` is set | gives agent sessions the `media` host object; `0`, `false`, `no` or `off` withholds it |

`media` lets the agent's Python make images, speech and music through
OpenRouter, on the operator's key, and writes each file into the
session's workspace:

- `media.image(prompt, path, transparent=False, aspect="1:1",
  quality="low", references=None)` writes a PNG from
  `openai/gpt-image-2.5-sunburst`. `transparent=True` asks for a real
  alpha channel, which on OpenRouter only OpenAI's image models give:
  Gemini's and `gpt-image-2` take no transparent background.
  `references` are workspace images to work from. Measured: about 11s
  and $0.006 at low quality.
- `media.speech(text, path, voice="Kore", style=None)` writes a WAV
  from `google/gemini-3.8-flash-tts` and returns its length in seconds.
  Gemini 3.8 reads `text` as a verbatim transcript, so a direction
  written into it (`[whispers]`, "Say warmly:") is spoken. `style` is
  sent as Gemini's `speech_metadata.style`, through OpenRouter's
  provider options for Google AI Studio, and sets the delivery
  ("whispering, conspiratorial"). Momentary sounds go inline in angle
  brackets (`<laugh>`, `<sigh>`, `<short pause>`) and are performed, not
  read. Speech is requested as raw PCM and wrapped as 24kHz mono WAV,
  about 48KB a second.
- `media.music(prompt, path, length="clip")` writes an MP3 from Lyria 3:
  `google/lyria-3-clip-preview` for a clip of about 30s ($0.04, about
  10s), or `google/lyria-3-pro-preview` for `length="song"`, whose length
  follows the prompt only roughly ($0.08, about 25s). It returns the
  length in seconds, read from the MP3's frames, and a vocal track's
  lyrics line by line: timed for a clip, untimed (`"at": None`) for a
  song, as Lyria gives them. Lyria answers only streamed,
  as 44.1kHz stereo MP3, and only when asked for audio before text; an
  answer without music is reported as an error rather than written.

All three take a list of dicts of their arguments to make several at once.
Relative paths are taken from `/workspace`, not the agent's cwd, and
nothing is written outside it. Only agent sessions get `media`, for the
same reason as `web`, and each session's is bound to its own workspace.
The file is written when the call returns; under dud the running call
cannot read it back, but the next call can.

## Voice calls

| name | default | what it does |
|---|---|---|
| `OPENAI_API_KEY` | unset | calls on GPT-Live, besides the `openai` provider |
| `PHONIC_API_KEY` | unset | calls on Phonic |

A call is the person talking with a voice assistant about a session
while they watch it work. The phone in the top bar calls about the
session in view, and ▾ beside it picks the service (one the server has
no key for can't be picked) and the voice, remembered in the browser.
The voice passes what you ask to the agent, as a message that starts
with `[via: voice call]`, tells you how the work goes, and tells you the
agent's answer. The chat shows such a message as what you said, under
"By voice", with the voice's side of the call folded away beside it.

Above the call's session, its pane shows a mark that moves with the
call's audio, what each side said as captions, your microphone, and Hang
up; after the call, why it ended, Call again and Close. Looking at
another session holds the call: your microphone is muted, the voice can
still tell you news, and a chip in the top bar stands in for the pane,
with Back to the call's session and "Move here", which moves the call to
the session in view. A call on hold ends after 15 quiet minutes. Editing an
earlier message, or restoring a publish, in the call's session starts
the call over with a fresh recap, since what the voice heard no longer
holds. The audio and the voice's side of the call
stay in the page; the server spends the services' keys for it, so no key
reaches the page: a GPT-Live call starts through the server
(`POST /api/calls/live`), and a Phonic call opens on a short-lived token
the server mints (`POST /api/calls/phonic/token`). Each starts at most six
calls a minute.

While a call is on a session, its agent is told so at the start of each
turn and given a `say` tool: a sentence or two for the voice to tell the
person, which lands on the session's feed as a `say` event. A turn
running when the call starts picks it up at the next one. With either
key set, every session's agent is told how a message that came by voice
reads, since a call's first hand-off can reach a turn that began before
the call did; so is any session whose conversation holds one. A call is a
lease the page renews: a page closed mid-call ends it a minute later.
Nothing about a call is kept; what lasts is what the conversation holds,
the hand-offs (messages that start with `[via: voice call]`) and the
agent's `say` calls.

## History

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_HISTORY_DAYS` | `7` | days of what sessions held that are kept; `0` keeps all of it |

Once a day, and ten minutes after it starts, the studio drops the files and
conversation of commits older than this. It can't be undone. Messages from
before then can no longer be edited. Every session as it is now stays at any
age, and so do published versions and the sessions as they were when they
were published, and versions an agent tagged with `ws-git tag`.

The store's file stops growing but doesn't shrink. Once the first commit has
gone, nontainer before 0.37 can't open the store. A value that isn't a number
of days stops the studio from starting.

## Delegation caps

| name | default | what it does |
|---|---|---|
| `NONTAINER_STUDIO_DELEGATE_TTL` | `24` | hours a delegate's branch is kept after it was last asked, resumed or pinned or its last run ended, and a held or lost call's scratch session after it ended; `0` turns the sweep off |
| `NONTAINER_STUDIO_DELEGATE_DEPTH` | `2` | how deep delegation may nest, in hops from the session a human started; `0` turns the cap off |
| `NONTAINER_STUDIO_DELEGATE_TOOL_CALLS` | `60` | tool calls one delegate turn may spend; `0` turns the cap off |
| `NONTAINER_STUDIO_DELEGATE_WAKES` | `32` | Automatic turns before the next human message and rolling daily limit for scheduled turns, excluding independently budgeted schedules. Set to `0` to disable waking. |

All four fall back to their defaults on an unparseable value rather than
raising, and all four are clamped at zero.

**`Registry(delegate_turns=...)` is not an environment knob.** The turn
budget a delegate spends before its answer resolves as `capped` is a
constructor argument, three by default, and `main()` does not pass one —
so a plain `nontainer-studio` run always uses three. Changing it means
building the `Registry` yourself.

What each cap means for the agent is in [Delegation](delegation.md).
