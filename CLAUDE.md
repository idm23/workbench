# Workbench

A personal tool for managing software projects on a home server. Lists projects,
shows a todo tree per project, and lets a task be worked on by hand, by Claude, or by a
model running on a GPU in the next room — with a written summary either way.

Runs on an always-on Ubuntu box, reachable only over Tailscale.

> **Status: early.** Users and their GitHub-backed projects exist, served by a FastAPI
> app installed with `./install.sh`, which then keeps itself up to date from `main`. The
> task tree is live: tasks nest, complete, and delete from a phone. A project can be
> cloned to the server, and `git/worktrees.py` can give a task its own worktree — though
> nothing calls it yet, because that is what runs are for. `runs` and `run_events` exist
> as tables with no reader. **The agent seam and the runner now exist**:
> `workbench/agents/` drives Claude behind a vendor-neutral interface, and
> `python -m workbench.runs.runner <id>` carries out a run end to end, writing every
> event to `run_events` as it happens. Runs start and stop from the task tree, each as its
> own systemd unit, and a run's page streams its output live and replays anything a
> sleeping phone missed. Every page shows how much of each rate-limit window is left.
> The installer now creates a dedicated `workbench` account, relocates the deployment to
> `/srv`, and finishes by saying what a person still has to do by hand —
> `python -m workbench.doctor` answers the same questions any time afterwards.
> **Agents now run on the real server.** The polkit grant, the per-run unit and the
> conversation path are all proven against the machine rather than a stub. What the first
> real use found was not any of those: it was the credential expiring on a clock nothing
> was watching, with every page still reporting a healthy login. See Deployment below.
> **There are now two backends and two kinds of machine.** `agents/local.py` drives a
> model served over a plain OpenAI-compatible endpoint, which is the first thing to test
> the swappability the seam was built for — it imports no SDK, so the rule that keeps
> Claude behind an adapter constrains it too. And `./install.sh --role=node` turns a
> second machine into a worker that serves that model, registers itself, and keeps itself
> updated. What running a real 7B first found was not the plumbing either: it was that a
> small model writes its tool calls as prose, claims to have finished things it never
> started, and reaches verdicts without reading anything. See Machines below.
> **A standing Claude session now runs on the head whether or not any task is.**
> `workbench-remote-control.service` keeps `claude --remote-control` up under its own
> named login, independent of the credential runs bill against — the baseline #66's
> on-demand spawning will sit on top of, not that feature itself.
> See `README.md` for what is actually live.

## How the code is laid out

Two rules, both held by CI:

- **No code file is longer than 600 lines**, tests and templates included. A file that gets
  there is split by topic into a package whose names say what is in it. Migrations are
  generated, so they are exempt.
- **Every public function has a docstring**, in numpy format. Tests, fixtures, test helpers
  and properties get one sentence.

The modules a process starts from keep their names, and each has a package beside it holding
its steps: `install_node.py` and `node/`, `deploy.py` and `rollout/`, `doctor.py` and
`health/`, `app.py` and `web/`. What every installer shares is in `setup/`.

## Reproducibility is a project goal

A fresh Ubuntu Server 26.04 machine, a `git clone`, and `./install.sh` must produce a
running service. Nothing else. **And the same clone with `--role=node` must produce a
node**, so the promise scales the way the hardware does: hand someone N machines, one
becomes the head and the other N-1 become nodes, from this repository and one command
each. If a step is needed, it belongs in that script rather than in a document — the bar
is that this repo could be handed to someone with a spare machine and work without a
conversation.

Three consequences that shaped real decisions:

- **Alembic from the start**, not `create_all()`. The alternative meant "delete the
  database when the schema changes", which is exactly the kind of undocumented manual
  step this rule exists to prevent.
- **Application data lives in `data/` inside the repo**, not `/var/lib/workbench`. An
  external path has to be created, permissioned, and remembered, and none of that
  survives a clone onto a new machine. It is gitignored, so pulling never touches it.
- **Updating is automated too, not just installing.** The same rule applied to the second
  install onward: "ssh in, pull, re-run the installer, remember to migrate" is a manual
  step, and a schema step that gets skipped is the one that corrupts something. A timer
  does it instead — see Deploying below.

The claim is kept honest by `scripts/test_fresh_install.py`, which provisions a clean
Ubuntu container, runs the install, drives the app over HTTP, and re-runs the install to
prove it repeats. A setup step that creeps outside `install.sh` makes that test fail.

Two things are deliberately *not* automated, and are decisions rather than oversights.
Both need a browser login against an account no script can know about:

- **Joining a Tailscale network** — *unless handed a key.* Every install takes
  `--tailscale-auth-key`, joins tagged `tag:workbench` with Tailscale SSH on, and never
  re-authenticates a machine already joined. Tagged is the part that matters: a device
  logged in as a person expires every 180 days and asks for a browser again, on every
  machine, which is a manual step on a clock nobody watches. Without a key, the doctor
  names the login exactly as before. `docs/nodes.md` has the one-time policy changes.
- **Signing the agent in.** Under a subscription the credential is an OAuth token minted
  by an interactive login, as the service account.

The rule they bend is narrower than it looks: a step may be un-automatable, but it may
not be *undiscoverable*. So `install.sh` finishes by running `python -m workbench.doctor`
and printing each outstanding step with the exact command. `scripts/test_fresh_install.py`
asserts the login step is named in that output, which is what keeps the promise from
quietly decaying — the failure it prevents is a machine that installs and deploys
perfectly and then fails every run at authentication with nothing anywhere saying why.
Which is exactly what happened here first time.

**The dedicated `workbench` account is no longer deferred.** It is created by the
installer, and the deployment is relocated to `/srv/<service name>` and chowned to it.
That location is forced rather than chosen: Ubuntu creates home directories mode 0750,
so a checkout under a person's home is one a separate account cannot even traverse.
Keeping the checkout *owned by* the service account is what lets
`setup.system.service_passwd()` and `rollout.commands.repo_owner()` stay as they are — both already
read the checkout's owner, so nothing needs a `getpwnam` in the render path and no
machine lacking the account goes red.

## Decisions already made

**Language: Python.** FastAPI + uvicorn, SQLite via SQLAlchemy, SSE for streaming agent
output to the browser. Ubuntu 26.04 enforces PEP 668, so everything installs into a venv
rather than system Python.

**The server has no Node, and keeping it that way is a constraint on backend choice**
rather than a consequence of one. A backend that needs a Node runtime on the box has to
justify it. The server's Python is 3.14, new enough that wheels are not guaranteed for
everything — worth checking in a throwaway venv before committing to any SDK.

**The agent backend is swappable, and the schema assumes so.** Claude is the first
implementation, not the interface. Nothing in the data model is named for a vendor, and
three things exist specifically to keep a later switch cheap:

- **`runs.backend` and `runs.model`** record what actually ran each attempt. This is the
  one column that genuinely cannot be backfilled — the moment a second backend exists,
  every earlier row is ambiguous without it. `projects.agent_backend` overrides the
  machine-wide `WORKBENCH_AGENT_BACKEND` default per project.
- **`runs.resume_token` is opaque.** It is never parsed, and it means nothing to a
  backend other than the one that issued it, which is why it is always read together
  with `runs.backend`. Named for what it does rather than after any SDK's "session".
- **`RunEventKind` is Workbench's vocabulary**, not a passthrough of whatever an SDK
  emits: `text`, `thinking`, `tool_use`, `tool_result`, `status`, `notice`. Backends
  translate into it. This is what keeps a run recorded a year ago readable after a
  switch, and stops two backends spelling the same thing two ways. It only grows when a
  *reader* needs a new distinction; anything else is a `notice`.

That adapter now exists. `workbench/agents/` is the seam: `protocol.py` defines what
Workbench asks for and accepts back, `registry.py` turns a backend name into an
implementation, and `agents/claude.py`, with its parts in `agents/claude_sdk/`, is the
only code in the repository permitted to import an agent SDK. It translates into `RunEventKind` and returns an opaque resume token,
so nothing above it can tell which vendor answered.

**A second backend now exists, which is the first evidence any of this works.**
`agents/local.py` drives a model served on this machine or this network through a plain
OpenAI-compatible `/chat/completions` — Ollama, `llama-server` and vLLM all speak it, so
which one is running is a URL rather than a code path. The telling detail is what it did
*not* need: no change to `test_seam.py`, because it imports `httpx` and no vendor SDK at
all. The seam constrains it exactly as it constrains the runner.

Four things it does differently, each forced rather than chosen:

- **There is no agent on the other end, only a model**, so Workbench supplies the tools
  (`agents/tools.py`, over `agents/toolset/`), drives the turn loop, and decides when the run is over. That is the
  real cost of the backend and also its one advantage: what the agent can do is a list in
  one file rather than a vendor's decision.
- **The plan phase is read-only by absence.** Claude gets that from the SDK's plan mode;
  here the tools that write are simply not in the list sent for a plan run, and `dispatch`
  refuses one by name even if the model invents it. There is nothing to bypass, which
  makes it the stronger of the two guarantees.
- **The transcript belongs to Workbench**, written under `data/sessions/` and named by the
  opaque resume token, because a local endpoint keeps no session to resume.
- **A run bills nothing**, so `total_cost_usd` stays null rather than becoming a zero. It
  spends a GPU and a wall clock; the rate-limit panel has nothing to say about it, which
  is the entire point of having it.

**What a real small model does, and what the loop had to grow to survive it.**
None of this came from design; all four came from the first runs against
`qwen2.5-coder:7b` on the node, and each one had already produced a *wrong result
that looked right* before it was fixed.

- **It writes tool calls as prose.** Ollama's parser only recognises Qwen's
  `<tool_call>` tags, so an untagged call arrives as message content — and a loop
  that reads "no tool calls" as "finished" records the JSON as the run's summary
  and reports success. The loop now recovers a call from text, keyed on the tool
  name actually existing in that phase so a summary containing JSON is still a
  summary.
- **It composes whole scripts before seeing a result.** Read, edit, commit,
  report, in one message — with the edit written against a file it had not read.
  So a batch stops at the first failure: everything queued behind one is
  reasoning from a result that never happened.
- **It reaches a verdict without looking.** The very first run reported
  `needs_replanning` — "the specification is too vague" — on turn one, having
  read nothing. `report_outcome` and `submit_plan` now refuse to be the first
  thing a run does.
- **It claims to have finished when it has not.** A `finished` is refused while
  the worktree is exactly as the run found it: no commit, no dirty file. Note
  where this sits — the local backend distrusts its own model, rather than
  Workbench changing what `finished` means for every backend. That question is
  still open below.

The last two are the same shape as the SDK-level distrust the Claude adapter
already has (`stopped_early` invalidating a self-reported outcome), which is
reassuring: a self-reported outcome is worth exactly as much as the evidence
beside it.

