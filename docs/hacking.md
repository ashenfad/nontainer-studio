# Hacking

## Working with a local nontainer checkout

Sync first, then override the SDK with your local checkout.

```sh
uv sync --extra dev --extra dud
uv pip install --no-deps -e ../nontainer
uv run --no-sync pytest
```

## Workspace schedules

The **schedules** tab beside **files** shows the session's committed
schedules and offers Pause, Resume, and Run now. Hold and failure reasons
appear on the row. Expand it to see the command, definition file, and
last result. Studio runs the clock as long as the server is
up. Scheduled notes open a turn through Studio's existing wake budget.
Studio releases workspaces opened by the clock after the scheduled work
and any resulting turns settle. Opening a session in the UI keeps it
resident.

If a scheduled wake turn fails, Studio returns its opening notes to the
inbox and retries the turn after one minute, then after five minutes if
needed. A third failure leaves the notes for the next human message.
The scheduled command has its own run history and each retry spends a
wake from the existing budget.

## The frontend dev loop

Svelte 5 + Vite in `frontend/`, built into `nontainer_studio/static/` and
committed, so users never need node:

```sh
uv run nontainer-studio            # backend on :8321
cd frontend && npm install
npm run dev                        # hot reload on :5173, API proxied
npm run build                      # refresh the committed bundle
```

## The architecture map

The UI keeps a **runtime per session**
(`frontend/src/lib/runtime.svelte.js`), each following its own SSE cursor
into the server's per-session event log. The shell is a projection of the
foreground runtime — that is what makes background turns and instant
session switching work.

The server-side halves:

| module | what it holds |
|---|---|
| `nontainer_studio/server.py` | the Starlette routes, CORS for apps, snapshot holding, the a2ui projection |
| `nontainer_studio/turns.py` | how a turn runs: the agno-stream → event mapping, the chain of turns, resuming, keeping a cut run, waking on delegates' answers |
| `nontainer_studio/sessions.py` | the registry's core: session open/fork/delete, synchronized rewind, the agent build; the rest of `Registry` is mixed in from the modules below |
| `nontainer_studio/session.py` | `Session`, `Db`, the durable transcript and what it says was delivered |
| `nontainer_studio/manifest.py` | `ManifestMixin`: the manifest and the app db handles |
| `nontainer_studio/publishing.py` | `PublishingMixin`: apps and versions, serving, what changed, migrations |
| `nontainer_studio/delegates.py` | `StudioRunner`, the loop that drives a forked session to an answer, and `DelegationMixin`, the registry's record of delegates |
| `nontainer_studio/titles.py` | `TitlesMixin`: session titles |
| `nontainer_studio/skills.py` | `SkillsMixin`: the starter skills, resolved per session kind and mounted read-only |
| `nontainer_studio/config.py` | what the environment decides: store, executor, apps config, settings, agent-only host objects |
| `nontainer_studio/prompts.py` | what the agent is told: the primer, frontend notes, tool and host-object text |
| `nontainer_studio/web.py`, `media.py` | the `web` and `media` host objects |
| `nontainer_studio/summaries.py` | the stateless second pass that names a session and describes an app |
| `nontainer_studio/calls.py` | voice calls' server half: the call that is on, the `say` tool, the recap, and the routes that spend the services' keys |
| `nontainer_studio/providers.py` | which model backends are available, model specs, thinking and context settings |
| `nontainer_studio/dummy.py` | the scripted model the tests (and you) can drive by hand |

## HTTP routes

`{name}` is a session slug and `{token}` a publication token. Verbs
marked **human** answer 409 for a delegate: the parent agent writes its
prompts and judges its branch, so a human turn landing in the middle
would rewrite a transcript the parent is still reading. Reading verbs,
`fork` and `delete` are untouched.

