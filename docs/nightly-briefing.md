# Nightly briefing experiment

[The executable comparison](../tests/test_nightly_briefing.py) publishes a
headless app, deletes its authoring session and discovers a daily 02:00 UTC
schedule. A test host dispatches a single nominal occurrence to the private
`_brief` POST on a frozen worker. Public POSTs get 404. This experiment
changes no Studio defaults, routes, clock or model settings.

The handler uses Studio's `JobDb` to read yesterday's titles in ID order.
The nominal due date determines yesterday, even on a late run. The worker
only gets `briefing.summarize` when the host opts into unattended model use.
Discovery has neither grant. A day key prevents duplicate rows and a replay
skips the model. Two independent concurrent fires could both spend before
either commits. The clock's admission rules are outside this test.

## What each loop needs

| Concern | agex 0.18.0 | Agno 3.3.3 |
| --- | --- | --- |
| Execution | `@agent.task` with `arun` and no world opens a fresh in-memory scratch store. | A fresh `Agent.arun` takes JSON, with no database, tools or telemetry. |
| Grants | A test provider adapter strips tool specs and scratch instructions before calling `ScriptedProvider`. | A `DummyModel` subclass checks that Agno offers no tools. |
| Validation | The task checks `list[str]` and returns `dict[str, str]`. The host validates the returned object. | The host validates the model's raw JSON directly. |
| Cancellation | Cancelling the awaiting task reaches the blocked provider and winds down the scratch run. | Cancelling the awaiting task reaches the blocked model invocation. |
| Usage | Read input and output counts on the provider reply. The task's usage event only reports input and cache reads. | Read both counts from the run metrics before parsing the reply. |

General agex scratch tasks can use workspace tools. For this comparison
the adapter sends the full validated list because agex can abbreviate the
input preview. The model sees only the instructions and data. The adapter
itself issues one fixed `run_python` call to JSON-decode the quoted reply and
call `task.success`. It never forwards model tool calls. The scratch code
checks that neither app grant is present. This constraint belongs to the
adapter and would need to be preserved with a live provider.

Both paths reject more than 20 titles, non-string titles and titles outside
1–120 characters. Reading up to 21 detects overflow. A valid response has
only a nonblank `summary` of at most 240 characters after trimming. Invalid
input stops before the model. A bad response fails the POST before storage
and retains the usage receipt.

## Limits and decision

A host-side guard admits one helper invocation per fire. Its monotonic
deadline starts before dispatch. The process worker has a hard request
deadline too, since killing a worker alone cannot interrupt a host call.
Tests check refusal before startup, cancel an in-flight provider and advance
the helper's timer after the provider starts. These are cooperative fakes.
A blocking provider would also need its own transport timeout.

The fixtures report 25 input and 6 output tokens. At fictional rates of 1
and 3 microdollars per token the receipt is 43 microdollars, including on
invalid replies. A skipped call costs zero. A cancellation with no receipt
has unknown cost. These figures test accounting only.

Keep the day key, validation, opt-in, time budget and receipt with the host
and app. For this single JSON reply Agno needs less adaptation. agex adds
typed scratch execution but needs a provider adapter to withhold tools.
This example gives little reason to add a general task API to Studio or
nontainer.

## Repeat offline

Run from the repository root with Studio dependencies and nontainer 0.24.0
installed. Both commands use scripted replies and require no keys.

```sh
# Development environment with both loops
python -m pytest -q tests/test_nightly_briefing.py

# Base Studio environment without agex or pytest
python -m unittest discover -s tests -p test_nightly_briefing.py
```

The first run passed 16 cases. The second passed eight Agno cases and
skipped the eight agex cases. The logs include expected handler errors
for the refusal and interruption tests.