**And the model itself is a decision with evidence, not a benchmark.** Three
were measured on the node, on the same small task, through
`scripts/test_local_model.py`:

| model | weights | result |
|---|---|---|
| `qwen2.5-coder:7b` | 4.7 GB | never used the tool channel; wrote every call as prose |
| `qwen3:8b` | 5.2 GB | completed it, 112s over 8 turns |
| `gpt-oss:20b` | 13 GB | completed it, 53s over 10 turns |

The one that looks best on paper is the one that cannot do it at all. The
fastest is a mixture of experts that activates a fraction of itself per token,
so it beats a model a quarter its size on a card that cannot hold either
comfortably. Neither fact is visible from a model card, which is the argument
for the harness existing: one small task against a real endpoint, with every
check reading the worktree rather than the model's own summary, because those
two disagree more often than seems possible.

`qwen3:8b` was the default for fitting rather than for winning — 13 GB of
weights looked like a bet on a machine nobody had described yet. Below is why
that stopped being true, and `gpt-oss:20b` is now the default: what it fitted
with was a context window too small to keep a run's task.

**That table measured execute runs only, and it was wrong about planning.** The
harness ran one execute task, which the loop nudges when a model stalls; plan
runs had no nudge. So `gpt-oss:20b` "completed it in 53s" and then failed every
real planning run it was given — fluent plans about the wrong subject, replies
that said nothing, and once, nine turns in, a question about whether there had
been a user query yet. The harness now plans first, after a deliberately long
read, and checks the plan is still about the task.

**What was actually wrong was the context window, and it looked like the
model.** Ollama sizes its window from the GPU, and on a card under 24 GB that is
4,096 tokens. A plan run on task 50 passed that at its fifth turn and reached
7,555. Ollama does not refuse an oversized request: it drops the oldest
messages until the rest fit, *keeping the system message* — so the rules
survived and the task, in the first user message, went first. Sent the whole
transcript and asked for the task's title, the model read 3,016 of 7,480 tokens
and answered with nothing; at 16,384 it quoted the title verbatim.

Five fixes, each for a failure seen on the node rather than reasoned about:

- **The node sets `OLLAMA_CONTEXT_LENGTH`** (32k, `WORKBENCH_INFERENCE_CONTEXT_TOKENS`
  to change it) in the drop-in it already owns, which the deploy tick converges.
- **The task is pinned in the system message**, the one thing truncation keeps,
  so a run that outgrows its window loses old tool output rather than its job.
  And the loop says when that happens: within a tool-call chain the prompt only
  grows, so the server reading fewer tokens than was just added is a notice.
- **Reasoning goes back with each reply.** Measured, not guessed: with a fact
  placed only in the previous turn's reasoning inside a tool-call chain, both
  models recalled it under `reasoning` and neither did under `reasoning_content`
  or `thinking`. Without it a model sees each result minus the thought that
  asked for it.
- **A run is told its budget, and a plan run's last turn offers only
  `submit_plan`.** Given its task and its reasoning, gpt-oss read the right files
  and then kept reading until the cap, twice, with no plan. Told "twenty turns
  remain" it wrapped up within seven. The note rides inside the latest tool
  result rather than as a user turn, because templates discard all earlier
  reasoning at a new user turn.
- **The tools answer the questions small models actually ask.** gpt-oss spells
  reading a file `open_file(path, line_start, line_end)` — fourteen times across
  two runs, each one refused — so that spelling is now understood. `list_files`
  had silently dropped any directory holding only directories, so `src/` was
  invisible at depth 1 and qwen3 spent a run guessing paths. An empty search
  now says the pattern matches lines, not file names, after qwen3 wrote
  `approve_plan.*?app\.py` eleven times; `query` is accepted for `pattern`,
  gpt-oss's other trained spelling. And a tool call Ollama itself could not
  parse — it answers those with a 500 — is retried like any malformed call,
  instead of ending the run.

After them, on the same task: `gpt-oss:20b` at 32k produced a correct plan four
times out of four in 21–33 turns and 160–302s — `finish_run(db, run,
RunStatus.SUCCEEDED)`, and the observation, beyond what the task said, that the
existing status guard then refuses a second POST by itself. Through the harness
at 32k both models now pass: `gpt-oss:20b` planned in 65s and executed in 48s,
`qwen3:8b` in 103s and 197s. A deliberate stress
run at the old 4,096 window still fails — nothing here makes a window that small
workable — but it now says why in its own log, naming the setting, instead of
producing a confident plan about something else. `qwen3:8b` now uses its
tools — it read `app.py` and `activity.py` in its first three calls, where the
run before the tool fixes spent twelve on failed searches and read nothing — and
still planned wrongly: it placed `approve_plan` in a module it is not in and
proposed `RUNNING`, a status in the very tuple it had just read. It is slow here
too once it has read anything, because a dense model's cache grows with the
window: on an 8 GB card 16k spills a gigabyte onto the CPU, and that run took
737s for six turns. Its tool literacy was the harness's to fix; its judgement
was not.

**Then execute found the same thing one layer down: the model could plan a
change and not make it.** Run 66 read the right code and spent fifteen turns
failing to edit it. `read_file` numbered lines with a tab, so gpt-oss pasted
`738\t` gutters back into the text it quoted, and read the tab as indentation —
its one "successful" edit put tab-indented lines into a space-indented function.
It edits by line range, which `edit_file` did not accept. And meaning to add one
test, it `write_file`d that test over a 1,637-line file. So `edit_file` takes a
line range, the gutter is `│`, a pasted gutter is stripped, a Python edit that
stops a file compiling is refused, and `write_file` will not shrink a long file
to a fragment. One design rule came out of a mistake worth recording: quoted text
may be matched loosely, because it only *locates*, but the replacement is used
exactly as sent. A version that re-indented it to match turned run 66's seventh
edit into a `return` inside a loop — valid Python that would have created one
subtask and stopped. Replaying run 66's own recorded calls through the new tools
applies the correct change and refuses every harmful one.

One consequence reached back into the vendor-neutral half. `prompts.execute_prompt` used
to tell the agent to use the `workbench-outcome` skill, which is one backend's mechanism
sitting in the module that exists to have none. It now states the *obligation* — report
finished, failed, or needs re-planning — and each backend appends the sentence saying how:
a skill for Claude, a `report_outcome` tool for the local loop. Both reach the same
`POST /api/runs/{id}/outcome`, so nothing above the seam learns there were two ways.

**A project chooses its agent, and where to go when that agent runs out.**
`projects.agent_backend` has always meant "override the machine default" and until now
nothing could set it — so a worker node could be installed, registered, reachable and
serving, with no way to send it work short of editing `/etc/workbench/env` and restarting.
Both settings live on the project page, because a settings page this app does not have was
not worth inventing for two selects.

`projects.fallback_backend` is the second: which agent to use when the first reports its
rate-limit window spent. Null means "wait for the window", and that is the right default —
the backends are not interchangeable. One bills a subscription and one spends a GPU, and
moving work between them is a decision worth making rather than discovering.

Four rules keep it from being surprising, and each of them is the answer to a way this
could go wrong quietly:

- **It moves on the backend's own word, never on a threshold of ours.** Only a `rejected`
  reading counts. `allowed_warning` means the backend thinks it is close, and moving then
  would relocate work on a guess.
- **A reading belongs to the backend that reported it.** A Claude window says nothing
  about a GPU, so `exhausted_windows` is scoped by the backend of the run that logged it.
- **A continuation never moves.** A resume token is opaque and means nothing to any
  backend but the one that issued it, so failing over mid-conversation would start cold in
  the same worktree — which from outside is indistinguishable from the agent having
  forgotten everything. Only runs that start fresh may move.
- **An explicit choice is never second-guessed**, and a run that did move says so in its
  own event log. A run that quietly went somewhere else is a result somebody will later
  try to explain from the wrong premise, and `runs.backend` recording what actually ran is
  only half of that — the other half is saying why at the time.

The rule is enforced rather than documented: `agents/tests/test_seam.py` parses every
module in the package and fails if a vendor SDK is imported anywhere else. That matters
because of how this decays — not by someone rejecting the decision, but by a series of
individually reasonable imports of the SDK's own types from the runner or a template
helper, after which the seam is gone and nobody notices. The registry imports backend
modules lazily inside the factory for the same reason the test exists: the web process
resolves backend names constantly and must never pull an SDK into its import graph to do
it.

**Planning, doing and checking can be three different agents, and each is off by default.**
Two project settings in the Agent panel: *execute approved plans with* and *recheck finished
work with*. The first hands an approved plan to another agent — "plan with Claude, execute
with local" — and because that agent cannot resume the planner's session, the approved plan
travels in its prompt. The second starts a read-only `review` run when an execute run
finishes with commits, and **nothing is published until it approves**: an approving review
opens the pull request with itself in the body; one that asks for changes, or reaches no
verdict, leaves the work on its branch with *Send back* (a new execute run, seeded with the
findings, on top of the work so far) and *Publish anyway* (which says so in the pull request).
A missing verdict is never read as approval. A review that cannot start — the concurrency cap
— publishes with a notice rather than stranding finished work.

Why it exists is measured, not assumed: on #64 the local model got about seventy per cent of
each subtask right and claimed tests passed four times when they had not run, while every
fix a person made on review was of the same few kinds — the call site the task called most
important, left out; an existing test's assertion deleted; formatting. The review prompt names
exactly those. Only backends that can deliver a structured verdict are offered as reviewers
(`registry.can_review`), which today means Claude; the local backend refuses the phase outright.
Turning either off is choosing the first option in its list again.

**And now the choice is made per run, not only per project.** `projects.allowed_agents`
restricts which `backend` or `backend:login` pairs may run a project at all —
`choosing.agent_allowed` enforces the exact pair, so a bare `claude` entry never also
covers a named login — and `choosing.agent_choices` turns that same list, or (with no
list) every backend on the machine plus a named Claude login for each one signed in here,
into what a person is actually offered. The Plan/Execute forms on the project page show it
as a `<select>` when there is more than one option — labelled `Claude (default login)`,
`Claude [name]`, or a backend's own name — and as a hidden field carrying the one choice
when there is only one, because omitting it would fall back to the project's own default
login, which a project restricted to a single named login refuses outright. Retry and
re-plan send no fresh choice at all: they carry on with whatever backend and login the
task's most recent run used, since that is the only account its resume token or its
worktree's Claude session exists for. Approving a plan follows the same rule for the same
reason — it starts execution as the plan's own backend and login, not the project's
current default. A named login is signed in exactly like the default one, just pointed at
its own config directory first, as the service account:
`sudo -iu workbench env CLAUDE_CONFIG_DIR=/home/workbench/.claude-logins/<email>
<venv>/bin/python -m workbench.doctor --login` — `doctor --login` hands off to the CLI's
own `auth login` with `os.execv`, which inherits the environment it was called with rather
than replacing it, so the `CLAUDE_CONFIG_DIR` set on the command line rides along into the
login and the credential lands in that login's own directory rather than the default one.

