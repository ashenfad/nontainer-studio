# Delegation

An agent can hand a task to a fork of itself and collect the answer a
turn or two later. Everything here is wired and tested; the knob is what
hands the agent the tool.

## The knob

`NONTAINER_STUDIO_SESSIONS` is **off by default for now**, while the
app-building path is polished. On, it registers the `sessions` tool and
turns the `ws-git` verb on with it, since that verb is how a delegate's
work comes back and nothing else is. Off, the tool is not registered and
the primer says nothing about delegating or about published apps — but
the session's helper is still built, so the retention sweep, the
drill-down routes and the delegates listing all keep working and simply
find nothing new. See [Configuration](configuration.md).

## The `sessions` tool

One tool with an action argument:

```
sessions ask        task=... [name=] [paths=] [inherit=] [wait=]
                    [fork_from="<session@commit or tag>"] [resume="<name>"]
sessions list       your jobs: name, status, what you asked for
sessions result     name=... — the answer, once the job is done
sessions cancel     name=...
sessions keep       name=...
sessions published  the human's apps: title, current version, origin tag
```

`published` is the studio's own action — it reads the app registry, which
is the studio's half of publishing and nothing nontainer holds. Every
other action is dispatched by nontainer unchanged, with the arguments the
model sent. Refusals come back as text rather than as exceptions: "no job
named x" is something a model can act on where a traceback is not.

`ask` returns at once with the child's name; `wait=true` blocks instead,
for when the next step needs the answer. A message from the person ends
that wait early and leaves the delegate working: its answer then arrives
as a note, as a detached one's does. `paths` narrows what the delegate
SEES without narrowing its branch — it still holds everything and may
write anywhere. `inherit="fresh"` (the default) gives it a fresh
conversation over those files; `"full"` continues the one at the fork
point. `resume=<name>` gives a new task to a delegate you already have,
conversation kept. One still working reads it at its next tool call's
result, and its answer covers both; one that has answered starts a new
run on it. An answer the parent had not read when the resume came is
folded into the next one, and kept if that run is cancelled, so it is
never lost.

A delegate is a fork with an agent on it. `ask` forks the session under a
name scoped to it (`analyst.sleepy-otter`), and the studio assembles that
branch the way it assembles any session — same model, same tools, same
python config, and the same app db, because a delegate works against the
store its parent is looking at, the way a real subagent does. Then it
runs the task as that session's turn, exactly as a human's turn runs. The
task arrives with a provenance header saying whose delegation it is, so
the mechanism is explicit rather than felt as an instruction from the
human principal.

## Nothing comes back on its own

The delegate's files are on its own branch, and the parent takes them
itself, in the terminal:

```sh
ws-git diff <name>                  # read what it did
ws-git merge <name>                 # take all of it
ws-git checkout <name> -- <paths>   # take some
ws-git worktree add <dir> <name>    # check its tree out under a directory
```

Everything a delegate writes is its answer, so it never needs `ws-git`
to hand its work over. A delegate that never touches `ws-git` answers at
its branch head, since every write is already there. One that does
commit is making checkpoints: whatever it writes after its last commit
is committed for it when it answers, under a message saying the
delegation mechanism made the commit, and the answer names that commit
(nontainer 0.8.6). The exception is a delegate that answers with a
merge of its own unresolved: its work is reported as left uncommitted
and `ws-git merge` refuses it, so conflict markers never arrive
unannounced.

test_app returns its screenshots and the app runtime keeps its handler
logs out of the workspace, so a delegate can check its scene with
test_app after committing and still merge cleanly. Older work's
`app/logs` and `app/screenshots` are never part of it either: they stay
on the delegate's branch, out of `ws-git diff <name>` and the answer's
list of changed paths, and a merge keeps the parent's own copies.

Without the verb, delegation is the degraded half of itself — the
delegate's answer is all that ever comes back, and the honest thing to
ask it for is findings rather than edits. That is why the `sessions` knob
turns `ws-git` on.

## How an answer arrives

Delivery is pull; the notification is the studio's. nontainer holds the
answer until something collects it, and the studio shows a count on the
parent's rail row.

Collection happens at two moments. **Mid-turn**, an answer that lands
while the parent is working rides out appended to its next tool result,
through the same inbox a human's queued message uses (nontainer 0.7.8).
**Between turns**, anything still uncollected is injected at the start of
the parent's next turn — ahead of the human's message in what the model
is sent, because it arrived first and the message is the instruction.
Either way the transcript gets the same `delegate` event, so the rail's
waiting count and the delivery record read one fact rather than two.

## Waking the parent

An answer does not wait for the human to say something. When one lands
and the parent is idle, it starts the parent's next turn itself, so the
parent can merge what is done and ask again for what failed while other
delegates are still working. The agent is told as much: after `sessions
ask` it keeps working or ends its turn saying what it is waiting for,
and never polls.