| path | method | what |
|---|---|---|
| `/` | GET | the built frontend's `index.html` |
| `/api/models` | GET | providers whose key and SDK are present, with their curated model picks |
| `/api/sessions` | GET | every session the rail shows |
| `/api/sessions` | POST | create-or-return. With no `name`, mint one — identity is always a slug nobody typed |
| `/api/sessions/{name}` | GET | what one name IS; `delegate` names the parent, or is null |
| `/api/sessions/{name}` | DELETE | delete the session and everything it owns; 409 while a turn runs |
| `/api/sessions/{name}/model` | POST | **human** — switch this session's model; memory carries over. 409 while a turn runs |
| `/api/sessions/{name}/title` | POST | **human** — the human's rename; a blank title clears the override |
| `/api/sessions/{name}/chat` | POST | **human** — send a message. With a turn running it is queued instead: 202, with the note's id |
| `/api/sessions/{name}/queue/{id}` | DELETE | **human** — withdraw a queued message, while it is still pending; 404 once delivered |
| `/api/sessions/{name}/edit` | POST | **human** — rewind files, memory and transcript to before a turn, then run the edited message |
| `/api/sessions/{name}/cancel` | POST | stop the running turn gracefully; the run persists with its partial work |
| `/api/sessions/{name}/events` | GET | the transcript feed: SSE replaying from `?since=N` then following live, or `?wait=0` for a JSON snapshot |
| `/api/sessions/{name}/a2ui` | GET | the same feed projected into A2UI v0.9 (see [What owns what](design.md)) |
| `/api/sessions/{name}/upload` | POST | **human** — write `?name=` into `uploads/`, committed as an `upload`; 413 past 50 MB |
| `/api/sessions/{name}/files` | GET | every file in the workspace, walked |
| `/api/sessions/{name}/file` | GET | one file's raw bytes by `?path=`, with a guessed media type |
| `/api/sessions/{name}/app` | GET | the preview pane's probe: does this session have an `app/` tree |
| `/api/sessions/{name}/publish` | POST | **human** — publish a new version of the session's app, starting it if this is the first |
| `/api/sessions/{name}/apps` | GET | this session's apps, each with how far its files have moved since the app's newest version |
| `/api/sessions/{name}/apps/{token}/changes/file` | GET | one app file's two sides: `?path=` as `?since=` holds it, and as the session holds it now |
| `/api/sessions/{name}/restore` | POST | **human** — rewind to one of this session's own publishes; no new turn is started |
| `/api/sessions/{name}/fork` | POST | branch into a new session; `{"conversation": "fresh"}` drops the memory and transcript |
| `/api/sessions/{name}/dependencies` | GET | what this session `uses` from others and what it is `used_by`, each as `{items, complete}`; a provider that is gone is `deleted`; never opens a session |
| `/api/sessions/{name}/delegates` | GET | what this session delegated and what became of each — the listing behind the rail's ⑂ badge |
| `/api/sessions/{name}/delegates/{child}/pin` | POST | pin a delegate's branch against the retention sweep; `{"pinned": false}` unpins |
| `/api/apps` | GET | every published app |
| `/api/apps/{token}/current` | POST | repoint an app's URL at one of its versions |
| `/api/apps/{token}/description` | POST | the human's own words for an app; blank clears them |
| `/api/apps/{token}/versions/{version}/branch` | POST | fork the origin session and rewind the child to this version's commit; 404 when the origin session is gone |
| `/api/apps/{token}/versions/{version}` | DELETE | delete one version |
| `/api/apps/{token}` | DELETE | unpublish: the versions, the database and the link stop working |
| `/api/calls` | GET | the voice-call services and whether the server has each one's key, and the call that is on |
| `/api/calls/live` | POST | start a GPT-Live session on the page's WebRTC offer (`{session, sdp}`), on the server's `OPENAI_API_KEY`; OpenAI's answer as it gave it |
| `/api/calls/phonic/token` | POST | a Phonic session token, minted on the server's `PHONIC_API_KEY` |
| `/api/sessions/{name}/call` | POST | **human** — start a call about this session (`{voice, service}`), move the call here, or renew its lease |
| `/api/sessions/{name}/call` | DELETE | **human** — end the call about this session |
| `/api/sessions/{name}/recap` | POST | **human** — a few spoken sentences on where the session stands, for a call's voice; `{lines}` is the end of the last call |
| `/api/{path:path}` | any | the fallback: an app in the preview iframe using absolute URLs lands here and gets a CORS-readable teaching 404 |
| `/preview/{name}` and `/preview/{name}/{path:path}` | any | the session's live `app/` tree, dispatched through its handlers |
| `/apps/…` | any | published snapshots: read-only, concurrent, token-addressed, under the apps CSP |
| `/static/…` | GET | the built frontend's assets |

The call routes answer only the studio's own page (or a request from no
page at all): a page on another site, or an app in the preview's
sandboxed frame, gets 403, since two of them spend the services' keys.
The `Host` must name this machine (`127.0.0.1`, `localhost`, `::1` or a
`.localhost` name), which also turns away a page that pointed its own
name at it (DNS rebinding).

The app-side routes need no human-only rule: they are addressed by
publication token, and moving a pointer, taking an app down or deleting a
version reaches no session at all.

## The event log

One append-only log per session. The SSE feed replays it from a cursor
and then follows live, so every client — the shell, a reload, the a2ui
projection — reconstructs the same transcript from the same events. Every
event carries its sequence number as its cursor.