**Runs bill a subscription, not the metered API.** Chosen deliberately, and the
default in `config/agent.py` rather than a convention someone has to remember.

The thing being defended against is silence. Both credentials are read from the process
environment, so an `ANTHROPIC_API_KEY` arriving for any reason — exported in a shell,
inherited from a parent, added to `/etc/workbench/env` for an unrelated tool — would move
every run onto per-token billing with nothing visible in Workbench changing. The first
sign would be an invoice. So the runner *strips* those variables rather than merely
declining to set them, and `WORKBENCH_BILLING=api` is how someone opts in out loud.

Three consequences that shaped code:

- **The credential is a file in the service user's home**, not a secret in
  `/etc/workbench/env`. Which account pays is therefore decided by which user the unit
  runs as — concrete rather than ambient. It also has to be *writable*, because the OAuth
  token is refreshed periodically, which is why the unit's `ReadWritePaths` covers
  `~/.claude`. Get that wrong and runs work for days and then stop.
- **The scarce resource is a rate-limit window, not dollars.** `RateLimitEvent` is
  translated into a structured notice carrying the window type, utilisation, and reset
  time, because "which run exhausted the five-hour window" is the question that will
  actually get asked. Those readings are recovered from `run_events` and shown as a meter
  on every page — every page, because the window belongs to the account rather than to a
  run, and is spent by anything else using the same subscription. The panel renders with
  no readings too: the moment someone wants it is *before* starting a run, so one that
  appeared only after the first run would be useless exactly when it was needed. It also
  raises the stakes on the concurrency cap: three taps starting three agents wastes a
  window rather than a few dollars.
- **`runs.total_cost_usd` is not a bill.** Under subscription auth it is the backend's
  own token valuation. Useful for spotting a runaway run, misleading if read as money.

None of this is Claude-specific by construction: `API_CREDENTIAL_VARS` is a list in
`config/agent.py`, and the next backend adds its own spelling to it.

**A standing, remote-controllable Claude session now runs on the head, independent of
any run.** Narrower than #66 on purpose — #66 is homebox-core spawning agents on demand;
this is the baseline that sits under it, so reaching in from elsewhere never depends on
someone having started a session by hand first. Shaped like every other always-on piece:
`workbench-remote-control.service`, `Restart=always`, installed and converged the same
way `workbench.service` is.

Two decisions the task asked for on purpose, rather than leaving to be discovered later:

- **Its own named login, never the one runs bill against.** The run credential answers
  "what does this bill to"; a person remote-controlling in directly is a different
  identity, and conflating the two would mean every run and every direct session show up
  as the same account. `CLAUDE_CONFIG_DIR` points at `.claude-logins/remote-control`
  (`WORKBENCH_REMOTE_CONTROL_LOGIN` to rename it), created and signed in exactly the way
  any other named login is — see "A named login is signed in exactly like the default
  one" above.
- **"Alive" and "usable" are two different doctor checks, not one.**
  `check_remote_control_unit` asks systemd, which only ever knows the process has not
  crashed. `check_remote_control_login` asks `agents.claude.named_login_credential_status`
  — the same renewal-window question `check_agent_credential` already asks of the default
  login, generalised to take any login's own directory — because a unit can be `active`
  while sitting at the CLI's own first-run setup screen with nobody there to click through
  it, which is exactly the "alive but not usable" gap this task exists not to repeat.