- **No polling.** nontainer calls the session helper's `on_answer` the
  moment an answer is recorded (nontainer 0.8.4), and an idle parent is
  woken then. A parent in a turn is passed over, and picks the answer
  up on its own: with its next tool result, or, for an answer that
  landed after its last tool call, on the chain that runs the human's
  queued messages, which goes straight on into a woken turn. The turn
  looks once more after it lets go of the session, for an answer that
  arrived in the moment between. A parent held for a moment by a
  publish, a restore or a fork is looked at again until it is free,
  since those look for no answers when they let go.
- **A woken turn opens with a `wake` event,** not a `user` one: it is no
  message of the human's and no edit anchor. The model is sent the
  answers and a short note from the mechanism saying nobody spoke.
  Answers that land together start one turn.
- **A stopped or errored turn turns waking off** until the human sends a
  message. A turn they stopped stays stopped.
- **A call that came back early wakes the session the same way.** Its
  report (see [design](design.md#words-for-an-agent-that-is-already-working))
  starts a turn that opens with a `wake` event, the model is told the
  reports are about work it left running, and it spends the same budget.
- **The budget is `NONTAINER_STUDIO_DELEGATE_WAKES`,** 10 by default:
  how many turns answers and reports may start before the human speaks again. A
  woken turn can delegate again, and that answer wakes it again with
  nobody in the loop, so this bounds it. Every message the human sends
  refills it. When it runs out, the transcript says so once, and the
  answers wait for the human's next message, as they do with `0`.
- **A delegate is woken by its runner, not the server.** A reply it
  gives while delegates of its own are still out is it waiting, not its
  answer: the runner waits for their answers (nontainer's
  `until_settled`), runs a woken turn with them, and returns the reply
  it gives then. A message left in the delegate's queue after its last
  tool call is read the same way. Those turns spend the delegate's own
  wake budget. If that runs out, the answer says which of its delegates
  it never read.

The text says whose answer it is and that this is the delegation
mechanism rather than the person at the keyboard: an answer is evidence
to weigh, not an instruction from a principal. A delegate's conversation
never comes back — its reply is the summary.

## What a restart leaves behind

A session's delegate jobs are kept in its ledger in the store, beside
its branch and outside it (nontainer's `store.ledger`), so a restart
leaves each delegate where it was. An answer nobody had collected is
delivered on the parent's next turn, `resume` continues the delegate,
and a keep still holds. A delegate's own session closes when it answers
and its jobs are kept the same way, so it can resume a delegate of its
own when it is asked again.

A run the shutdown stopped (see below) reads `cancelled`, and a
cancelled job delivers nothing. So the parent's next turn carries a note
for it, once per stopped run, saying the task is outstanding and that
`sessions ask` with `resume` carries it on. A run that was carrying an
answer the parent had not read is the exception: the job keeps that
answer, and the next turn delivers it instead of the note, since it
says the run after it was cancelled. A run the studio was killed
in the middle of, with no shutdown to stop it, holds its job for a few
minutes and then reads cut off (nontainer's `orphaned`), with an answer
saying it stopped without answering.

A delegate asked before the studio kept these ledgers has no job after a
restart: the record of who forked whom and the branch are there, and the
answer is gone. The parent's next turn carries one note per such
delegate — into the transcript and into what the model is sent — saying
the task is outstanding, that `ws-git diff` / `merge` / `checkout` still
reach the branch, and that asking again is `sessions ask` rather than
`resume`. Delivery is a fact of the transcript like every other, so a
rewind past either note brings it back and a second restart does not
repeat it.

An edit that rewinds to a message from before a delegate was asked for
unsays the delegate along with the turns after that message. Its answer
is never delivered, a running one is cancelled so its answer is dropped
when it lands, and it leaves the strip, the rail and the waiting count.
Its branch stays and ages out like any other. Asking it again by name
(`resume`) brings it back into the conversation. A rewind to after the
ask but before the answer is the other case: the ask still stands, so
the next turn delivers the answer again.

Shutting the studio down does not wait for a delegate. Each delegate runs
as a task on the server's own loop, where a human's turns run, and
closing cancels every run in flight before it waits for them. A stopped
turn is kept like any other cut turn — the child's memory keeps what it
did, and its transcript says the studio shut down — and the job ends
cancelled. A delegate asked as the studio is shutting down answers
`failed` at once rather than start a turn.

## Budget and caps

Budget is turns: three by default, and a delegate that stops without a
reply spends the rest being asked to finish before its answer resolves as
`capped`. That number is `Registry(delegate_turns=...)`, a constructor
argument rather than an environment variable, and `main()` never passes
one.

Each of those turns is a tool loop with nobody watching it and no stop
button over it, so a delegate's agent also carries a per-turn tool-call
cap: `NONTAINER_STUDIO_DELEGATE_TOOL_CALLS`, 60 by default, `0` off. Past
it the calls are refused with a tool result saying so and the turn
carries on to its reply. A human's session carries no such cap.

**Delegation does not nest forever.** A delegate is a full agent on the
parent's model, with up to four delegates of its own running at once,
so nesting multiplies rather than adds. `NONTAINER_STUDIO_DELEGATE_DEPTH` counts
hops from the session a human started: 2 by default, so that session
delegates and its delegates delegate, and the generation after them reads
a refusal on `sessions ask` telling it to do the task itself and answer
with what it found. The refusal is written before the fork, since the
fork is the expensive half. The other actions stay, and only the session
the cap binds is told about it. `0` turns the cap off.

## Retention

A delegate's branch is not forever. Retention is an idle TTL: one nobody
has dealt with for `NONTAINER_STUDIO_DELEGATE_TTL` hours (24 by default)
has its branch deleted and its answer dropped, so a week of delegating
does not leave a week of branches.

Reading an answer counts as dealing with it, and so does `sessions keep`,
which exempts a delegate for good. The agent is told both, and the rail's
⑂ badge opens the same list for the human, with a `keep` toggle per
delegate and an age beside it.

The sweep runs when the studio starts and hourly after that. nontainer
supplies it and schedules nothing on purpose: a sweep on the way past an
`ask` would make one delegate's retention depend on how often another is
asked for. The studio decides what to spare (a keep, a delegate open in
the studio, one whose own delegates are kept or open) and each parent's
ledger carries the sweep out, a closed session's included, so its job
reads swept rather than holding an answer about a branch that is gone. A
`keep` is the job's flag in that ledger, set by the agent's `sessions
keep` and the human's toggle alike, so whichever came last stands. A
delegate no ledger holds, asked before the studio kept them, is swept
off the studio's own record of who forked whom. `0` turns the whole
thing off.

A swept delegate's name is refused rather than opened: the record still
says whose delegate it was, so opening it fresh would hand back a blank
session wearing the name of work that is gone. The rail shows that status
as `swept`.

## Starting from a published app

Publishing names the session commit a version came from with a store tag,
`<token>/<version>/origin`, which outlives the session the way the app
does. `sessions published` lists what the human has published with those
tags, and a store tag is a ref wherever `ws-git` takes one:

```sh
ws-git worktree add old <tag>          # the whole origin tree, read-only
ws-git checkout <tag> -- app/          # take files out of it
ws-git diff <tag>                      # compare it with here
```

The origin is the SESSION, where a version is `app/` alone — so the
notes, the uploads and the data beside the app come with it. `sessions
ask` with `fork_from=<tag>` and `inherit="full"` goes further and puts
the task to a clone of the agent that built it, carrying its memory as of
the publish; `fresh` gives that agent's files and no conversation. So
"another one like that" starts from the app rather than from a blank
page. An app whose current version carries no origin tag says so in the
listing: there is nothing to mount, take from or fork there.

Reading a tag needs `ws-git`, so the skill that teaches this workflow is
seeded only into sessions that have the verb.

## Watching delegates work

A parent waiting on its delegates has ended its turn, so nothing about
its own transcript says it is not done. Three things do:

- **The strip above the composer.** One card per delegate that is out,
  from the moment it is asked for until its answer has reached the
  parent: its name, how long it has been at it, and under them the last
  thing it did ("Ran Python …", "thinking"), or that it answered, failed
  or ran out of turns. The cards share a grid of equal columns, so they
  stay put as their steps change, and a line above counts them ("3
  delegates working · 1 answered · 1 failed"). A card opens the delegate's own
  transcript, which streams live. The strip refreshes when the parent asks, when an
  answer arrives, and every two seconds only while one is running.
- **The rail.** A session whose delegates are running shows a pulsing
  ⑂ count, whatever its own dot says.
- **The work lines.** A `sessions` call reads as what it did: "Asked
  intro: Scene 1 …", grouped as "Asked 3 delegates".

## A delegate is readable, not drivable

Delegates stay out of the rail — they are forked by a tool call, not by a
human — and are deleted with the session that asked. Which sessions those
are is recorded when the studio opens one, never read off the name:
`analyst.sleepy-otter` says who asked, and an `analyst.notes` you made
yourself is an ordinary session that nothing hides or deletes.

Clicking one in the ⑂ listing opens its transcript in the ordinary chat
view. The parent's title sits in a breadcrumb above it, a bar stands
where the composer would be saying what the session is (status, whose
delegate, `keep`), and any delegate it forked in turn is listed under
that bar — so the drill-down nests as deep as the delegation did.

Every verb that would drive a session — chat, edit, restore, model,
title, upload, publish — refuses a delegate with a 409, because the
parent agent writes its prompts, judges its branch and integrates it.
Reads are allowed: a human looking at what a delegate built needs to see
the diff, and a diff commits nothing. An app is addressed by token rather
than by session, so taking one down or moving its pointer is app
management either way. Forking one is still how you take its work as a
session of your own.