| type | fields | when |
|---|---|---|
| `user` | `text`, `head`, sometimes `from_queue` | a turn starts. `head` is the workspace commit BEFORE the turn — the undo anchor an `edit` checks out. `from_queue` names the queued messages this turn was started with |
| `interject` | `id`, `text` | a message you queued mid-turn has just been handed to the model. No `head`: the turn it landed in began before you said it, so it is not an edit anchor |
| `wake` | `head` | a turn starts that nobody spoke to start: delegates' answers or calls' reports woke the session. Like `user`, `head` is the commit before it |
| `report` | `id`, `label`, `text`, `images` | a call that came back early has ended and what it returned has been handed to the model. `label` names the mechanism (`ws-ps`), `images` counts the images it returned |
| `delegate` | `name`, `status`, `text` | a delegate's answer reached the model, or the note saying its run was stopped or lost |
| `text` | `delta` | a chunk of the agent's prose |
| `thinking` | `delta` | a chunk of reasoning, from native model thinking or agno's reasoning manager |
| `tool_start` | `name`, `args` | a tool call begins; `args` are shaped and shortened for display |
| `tool_end` | `name`, `result` | a tool call returns. A mid-run message is cut back out of the result first, so the tool box shows the tool's own output |
| `artifact` | `name`, `path`, `kind` | a `ui = {...}` value became a file; parsed from the raw tool result, so a long one does not truncate the note away |
| `compaction` | `turns`, `summary`, `tokens_before`, `tokens_after` | the agent's earlier turns were folded into one summary (`turns` of them, including any an earlier fold covered), mid-turn, before a model call. Sizes are in tokens and estimated |
| `notice` | `text` | turn stopped, model switched, upload written, a provider error the turn is resuming from |
| `usage` | `input_tokens`, `cached_tokens` | context telemetry, one per model call; the frontend keeps only the latest |
| `error` | `message` | the run errored and its resumes (`RESUME_BACKOFFS`) did not clear it, the run loop raised, or the studio shut down on a turn it could not wait out |
| `done` | `run_id`, `head` | the turn ended. `head` is the workspace at turn end — the commit ↔ conversation mapping a rewind needs |
| `title` | `title`, plus what was stored | the session was named or renamed |
| `publish` | `token`, `version`, `title`, `url`, `head`, `tree` | a version exists. Emitted only after the fact, since it is a durable landmark you can restore to |
| `truncate` | `to` | an edit or a restore cut the transcript. The log stays append-only; projections apply the cut |
| `say` | `text` | the agent called `say` while a voice call was on: words for the call's voice to tell the person, already made speakable |

## Tests

```sh
uv sync --extra dev
uv run playwright install chromium   # once, for the browser tests
uv run pytest -n auto   # a test per core; plain `uv run pytest` runs them one by one
```

No LLM key is needed anywhere in the suite.

- `test_server.py` drives the server plumbing — workspaces, forks,
  publish, restore, the queue — against a `FakeAgent` that
  stands in for the whole agent. Subclasses of it script the specific
  behaviour a test needs (a thinking agent, an artifact agent, one that
  hangs until a gate opens).
- `test_e2e.py` runs the whole stack in a real browser — uvicorn, SSE,
  the built frontend, agno's run loop, real tools — with only the model
  scripted. It needs the committed frontend build and the Chromium
  install above, and skips cleanly without either.
- `test_delegates.py`, `test_providers.py` and `test_summaries.py` cover
  the delegation loop, provider and spec handling, and the generated
  title and description.
- `test_calls.py` covers voice calls' server half: the call, what it
  changes for the agent, the recap, and the services' keys, with the
  services answered by a mock transport.

The dummy model reads its script out of the user message, so there is no
side channel between the test process and the server:

```
!think Hmm, let me consider this.
!tool file_write {"path": "/notes.md", "content": "hi"}
!fail provider overloaded
!text Here is your reply.
```

One model turn emits the `!tool` calls if there are any that have not run
yet — the real loop executes them and reinvokes — and otherwise emits the
`!text` reply, streamed in two deltas to exercise the streaming path. A
message with no directives echoes back.

`!fail` makes the reply call raise agno's `ModelProviderError` with the
rest of the line as its message, the way a provider failure reaches the
run. Each `!fail` line is spent on one call, in order, and the call after
the last one answers with `!text` — so the script above writes the file,
fails once, and answers when the turn resumes. The tests build the model
without the server's model-call retry, where one `!fail` ends the run;
under the server's own model, which retries a failed call twice, three
lines are what get past it.

That makes it useful interactively too: run the server with
`NONTAINER_STUDIO_MODEL=dummy` and type directives to puppet the agent
through the real stack.