**`--remote-control` turns out to need a real pty, and that shaped `ExecStart`.** Tried
directly under a plain pipe — stdin as `/dev/null`, the way a unit's is by default — the
CLI refused immediately: "Input must be provided either through stdin or as a prompt
argument when using --print," never opening its interface at all. Given a pty instead
(the stdlib's own `pty.spawn`, which needs nothing external), it rendered its full
first-run setup screen correctly. So `ExecStart` is `python -m workbench.remote_control`
rather than the CLI directly: that module resolves the CLI's path through
`agents.claude.remote_control_argv` — the one module allowed to know the SDK bundles a
binary — and hands it the pty itself. Named with this machine's hostname rather than the
CLI's own auto-generated name, so a person reading their Remote Control session list from
a phone recognises which one it is.

**A fresh login hit that setup screen and sat there, which is "active" and not useful —
the exact split the two doctor checks exist to catch.** `auth login` signs in without
finishing onboarding, so the wrapper now answers it first:
`agents.claude.skip_first_run_setup` merges `hasCompletedOnboarding`, a theme, and trust
for the session's own empty workspace into the login's `.claude.json` — measured against
2.1.239 to open straight to the prompt. What follows is the history of the problem. `Restart=always` protects against
a genuine crash — the CLI dying, an unhandled error in the wrapper — but does nothing for
this failure, because nothing crashed: the process is simply waiting on a keystroke nobody
can supply over a unit with no terminal. The fix is the same one-time manual step every
login already needs: sign in once, from a real terminal, as the service account, before
the unit's own restart loop is relied on for anything.

**Enabled and started at install time, restarted only when its own unit changes.**
`install_service()` enables and restarts it exactly like the app unit. Deploy convergence
is more careful: `converge_remote_control_unit` only `try-restart`s it when the rendered
template itself differs — restarting it on every deploy tick, the way `workbench.service`
is, would interrupt a person's live session for a change that has nothing to do with this
unit at all. Mirrors `node.client.converge_client_unit`'s own restraint, from the other
end: a changed unit nobody restarts is a unit still running what it was before the change.
**The deployer enables it once, because otherwise nothing did.** A head that got this
unit from the timer had the file and nothing more: `disabled`, never started, for ten
days, and not even a reboot would have helped, because nothing had linked it into a
target. `rollout.sessions.converge_remote_control_enabled` runs `enable --now` the first time and
records that in `data/remote-control-enabled`, so a session someone later disables by
hand stays disabled. The directory it works in is converged on every tick before that — the
installer was the only thing that made it, and the first start the deployer ever caused
failed at `NAMESPACE` on its absence, restarting every two seconds. And once systemd
hits its start limit the unit is `failed` for good, so the deployer also starts again a
session that is enabled and `failed` — never one that is merely stopped or disabled.

**Deliberately narrower than #66.** No `WORKBENCH_DB`, no plugin directory, no project
worktree: this session works in its own directory (`agent_home()/remote-control`,
pre-created the same way `.claude` is, for the same `ProtectSystem=strict` reason), with
no stake in any project's checkout or the live database. Giving it one is #66's decision
to make, not a default this task should have smuggled in.

**And now each project has one too, signed in as the project's own account.**
`workbench-project-session@<project id>.service` works in that project's clone, as
`choosing.project_claude_login`: a Claude login named by `agent_backend`, else the
default login, else — for a project whose `allowed_agents` excludes the default, which is
how `Pivot-Robots/pivot` says "the work account" — the first named Claude login it lists.
A session under any other login would be one `agent_allowed` refuses a run for. Three
decisions in it:

- **The deployer decides, and never as root against the database.**
  `python -m workbench.project_sessions write` runs as the service account, writes one spec
  per project into `data/project-sessions/`, and prints `{id: fingerprint}`; root then
  enables a new project's session, `try-restart`s one whose spec changed, revives one
  systemd gave up on, and disables one whose project is gone. An unchanged spec is never
  restarted, for the same reason the head's session is not: it may be a live conversation.
  Root opening the database would leave root-owned `-wal`/`-shm` files the app cannot
  write, and the session reads a spec rather than the database because it may not write
  `data/` at all.
- **It may write the clones, the scratch databases and the logins — never `data/` itself.**
  `WORKBENCH_DB` points at the clone's scratch database as it does for runs, and the unit's
  `ReadWritePaths` stop at `data/repos`, so the live database is out of reach by
  construction rather than by convention, which is stronger than runs have yet.
- **Production only.** Staging restores production's projects, so a second set of sessions
  there would be signed in as logins staging does not have.

A named login never created on this machine gets no session rather than one waiting at
the sign-in screen. Every session asks for `--model opus` — the alias, so it follows the
SDK pin: 2.1.239 knew no Opus 5.5, and the 0.2.168 SDK's 2.1.301 does.

**Tasks live in local SQLite, not GitHub Issues.** GitHub is used for code hosting,
remotes, and PRs only. Issues were considered and rejected: every UI interaction
becomes a network round-trip, and the sub-issue API is an awkward fit for the
"a task can grow or gain children" behavior this tool is built around. Syncing to
Issues later is possible if mobile visibility turns out to matter; the schema is
ours either way.

**Nothing runs in the cloud.** The agent has to execute in a checkout of the repo,
and the repos are on this machine. Cloud hosting would mean either shipping code out
or letting something reach back in. AWS was considered and rejected on fit, not cost.

**One git worktree per task.** This is the load-bearing idea. Starting a task —
manually *or* with an agent — creates a branch and a worktree; the agent runs with
`cwd` set to that worktree, and manual work happens by `cd`-ing there. Consequences:

- Two tasks can be in flight without stomping each other.
- Manual and agent work produce the identical artifact (a branch with commits), so
  "summarize what I did" and "summarize what Claude did" are one code path.
- An interrupted session still summarizes usefully, because the summarizer is fed
  both committed and uncommitted diffs.

**The agent commits; Workbench pushes and opens the pull request.** Split deliberately,
and the prompt says so out loud, so that a run which dies midway leaves its work on a
branch rather than a half-formed pull request. Two consequences that are easy to get
backwards. The two halves use *different credentials* — the push rides the service
account's SSH deploy key, opening the pull request needs `WORKBENCH_GITHUB_TOKEN`
through the API — so a machine with one and not the other pushes successfully and then
stops, which is a notice on the run rather than a failure of it. And the pull request
targets **whatever the worktree was cut from**, not the repository's default branch:
that is what sends work into `staging` on a project that promotes through it, and what
makes a task branched from another task stack onto it instead of jumping the queue.

For the same reason the origin picker defaults to `staging`. A branch cut from `main`
and aimed at `staging` carries every promotion merge `main` has had since, and the pull
request lists them as if they were part of the change. Note this is the default a person
sees, not the fallback for an origin nobody ever chose — that stays on the default branch,
because a project reached through the JSON API may have nothing called `staging` at all.

Publishing happens only on the path that closes the task: an explicit `finished` outcome
that was not cut short. A run that says nothing, or that ran out of turns, leaves its
commits for a person. A run with no commits at all is a notice and not a pull request —
see the open question about whether that should be an outcome of its own.

**A run ends when the agent is done; talking to it afterwards is a separate act.**
Plan and execute runs stop the moment the agent delivers its result. They used to wait
`input_idle_seconds` — five minutes — in case somebody typed, which bought nothing and
cost a lot: the run stayed `running` long after it was finished, held one of two
concurrency slots, and delayed the pull request by the length of the window. It could not
have worked either, because `request.inputs` is only pulled *between* turns, so nothing
typed during a plan run ever reached the agent.

A conversation still waits, because that is the whole point of one. To talk to a finished
run, continue it: a new `conversation`-phase run scoped to the same task, resuming the
same session, in the same worktree — which it must be, because a backend's session token
is keyed to the directory it was issued in. A new run rather than a resurrection of the
old one, so the record of what happened stays what happened. So a dialog is something a
person chooses, not something every run waits around on the chance of.

**The project chat is always visible, and never kept running.** It sits beside the task
tree (two columns on a computer, a tab on a phone) and reads every conversation run of the
project as one thread (`runs/chat.py`). Sending a message types it into the running session
if there is one, and otherwise starts a run that resumes the same session with that message
as its opening. Keeping a process alive between messages was considered and bought
nothing. An idle session spends no tokens either way. And the prompt cache does not
outlive a pause of more than a few minutes, so the first message after a break re-sends
the whole transcript whether or not the process stayed up. What staying up *would* cost
is a slot. The project chat has a slot of its own for the same reason: a chat that queued
behind task runs, or stopped them starting, would be no use for talking about them.

**The chat can now press Plan or Execute itself, on the same terms as a tap and no
looser.** The only thing that started a run used to be the HTML form at `POST
/tasks/{task_id}/runs`, answering with a redirect carrying a `notice`/`error` query param —
useless to anything that needs a real answer back rather than a page to render.
`POST /api/tasks/{task_id}/runs` is the JSON twin, built by lifting the form route's own
validation into `lifecycle.request_run` so the two share one implementation rather than
two that could drift: the concurrency cap, `agent_choices`/`allowed_agents`, and the "a
task with children has no single thing to do" refusal all apply exactly as they do to a
button press. Both backends reach it the way they reach everything else above the seam —
a skill for Claude (`workbench-runs`), a tool for the local loop (`start_run`, offered only
in `RunPhase.CONVERSATION`, never execute or plan) — so nothing above the seam learns there
were two mechanisms.

The question worth deciding deliberately, rather than inheriting by accident: the chat
starts a run only when the person in *that* conversation explicitly names a task and asks
for it, in that turn — never on its own initiative, and never as a batch decision to work
through several tasks unattended. Opening a pull request with no click per task is a real
behaviour change, not a wiring exercise, and nothing asked for it. The bound is stated
twice — in the skill's and the tool's own description, and again in the conversation
prompt's wording — because a capability that spends a concurrency slot and may open a pull
request earns saying it twice: once where the model reads what it is doing, once in the
tool it reaches for. `TaskOut` grew a `latest_run` field (id, phase, status, summary,
pr_url) so a later question in the same conversation — "did that finish?" — is answered by
re-reading the tree rather than by the launch call blocking, which it must not: the run it
started keeps going after the conversation does, on its own, exactly like every other run.

**An agent can now ask a question, and that is the same decision rather than a reversal
of it.** Agents said outright, in real runs here, that there was no way to reach the
person — and every prompt told them so, because asking did nothing. Now an execute run
that hits a fork it cannot settle reports `needs_answer` through the same outcome API as
everything else, and **stops**: status `awaiting_answer`, holding no concurrency slot,
work left on its branch, no pull request. Answering it from the task tree is the
continuation that already existed, seeded with the answer, resuming the same session — so
the agent gets its own question back in context.

Stopping rather than waiting is the whole point. A run that blocked on a question while
staying `running` would be `input_idle_seconds` again with a better excuse.

Three details that are decisions rather than mechanics. **`awaiting_answer` is its own
status**, not a second meaning for `awaiting_review`: both wait on a person, but one wants
a plan approved and the other wants a question answered, and they offer different buttons.
**A plan run cannot ask** — the phase is genuinely read-only and can call nothing — which
is why `plan_prompt` still tells it to state its interpretation, and why naming the fork
clearly in a plan is what lets the execute run ask about it. And **the prompts bound the
behaviour rather than inviting it**: an agent that asks about everything costs a person
their attention every time, which is worse than one that decides and says so, so both
backends are told to ask only where the answer changes what gets built.

**Something tells you, on whatever device you said.** A run finishing, a plan waiting to
be read, and a run that stopped to ask are all things you learn about by having a page
open or by checking back — which is fine at a desk and useless on a phone. So a terminal
transition now sends a Web Push to the devices that asked for one.

- **Web Push rather than Tailscale device discovery**, because the browser already knows
  what a device is and hands over an endpoint that works from anywhere. It also does not
  reopen the no-ingress decision: a push is a POST *out* to the browser vendor's push
  service, and nothing has to reach in.
- **The trigger is `finish_run`**, which every terminal transition already passes through
  from both the runner and the web process. A hook per call site is a hook that gets
  missed — there are about twenty.
- **Two kinds, not one.** `run_finished` is news; `run_needs_you` — a question, or a plan
  awaiting review — is a thing only you can unblock. A phone worth waking for the second
  is not necessarily worth waking for the first, which is why a device subscribes to a
  list rather than a flag. Cancelling notifies nobody: you pressed the button.
- **One transport, deliberately not a seam.** The agent backend earned an adapter because
  a second vendor was a stated intention. No second transport has been asked for, and
  what the task actually wants — a new trigger being a new call site — is what a generic
  `notify()` already gives.
- **A push can never affect a run.** Every failure path ends in a log line and a note on
  the device row; a subscription the push service reports as gone is disabled rather than
  deleted, because silencing a device remotely is possible and re-subscribing it remotely
  is not.

Three things that were found rather than designed, all by sending a real push instead of a
stubbed one:

- **The web unit did not read `/etc/workbench/env`.** Only the deploy and run units did.
  The keys would have reached the runner and not the process that hands the browser a
  public key to subscribe with — so subscribing would have done nothing on a perfectly
  configured machine. That is the pull request token's failure exactly, from the other
  side, and the fix is the same one line.
- **A VAPID `sub` must look routable.** `mailto:workbench@<hostname>` is what
  `agent_git_identity` does for commits and git accepts anything; the push library does
  not, and refuses with "Missing 'sub' from claims", which names neither the setting nor
  the reason. `.invalid` is reserved by RFC 2606 for exactly this shape.
- **On iOS, push is delivered to an installed web app and never to a Safari tab.** The
  manifest already says `display: standalone`, so this works — from the home screen icon
  only, which is worth knowing before concluding it is broken.

The keypair is generated by the installer, because nothing about it needs a person — the
one automatable credential in a project whose other two need a browser. It is never
regenerated: the public half travels into every subscription a browser makes, so replacing
it silently orphans every device already subscribed, and `scripts/test_fresh_install.py`
asserts a re-install leaves it alone.

**And the deployer generates it too, which is the third time that lesson has been
learned here.** The units were the first, the polkit rule the second: something the
installer created, that a machine updated by the timer therefore never got. This one
failed the same way and was caught the same way — notifications reached production, the
unit was correctly re-rendered to read `/etc/workbench/env`, and the page still said
there were no keys, because nobody had a reason to re-run `install.sh`. Anything the
installer creates that a deploy does not converge is a step waiting to be forgotten.

The fourth was a client node's unit, and it was the most expensive of the four: the
change to Moonlight Embedded deployed, the unit that still ran `moonlight-qt` did not
change, and the television stayed black for twelve days while that unit reported
`active` and the doctor reported "streaming now". `converge_client_unit()` now runs on
every tick, restarts what it rewrites, and the doctor says *running* — which is all
`is-active` ever knew.

**Data model**, as built rather than as sketched:

```
users     → projects → tasks → runs → run_events
```

- **`projects`** — owner, repo, github_url, default_branch, plus `setup_command` and
  `agent_backend`. Deliberately *not* the clone's path: that is derived from owner and
  repo by `git.worktrees.local_checkout()`, because this database is copied between
  instances. Staging restores production's snapshot on every deploy, so a stored absolute
  path arrived in staging still pointing at production's checkout — and once runs exist,
  that means staging creating worktrees inside production's repository.
- **`tasks`** — self-referencing `parent_id` for the tree, `position` for sibling order,
  and `branch`/`worktree_path`, which live here rather than on runs because a plan run and
  the execute run after it share one checkout.
- **`runs`** — one row per attempt: `phase` (plan|execute), `status`, `backend`, `model`,
  `resume_token`, `pid`, `plan`, `summary`, `diffstat`, `pr_url`, `total_cost_usd`,
  `num_turns`.
- **`run_events`** — every message a run emits, unique on `(run_id, seq)`, in Workbench's
  own `RunEventKind` vocabulary. This is what makes a run survive a restart and an SSE
  stream replayable.

The tables exist and are migrated; nothing reads or writes `tasks`, `runs`, or
`run_events` yet. The schema landed ahead of the code so the deployment pipeline had
something real to migrate.

**Workbench runs as a systemd unit, not a container.** The server's general convention
is Docker Compose for self-contained services, but Workbench's job is to manipulate the
host — worktrees, build tools, `systemctl` — so it runs natively. The full rationale is
in `docs/server-conventions.md`.

## Machines: a head and its nodes

One repository, two things it can make of a machine. A **head** runs Workbench — the app,
the database, the worktrees, the runs. A **node** lends the head something it does not
have; today that is a GPU serving an OpenAI-compatible endpoint for `agents/local.py`,
and the shape is meant to hold when the next machine is good at something else.

A node runs no web app, holds no database, and executes no runs. It keeps itself up to
date and answers what it is, and that is deliberately the whole of it: the smaller the
node's job, the less there is to go wrong on a machine nobody is looking at.

**A node is a minimum, and every job it does is a capability.** `--role=node` on its own
installs a role marker, a head to report to, units and a deploy timer — the smallest
machine that can be reached and updated. `inference` adds Ollama and the model;
`gaming` adds Steam, Sunshine, the render surface and the switch; `client` adds a
Moonlight unit that puts a stream on a screen. They compose, and they are the only thing
that decides what gets installed and what the doctor asks about.

That split was forced rather than chosen. The model server used to install
unconditionally, which was correct while every node was an inference node and wrong the
moment one was not: an arm64 Raspberry Pi whose entire job is to *display* a stream was
still handed a CUDA-shaped install it could not use, and then asked by the doctor about a
missing GPU and a dead endpoint — both true, neither actionable, which is the fastest way
to teach someone to skim the one report that matters. `DEFAULT_CAPABILITIES` stays
`inference` purely for compatibility: every node installed before this existed serves
models and must keep doing exactly that.

**The client must be operable from somewhere else, and that disqualified the obvious
choice.** `moonlight-qt` streams well and cannot be driven from a script: it ignores
`--video-decoder`, ignores `videodecoderselection` in its own config file, and shows its
pairing PIN only in a GUI dialog. The third is what settled it — pairing is a one-time
step this project already tolerates several of, but on a machine with no keyboard and a
television in another room that PIN was not *manual*, it was unobtainable. Moonlight
Embedded prints it to stdout, so `install_client()` builds it from source: it is packaged
for nothing, which is a real maintenance cost taken deliberately, because the alternative
could not be operated at all.

**Sound has to be told to leave by the cable the picture leaves by.** PipeWire's default
sink on a Raspberry Pi is the 3.5mm analogue jack, so a client node plays perfect audio
into a socket with nothing in it. Found twice, once per Pi, because nothing anywhere
reports it — which is why the installer now sets HDMI explicitly and the doctor asks.

**A client node's fan runs on temperature now, and the pin was measured rather than
guessed.** `homebox-node-2`'s fan is on GPIO14 (header pin 8), active high — but the
first evidence said otherwise. `pinctrl` reported GPIO14 as an *input*, and across the
whole board only eight pins were outputs, every one a known system function (LEDs,
Bluetooth and WiFi power, SD card power, reset). That looked conclusively like a fan
wired straight to 5V with no control line at all, and the honest answer looked like
"nothing to control".

What settled it was a thermal A/B rather than an inspection, because the fan's *effect*
is measurable from anywhere and its noise is not — which mattered, since nobody was in
the building. Under an identical 4-core load: pin low reached 82°C and was still
climbing; pin high plateaued at ~63°C. Eighteen degrees apart, and one of them past the
throttle point.

So `install_client()` writes `dtoverlay=gpio-fan,gpiopin=<n>,temp=60000` and the kernel's
thermal governor owns the pin. Verified closed-loop: off at 45°C, on crossing 60°C,
holding ~62°C under sustained load, off again on cooldown. Idle is ~33°C and a streaming
workload ~42°C, so in ordinary use it should never spin.

Three things worth keeping. **The pin is recorded, never guessed** (`--fan-gpio`,
`data/fan-gpio`), because which header pin a fan sits on is a fact about one machine's
wiring that nothing on the machine reports — and an overlay naming a pin that controls
nothing looks exactly like working thermal management. **A node that declares no fan
gets no overlay**, which is why the doctor reports `unknown` there rather than
complaining about a fan that does not exist. And **the doctor asks the kernel whether a
cooling device actually registered**, not whether the line is in `config.txt`: an
overlay only takes effect at boot, so "written" and "working" are different questions.

GPIO14 is also the UART transmit line, and `console=serial0` was in `cmdline.txt`. No
live conflict — the mini-UART was never enabled, which is why the pin read as a plain
input — but removed while claiming the pin rather than left to surprise someone.

**A client node is the television's end of a gaming node's link**, and the one thing it
needs is to *not* have a desktop. It renders with `SDL_VIDEODRIVER=kmsdrm`, straight to
the display; under a compositor it cannot take DRM master, so the hardware decoder it
already reaches for fails and it either falls back to the CPU or renders black while
reporting success. Both happened here, on a Pi 4 whose H.264 block decodes 1080p at 83fps
perfectly well when asked directly. There is no setting that fixes it — `moonlight-qt
stream` ignores both `--video-decoder` and its own config file's
`videodecoderselection` — so the install targets a Lite image and the absence of a
compositor *is* the mechanism. Worth knowing before concluding the hardware is at fault:
on that machine four CPU cores decode 1080p faster than the dedicated block does
(119fps against 83), so hardware decode buys power and heat, not frames. Measured on the
real thing since: 1080p60 costs about 40% of the Pi, leaving ~59% idle at 42°C with
`throttled=0x0`. Nothing on that board is short of anything, so the dead end costs
nothing at this resolution.

**The role is one recorded fact, and three things read it.** `install_node` writes
`data/role`, `config.machine.role()` reads it, and `setup.unit_files.units()`, `rollout.rebuild.rebuild_and_restart()`
and `doctor.checks_for_this_machine()` all key off that one answer. A file rather than
`Environment=` in a unit, because the question is asked by things nobody started from a
unit — `python -m workbench.doctor` run by hand on a node has to answer as a node, and an
environment variable that only exists inside systemd would have it answering as a head.

What each reader does with it is worth stating, because all three are the same mistake
avoided from different angles: a node installing the head's units would leave a web
service failing on a database that was never created; a node's deploy migrating would
create a schema nothing reads and then let `alembic check` decide whether a deploy
succeeded on a machine with no stake in the answer; and a node asked the head's questions
would report a missing deploy key, a missing pull request token and an unauthenticated
agent — all correct, none actionable, which is the fastest way to teach someone to skim
the one report that matters.

**The installer is split by name, not by flag.** `setup/` is what both share and has
no `main()` at all; `install_core.py` and `install_node.py` are the two flows. The
alternative was one `main()` with a role branch threaded through it, which is the version
where you cannot read half without holding the other half in your head. Two mechanics
follow from the split rather than from taste: `become_root` and `hand_off_to` each take
the module to come back as, so the role survives sudo's environment scrubbing and the
re-exec after relocation *structurally* — a node that relocated and came back as a head
would install the wrong units on the machine it had just moved to.

**The LAN is the path, and the tailnet is the fallback.** Head and node sit on the same
home network — `192.168.1.x`, one hop — so that is the direct route, while the tailnet
adds WireGuard and a dependency on a coordination server to reach a machine in the next
room.

The tailnet is a real fallback rather than a theoretical one: both machines are on it and
resolve by MagicDNS. But it was *not* reachable from the laptop this was written on until
partway through the work, which is the reason the head probes an ordered list of
addresses rather than being told one. A name that resolves today is not a name that
resolves tomorrow, and the failure mode of assuming otherwise is a run that dies at the
first request with a DNS error.

**So the model server binds `0.0.0.0`, and that is a decision rather than a default.**
`OLLAMA_HOST` takes one address; serving the LAN and the tailnet and loopback means
serving all of them. The consequence belongs in the open: the endpoint is
unauthenticated, so anything on the home network can spend that GPU. That is a wider
audience than the two-device tailnet the "no auth at the app layer" note below was written
against, and if it ever matters the mitigation is a firewall rule on the node rather than
a setting in Workbench.

**A node answers two buttons, and that is the one thing that reaches *in*.** Until the
Play button, a head could only read what nodes told it. `workbench-node.service` listens on
port 8790 for `POST /stream/start` and `/stream/stop`, plus one read, `GET /stream`, which
says whether the stream is on so the first screen offers Play or Stop rather than both.
That is all it accepts: fixed verbs with no arguments, each a `systemctl` call on a unit the node itself names (the client's
stream, and a root oneshot that starts the gaming account's Steam with `--user -M`). It
runs as the service account, and polkit grants that account exactly those units. Like the
model server it is unauthenticated on every interface, so anything on the home LAN can put
the game on the television. The listener was chosen over two alternatives. One was the
head SSHing in, which means a key on the head, readable by agents, that unlocks every
node. The other was nodes polling the head: no ingress, but slower, and another loop on
every node. The safety argument depends on the request being unable to choose *what*
runs, so a verb that takes an argument would need that argument made again.

**Two things a node install owns, and two it deliberately does not.** It owns the systemd
drop-in that decides where Ollama listens, and the model pull. It does not own the GPU
driver — a driver install is reboot-shaped, so `check_gpu` reports it with the exact
command, exactly as the agent login is reported — and it does not own Ollama's own unit,
because that is replaced on upgrade and a drop-in is not. Ollama itself is driven rather
than reimplemented: its CUDA handling is the part we least want to maintain, and
`llama-server` or vLLM fit behind the same URL if it disappoints.

**Nodes register themselves, and the head probes rather than trusts.** `./install.sh
--role=node --head <the URL you open Workbench on>` writes the head's address beside the
role marker,
POSTs the node's name, addresses, capabilities, model and GPU to `/api/nodes`, and repeats
that on every deploy tick. Adding a machine is therefore something you do *on that
machine*; nothing is typed on the head.

Three decisions inside that are worth keeping.

- **Addresses are an ordered list, not a field per network.** A node advertises every
  route to itself, LAN first, and the head tries them in order and writes down which
  answered (`last_good_address`, tried first next time, so the common case is one
  connection). Which route works is a property of where the asking happens, not of the
  node — and on this pair of machines the answer already changed once mid-project. A
  route that stops working now costs one failed connection instead of a run.
- **A re-registration forgets a remembered route that is no longer offered.** Otherwise a
  node that moved network keeps a `last_good_address` on the old one, and every run pays
  the timeout before falling back.
- **The runner asks, and the backend is told.** `AgentRequest.endpoint` carries the chosen
  node, because a backend may not touch the database and choosing between nodes means
  reading a table and probing an address. A machine with no nodes registered gets `None`
  and behaves exactly as it did before there were any: the backend uses
  `WORKBENCH_INFERENCE_URL`, which is still there and still wins when set.
- **The node also decides which model, unless someone said otherwise.** A head knows what
  it was configured for; a node knows which weights it actually pulled, and when those
  disagree it is the head that is wrong — it asks for a model the node has never heard of
  and the run dies at the first request. So the order is: the run's own `model`, then an
  explicit `WORKBENCH_LOCAL_MODEL` on the head, then whatever the node reports, and only
  then a default. The node outranks a *default* rather than a decision.

**The head's address is not `http://<host>:8787`,** and that is worth writing down because
it looks like it should be. The app binds `127.0.0.1` and `tailscale serve` publishes it,
so a node registering against that form reaches nothing. Whatever you open Workbench on is
what `--head` wants. The node says so in the warning it prints when registration fails,
which is the only place anyone will be reading at the time.

`last_seen_at` is a heartbeat rather than a record of the last deploy, because the node
re-registers on every tick including the ones that pull nothing. That is the only way a
head notices a node has gone away — nothing here polls.

**A node can also stream a game, on the same card it lends to inference.** One 8 GB card
cannot hold `qwen3:8b` and a game at once, so the two are mutually exclusive by capability
rather than by contention: `--capabilities=inference,gaming` installs `workbench-gaming.
service`, a switch that stops Ollama and re-registers the node as not offering inference the
moment a game needs the card, and reverses both afterward. Driven by Sunshine's
`global_prep_cmd`, authorised by a polkit rule scoped to exactly one account and one unit —
narrower than the run rule needs to be, in the same direction it already argues for: that
one grants to the account running model-authored commands, this one to a human's everyday
login, and "may manage units" on a machine that is also a server is a standing privilege
neither should have more of than the one thing it is for.

**What Steam and Sunshine render into is a decision kept separate from everything else,
on purpose.** A gaming node has no monitor, so something has to stand in for one, and which
something is not a question this project's own documentation can settle — it depends on a
specific card and driver, not on taste. `render.py` isolates it behind one dispatch point,
keyed off a marker the same shape as the gaming user's; switching later is writing a second
implementation and flipping that marker, not touching the switch, the doctor, or the polkit
rule. The default (`x11-dummy`) is the deeper, longer-running community precedent
specifically for Sunshine on NVIDIA, chosen over the newer `gamescope` path because that
vendor's headless-Wayland output story has historically been the less-exercised one — a
judgment call under real uncertainty, not a fact, and one only running it on an actual node
resolves. See `docs/gaming.md` for the practical guide, including exactly which parts of
that recipe are documented rather than yet proven on this project's own hardware.

**A real stream has now run, from the node to a Raspberry Pi on the television, and what it
found was that every piece worked and the system as a whole did not.** Pairing, the render
surface, the app list, the polkit grant and the unit were all correct and all proven. Four
things were wrong underneath, and the reason they are worth recording together is that
*none of them failed*. Streaming worked throughout. Every page was green.

- **The GPU was never encoding.** Sunshine's ffmpeg wanted NVENC API 13.1, the driver
  offered 13.0, and it fell through to `libx264` — smooth 1080p video, produced by the CPU,
  on a machine chosen for its graphics card. Sunshine logs that under its own *ignore any
  errors above* banner, because on a node with no GPU the fallback is exactly right. The
  only thing that separates the two cases is *which encoder was chosen*, and nothing asked.
  The doctor asks now.
- **The switch had never once fired.** `global_prep_cmd` was written into `apps.json`,
  where this Sunshine reads it from `sunshine.conf` instead — it is edited on the
  *Configuration* page of the web UI, not the *Applications* page. Sunshine parsed the file,
  listed the app, streamed happily, and silently ignored the key. So every stream left
  Ollama running and the node still advertising inference on a GPU a game was using, which
  is the precise state `workbench-gaming.service` exists to prevent.
- **Sunshine could not survive a reboot.** Its packaged unit is
  `WantedBy=graphical-session.target`; a gaming node never reaches that target, because its
  X server is a *system* unit and nobody logs in. `enable --now` hid this completely — the
  `--now` half starts it during the install, so the node was always streaming by the time
  anyone looked, and `is-enabled` said `enabled` the whole time. Only the next reboot ended
  streaming, silently. This is the third time this project has found a unit that was
  enabled and not running, and the first where the *link target* was the lie.
- **There was no audio at all**, because there is no sound card: PipeWire comes up with no
  sink and Sunshine captures a sink's *monitor*. The stream carried perfect video and
  `There will be no audio`.

One thing was found and deliberately **not** fixed, because it is a design question rather
than a defect. Sunshine runs its `undo` command when an app is *quit*, not when a client
*disconnects* — and that is correct for gaming, where a Wi-Fi hiccup must not kill a
running game. But it means a television switched off, or a dropped connection, leaves the
switch latched and the node out of the inference pool until somebody notices. The unit's own
comment already worried about exactly this shape for a power cut and solved that case by
never enabling the unit; this is the same hole through a different door, and closing it
means deciding how long a disconnected session should hold a GPU. Recorded as an open
question below rather than guessed at.

**A third kind of machine: external.** `./install.sh --role=external` is for a machine that
lives elsewhere and only needs to reach home — the first is a work laptop that must stay on
its employer's tailnet. It runs as the person, never root: a userspace `tailscaled` as a
*user* unit, logged in to the home tailnet, touching no interface, route or DNS of the other
one; and a fenced block at the top of `~/.ssh/config` sending the recorded host patterns
through it. No deployment, no timer (the checkout is someone's working clone), and no
registration, because it lends nothing and nothing needs to know where it is. Its doctor
asks only two things: is the home daemon logged in and not about to expire, and does ssh
reach anything through it.

## Deployment

- systemd unit, `Restart=always`, logs to journald. systemd 259 supports
  `ProtectSystem=strict` with an explicit `ReadWritePaths=` allowlist, which is
  preferable to disabling hardening wholesale — the agent legitimately needs to write to
  repos and run build tools, but it does not need the whole filesystem.
- Runs as a dedicated unprivileged `workbench` user with no sudo. A headless agent
  with pre-approved permissions executes model-authored shell commands; the separate
  account bounds the blast radius to files recoverable from GitHub.
- Secrets in `/etc/workbench/env` (mode 0600, owned by the service user), loaded via
  `EnvironmentFile` — **by every unit that spends one, which for a while meant the wrong
  unit**. The deployer read that file and the run unit did not, so `WORKBENCH_GITHUB_TOKEN`
  reached the process that reports staging acceptance and not the process that opens pull
  requests. A correctly configured machine pushed every branch and then reported the token
  as unset. Nothing looked broken, because publishing is deliberately not allowed to fail a
  run: the symptom was pull requests that never arrived on runs that said they succeeded.
  Granting it is one line, and it is `EnvironmentFile=-` rather than `EnvironmentFile=` —
  a fresh install has no such file, and a unit that insisted on one would turn a missing
  pull request into a missing run. Alternatively authenticate the bundled CLI once as that user to
  bill against a Claude subscription instead of the API — which is what this install
  does: `sudo -iu workbench <venv>/bin/python -m workbench.doctor --login`. Either way
  the credential is readable by model-authored shell commands running as that user —
  inherent, but worth stating.
- **An agent never sees the real database.** The run unit points `WORKBENCH_DB` at this
  instance's database and grants its directory, because the runner records events there
  — and every command the agent ran used to inherit both, so an `alembic upgrade head`
  typed in a worktree applied that branch's unreviewed migration to production. The
  database is the one file GitHub cannot give back. `config.agent.agent_environment(worktree=)`
  now points the variable at a scratch database per worktree, for `run_command`, the
  Claude CLI and the project's setup command alike, and `remove_worktree` deletes it.
  Overridden rather than unset: unset, code imported from the deployment's own virtualenv
  falls back to `repo_root()`, which is production again. What it does not stop is an
  agent that goes looking for the file by path; `ReadWritePaths` cannot help, because the
  runner in the same unit has to write there. That wants the runner split from the agent's
  process, and it is still #87's remaining half.
- **The credential is two paths, not one.** `~/.claude` is a directory; `~/.claude.json`
  is a separate file beside it. An allowlist naming only the first leaves the second
  read-only under `ProtectSystem=strict`, and the CLI writes both. That failure arrives
  late — reads work, so runs succeed until the OAuth token is refreshed and cannot be
  saved. Both units grant both paths, and the run unit also grants `~/.ssh`, which `ssh`
  writes on first connection.
- **The subscription login expires on a clock nothing was watching.** The credential is
  two dates, not one: an eight-hour access token the backend renews unattended, and a
  renewal window of about a fortnight that is anchored to the original browser login and
  is *not* extended by renewing. So a server signed in once stops working roughly two
  weeks later however much it runs, and `claude auth status` keeps reporting a healthy
  `claude.ai` login throughout — it answers which account, never whether it works. The
  doctor now reads the window itself and warns three days out. Automating past that is
  not possible: the SDK has no auth surface, and the only unattended renewal that exists
  is the one a run already does for free. See `docs/learning-notes.md`.
- **The deploy key can only be used by a remote that speaks SSH, and clones do not.**
  Every clone is made from `projects.github_url`, which `RepoRef.url` always rebuilds as
  HTTPS whatever was typed — so `origin` is HTTPS and a push asks for a password GitHub
  stopped accepting. Nothing caught it because fetching a public repository needs no
  credentials at all: push is the first operation in a run that authenticates, and the
  doctor's key check passed the whole time it was broken. `push_branch` now sets
  `remote.origin.pushurl` to the SSH form on the way in, leaving the fetch URL alone —
  split rather than switched, because requiring a key to *read* would mean a key just to
  add a public project. Doing it at push time rather than clone time is what repairs the
  clones that already exist, since nothing re-clones them.
- **The doctor knows about the pull request token, because nothing else did.** Whether
  `WORKBENCH_GITHUB_TOKEN` is installed is checked without a network, so it reaches the
  page banner too; whether GitHub still accepts it, and when it expires, needs one and so
  does not. The check reads `/etc/workbench/env` rather than its own environment — the
  token lives in a *unit's* environment, and a person running the doctor by hand has no
  such thing, so reading `os.environ` alone would report it missing on a machine where it
  is configured perfectly. A file it cannot read is `unknown`, never `fail`: mode 0600
  owned by the service account is the correct state, and a person running as themselves
  must not be told their token is gone. The expiry warning exists for the same reason the
  agent credential's does — a fine-grained PAT lasts 90 days by default, and the failure
  when it lapses is pull requests quietly not appearing on runs that report success.
- The service user needs its own SSH deploy key and `user.name`/`user.email`, or
  unattended pushes and agent commits will fail. Prefer per-repo deploy keys or a
  fine-grained PAT over an account-wide key, which would grant push to every repo.
- App binds `127.0.0.1`; `tailscale serve --bg http://127.0.0.1:8787` terminates TLS
  and publishes it at `https://homebox-core.tail4c4cf3.ts.net`. Requires MagicDNS and
  HTTPS Certificates enabled in the Tailscale admin console. Valid HTTPS is what makes
  "Add to Home Screen" behave like a real app on a phone. Never `tailscale funnel` —
  that exposes it publicly.
- **There is no auth at the app layer.** This is only acceptable because the server sits
  on a two-device personal tailnet. `tailscale serve` publishes to the entire tailnet, and
  this app is remote code execution by design. Revisit before joining the server to any
  shared tailnet. Note that a node's model server widens this further: it binds every
  interface, so it is reachable by the whole home LAN rather than by the tailnet alone —
  see Machines above.
- Backups: only the SQLite file is irreplaceable (repos are on GitHub, worktrees are
  disposable). Use `sqlite3 workbench.db ".backup ..."` on a timer, not `cp` — WAL
  mode makes a naive copy of a live database unsafe. Then restic/borg offsite. The
  server is a single volume, so the offsite leg is the only real backup. Note that
  agent session transcripts live in the service user's home and are on neither GitHub
  nor the SQLite file.

- **A private project is read with the pull request token, not a second login.** The
  lookup and every clone or fetch go anonymously for a public repository. For a private one
  that cannot work: GitHub answers an anonymous request for it with the same 404 as for a
  repository that does not exist. `WORKBENCH_GITHUB_TOKEN` already holds Contents: Read, so
  the API lookup sends it, and git gets it through a credential helper that exists only in
  the `GIT_CONFIG_*` environment of the one command, never in the clone's config. A helper
  rather than a header, because git asks a helper only after a 401: public repositories
  still fetch anonymously, and an expired token breaks nothing that worked before. And
  never in the clone's config, because the clone is the directory an agent works beside.
  `gh auth login` was the obvious alternative. It lost because it would be a third credential
  for a job this one already has the permission for.
- **A token per owner, because a fine-grained token cannot span two.** It is minted for one
  account or organisation and reaches only its repositories, so a project in an organisation
  (`Pivot-Robots/pivot`, the first) cannot share Workbench's own token.
  `WORKBENCH_GITHUB_TOKEN_<OWNER>` (uppercased, other characters made `_`) is that owner's,
  and the shared one is the fallback for everything without one. **An owner with its own token
  is reached entirely through it, push included:** its clones push over HTTPS rather than with
  the deploy key. The account has one SSH key, and GitHub lets a deploy key belong to one
  repository, so the alternative was asking a second organisation for a key per repository.
  Owners without one push over SSH exactly as before. That asymmetry is deliberate: switching
  every project to the token would break any whose shared token was never granted Contents:
  write, on a machine nobody is watching. The doctor checks each owner's token and its expiry.
## Deploying is automatic, and pull-based

**Merging to `main` is the deployment.** `workbench-deploy.timer` fires every five minutes;
`workbench-deploy.service` fetches, fast-forwards, syncs, migrates, reinstalls any changed
unit, and restarts the app. There is no server step after a merge, and in particular no
schema step to forget.

**Pull, not push, and this is forced rather than chosen.** The server has no public
ingress — tailnet only, and `tailscale funnel` is ruled out above — so GitHub webhooks
cannot reach it and neither can a GitHub Actions runner. A self-hosted runner would work
but means parking a long-lived registration credential on the box and letting workflow
code execute there. Polling needs no inbound path, no secret, and no new daemon. The cost
is latency: a merge lands within the timer interval instead of instantly.

**Every step converges rather than firing on a change.** Installing units, restarting the
service, and running staging acceptance all decide from state — is the rendered unit
different, is the running process older than the checkout, has this revision been reported
on — not from "did this tick pull something". All three were the other way once, and all
three broke identically: a deploy that changed the checkout and then died left work no
later tick would ever pick up, with nothing on the machine looking wrong. The third was
the worst, because it left production serving code five commits behind what the repository
said was deployed. `docs/learning-notes.md` has the post-mortems.

**It refuses rather than reconciles.** A checkout that is dirty, on another branch, or
carrying a local commit is reported into the journal and left untouched, so working on the
server by hand is never interrupted and nothing is discarded.

Uncommitted work is caught by an explicit `git status` check, not by `git merge --ff-only`.
Relying on the merge was the original design and it was wrong: git only refuses a
fast-forward that would *overwrite* a modified file, so a commit touching any other path
sails over someone's working state. That made "is my work safe" a function of what the
incoming commit happened to contain — not something anyone can reason about from the
server. Found by the deploy-cycle test, whose incoming commit deliberately touches nothing
the checkout had edited.

A migration failure stops the deploy *before* the restart, leaving the old code running
against the schema it matches — a failed deploy should not become an outage.

**Required CI checks are now load-bearing.** A merge reaches the server within five
minutes with nobody watching, so branch protection is the only thing standing between a
red build and a restarted service. Turning the timer on and leaving `main` unprotected
would be the actual risk here, not the automation itself.

### Staging, and why promotion stays manual

`staging` is a second install on the same box — its own units, port 8788, its own `data/`
— deployed by the same timer from the `staging` branch. Two things make it worth having
rather than just running CI twice:

- **It migrates a snapshot of production before every deploy.** A migration that passes
  against empty tables routinely fails against real rows, and this is the only place that
  is caught before production. The snapshot uses SQLite's backup API, never a file copy,
  because production is live and in WAL mode.
- **It is reachable from a phone**, so "does this actually feel right" is answerable
  before promoting rather than after.

Acceptance runs automatically after each staging deploy and POSTs a `staging-acceptance`
commit status. That call is **outbound**, which is what lets the whole flow work without
exposing the server — GitHub cannot ask how staging went, so the server tells it. The same
no-ingress constraint that forced polling shapes this too. Branch protection on `main`
requires that status, so a commit that never ran on staging cannot be promoted.

**The `staging` → `main` pull request now opens itself**, in
`.github/workflows/promote.yml`, triggered by GitHub Actions' `on: status` event — which
in this repository only ever fires for `staging-acceptance`, since that is the only thing
that posts a classic commit status here; CI's own results are check runs, a different
mechanism, and never trigger it. The workflow opens the PR (or leaves an already-open one
alone) once that status goes green, using the run's own scoped `GITHUB_TOKEN` rather than
`WORKBENCH_GITHUB_TOKEN` — opening a pull request needs `pull_requests: write`, and the
server's token is readable by any agent running there, so this belongs in Actions and not
on the box. One thing worth knowing before touching that file: `on: status` workflows run
only from the *default branch's* copy, so a change to it does nothing until it reaches
`main`, whatever branch the status itself was posted for.

**`main` refuses anything that is not from `staging`**, via
`.github/workflows/guard-main.yml`, a required check named
`Only staging may merge into main` that fails immediately, with a legible reason, when a
pull request into `main` has any other head branch. Before this existed such a PR didn't
fail — it sat forever waiting on `staging-acceptance`, a status that is only ever posted
for `staging`'s own commits, so the actual problem never surfaced as anything but
silence. Ruleset required-check syntax cannot express "only from branch X" directly,
which is why this needed its own job rather than a ruleset setting. **And it has to be dispatched, not just triggered.** The promotion PR
is opened with the workflow's own `GITHUB_TOKEN`, and GitHub starts no workflow for an
event that token caused, so for four promotions the check never ran and — never having
been added to the ruleset either — nothing noticed. `promote.yml` now dispatches the
guard against `staging` on every green acceptance (`workflow_dispatch` is the one event
that token may trigger), which attaches the check to the PR's head commit.

This is also what lets *Require branches to be up to date before merging* stay off.
That setting exists to stop a PR merging against a base it was never actually tested
against — which matters when multiple PRs can race to change the same base branch. Once
the guard check is required, exactly one branch can ever reach `main` through a pull
request, and nothing else lands there without an admin's deliberate bypass, so there is
no second PR to race. Turning the setting on would instead reintroduce a version of the
`staging-acceptance` chicken-and-egg: GitHub's "Update branch" button makes a synthetic
merge commit that is never itself deployed as `staging` and so can never earn a
`staging-acceptance` status — permanently blocking the very merge it was meant to
unblock, the moment `main` and `staging` drift by even one commit (an admin bypass
hotfix, say). Leaving it off avoids that trap without giving up anything the guard check
doesn't already cover.

**Merging is deliberately a human action.** The status goes green and the pull request
opens on its own; nothing merges itself. This tool's purpose is running agents that write
code, and agent-authored
changes will be the main thing flowing through this pipeline — a person looking before it
reaches the machine they depend on is worth the click. Auto-merge is one GitHub setting
away once the acceptance suite has earned that trust.

**A failed acceptance is not a failed deploy.** Staging keeps the code it just installed,
because that is the state someone needs in order to go and look at what broke. What it
does instead is post red, which is what stops promotion.

**It cannot install itself.** A machine with no timer never checks for the commit that
would give it one, so `install.sh` gets run by hand exactly one last time on any server
that predates this. Worth noting because it is the one place the reproducibility rule
bends: a *fresh* clone gets the timer from the first install, and only an existing
deployment needs the manual step.

**The move to `/srv` bends it the same way, and deliberately.** The deployer re-renders
units but never relocates, so this code can reach a server and change nothing until
somebody runs `install.sh` by hand. Relocating a live deployment underneath a running
service is not a decision a five-minute timer should be making unattended at 3am. The
cutover is in `docs/deployment-setup.md`; it is reversible, because the relocation copies
rather than moves.

**The deployer runs as root, the app does not, and the installer now works the same way.**
Both need root — one to restart the unit, the other to create an account and write to
/etc — and both drop to the checkout's owner for every command touching git, the
virtualenv, the database, or that account's home. Doing any of it as root leaves
root-owned files the unprivileged service can no longer write, which surfaces later as a
service that starts and then cannot save anything.

That drop lives in `setup.system.service_run` and `rollout.commands.run_step` delegates to it. One copy on
purpose: two spellings of "become the service account" is two places for it to drift, and
the drifting one would be creating root-owned files in a directory the service must
write. It uses `subprocess`'s own `user=` rather than `runuser`, because runuser opens a
PAM session and PAM logs every one — three lines per command into the journal that is the
only place a bad deploy explains itself.

For the same reason `setup.system.service_user()` reads the *checkout's owner* rather than the
current euid — reading the euid would silently re-render every unit with `User=root` on
the first automatic deploy, handing an agent a root shell. Now that the checkout is owned
by the service account, that indirection is load-bearing rather than incidental.

**`setup/` imports nothing but the standard library**, and that is a constraint rather
than an aesthetic. It runs *before* a virtualenv exists, because one of the first things
it decides is whether this checkout is where the deployment belongs — and building a few
hundred megabytes of environment in a directory it is about to abandon is the one cost
worth restructuring to avoid. `install.sh` therefore starts it with `uv run --no-project`
and a `PYTHONPATH`, and the environment is built afterwards, at the deployment, by the
account that will own it.

**Relocation copies rather than moves.** The checkout someone cloned is left exactly as it
was, so the operation needs no confirmation, breaks nothing if it fails, and leaves the
old database as a free point-in-time backup; rolling back is re-running the old
installer with `WORKBENCH_DEPLOYMENT_ROOT` pointing at itself. A deployment already there
and already owned by the account is handed off to rather than copied over, which is what
makes re-running the *abandoned* checkout's `install.sh` harmless — and somebody will,
because that is the directory they remember.

### Known trap: self-deployment

Workbench is intended to eventually be developed inside Workbench, and a task ending in
"restart the workbench service" would kill the process serving the request.

**Half of this is now handled.** Deploys run from their own systemd unit, so the restart
they trigger lands on a different cgroup and cannot kill the deployer — and since the
timer owns deployment, nothing has to reach back into the app to trigger one at all.

The web tier is now a pure reader, and the runner is a separate process reached only by
a run id: `python -m workbench.runs.runner <id>`. Every event is committed as it happens,
so a run that dies halfway is still legible, and the runner catches SIGTERM to record
`cancelled` rather than vanishing.

**But `start_new_session=True` is not enough on its own, and this changes what the runs
slice has to do.** A new session detaches a process from its process group; it does not
move it out of the unit's control group. systemd's default `KillMode=control-group` kills
*all remaining processes in the cgroup* on unit stop, so a runner spawned by the app is
still killed by a deploy restarting that app — verified in `systemd.kill(5)` rather than
assumed. Deploys land every five minutes with nobody watching, so this would be routine,
not rare.

**Settled: one systemd unit per run.** `workbench-run@<id>.service`, started over D-Bus by
the app and therefore in its own control group, so a deploy restarting the web service
cannot reach it. Chosen over a transient user scope not for the deploy problem — either
would do — but because a unit is a *job*: addressable, inspectable, stoppable, and
resource-limited, which is the shape this grows into when work starts being dispatched to
other machines.

Two things that are easy to get backwards. A unit is not remote dispatch; systemd is an
init system, not a scheduler, and what makes another machine cheap is `runs.executor` plus
an opaque `runs.handle` — a third `Executor` implementation, not a different init system.
And unit-per-run does not *require* polkit: a named unit in the user manager needs no
privilege, but only gets the controllers that manager was delegated (`memory pids` here —
no `cpu`, no `io`, and no device policy), which rules it out for the heavy jobs this is
for.

**`docs/running-agents.md` is the long version** — what a run consists of, why a process
group is not a control group, and what each option costs. Worth reading before that file,
because the runner looks over-built until the cgroup behaviour is clear.

## Open questions

Unresolved. Recorded here so they are not rediscovered later.

- **Agent sessions are directory-scoped — for one backend.** Claude's resume token is
  keyed to the directory it ran in, which conflicts with "worktrees are disposable":
  deleting a task's worktree orphans the `resume_token` its runs point at. Per-task
  worktrees narrow this but do not close it. Some SDKs expose a pluggable session store,
  which would let those live in our own SQLite instead of on disk. Worth noting that the
  local backend has no such problem and not because it solved one — it had to keep the
  transcript itself, since a `/chat/completions` endpoint remembers nothing, so the
  conversation is a file under `data/sessions/` that no worktree owns. That is what the
  fix for Claude would look like if an SDK ever allows it.
- **Polling is how the stream tails.** There is no in-process signal available: the runner
  is a different process in a different cgroup, and SQLite has no LISTEN/NOTIFY, so the
  table is the only thing the two share. Once per second per open page is fine at this
  scale and would not be on a busy one.
- **`setup_command` is per project, but the need is per worktree.** A project whose setup
  is "symlink `.env` and the venv from the main checkout" cannot express that as one
  command without knowing the source path.
- **How much does the dedicated account actually bound?** It now exists — the service
  runs as `workbench`, which owns `/srv/workbench` and nothing else and has no sudo — so
  the blast radius is bounded to files recoverable from GitHub, plus the credential in
  that account's home, which model-authored shell commands can still read. That last part
  is inherent to running an agent on a subscription and is not fixed by any account
  boundary. What is genuinely untested is whether the bound holds in practice, because no
  agent has yet run on the real server.
- **Does the agent work under `ProtectSystem=strict`?** The credential paths are now
  granted explicitly (`~/.claude`, `~/.claude.json`, `~/.ssh`), but every one of those was
  reasoned about rather than observed — no token has been refreshed on this machine. The
  doctor reports `unknown` rather than crying wolf if the probe cannot run, and the fix
  for anything missed is one more `ReadWritePaths` line.
- **Is `tailscale serve status` readable by a non-operator account?** The banner's check
  runs as the service account, which is not the tailnet operator. If it turns out to need
  that, the check degrades to `unknown` and the fix is
  `sudo tailscale set --operator=workbench`.
- **Is "no commits" a failure?** A run where the agent correctly concludes nothing needs
  changing produced no pull request, but calling that `failed` reads as a malfunction when
  it was judgement. Probably wants a third outcome.

  The local backend has since taken a position on half of it, and deliberately in the
  narrower place: it refuses a self-reported `finished` while the worktree is exactly as
  the run found it, because a small model claims to have finished things it has not
  started. That is a backend distrusting its own model, not Workbench deciding what
  `finished` means — which is still this question, still open, and now with evidence that
  the two cases ("nothing needed doing" and "nothing was done") are told apart by asking
  the agent rather than by counting commits.
- **Rate-limit readings are only as fresh as the last run.** The panel updates when a
  backend reports a reading, and nothing else asks. A one-turn probe session does emit
  one — measured, it works — but it costs about 11,600 cache-creation tokens a shot,
  because the CLI rebuilds its system prompt and tool definitions every fresh session.
  That rules out a timer: probing every fifteen minutes would spend a substantial slice
  of a five-hour window measuring that window. Wants on-demand refresh past a staleness
  threshold, default off, and a `rate_limit_readings` table — a probe has no run to hang
  events on, and that table would also retire the `json_extract` scan. Note that
  `utilization` was null in both real samples, so the percentage bar is the optional
  extra and the status is the primary signal.

- **How long should a disconnected stream hold the GPU?** Sunshine runs a prep command's
  `undo` when the app is *quit*, never when a client merely *disconnects* — deliberately, so
  a dropped connection does not kill a running game. Workbench's switch is latched by the
  `do` half, so a television switched off at the wall leaves `workbench-gaming` active and
  the node advertising no inference, indefinitely. Proven live: quitting properly
  (`moonlight-qt quit <node>`) runs the undo and restores Ollama within a second; killing
  the client does not, ever.

  **The "always quit" workaround is now dead, which promotes this from tidiness to a real
  cost.** That advice rested on quitting actually working, and with the CLI client it does
  not: `moonlight quit <node>` connects and then hangs indefinitely, returning nothing.
  Worse, run as the wrong account it silently mints a *new* client identity
  (`Generating certificate...done`) and asks the node to quit as a stranger, which the node
  correctly ignores — a failure that looks exactly like the command not working. So every
  way of ending a stream now leaves the switch latched, and the only reliable release is
  `systemctl stop workbench-gaming` on the node itself. Found within minutes of the first
  real use.

  Four shapes, and the last is new and probably right. A timeout on the switch trades "a
  game paused for lunch loses its GPU" against "an unattended node is lost until someone
  notices". Polling Sunshine for whether a client is connected puts a reader on a second
  machine's state, which is what nodes were built to avoid. Documenting "always quit" is
  what `input_idle_seconds` already argues against — and no longer works anyway.

  The fourth: hang the release off **the client unit's own lifecycle**, with
  `ExecStopPost` on `workbench-client.service` telling the node to release. systemd knows
  when that unit stops for *any* reason — a clean stop, a killed process, a crash, a
  reboot — which is precisely the signal Sunshine's prep-command mechanism cannot give us,
  because it only ever hears about the app and never about the client. It puts the
  knowledge on the machine that actually has it. It does not cover a client that is
  *powered off* mid-stream, so it wants pairing with a timeout rather than replacing one.

  Note the failure is bounded rather than permanent: the unit has no `[Install]` section,
  so a reboot clears it.

- **Event log growth is unbounded.** Every tool call of every run is a row, kept forever.
  Fine now; wants pruning before it is not.
- **Whether a parent task's status should derive from its children.** Currently
  independent, with a `2/5` progress count shown instead.
- **Should the server hold a long-lived token instead?** `claude setup-token` mints one
  (inference-only scope, supplied as `CLAUDE_CODE_OAUTH_TOKEN`), which is the shape a
  headless box wants and would retire the fortnightly re-login entirely. It bills the
  subscription, so it is untouched by `API_CREDENTIAL_VARS` stripping, and it would ride
  the `EnvironmentFile` mechanism `/etc/workbench/env` already has. Against it: that
  moves the credential out of the service account's home, which is currently what makes
  "which account pays" concrete rather than ambient.
- **No deploy has ever failed on the real server.** Every refusal path — dirty checkout,
  crash-on-boot preflight, migration failure — is proven on CI runners and in unit tests,
  never on this machine. The first genuine bad deploy is still an unknown. A *run* has now
  failed there, at authentication, which is what the credential-window check above came
  from.

### Answered by the schema and deployment slices

Kept because the reasoning is load-bearing, and because a stale "open" question is worse
than no list at all.

- **Does the agent SDK work on Python 3.14, and does it need a CLI on `PATH`?** Tested
  against `claude-agent-sdk` 0.2.139: installs cleanly, and the wheel bundles a native
  binary that `_find_cli()` prefers over anything on `PATH`. Verified under
  `env -i PATH=/usr/bin:/bin`. So no Node and no separate install — but note this is one
  backend's answer, and the question returns for any other.
- **One worktree per task, or per run?** Per task. `branch` and `worktree_path` are on
  `tasks`, because a plan run and the execute run after it share a resume token that is
  scoped to the directory it ran in.
- **Blocking `sqlite3` in async handlers.** Route handlers are sync `def`, which FastAPI
  runs in a threadpool. The one `async def` endpoint will be the event stream, reaching
  the database through `asyncio.to_thread`.
- **SSE replay.** Done, and it is the reason `run_events` is numbered per run rather than
  globally. A reader says how far it got — through `Last-Event-ID` on reconnect, or `after`
  on first load — and gets the rest exactly once. A phone that sleeps through half a run
  loses nothing, and reading a run back a week later is the same query with a different
  number in it.
- **Nothing caps concurrency.** `max_concurrent_runs` defaults to 5, and `start` reaps
  before checking it — otherwise a run killed mid-flight holds a slot forever and the cap
  becomes a way to lock yourself out. A project's own conversation is not counted: it is
  the chat beside the tree, one per project, and it must neither queue behind task runs
  nor stop them starting. A task's Discuss conversation is counted, because it is work on
  that task.
- **Store token and cost per run.** `runs.total_cost_usd` and `runs.num_turns` exist. A
  backend that reports neither leaves them null rather than zero.
- **`open/active/done` has nowhere for a failed or cancelled run.** Task statuses are
  open/active/blocked/done/cancelled; runs are
  queued/running/awaiting_review/succeeded/failed/cancelled, with `awaiting_review` the
  one non-terminal pause.
- **A fresh worktree is not a working checkout.** `projects.setup_command` is where the
  answer goes, though see the open question above about its shape.
- **Large diffs will blow the summarizer's context.** Mostly evaporated: there is no
  separate summarizer, the agent writes its own summary while it still has the context,
  and only the diffstat is stored — bounded by file count rather than change size.

## Deferred

### Pipeline polish

Wanted, not urgent. Grouped because they are one change to how promotion works.

- **Squash-merge into `staging`**, so each pull request is one commit there — but
  **promote to `main` with a merge commit**, never a squash or a rebase. Only a merge
  commit leaves `staging` an ancestor of `main`, which is what advances the merge base.
  Measured after the first squash promotion: the next pull request would have shown 16
  files and 1,419 lines when 12 files and 1,071 lines actually differed, and that gap
  compounds each cycle. See `docs/learning-notes.md`.
- **Keep `staging` realigned with `main`.** Mostly falls out of the point above: once
  promotion uses a merge commit, `staging` is always an ancestor of `main`, so catching
  it up is a fast-forward rather than a force push. Automating even that would need a
  bypass actor on the `staging` ruleset, because its `pull_request` rule blocks direct
  pushes from workflows too — a lot of machinery for something the merge method gives
  away free. Probably not worth it.

### Later

- Recurring tasks and scheduled agents. The original motivation, but it needs the
  task/run loop working first. Lean toward an in-process scheduler over systemd timers —
  the app is always-on anyway, and a timer would need to reach back in over HTTP to hit
  the same "start a run" code path.
- Cross-project "what should I work on next" view.
- Optional GitHub Issues sync.
