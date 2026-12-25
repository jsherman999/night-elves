# night-elves

Drop tasks into a queue during the day from the CLI, a web form, or a text
message. Overnight, local models on the Mac Studio work through them. As the
billing cycle runs out, leftover Claude API credit is spent on planning,
review, and the hard tasks instead of expiring unused.

The default Studio profile runs locally. Mistral 5 Nano handles coding, answers,
research and documents. Qwen4 routes tasks and checks claims. Inkling 2 Mini
tries small edits with tests. [Install the stack](#install) or see the
[model settings and results](#studio-model-settings).

The queue itself uses the Python 3.11+ standard library. The agent tier also
needs OpenCode v2 and the sandbox runtime. The diagrams and spending rules
below show the Studio with optional hosted backends enabled.

## How it works

```
 CLI ──┐                          ┌─ local      (Nano / Qwen4 / Inkling)
 web ──┼─► SQLite queue ─► nightly ┼─ claude_api (monthly API credit, metered)
 SMS ──┘                  run     ├─ claude_cli (`claude -p`, subscription limits)
                                  └─ codex      (`codex exec`, optional reviewer and
                                                 manager of the local agent)
```

What happens to a task, step by step, is drawn on the site's **Explain
workflow?** page (`/workflow`, linked from the queue and the dashboard), where
the boxes name the backends and models your own `config.toml` routes to. The
same three figures for the setup described here:

![How a queued task reaches the written-answer path or the agent path](assets/workflow-routing.svg)

![How a written answer is produced, reviewed, retried and escalated](assets/workflow-answers.svg)

![How an agent task is worked, checked, reviewed, retried and escalated](assets/workflow-agents.svg)

Green runs on the Mac and is free, blue is a flat-rate plan (claude.ai or
ChatGPT), yellow is the Claude API and is billed, red is a failure.
`python -m elves.workflow assets` redraws the files.

Every model call is written to a `spend` ledger. The API credit is paced from
that ledger, so the dispatcher always knows how much is left and how many days
remain.

| Mode | When | Planner | Executor | Reviewer |
|---|---|---|---|---|
| conserve | first half of the cycle | none | local | codex if enabled, else a local model |
| pace | second half | frontier | local | frontier (local if tonight's allowance is gone) |
| endgame | last 7 days | frontier | frontier for priority 1-3, else local | frontier |

In every mode:

- A task with `--tier frontier` goes straight to the frontier model. If there is
  no allowance left tonight it stays queued.
- A task with `--tier agent` goes to an agent with tools, in a sandbox: the local
  agent first if one is set up, else Claude Code (see [Agent tier](#agent-tier)).
  Its work is accepted only when its own check passes.
- An `auto` task is sized up once, before its first run, by a short call to the
  local model (`roles.classifier`; `"off"` turns it off). One that needs tools
  (clone, build, test, change or push code, make files or media) becomes an agent
  task, and so does one that asks for a repository's code to be reviewed or
  searched for bugs, which takes a clone: reading it page by page over the web
  costs far more and sees less. One that needs current information from the web goes to `claude_api`,
  which searches and fetches pages itself (`server_tools`). When Claude has no
  allowance left tonight, the task goes to the local model if that can search
  (see [Local web search](#local-web-search)); if it can't, the task waits rather
  than be answered from memory. The rest are routed as below. The task page says
  what it was sized up as.
- A task can say when it's done (`--done-when`). The executor, the reviewer and
  the agent are all held to it; without one, the planner writes some.
- A task that fails locally twice is escalated to the frontier model. Failing
  includes a reviewer's FAIL, so local answers get a review even in conserve
  mode: by codex if it's enabled, else by `roles.local_review` (or the local
  model itself).
- "Frontier" means the API credit first. When tonight's allowance is used up,
  it falls back to `claude -p`, which normally runs inside its time window and up
  to its nightly run cap, so the subscription is fresh in the morning.
- Tonight's allowance is `remaining / days_left * burst`, capped per night.
  The allowance is checked before each call, not during one.
- One task may use at most `budget.max_usd_per_task` of API credit (default $3,
  `0` for no limit), counted across all its calls since it was last queued. A
  task at the limit fails at once with that reason, instead of retrying. Inside
  a long search-and-read call, Anthropic hands the turn back every ten steps;
  when the cost has reached what the task has left, night-elves has Claude
  write its answer from what it has gathered, without the tools, and the result
  says it was cut short. A call can still pass the limit by up to ten steps
  plus that last answer, so treat it as a brake, not an exact cap. It covers
  billed API calls only, not `claude -p` or agents on the subscription.
- Three failed attempts mark a task `failed`. A reviewer rejection is retried
  the same night with the feedback attached. A backend error costs the task one
  attempt and holds it until the next run, so an outage can't fail a task
  outright. A backend that errors three times in a row is skipped for the rest
  of the run. An agent that worked and then failed doesn't count towards that:
  the backend was up, and the tasks behind it still get their turn.
- An agent that runs out of time hasn't failed. Its files and its session are
  kept, the other tasks get their turn, and then it carries on where it
  stopped, up to twice per agent in one run. Each time counts towards moving
  the task to Claude's agent (`escalate_after`), not towards `max_attempts`.
  A task that runs out of time `limits.max_timeouts` times (default 4) is
  marked `failed`.

## Install

On a 128 GB Apple Silicon Studio, first install the
[local services](https://github.com/jsherman999/mac_studio_local_agent_setup#install-the-studio).
From a clean macOS account with the Xcode command line tools installed, run

```sh
mkdir -p ~/src && cd ~/src
git clone https://github.com/jsherman999/mac_studio_local_agent_setup.git
cd mac_studio_local_agent_setup
make prep
make models search opencode
cd ~/src
git clone https://github.com/jsherman999/night-elves.git
cd night-elves
./scripts/setup-studio.sh --smoke --launchd
export PATH="$HOME/.local/bin:$PATH"
elf list
```

The installer uses uv to install the editable queue with Python 3.12, installs
`srt` if missing and creates the missing settings and sandbox files under
`~/.night-elves`. It generates a random dashboard token in the private
`~/.night-elves/env` file on first install. Open [the queue](http://127.0.0.1:8377/)
on the Studio and sign in with that token. Enable the [LAN listener](#lan-dashboard-and-queue)
separately if needed. The model services stay on loopback.

- The installer checks the three model IDs and the active routing. `--smoke`
  exercises a sandboxed Nano coding task in a temporary queue. It checks the
  saved file and the actual provider recorded in the OpenCode session. It uses
  no hosted reviewer, production queue, notification or push destination.
- Fresh Studio installs enable [public research for local agents](#public-research-for-local-agents).
  Use `./scripts/setup-studio.sh --agent-web` to add the setting on an older
  install. This leaves existing choices in place. Both `--agent-web` and
  `--smoke` check search from the sandbox and verify rejection of loopback
  page requests when enabled.
- `--launchd` installs the web, due and nightly login agents for this checkout.
  Omit it for manual runs. The installer keeps existing settings, credentials,
  queues, jobs and plists. If a legacy model configuration fails validation,
  merge the [new settings](#studio-model-settings) before running it again.
- Without credentials the queue uses local backends, including for high
  priorities. Agents must pass the workspace check. Hosted manager review
  requires an explicit setup. Frontier-only jobs wait while those backends
  are disabled. The optional Jev reader and browser tools need separate installs.

### Enable supervised overnight work

For the Studio's independent review policy, install and sign in to Codex,
enable `[backends.codex]`, and set `agent_review = "codex"` and
`agent_handoff = "codex"` under `[roles]`. Add Gemini as a second choice with
`["codex", "gemini"]` after configuring its CLI and enabling its backend.
Enable `cmd_review` if you have that stand-in. Configured review requires a PASS.

To escalate high-priority jobs and retries to Claude Code, complete its login,
enable `claude_agent` and optionally `claude_cli`, then follow
[unattended sign-in](#unattended-worker-sign-in). Run `elf auth`. For paid API
use, verify the budget, cycle day and prices, set `ANTHROPIC_API_KEY` in the
private environment file and enable `claude_api`. Never put tokens in Git.
Set `github.owner` for [repository tasks](#github-account-for-repository-tasks).
After configuration changes restart the web service with
`launchctl kickstart -k "gui/$(id -u)/com.nightelves.web"`.

### Other local servers

For a manual installation use `uv tool install --editable .` on Python 3.11+
and copy `config.example.toml` to `~/.night-elves/config.toml`. Set each role
to a backend your machine provides or clear the optional role. Match
`opencode.example.json` and the sandbox files to the selected agents.
The Studio install script specifically checks the three Studio services.

## Use

```sh
elf add "Summarise the open issues in ~/notes/issues.md"
elf add -p 1 -t frontier "Design the schema for the access-review tool"
elf add -t agent "Capture 5 seconds of the Bluesky firehose to a JSON file"
elf add --override-hours "Check the latest release notes and summarize the changes"
elf edit 8 --override-hours           # run a queued Auto or Agent task now
elf add --at 01:30 -t agent "Record which hosts answer ping on the LAN"
elf add -t agent --done-when "a screenshot of each form is in shots/" \
        "Clone github.com/me/app, run it, and screenshot its forms with Playwright"
elf add --from 9 "Using these 3B2 notes, build a quick-reference page"
cat spec.md | elf add -
elf list
elf show 3
elf search 3b2 emulator # tasks whose prompt or result has every word
elf archive 3 4         # off the web page's recent list; results are kept
elf unarchive 3
elf budget              # mode, credit spent, tonight's allowance
elf run --dry-run       # show how each queued task would be routed
elf run                 # work the queue now
elf retry 3             # requeue a failed, cancelled or finished task
elf cancel 4 5          # take queued tasks out of the queue
elf edit 4 -t agent -p 2 --at 01:30    # also --prompt, --done-when, --now, --tonight
```

Only queued, failed or cancelled tasks can be edited. Use `--tonight` to
remove a scheduled time and leave the task for the nightly run.

### Run now

On **Queue → New task**, choose when the worker should pick up your task.

- **Nightly** joins the regular 1 AM queue on the Studio. This is the default.
- **Schedule** opens a required time field. Enter a Studio time such as
  `2pm` or a full date and time. Model hours still apply.
- **Run now** makes the task due immediately, even outside model hours.

On an existing queued task, open its number and tap **Run now**.
The worker checks every minute, prioritizes
these requests, and ignores backend hours for the next attempt. It finishes
any active job first. This works for all ordinary tiers, including GitHub
pushes. The equivalent commands are `elf add --now 'task'` and `elf edit ID --now`.
The older `--override-hours` option and API action are aliases.

The override is consumed when the worker claims the task. Usage limits and
review still apply. Edits and rescheduling clear a pending request. Scheduled
maintenance keeps its own timetable.

Results land in `~/.night-elves/results/<id>.md`, with a `digest-<date>.txt`
after each run.

### Nightly schedule

Run `./scripts/setup-studio.sh --launchd` once in your logged-in Mac session.
The nightly agent launches `scripts/nightly.sh` at 01:00. It reads the private
env file and wraps the queue in `caffeinate`. Keep the checkout in place.
If you move it, update the absolute paths in the installed nightly and due plists.

`caffeinate` only holds the Mac awake once the run has started. If the Mac
sleeps, launchd runs the job when it next wakes, so either stop it sleeping on
power (`sudo pmset -c sleep 0`) or wake it just before the run
(`sudo pmset repeat wakeorpoweron MTWRFSU 00:55:00`).

### Scheduled tasks

`--at` holds a task until a local time such as `01:30`, `1:30am`, `2pm` or
`2026-11-20 07:05`. A bare time means its next occurrence. Use a complete
`am`, `pm`, `a.m.` or `p.m.` suffix for the 12-hour clock. From the phone,
start the prompt with `at 1:30am` or send an `at` field to `/tasks`. Inline
times need a colon or a complete suffix. In `at 1:30 a quick audit`, the
prompt remains `a quick audit`.

A second launch agent, `launchd/com.nightelves.due.plist`, runs
`elf run --due-only` every minute. It only picks up scheduled tasks whose time
has come, and it is silent and sends no digest when there are none. If the
nightly run is busy, it leaves the task to that run, which takes due tasks
before anything else. The Studio installer includes this agent with `--launchd`.

What "at" means:

- It's "not before", accurate to about a minute when nothing else is running.
- Under normal hours Claude agent tasks wait for the 01:00–07:00
  window and Claude text tasks for 01:00–05:00. Local models run at any hour.
- A scheduled task that hits a backend error is retried 30 minutes later.
- Hosted run caps and API allowances count from local midnight. Scheduled
  daytime calls share the same allowance as the nightly run. The Studio's
  local models can run any number of jobs per day.

### Nightly Panzer War bot games

On the Studio, enable the built-in job in `~/.night-elves/config.toml`.

```toml
[jobs]
panzer_war = true
```

The existing workers schedule a task for 01:00 local time, once per calendar
date. The next task appears in the queue. **Skip this night** only cancels
that date. To stop the schedule, turn the setting off and cancel any remaining
queued game. No model, GitHub credential, push permission or agent checkout is
needed. The job uses macOS sandbox-exec and Node 26 on the worker.

Each run downloads the public `jsherman999/panzer-war` main archive and uses
the TypeScript engine and bots directly. The report records the revision and
flags offline runs that use a cached copy. The 100 games are divided across
all scenarios, currently five each. Seeds change every night. Any illegal
move, inconsistent replay, broken board invariant, timeout or unfinished game
fails the task. The report includes the failing scenario and seed.

To replay one game, open a Panzer War checkout at the report's revision and
substitute the reported scenario and seed in this command.

```sh
node --permission --allow-fs-read=. ~/src/night-elves/elves/panzer_soak.mjs s01 1000
```

#### Automatic repairs for reproducible failures

To enable repairs, set `panzer_repair = true` alongside `panzer_war = true` in
`[jobs]`. Both settings default to off. The soak itself uses no models. Repairs
use the configured coding agents, an independent command-line reviewer in
`roles.agent_review`, and the normal retry limits, budgets and time windows.

Prepare a private copy of the locked test tools once, using a trusted checkout
of `jsherman999/panzer-war` and the game's pinned pnpm version. Run these commands
from the game repository on the Studio. For a custom queue path, put
`panzer-tools` beside the queue database.

```sh
tools="$HOME/.night-elves/panzer-tools"
mkdir -p "$tools"
git archive HEAD package.json pnpm-lock.yaml pnpm-workspace.yaml \
  packages/pl/package.json packages/hex/package.json apps/web/package.json \
  | tar -xf - -C "$tools"
(cd "$tools" && pnpm install --frozen-lockfile --ignore-scripts)
```

When a dependency manifest or lockfile changes, refresh these tools from
the reviewed revision. Verification stops on a mismatch. No agent installs
dependencies as part of the host checks.

1. The failed soak stays visible and links to its repair tasks. Night Elves
   replays failing seeds on the exact game revision. Cached offline runs,
   runner errors and failures that do not reproduce remain in the report.
2. One repair is queued per failure type and action on that revision. The
   duplicate check survives restarts, retries, cancellations and later nights.
   Retry the linked task to revisit a failed or cancelled repair.
3. The agent works on a private copy of the failing revision. The host accepts
   changes to existing engine or bot TypeScript files and a new Vitest regression
   test. It reconstructs a clean project for verification and ignores agent
   commands. The new test must fail on the original code. The proposed fix must
   pass the failing seeds, lint, type checking, the complete test suite, a web
   build and the original 100-game soak. Failures go back to the agent with
   details. An unrelated failure in that batch also blocks acceptance.
4. A different workspace-capable reviewer must return a clear PASS. With
   publication disabled, **Done** means a local patch is available. Choose
   **Download tested patch** and check it against the reported revision with
   `git apply --check panzer-repair.patch`.

#### Automatic publication and live checks

The Studio can publish independently reviewed fixes for the Panzer War soak.
It needs the GitHub App installed on `jsherman999/panzer-war`, the Pages
workflow that emits `build.json`, Google Chrome in Applications and a private
Playwright install. From the Night Elves checkout, install the locked browser
tools alongside the queue database.

```sh
browser="$HOME/.night-elves/panzer-browser"
mkdir -p "$browser"
cp e2e/package.json e2e/package-lock.json "$browser/"
(cd "$browser" && npm ci --ignore-scripts --no-audit --no-fund)
```

Set `panzer_publish = true` under `[jobs]` alongside the two enabled settings.
The default is off. Only a repair linked to a failed soak is eligible. The
agent has no push target. After the checks and independent PASS, the host
fetches main using an App token restricted to repository contents. It applies
the reviewed patch privately and requires the resulting tree to match the
tested files byte for byte. If main moved, the release stops. A fresh soak of
the new revision can queue another repair. All pushes are fast-forward only.

The worker records the exact commit before pushing. It checks the remote
branch, waits two minutes and then checks Pages in Chrome at phone and desktop
sizes. The deployment revision and loaded asset hashes must match the receipt.
The first and last failing seeds play to completion (the same seed twice for
a single failure). Both games must match their local winners, stay within the
stacking limit and produce no JavaScript errors. Only then is the repair
**Done**. The task report records the commit, live link and outcomes.

The worker retries temporary push or live check failures up to five attempts
per step. A restart resumes from the saved commit. A live failure leaves the
push in place and marks the repair **Failed**. Requeue it to repeat the live
check without a new coding turn or push. Turning off `panzer_publish` pauses
pending releases and returns new repairs to local patch mode. Set
`panzer_repair = false` to stop repairs while continuing the regular soak.

### Web intake

```sh
. ~/.night-elves/env
elf serve               # manual start only, if the web LaunchAgent is off
curl -H "Authorization: Bearer $ELVES_TOKEN" -H 'Content-Type: application/json' \
     -d '{"prompt":"...","priority":3,"tier":"auto"}' http://127.0.0.1:8377/tasks
```

The main site binds to loopback. Reach it through Tailscale or a tunnel.
For access from home, see [LAN dashboard and queue](#lan-dashboard-and-queue).
`launchd/com.nightelves.web.plist` keeps both listeners running.

**In a browser**, open **Queue** to see running, waiting and recent jobs.
On a phone, select **New task** to open the submission form. The **Dashboard**
tab shows costs, model calls and logs. **Workflow** explains how a task gets
routed. The interface follows the device's light or dark appearance.

Select a task number to read its result, edit the prompt or settings, run it
now, cancel it or put it back in the queue. Results are shown formatted from their
Markdown (headings, lists, tables, code, links), with a link to the plain text.
Open [Artifacts](#find-and-download-artifacts) for previews, downloads and code changes.
The renderer is in `elves/md.py`: it escapes all source text, shows raw HTML as
text, and only links http(s), mailto and same-site paths. The sign-in is a cookie derived from
the token (HttpOnly, SameSite=Strict, Secure over HTTPS), so changing
`ELVES_TOKEN` signs every browser out.

**As JSON**, with the `Authorization: Bearer` header:

| Request | Does |
|---|---|
| `POST /tasks` `{"prompt", "priority", "tier", "at", "criteria", "from", "push_target"}` | queue a task (`criteria`: done when; `from`: `"9, 12"` or `[9, 12]`) |
| `POST /tasks` `{"prompt":"…","tier":"auto","override_hours":true}` | make the next attempt due now outside normal hours, omitting `at` |
| `POST /tasks` `{"prompt":"…","schedule":"at","at":"2pm"}` | choose the browser's `nightly`, `at` or `now` mode. Only `at` needs a time. Inline phone times still work with the nightly default. |
| `POST /tasks` as `multipart/form-data`, same fields plus `files` | queue a task with files |
| `GET /tasks` | the latest 100 tasks |
| `GET /tasks?q=3b2+emulator` | tasks whose prompt or result has every word, each with a `snippet` |
| `GET /tasks/<id>` | one task, with its result text and its files |
| `GET /tasks/<id>/f/<n>` | its nth file (1-based) |
| `POST /tasks/<id>` `{"action": "save", "prompt", "tier", "priority", "at", "criteria", "push_target"}` | edit it (`"at": ""` clears the time) |
| `POST /tasks/<id>` `{"action": "now" \| "cancel" \| "retry"}` | run it immediately outside model hours, cancel it, requeue it |
| `POST /tasks/<id>` `{"action":"override_hours"}` | backward-compatible alias for now |
| `POST /github/suggest` `{"prompt": "..."}` | suggest a default branch without approving a push (App mode) |
| `POST /github/suggest` `{"prompt":"…","automatic":true}` | preview the destination of a direct push instruction. Returns a null target for local work. |
| `POST /tasks/<id>` `{"action":"publish","target":"owner/repo@branch","oid":"..."}` | retry a failed App push for this exact reviewed commit |
| `POST /tasks/<id>` `{"action": "archive" \| "unarchive"}` | take a finished task off the recent list, or put it back |

A change to a task a run has already started returns 409.

### Dashboard

`/dashboard` on the web intake is one page
for what the elves are doing and what it costs:

- **Now:** the task being worked on and for how long, the queue, today's model
  calls and model time, the API credit used this cycle and today, and what
  today's subscription runs would have cost at API prices.
- **Services:** whether the local model server, SearXNG and the browser reader
  answer.
- **bhose resources** shows the last hour of download speed, disk writes,
  memory and database size. Expand **Hourly usage** for the last 24 hours.
  The web service samples once a minute, even with the dashboard closed.
- **Model runs:** time, cost and calls per day for the last 14 days, by backend
  (hover or tap a day for its numbers).
- **Backends:** whether each can run now and why not (its hours, its runs for
  today, tonight's allowance), with today's calls, tokens and time, and its
  cost for today, 7 days and the billing cycle.
- **Tasks** most recently changed, with failed tries, time, cost and last error.
  A task's number opens its page.
- **Model calls:** the latest 80 lines of the ledger.
- **Logs:** the end of `nightly.log`, `due.log` and `web.log` (the files launchd
  writes beside the queue), with a filter box.

Three things open a breakdown when clicked:

- **API credit** lists what was charged this cycle: one line per task and kind
  of call, biggest first.
- **Subscription usage** lists the same for today's runs that were not
  charged.
- **A backend's name** says what that backend is, how it is paid for and which
  roles it fills, with its totals, what kinds of calls it made in the last 14
  days, and its latest calls.

There are two kinds of cost on the page, and only one of them is money you
paid. A plain figure was billed to the API credit; only the `anthropic_api`
backend (`claude_api`) does that. A figure marked "unbilled" is what a
run on a flat-rate plan (`claude -p` on the claude.ai subscription) would have
cost at API prices, worked out from its token counts; nobody was charged it.
Local models cost nothing.

It reloads each minute while it is in front and scrolled to the top.
`/dashboard.json` gives the figures to a script with the bearer token.

With a `[services.bhose]` profile, Night Elves polls `/api/stats` on the first
configured loopback port. The `bhose` field includes the latest sample, minute
readings and hourly totals. Downloads count Jetstream and HTTP payloads.
macOS provides physical memory footprint and bytes written by the service and
dashboard processes. The database figure includes the SQLite write-ahead log.
Writes can far exceed net file growth as SQLite reuses pages.

The sampler stores counters in `bhose-resources.sqlite3` beside the queue and
keeps one day plus two minutes for rate calculations. Each interval counts
toward the hour it ends in. Gaps over two minutes and changed process identities
start a new baseline. A dash means the metric was unavailable. The first rates
appear after two samples. No post content is copied into the history.

### Trusted Tailscale devices

By default the main site requires a token. To recognize a specific phone or
computer through [Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve),
set all four fields in the existing `[web]` section and restart the web service.
Use the client's login and addresses from `tailscale status --json`.

```toml
host = "127.0.0.1"
public_url = "https://studio.example.ts.net"
tailscale_login = "you@example.org"
tailscale_ips = ["100.100.101.102"]
```

List individual device addresses, including their Tailscale IPv6 addresses
if used. Serve must proxy directly to the loopback listener. The main site
checks both the account and the device address on each request. A match
grants full control including GitHub approvals. A trusted phone can open
`/github` in a private tab without first signing in. The queue and dashboard
show **Trusted Tailscale device**. Each push still needs a target.

Use a trusted host. On macOS this requires the system Tailscale network
extension. Night Elves uses `lsof` to reject direct connections from programs
running as the same user, including task checks. Other local accounts still
need to be trusted. Never expose that listener on another
network interface or through a second proxy. Remove the device addresses and
login and restart the service to turn off automatic access. Previously issued
login cookies remain valid until sign-out or rotation of the main token.

### LAN dashboard and queue

The optional second listener supports three access levels. Its view token
always grants read-only access.

| Settings in `[web]` | Direct access on your home subnet | Other connections to the second listener |
|---|---|---|
| `view_port = 8378` | View token required | View token required |
| Also set `view_lan_subnet` | Read-only without a token | View token required |
| Also set `view_lan_control = true` | Queue control except GitHub publishing | View token required |

**Every device on a trusted subnet with full control can see files and logs,
run agents and use paid models.** With `push.lan_prompt_targets = true`, direct
home clients can also request owned repository pushes, edit and retry those
tasks and request configured services. This includes private repositories.
Other viewers remain read-only. App registration stays on the main site.
Traffic on this port uses plain HTTP. Only enable controls on a network you
trust. Keep guest devices off that subnet and avoid forwarding this port.

To set up the listener, generate a separate view token once if you need one.
Keep the existing token if already configured. It must be at least 12
characters and different from `ELVES_TOKEN`.

```sh
(umask 077 && echo "export ELVES_VIEW_TOKEN=$(openssl rand -hex 24)" >> ~/.night-elves/env)
```

For full control, put these entries in the existing `[web]` section of
`~/.night-elves/config.toml`. Use your own private IPv4 subnet.

```toml
view_port = 8378
view_lan_subnet = "192.168.40.0/24"
view_lan_control = true
```

Restart the web service with
`launchctl kickstart -k "gui/$(id -u)/com.nightelves.web"`.
Open `http://<mac-name>.local:8378/dashboard` or use the Mac's LAN IP.
Choose **New task** to submit a job with optional files, or **Queue** to
see waiting and recent jobs. The root URL opens the queue directly. Open a
task number to edit, run now, cancel, retry, resubmit or archive it as its
state allows. A running task stays locked.

Both ends of the connection must be on the configured subnet. The server
checks the host and port on each request and rejects forwarded requests for
token-free access. Task POSTs require a matching HTTP `Origin` header. Browsers
send it automatically. For a script, set it to the exact base URL, including
the port and excluding the trailing slash. Keep the main token off this
listener. The SMS webhook stays on the main site.

To turn off controls, set `view_lan_control = false` and restart. Read-only
viewers can see prompt excerpts, logs and results. Set `view_tasks = false`
to hide individual task pages from those viewers. Remove `view_lan_subnet`
to require a view token everywhere, or set `view_port = 0` to turn off the
listener. Restart after each change.

### Find and download artifacts

Open **Queue → task number → Artifacts** on the main site or the full-control
LAN dashboard. The section appears above the result when an agent has saved
files. **Attachments** holds the original inputs. Use **Run report** under
the result to download the saved Markdown response, checks and reviewer notes.

- Select **Preview** to read Markdown, inspect CSV or TSV tables, or view
  text and code. Images open directly. Use the download arrow to save the
  original bytes. HTML and scripts are displayed as escaped text.
- For more than five files, select **View all files** to search by name or
  folder. Bookmark `/t/<id>/artifacts` to go straight to the file list.
- **Download ZIP** packages the visible workspace files with their paths and
  executable permissions. This includes source files that did not change.
  Retries share a workspace, so files reflect the latest state. Wait for the
  run to finish for a stable copy.
- **View diff** opens the committed Git changes. Expand individual files or
  select **Expand all**, then use **Download patch** to save the changes.
  Consecutive Night Elves commits for the same task are compared against the
  source before its first attempt. If the task created the repository, the
  comparison begins with an empty tree. Other histories show the last commit
  against its parent. Workspaces without Git still support previews and ZIPs.

Read-only viewers cannot access these downloads. The file browser omits
`input/`, dependency and cache folders, links, most dotfiles and common key
or credential filenames. Keep secrets out of workspaces. The filters cannot
identify sensitive content inside an ordinary file.

The browser lists up to 5,000 files and scans up to 25,000 entries. A partial
listing or more than 2 GiB of files disables ZIP export. Text previews show
the first 256 KiB, tables up to 200 data rows and 50 columns, and images up
to 32 MiB. Diffs are limited to 2 MiB and 100 task commits. Larger files can
still be downloaded individually. The originals live in
`~/.night-elves/work/<id>/` on the worker.

### A task's page, resubmitting, and Guide / fix

`/t/<id>` separates **Task details**, **Run settings**, **Attachments** and
the **Run record**. The prompt and completion criteria expand as you type.
Use **Show all** to read a long field without scrolling inside it. **Discard**
resets unsaved changes. Save edits before selecting [**Run now**](#run-now).

While a task runs or approaches its scheduled time, the page refreshes every
30 seconds when visible and near the top. Editing pauses refresh. During a
retry, **Previous attempt** contains the earlier result and **Read feedback**
opens the review notes. If a due agent task must wait for a model's run
window, the page shows which backend can run next and when its window
opens. The run record lists model calls, timing, tokens,
costs, any plan and relevant log lines.

**Add instructions** appends a dated note to a queued task. For a finished
task, open **Revise and resubmit** to append instructions and queue a new
attempt. An agent keeps its workspace and session. The task runs at the next
nightly run unless you select **Run now**.

**Guide / fix** asks a frontier model to work out those instructions. It is
given the task, its outcome, errors, feedback, model calls, log lines and the
result, and replies with a short diagnosis for you and instructions written to
the model that will redo the task. The page shows the diagnosis and puts the
instructions in the box, where you can change them before sending; nothing is
resubmitted until you press the button. The guide is written in the
background and the page picks it up when it is ready.

`roles.guide` names the backend that writes guides. Left empty, it is Claude
on the subscription (`roles.frontier_sub`), and failing that the API while
tonight's allowance lasts. Because you asked for it, a command backend's hours
and nightly run count don't hold a guide back, but the call is in the ledger
(kind `guide`), so it counts towards that backend's runs for the day.

### Watching a run

Open a running task from the queue. **Where it is now** shows the current
step, backend and start time. The highlight follows the task through its
workflow. Tap the glowing step or select **Open the session log**. Keyboard
users can focus the step and press Enter or Space. The log updates every two
seconds while open. Clear **Follow** to read earlier lines. Finished tasks
show **Where it ended**. Panzer War repairs include the independent review,
publication and live checks when enabled.

Choose **Workflow → Preview a running task and its log** to try this while
the queue is idle. The example runs entirely in the browser and uses no
models. Pause and resume it at any step.

The authenticated task page reads `/t/<id>/live?from=<byte>`. The log in
`work/<id>.session.log` includes step changes, model replies, tool commands
and selected output. It can contain private task data. Treat it like a task
result. The oldest half is discarded once it exceeds 4 MB. Earlier tasks
have no retroactive log. The queue adds its stage column on first use.

### Using an earlier task's result

Every result is a Markdown file, `~/.night-elves/results/<id>.md` (an agent's
other files are in `~/.night-elves/work/<id>/`, listed at the end of that
file). To build on one, reference the task when you queue the next:

- `elf add --from 9 "..."` (repeatable, or `--from 9,12`)
- the web form's "Use results of tasks" box, or `"from": "9, 12"` in JSON
- from the phone or SMS, start the prompt with `from #9:` (or `from #9, #12:`)

Each result is attached to the new task as `task-<id>.md`: a copy taken at
queue time, so rerunning task 9 later doesn't change it. As a text file it is
pasted into the prompt for any tier, and an agent also gets it in `input/`. A
task that has no result yet can't be referenced ("#9 has no result yet"), and
results count towards the 200 KB of text a task can carry inline.

### Public research for local agents

On the Studio, Mistral 5 Nano, Inkling and Qwen4 can search and read public
pages while coding in OpenCode. Set this in `~/.night-elves/config.toml` to
enable the feature on an existing server or change `enabled` to `false` to
turn it off. Keep the URL on loopback and match your SearXNG port.

```toml
[agent_web]
enabled = true
search_url = "http://127.0.0.1:8888"
```

Night Elves gives the agent a temporary loopback URL in `ELVES_WEB` and
instructions for submitting a `search` or `read` field. A search sends
public keywords to the local SearXNG instance. A read performs a public GET
without browser cookies, user credentials, custom headers or JavaScript.
It checks every address on every redirect, connects to a validated IP and
preserves HTTPS hostname verification. Only standard HTTP and HTTPS ports
are allowed. The reader returns text and links or media metadata. It cannot
relay an audio stream or act as an application dependency.

The helper allows 32 requests per coding attempt, up to five redirects per
read, 1 MiB of source and 16,000 characters of page text. It closes before
the independent CHECK. Reviewers, maintenance repairs and tasks recognized
as offline receive no helper. The agent's sandbox rules still govern direct
connections, credentials and filesystem access. Keep sensitive data out of
search terms and URLs. Public results are untrusted input.

**Diagnosing a stopped run**

- **Network blocked** means the sandbox repeatedly refused connections or
  the agent reported a required source was inaccessible. After three
  sandbox denials without an observed successful web request, the worker
  stops the coding process, records the work as failed, and preserves the
  workspace for manual retry. A website returning HTTP 403 alone does not
  trigger this cutoff. Supply usable sources or fix the access issue before
  retrying. Check the saved GitHub destination on the task.
- **Work incomplete** means the agent reported unfinished work. A successful
  local demo or test cannot establish that an external integration works.
- **Verification failed** means the independent CHECK ran and failed. Open
  feedback for the command and output. **Authentication required** indicates
  a worker login problem. **Time limit reached** records a timeout separately.

The task page and digest summarize the reason. The session log retains
tool output and the previous attempt remains visible while a retry runs.

### Local web search

A local model answers from memory unless it is given a way to look things up.
Point its backend at a [SearXNG](https://docs.searxng.org/) instance with JSON
output enabled:

```toml
[backends.nano]
search_url = "http://127.0.0.1:8888"
```

Handed search tools and left to itself, a local model searches once, opens a
page or two, fills in the rest from memory and says it checked everything. So
night-elves runs the research in stages (`elves/research.py`), and checks in
code whatever code can check:

1. **Plan.** The model lists the searches to run, or says the task needs none
   (then it is answered directly, and the result says so). A task sized up as
   needing the web is always researched.
2. **Search and pick.** night-elves runs the searches; the model chooses which
   results to open. Pages the task itself names are read first.
3. **Read.** One page at a time, the model writes notes, each with a quote from
   the page. Each note needs a matching quote to be kept. Links the model
   wants to follow are followed only if they are on that page, and go ahead of
   the other results, so it can go a level deeper.
4. **Write.** The model writes the result from the notes alone.
5. **Trace the links.** Every URL in the result is either a page that was read,
   a link seen on a page or in the results (these are tested: does anything
   answer?), or from nowhere. Dead and from-nowhere links go back to the model
   to be removed.
6. **Check the claims.** In a call of its own, the model (or the backend named
   by `check_with`) compares the result with the notes; unsupported claims go
   back to be corrected. The corrected answer is checked again. An unreadable
   verdict, unresolved claims or dead or invented citations fail the attempt.

If fewer than `min_pages` pages gave useful notes, the attempt fails ("research
came up too thin") instead of producing a thin answer; on the `auto` tier two
such failures escalate the task to Claude. Under each result is a research
record written by night-elves, not the model: the searches, the pages notes
came from, what couldn't be opened, where the cited links came from and what
the claim check found.

Settings, on the backend, with their defaults:

```toml
max_queries = 6      # searches planned
max_pages = 10       # pages opened; a third of them are kept for followed links
min_pages = 2        # fewer with useful notes is a failure
page_chars = 12000   # of a page per reading call
page_parts = 2       # reading calls per page (so 24,000 characters are read)
max_probes = 12      # cited links tested for being there
check_with = "qwen4" # check local research claims against the notes

[backends.nano.extra]         # added to every request to this backend as it is
reasoning_effort = "low"       # already set on the Studio server
```

A research task makes a dozen or more model calls and takes minutes, not
seconds. Pages are fetched by `elves/webtools.py` (standard library only):
http(s) only, at most 3 MB, and only from hosts that resolve to public
addresses, redirects included, so a page can't steer a fetch into this Mac's own
services or the LAN. Files that aren't text (archives, PDFs) count as existing
but aren't read.

#### Pages that need a browser

The plain fetch gets nothing from a page that is drawn by JavaScript. Point the
backend at a [Jev browser service](https://github.com/jsherman999/jev_local_web_seatch-)
and those pages are read in a real, headless Chrome instead:

```toml
[backends.nano]
reader_url = "http://127.0.0.1:8776"
reader_pages = 4      # browser reads per task
reader_timeout = 90   # seconds each
```

The browser is tried only when the plain fetch is refused (HTTP 401, 403, 429
and the like) or an HTML page comes back with under 400 characters of text, and
never for the link probes of stage 5. It is asked to dismiss a consent banner
and stop: no following links, no forms. What it read goes through the same
stages as any page, and the research record says which pages were read that
way and why. The service's bearer token is read from `$ELVES_READER_TOKEN`
(put it in `~/.night-elves/env`); it is removed from what agents and their
checks are given, so a check, which may reach localhost, can't use the browser
to reach the internet.

What it doesn't do: get past a bot check. Cloudflare and its like turn a
headless browser away too, and on the Studio Stack Overflow, Reddit and npm all
answered with a "verify you are human" page. Those reads are refused (the
record says "the site's bot check stopped the browser too"), so such a page is
never handed to the model as the page. And the browser, unlike the plain fetch,
is not held to the public internet: the URL is checked before it is sent, and a
read that passed through a private address is thrown away, which keeps that
page's text from the model but can't stop the request being made. Each read
sends the page to TypeSafe (Jev's model) and costs a fraction of a cent.

Two limits remain. The checks catch invented links, misquoted pages and claims
the notes don't support; they can't tell whether the right pages were found or
whether a page is itself wrong, so a local model's research is still a draft.
And the model reads untrusted pages while holding the task's text: it can't run
anything, but a hostile page could in principle steer which links get fetched.
Don't give this tier secrets alongside open-ended browsing.

### Finding and archiving past tasks

To find the number of a task to build on, search by keyword: `elf search 3b2
emulator`, the search box above the queue on the web page, or `GET
/tasks?q=...`. A task matches when its prompt or its result file contains
every word (case is ignored; the first 2 MB of each result is read). Matches
are listed newest first with the text around the first hit. On the web page,
each match that has a result gets a Use button, which adds its number to the
form's "Use results of tasks" box.

A finished, failed or cancelled task can be archived: the Archive button on
its row under Recent or on its page, or `elf archive <id>`. That only takes it
off the web page's recent list. The task, its result file and its workspace
stay on disk, so it still turns up in searches (marked "archived"), still
opens at `/t/<id>`, and still works with `--from` / `from #9:`. "Show archived
tasks" under Recent lists them with an Unarchive button; running an archived
task again also brings it back.

### Files and images

A task can carry up to 20 files of any type: a screenshot to build something
from, a CSV to analyse, a PDF to summarise, a log to dig through. Attach them
with the form's file picker, `elf add -f data.csv -f notes.md "..."` on the
Studio, `curl` from anywhere on the tailnet:

```sh
curl -H "Authorization: Bearer $ELVES_TOKEN" -F 'prompt=Find the outliers' -F tier=agent \
     -F files=@sales.parquet -F files=@notes.md https://<studio>.ts.net/tasks
```

or an iPhone share-sheet Shortcut. `scripts/make-shortcut.py https://<studio>.ts.net`
builds and signs a ready-made one, "Send to Elves" (it needs macOS signed in to
iCloud). Open the file to import it; Shortcuts asks for the token then, so the
file itself holds no secret, and iCloud syncs it to the phone. To build it by hand:

1. New Shortcut, turn on **Show in Share Sheet**, receiving **Images** and **Files**.
2. **Ask for Input** (text): "What should the elves do?"; **List** `agent`, `auto`,
   `frontier` and **Choose from List**.
3. **Get Contents of URL**: `https://<studio>.ts.net/tasks`, method POST,
   header `Authorization: Bearer <ELVES_TOKEN>`, request body **Form** with
   `prompt` = Provided Input, `tier` = Chosen Item, and `files` as a **File**
   field set to Shortcut Input. (`images` is accepted too.)
4. **Get Dictionary Value** `message`, then **Show Notification**. Errors carry
   a `message` too ("Not queued: ..."), so failures show up the same way.

With a bearer token the reply is JSON (`{"id", "files", "message"}`); the
browser form gets the queue page. Uploads are streamed to disk, so size is
limited only by `[web] max_upload_mb` (2048 by default) and free space. A
multipart upload requires a bearer token or sign-in cookie on the main site.
The [LAN listener](#lan-dashboard-and-queue) checks the direct connection and
request origin. Both check access before reading the upload.

Each file gets a kind when it arrives, and the kind decides who can work on it:

| Kind | What | Who |
|---|---|---|
| text | UTF-8, up to 200 KB for all of a task's text files together | any tier: pasted into the prompt |
| image | PNG, JPEG, GIF, WebP, HEIC (converted to JPEG; shrunk past 2048 px or 3.75 MB with `sips`) | Claude, or the local vision model |
| pdf | up to 30 MB | Claude, or the local vision model up to 20 pages |
| data | anything else, or text past the 200 KB budget | `agent` only |

**Local vision.** The `nano_vision` backend takes images and PDFs of up to
20 pages. The Studio uses it first for `local` and `auto` tasks. Qwen4 is the
local fallback. When enabled, Claude can take over an auto task after two
failed attempts or for priority 1–3 tasks in the endgame. There is no planner or reviewer for these,
since they couldn't see the images. Images go as data URLs in the OpenAI
format; PDF pages are rendered to PNG by `elves/pdfpages.swift`, which is
compiled with `swiftc` the first time a PDF arrives (macOS with the Xcode
command line tools) and also counts the pages at intake. Without a vision
backend, `local` refuses images and PDFs and `auto` sends them to Claude.

Queue a task with data files explicitly as `agent`. The agent gets copies
in `work/<id>/input/`, made
with APFS clones so a big file isn't stored twice and the original stays
untouched. The frontier model gets images and PDFs inline through the API, or,
on the `claude -p` fallback, as files in the attachments folder it runs in.

Files are stored in `~/.night-elves/attachments/<id>/` under generated names
(`2-sales.csv`: the position, then the upload's name with anything outside
`A-Z a-z 0-9 . _ -` replaced), and listed on the task's page. Images show as
thumbnails; images, PDFs and text open in the browser, and everything else
(HTML and SVG included, which are treated as text or data) is shown as plain
text or downloaded, never run. SMS intake is text only.

### SMS intake

Two ways:

- **Through an agent gateway.** If Hermes Agent (or similar) already answers
  your texts, have it run `elf add --source sms "<message>"`.
- **Twilio-style webhook.** Point the number's webhook at
  `https://<your-tunnel>/sms?key=<ELVES_TOKEN>` and list your phone number in
  `web.sms_allow`. Start a message with `!` for priority 1, `opus:` to
  request the frontier tier, `agent:` for the agent tier, `at 1:30am` to
  schedule it, or `from #9:` to attach task 9's result. These can be combined
  in any order. The same shorthand works
  for prompts posted to `/tasks` without a `tier`.

### Morning digest

Set `[notify].argv` to any command that can deliver text. For iMessage, use
`scripts/imessage.applescript` with the recipient's phone number or Apple ID:

```toml
[notify]
argv = ["osascript", "/Users/YOU/night-elves/scripts/imessage.applescript", "+16125550123", "{text}"]
```

Set `[web].public_url` to the address the phone pages are reached at (your
Tailscale name, for example) and each finished or failed task in the digest
gets a link to its result page.

Messages must be signed in to iMessage on the Mac that runs the queue. If it
is signed in to your own Apple ID and the recipient is you, the digest lands
in your conversation with yourself, which iOS doesn't notify for. The
first send from launchd asks for permission to control Messages: approve it
on that Mac's screen (Screen Sharing works), or allow it later in System
Settings > Privacy & Security > Automation. Until then the send fails, the
failure is logged, and the digest is still written to the results folder.

## Backends

| Type | Use for | Cost tracking |
|---|---|---|
| `openai_compat` | any OpenAI-compatible local server | tokens only |
| `anthropic_api` | Claude API key | dollars, from token counts and your prices |
| `command` | any CLI that takes a prompt and prints an answer | runs per night; tokens (and API-price estimates, where the tool gives them) with `output = "claude-json"`, `"opencode-json"` or `"codex-json"` |

Every call's time, tokens and cost go in the ledger, and each finished or failed
task shows them in the web UI: wall-clock time over all attempts, tokens in and
out, the API credit billed, and, for subscription runs (`claude -p` with
`--output-format json`), what the same work would have cost at API prices. Local
models cost $0.

`claude_api` runs with thinking on (Opus can't turn it off), and thinking counts
against `max_tokens`, so keep that high (32000): at 8192, hard tasks used the
whole budget thinking and came back empty. An empty reply now says why (out of
tokens, or declined). `effort` sets how hard it thinks, and `fallbacks` (on
unless set to false) reruns a declined request on another model.

A `command` backend passes the prompt as an argument where `{prompt}` appears
in `argv`, or on stdin if it does not. Nothing goes through a shell.
`ANTHROPIC_API_KEY` is removed from its environment, because `claude -p` bills
the API key instead of your subscription when the key is set, and the ledger
would record that spend as $0. Set `env_unset` on the backend to change the
list.

### GitHub account for repository tasks

Set `github.owner` to the GitHub login that “my repos” refers to. An explicitly
named owner or URL takes precedence. The account hint follows GitHub tasks
through retries, reviews and handoffs. It grants no push permission.

```toml
[github]
owner = "your-login"
# Optional command shown to agents for listing public repositories.
# Use a read-only helper installed on your worker that follows pagination.
# inventory_command = "python3 ~/.agents/skills/github-repos/scripts/list_public.py"
```

The optional [GitHub repositories skill](skills/github-repos/SKILL.md)
includes a public inventory helper that checks ownership and follows every
page without credentials. To install a fresh copy from this checkout, use
the same login as `github.owner` and uncomment `inventory_command` above.

```sh
mkdir -p ~/.agents/skills
cp -R skills/github-repos ~/.agents/skills/
printf '%s\n' 'your-login' > ~/.agents/skills/github-repos/owner.txt
python3 ~/.agents/skills/github-repos/scripts/list_public.py
```

Night Elves keeps the helper out of the instructions when a task has attachments,
so an audit of a supplied snapshot can stay offline. Command backends drop
GitHub token variables and the SSH agent socket by default.

## Agent tier

Most tasks are text in, text out. A task queued with `--tier agent` instead
runs an agent with tools, so it can run commands, write files and fetch from
the network. The classifier can also select this tier for an auto task.
Two common options are

- **The local agent** uses OpenCode inside the sandbox runtime. On the Studio,
  Mistral 5 Nano takes routine coding, precision work and repairs. Inkling 2 Mini
  tries qualifying small edits with tests. Both can run at any hour without
  a daily quota. Each task still has its own retry and timeout limits.
- **Claude Code** (`claude_agent`): takes a task after the local agent has
  failed it or run out of time on it twice (`escalate_after`), and takes priority 1-3 tasks
  (`hard_priority`) from the start. Without a local agent it takes them all.

The `claude_agent` backend:

- runs in `~/.night-elves/work/<id>/`, and the result file lists what was saved there
- uses `--restricted`, so your user, project and local Claude settings,
  hooks and MCP servers are ignored, and the file tools stay in the workspace
- loads `~/.night-elves/agent-settings.json`, a copy of
  `agent-settings.example.json`: Bash runs in the macOS sandbox with writes
  limited to the workspace, reads of `~/.ssh`, `~/.config`, keychains and the
  night-elves secrets denied, network limited to `allowedDomains`, and no
  fallback to unsandboxed commands
- uses `--permission-mode dontAsk`, so anything not allowed is refused rather
  than waiting for a person
- never sees `ANTHROPIC_API_KEY` or `ELVES_TOKEN`, so it can't bill the API or
  queue tasks for itself
- stops after 200 turns, or after `timeout` seconds (90 minutes), when its
  whole process group is killed
- honors `max_runs_per_night` even when a user overrides the subscription
  window for an Auto task

It is set up to build small apps in one go: the allowlist covers PyPI, npm,
crates.io, GitHub and the common front-end CDNs; package caches (`uv`, `pip`,
`npm`, `cargo`) point into the workspace through the backend's `env` table;
`allowLocalBinding` lets it start a dev server and test against it; and the
instructions it gets ask for a README, a passing build and tests, and no
servers left running. The sandbox never lets it write `.git/config` or hooks,
so it can't `git init`; night-elves commits the workspace to git itself when
the task finishes, leaving out caches, `node_modules`, `target` and venvs. It can only use the toolchains already installed
(Node, Python via `uv`, Rust, Swift on the Studio), because it can't install
Homebrew packages. `allowLocalBinding` also lets it reach other services on
localhost, including the Nano endpoint.

On the Studio, `sudo`, writes to the home folder, reads of `~/.ssh` and
connections to unlisted hosts were all refused by the sandbox. A deny rule
alone is not a boundary (`sh -c "sudo …"` gets past it); the sandbox is what
stopped it. Add hosts a task needs to `allowedDomains`.

### Unattended worker sign-in

Local inference runs without a Claude or GitHub login. A Claude Code turn
uses the subscription. GitHub pushes run on the host after approval.
Use `elf auth` as the worker user to check the configured sign-ins without
submitting a task. The nightly digest includes warnings. A shell over SSH
can see a different macOS Keychain from a LaunchAgent. Test the same
`CLAUDE_CONFIG_DIR` and login context used by the scheduled job. Even
setting the variable to the usual folder can select a different Keychain entry.

For unattended Claude calls, set `use_setup_token = true` in both
`[backends.claude_cli]` and `[backends.claude_agent]`. Without a token file,
these use the existing Claude profile. To install or renew a
[one-year Claude token](https://code.claude.com/docs/en/authentication#generate-a-long-lived-token),
run this in a private terminal on a computer with Claude Code and SSH access.

```sh
./scripts/setup-claude.sh user@worker
```

Approve in the browser, then copy the token printed by `claude setup-token`
into the worker's hidden prompt. You can also run `elf auth --install-claude`
directly on the worker. Installation makes one small tool-free subscription
request and replaces `~/.config/night-elves/claude.oauth` atomically with a
mode-600 file on success. No restart is needed. Keep the token out of chat,
the global environment, prompts, git and launchd plists. The Claude process
receives it only at launch with subprocess credential scrubbing enabled.
Keep `~/.config` denied in every agent and check sandbox. Remove the file
to return to the interactive profile. Removing the file does not revoke a token.

`elf auth` reports the installation date and suggests renewal after 335 days.
The actual lifetime starts when the token is generated. The check cannot
detect early revocation without a request. For an interactive login the
warning starts ten days before the reported upper bound, when available.

A zero-token login failure keeps the prior session and costs no task attempt
or nightly slot. The dispatcher skips that backend for the rest of the run
and new timer runs observe a 30-minute cooldown. A second configured agent
can take over. With `limits.local_on_login_failure = true`, an eligible
agent job can instead use one local recovery per night during the affected
agent's window. This needs an available local worker and independent reviewer.
The normal checks, time limits and review still apply. Jobs with a push
target, pending review or only one remaining attempt or timeout stay on their
original policy. No paid API fallback is added.

### Pushing to GitHub

#### Connect a private GitHub App

For unattended publishing to one personal account, set these values in the
existing sections of the worker's `~/.night-elves/config.toml`. Replace
`your-login` with the same GitHub login in both sections.

```toml
[github]
owner = "your-login"

[push]
owners = ["your-login"]
github_app = true

[web]
public_url = "https://your-studio.your-tailnet.ts.net"
```

1. Restart the web service. Open **GitHub publishing** on the dashboard
   or visit `/github` on the signed-in HTTPS site. A private Tailscale URL
   works when the browser can reach it. Keep the browser on the same device
   during setup.
2. Sign in to GitHub as the configured owner and choose **Create GitHub App**.
   GitHub returns to the Studio with a single-use registration code. Finish
   this step within 30 minutes of opening the form. The App is private and
   requests Contents and Workflows write access. Workflows write access allows
   a reviewed change to modify GitHub Actions workflows.
3. Follow **Install** and choose your account. Choose selected repositories
   for limited access or all repositories to include future ones. Return to
   `/github` and check for **Connected**. `elf auth` also checks the installation
   and its permissions. Repository and branch rules still apply.

The Studio uses [GitHub's manifest flow](https://docs.github.com/en/apps/sharing-github-apps/registering-a-github-app-from-a-manifest)
to save the App identity and private key in `~/.config/night-elves/github-app.json`
with mode 0600. Keep this directory outside task workspaces and denied to all
agents, reviewers and checks. Never upload the file or paste its contents into
a task. The host obtains a [temporary installation token](https://docs.github.com/en/apps/creating-github-apps/authenticating-with-a-github-app/authenticating-as-a-github-app-installation)
for one repository per push. App mode never falls back to the worker's personal
GitHub login. Use **Manage access on GitHub** to change or remove the installation.
If the key is compromised, revoke it in the App's GitHub developer settings.

With `push.github_app = false`, the original host Git credential helper is
used. For that mode, run `gh auth login` and `gh auth setup-git --hostname github.com`
as needed. `github.check_host_login = true` checks the signed-in account
against `github.owner`. Both modes keep credentials outside the agent sandbox.
With `push.prompt_targets = true`, the host prepares the selected branch
using a single-repository read token. The sandbox receives a local Git bundle
or an initialized checkout for an empty repository. No token enters the checkout.
Without this option, supply an authorized clone for private work.

#### Persistent Studio services

Configure a Node service on the Studio in `config.toml`. The example file
shows a two-process setup. In the same job that requests a push, ask to
**start the app on the Mac Studio**. The destination must match the service
profile. Night Elves runs the check and requests an independent review of the
code, dependencies and runtime behavior before publishing.

After verifying GitHub, the host extracts that exact commit, installs locked
production dependencies with lifecycle scripts disabled, then runs the
configured Node entry points as per-user launchd jobs. Agents stop their
own test servers. Only the host starts the persistent services. Each program
must own its loopback port and return HTTP 200 with the configured marker.
Use **Retry Studio service** to check the GitHub revision and restart a failed
installation without repeating the coding turn or push.

Launch definitions live in `~/Library/LaunchAgents/com.nightelves.studio.*`.
Data and logs live in `~/Library/Application Support/Night Elves/Services/<name>`.
The runtime uses Node 26, scoped filesystem permissions, network access and a
clean environment. A failed health check restores the previous launch definitions.
Any configured Tailscale Serve route is managed separately.

#### Choose a GitHub destination

With the GitHub App and `push.prompt_targets = true`, ask directly in an
Auto or Agent task, for example **Fix the tests in jsherman999/demo and
push to main**. Auto switches to Agent for a push. Name one installed
repository and optionally specify a branch with `owner/repo@branch`. The
host checks App access and looks up the default branch when needed. If it
cannot resolve a push request, the form keeps the draft and asks for a
destination before the worker spends any model time. A link alone, a code
example, previous results and model output grant no permission.

The **GitHub destination** below the prompt previews the detected repository
and branch as you type. An explicit branch can be previewed on the Studio
without contacting GitHub. An omitted branch needs a default branch lookup.
Queuing rechecks the destination and App access. If the preview no longer
matches, the draft stays open for correction.

Expand **GitHub destination** to type a manual override, look up the default
branch for one repository in the prompt, or select **Keep local** to skip
publishing even if the instructions mention a push. A saved
destination survives edits, retries and handoffs. Changing repositories
requires updating the destination. Each new commit must pass checks and
independent review. Use **Run now with push** to supply a missing target on
a failed task and start another attempt. Direct LAN controls also need
`push.lan_prompt_targets = true`. Both prompt settings default to off.

The Studio retries temporary GitHub App lookup, token, fetch and branch-read
failures up to twice, normally after one and two seconds. Short GitHub
`Retry-After` delays of up to five seconds take precedence. Longer delays,
permission errors and rejected branches stop the operation. After an
interrupted push the worker checks the remote branch first. It retries only
the same reviewed commit if the branch can be read and does not match.
No new task or review is created by these retries.

The CLI accepts `--push-to` and `--keep-local`. The JSON API accepts
`push_target` and `keep_local`. With automatic targeting off, **Authorize a
GitHub push** is a one-time choice that must be renewed on edits and retries.

```sh
elf add -t agent --push-to owner/repo@feature/example 'Fix the tests and commit the change'
```

The agent commits in a clean, full clone on the approved branch and reports
`PUSH: <clone folder> <branch>`. App mode can also identify a single matching
clone directly inside the workspace. Night Elves pins its commit, runs the
check and requires an independent command reviewer to inspect and pass it.
The host imports the same commit from a sandboxed Git bundle into private
storage. It consumes approval before pushing. The host never runs Git inside
the agent's clone or force pushes. The task succeeds only when GitHub reports
the exact commit on the approved branch.

If publication fails, use the task's **Retry push only** after checking access
and branch rules. This reauthorizes only the saved commit, without calling the
agent. The private snapshot is removed after success or when edits or a new
run invalidate it. A changed remote history may require a fresh review.
Earlier blocked tasks without a reviewed snapshot need a new authorized run.

Without authorization the agent works locally. An unauthorized `PUSH:` line
or `BLOCKED: PUSH_TARGET` stops the task and preserves its files. Authorize
each repository and branch separately.

#### Night Elves browser soak

On the Studio, install Chrome and Node and run
`npm ci --prefix e2e --ignore-scripts` in the editable source checkout.
Enable App prompt targets. The Studio uses the following options in `[jobs]`.

```toml
night_elves_soak = "jsherman999/night-elves-soak@main"
night_elves_explore = true
night_elves_repair = true
```

Restart the loopback web service after changing the settings. Its controller
reserves one job per local date at 1 AM. Skip a queued date to cancel just
that occurrence. Clear the destination and disable both options to turn it
off completely. Panzer War has its own independent schedule.

The browser submits two tasks through the real queue. A signed submission
binds each to the active soak at insertion. A dedicated dispatcher runs
only these tasks while normal work continues. Both use the existing routing,
budget ledger and review policy. The worker skips active browser children
during pickup and crash recovery. A web restart marks interrupted checks
failed, preserving evidence and preventing duplicate publication.

The Auto check requires the exact numerical answer on both the first run
and the retry. The Agent checks a one-line marker and requests a reviewed
push to the dedicated test repository. The controller verifies the published
commit receipt, session logs and configured Studio services.

With exploration enabled, each night's task number seeds a reproducible
walk through an isolated queue. Playwright exercises phone and desktop
layouts, changes scheduling and priority, preserves files across validation
errors, edits and retries GitHub targets, opts out of publication, searches,
archives and restores. The live workflow test and Python suite run as well.
A local model reviews a synthetic screenshot and interaction details for
usability issues. Its suggestions are advisory.

The Studio checks LAN controls and the Tailscale HTTPS endpoint without
sending credentials. When the trusted iPhone opens the queue over Tailscale,
the page can also check mobile width, dashboard and workflow access once
per 30 minutes. Only the latest timestamp and outcome are retained. The task
page shows the last observation separately. No phone visit means no fresh
device result.

**Automatic Night Elves repair** is opt-in on the Studio. A repeatable
failure in the isolated checks creates one repair per revision and symptom.
A network interruption, a failed live service or a visual suggestion alone
does not authorize changes. The repair runs as a normal agent task against
`jsherman999/night-elves@main`. The host requires an independent PASS, a
single commit based on the recorded revision, application changes and a
new regression test. It rejects changes to existing tests or the repair and
publication harness. It runs the regression on both revisions, replays the
same browser seed and checks the full suite before publishing the exact
reviewed commit. It then fast-forwards the clean Studio checkout, restarts
the web service and verifies the live site. If installation fails, use
**Retry Studio service** to retry that revision without another coding turn.
The original failed job and the linked repair retain separate reports.

### Tools and network

Agents can use whatever is installed on the Mac (`ls /opt/homebrew/bin`), but
can't install anything system-wide; on the Studio that includes Node, Python
(`uv`), Rust, Go, Swift, Java, ffmpeg and ImageMagick. macOS won't nest
sandboxes, so SwiftPM needs `--disable-sandbox`, which the agents are told. The
sandbox can't allow every site: `allowedDomains` takes names and `*.name`
wildcards but refuses `*`, so the examples list package registries, GitHub,
Hugging Face, docs sites and CDNs. Claude's agent also has `WebFetch` and
`WebSearch`, which reach any site outside the shell sandbox.

### Done means checked

An agent doesn't get to declare itself finished. Its instructions end with a
contract: the last two lines of its reply must be

```
STATUS: DONE            (or INCOMPLETE)
CHECK: <one shell command that exits 0 only when the work is right>
```

When the agent exits, night-elves runs the `CHECK` command itself, from the
workspace, under `sandbox-exec` with its own profile: writes only in the
workspace and the temp folders, no network except localhost, no secrets, and
`sudo`, `osascript`, `security`, `launchctl` and `ssh` refused. It gets
`check_timeout` seconds (10 minutes), and anything it leaves running is killed.
The work is accepted only on `STATUS: DONE` and a check that exits 0. A missing
STATUS line, `INCOMPLETE`, or a failing check counts as a failed attempt, and the
next attempt is told why, including the end of the check's output. The task's
`--done-when` text, if it has one, is in the agent's instructions too, and the
check should test it. Missing, duplicated, skipped or unstartable checks fail the
attempt. A few obvious no-op commands such as `true` are rejected too. The reviewer
still needs to decide whether the check proves the task requirements.

The result file has a **Check** section with the command, its exit code and
the end of its output. A rejected attempt's result is kept too, marked "not
accepted", and the workspace is committed to git after every attempt, so you
can see what each one did.

### Retries continue the session

A retry doesn't start over. Each agent task keeps a session id
(`session_args`/`resume_args` on the backend): Claude Code gets `--session-id`,
then `--resume`, and opencode gets `--session ses_…`, which creates the session
the first time and continues it after. So an agent that hit its time limit or
turn limit, or whose check failed, carries on with everything it knew, and is
told what went wrong. If the session has gone (Claude prints "No conversation
found"), it starts a new one in the same workspace, told that the earlier files
are there. A task that moves from the local agent to Claude starts a Claude
session, with the same workspace and the same feedback.

Some failures leave a session that can't continue. opencode stops with
"compaction.failed" when the model can't summarise a full context, and resuming
that session would stop the same way. A backend's `new_session_on` lists text
to look for in the last error (`["compaction"]` for the local agent); when it
is there, the next run starts a new session in the same workspace.

Match the provider's `limit.context` in `opencode.json` to the model server.
Nano and Qwen4 use 65,536 tokens. Inkling uses 131,072. All three reserve
a maximum of 16,384 output tokens per request. An oversized context setting
can break an agent session part-way through a long task.

### A manager for the local agent

A local model working as an agent fails in ways its own check doesn't catch: it
reports DONE on work that misses half the task, or it works for its whole time
limit without finishing. A stronger model can watch over it for a fraction of
what doing the work would cost. Three roles name that manager, each off until
set, and each used only for the local agent's tasks (Claude's agent is the
stronger model, so nobody manages it):

| Role | When | What the manager does |
|---|---|---|
| `agent_review` | the agent said DONE and its check passed | Reads the workspace and the check, and replies PASS or FAIL. A FAIL is a failed attempt: the agent's next run gets the faults to fix. |
| `agent_handoff` | a run stopped at its time limit, or crashed part-way | Reads the workspace and the end of what the agent printed, and writes the next run a note: what works, what is left, the next steps. |
| `agent_plan` | before the agent's first run | Writes a plan of small steps and a "Done when" list, which the reviewer checks too. Written once per task (again if the task is edited) and kept in `work/<id>.plan.md`. |

So the layers are: the local agent does the work, the manager plans, checks
and unsticks it, and after `escalate_after` failed attempts the task goes to
Claude's agent as before.

Planning and handoff are optional. A configured review needs an explicit first-line
PASS. A missing verdict triggers the next available reviewer. If nobody can review a
local agent's checked work, the dispatcher saves it as unaccepted. The next attempt
reruns the check and requests review again, without paying for another coding turn.
Editing the task or requeueing it manually discards the saved reply.

#### Local agent time limits and trials

The Studio profile sets `max_runs_per_night = "unlimited"` for `nano_agent`,
`inkling_trial` and the optional `qwen4_agent`. Direct local text and vision
calls already run without a quota. The dashboard still counts each run.
Each task keeps its retry and escalation rules. A hosted reviewer can still
run out of calls even when the local worker is ready.

To upgrade an existing installation, set that value in the local command
sections of `~/.night-elves/config.toml`. Remove `trial_tasks` from Inkling
and any optional Qwen4 trials you want to keep using indefinitely. Leave
hosted limits unchanged. Restart the dashboard to refresh its settings.
Omitting `max_runs_per_night` on a command gives it five runs a day.
The integer `0` blocks runs.

Set `stall_timeout` on the OpenCode command backend to stop an idle turn early.
For example, 720 seconds allows 12 minutes without file changes or a new completed
shell command. Repeating the same command and updating session caches do not reset
the timer. A long silent command can hit this limit. The ordinary `timeout` still
limits productive turns. An interrupted job keeps its workspace and yields to
the queue. The nightly deadline also bounds agent execution. Verification and
review can finish afterwards. A timed-out local agent that already printed a
complete reply can be recovered only after a fresh successful check and manager
approval. Tasks authorized for a push are excluded from this recovery.

First-attempt workers can serve unlimited distinct tasks by default. To
run a limited trial, define a separate backend for each model and set its
`trial_tasks` to a positive integer. Set `roles.local_agent_trial` to the name of
a sandboxed command backend and/or `roles.local_research_trial` to the name of
an OpenAI-compatible backend. The dashboard shows how many distinct tasks have
used each trial, counted across restarts. Disabling a trial role returns work
to the baseline. Use a new backend name for a fresh trial.

The dispatcher looks at the request and its acceptance criteria. It uses the
following order when a task qualifies for local agent work.

| Request | Worker on the Studio |
|---|---|
| Audit GitHub Pages, parse a log, repair rejected work or work on regular expressions | Nano via `nano_agent` |
| Fix a typo in label.py and run pytest | Inkling via `small_agent_trial`, then Nano when unavailable |
| Implement a Python command line or change an app | Nano via `nano_agent` |
| Other agent work, unavailable pilots or a failed check | Nano via `nano_agent` |

The small pilot looks for both a narrow edit and a test command or suite
in the request or acceptance criteria. It excludes attachments and changes
mentioning risks such as credentials, permissions, migrations and deployment.
These are text heuristics. Every local worker still has to supply a working
check and pass the configured review. A pending review resumes without spending
another coding turn. Existing sessions, authorized pushes and high priorities
stay outside the first-attempt pilots.

If a routine pilot is enabled it can take over once after an Inkling timeout.
On the Studio the baseline Nano worker takes over. Rejected work and failed checks go to the baseline with
feedback. A handoff between models starts a new session in the same workspace.
The usual combined limit on failed and timed-out local turns still applies,
so two unsuccessful turns normally leave the task waiting for Claude Code.

For optional research the trial model first decides if a search is needed.
The usual local model writes plain answers and JSON. Only tasks that enter
research execution count toward the trial. The trial model reads pages
and writes from notes using the usual local search and browser settings.
Its `check_with` selects a claim checker. The ordinary model can retry a failed
trial using the same search session. Automatic web tasks still prefer Claude
when available. For ordinary prose, `local_fallback` can take over if generation
fails. Requests for strict JSON stay on the main text path. Explicit instructions
like “return only a JSON object” trigger a syntax and top-level shape check.
An array requested as strings must be flat and contain strings. Invalid answers
go back with specific feedback under the usual retry limits. This is a format
check and cannot verify individual values or an arbitrary JSON schema.

For local vision, `precision_vision` takes PDF requests for exact fields, OCR,
verbatim transcription or structured output such as JSON and CSV. Other PDFs
and images use `local_vision`. On retry Night Elves prefers a different available
model, including `vision_fallback`. File size and page limits still apply.

#### Studio model settings

[The template](config.example.toml) and [sandboxed OpenCode providers](opencode.example.json)
use these local endpoints. The service installer in
[mac_studio_local_agent_setup](https://github.com/jsherman999/mac_studio_local_agent_setup)
pins the weights, launchers and server versions.

| Backend | Port | Model | Job |
|---|---:|---|---|
| `nano` | 18947 | `mistral-5-nano` | General answers, strict JSON and research with SearXNG on 8888 |
| `nano_vision` | 18947 | `mistral-5-nano` | Images, PDFs and exact fields without a web search |
| `nano_agent` | 18947 | `studio-nano/mistral-5-nano` | Sandboxed coding, audits and repairs |
| `qwen4` | 18946 | `qwen4-35b-a3b` | Classification, local review, claim checking and fallback for prose or vision |
| `inkling_trial` | 8766 | `inkling/inkling-2-mini-metal` | Small edits with tests, one first attempt per task |

On upgrade, back up the existing files privately. Copy the new Nano blocks,
Qwen4 and Inkling settings and matching local role assignments into your
existing configuration. Keep cloud, review, push, budget, LAN and login
settings specific to your machine. Update both `nano_agent` and its `.env`
section. Merge the three OpenCode providers and default model into
`~/.night-elves/opencode.json`. Leave `local_agent_trial` and
`local_research_trial` empty. Old rows retain their backend names. Finish
pending manager reviews on the old worker before removing its definition.
Run `./scripts/setup-studio.sh --smoke` and check the dashboard's workflow.

**Why Nano?** In the December 16–18 Studio trials, Nano completed every
coding job in 25 minutes and passed all eight PDF questions. It matched
Qwen3.8 on these checks and used 79% less total coding time. Qwen4 was the
quicker classifier and reviewer.

| Model | Coding jobs | Hidden checks | Total coding time | PDF questions |
|---|---:|---:|---:|---:|
| Mistral 5 Nano Preview, low reasoning | 6/6 | 57/57 | 25m 07s | 8/8 |
| Qwen4 35B A3B, low reasoning | 5/6 | 56/57 | 42m 53s | 7/8 |
| Qwen3.8 27B, retired | 6/6 | 57/57 | 121m 28s | 8/8 |
| Inkling 2 Mini | 2/6 | 52/57 | 32m 34s | Text only |

Each model had one scored attempt per job with a 30-minute worker limit,
a 12-minute stall limit and a 10-minute verification limit. The comparisons
used the same fixtures on different days. These results cover six tasks.
The Studio's subsequent deployment check also passed all 10 URL-matching
tests and independent Codex review.

#### More than one backend in a role

`frontier_sub`, `agent`, `second_opinion`, `guide`, `stand_in` and the three
`agent_*` manager roles take either a backend's name or a list of them, the
preferred first:

```toml
[roles]
agent = ["claude_agent", "other_agent"]   # the second works when Claude's is outside its hours
agent_review = ["codex", "another"]       # the second reads the work when Codex can't
```

The first backend in the list that can run now does the job: one that is
switched off, outside its `window` without an override, out of runs for the night, or marked down
for the run is passed over. For a review or a manager's call, a backend whose
call fails is also followed by the next. The other roles name one backend.

#### A stand-in for the manager

A flat-rate plan runs out: Codex stops at its `max_runs_per_night`, or its
weekly limit, or it hangs once and is left alone for the rest of the run.
`roles.stand_in` names a backend that takes the call instead:

- for the manager roles that are set (`agent_review`, `agent_handoff`,
  `agent_plan`), when the manager can't run now, or its call fails;
- for the review of a local answer, when `second_opinion` can't run or fails.
  The order is `second_opinion`, then `stand_in`, then the local reviewer.

It is asked only when the one named for the job couldn't do it, and a role that
is off stays off. If the stand-in fails too, the task goes on as before: an
answer is reviewed locally, and an agent's work is accepted on its check. The
result file and the task's page name whoever gave the review.

`[backends.cmd_review]` in `config.example.toml` is Command Code's `cmd` in that
role, with `srt-cmd-review.example.json`: it can read the workspace, write only
its own `~/.commandcode`, and reach only Command Code. Shown a `slugify` that
passed its one weak test but left doubled and trailing hyphens, `qwen/qwen3.7-max`
replied FAIL and named both faults and the thin test; shown the fixed one, PASS.
The two reviews took 14 and 23 seconds and read 32K and 114K tokens. At the
plan's rate (about $0.40 per million tokens read, measured on 2026-11-15) that
is 1 to 5 cents a review, against the Go plan's caps of $3 per five hours and
$6 per week. The task and what it reads in the workspace go to Command Code and
the model's host.

To use Codex on a ChatGPT plan as the manager:

```sh
npm i -g @openai/codex                    # not the Homebrew cask: see below
codex login --device-auth                 # prints a code to enter in any browser
cp srt-codex.example.json ~/.night-elves/srt-codex.json
```

Then copy the `[backends.codex]` block from `config.example.toml` without
`enabled = false`, and set the roles to `"codex"`. Codex runs inside srt with
its own settings file: it can read the workspace but write only its own
`~/.codex`, can't read the secrets the agents can't, and reaches only OpenAI.
Codex's own sandbox is switched off, because macOS can't start one sandbox
inside another, and its read-only mode would still let it read `~/.ssh`.
`SSL_CERT_FILE` is set because the sandbox stops Codex asking macOS which
certificates to trust. The task, the end of the agent's reply and whatever the
manager reads in the workspace go to OpenAI.

Install Codex with npm on a Mac that runs unattended. Homebrew's cask marks the
binary as downloaded, so Gatekeeper assesses it at every launch, and on the
Studio one of those assessments never finished: after that, every `codex`
started from that path hung before its first instruction (`log stream` showed
syspolicyd "waiting on another evaluation"), until the cask was removed.

`scripts/agent-bench.py <model> --manager codex --plan` measures what a manager
adds on this Mac: the same hidden-test tasks through the dispatcher with the
model alone, with review and handoff, and with the plan too.

### A hosted model as the first agent

`roles.local_agent` is whichever agent is tried first, before Claude's; it
doesn't have to run on the Mac. `[backends.cmd_agent]` in `config.example.toml`
drives a hosted open model through [Command Code](https://commandcode.ai)'s
`cmd` CLI, inside srt with `srt-cmd.example.json`. Set `roles.local_agent =
"cmd_agent"` to use it; the manager roles then review and unstick its work as
they would the local agent's, and Claude's agent still takes over after
`escalate_after` failures.

A probe on 2026-11-15 found that inside srt `cmd` can write in the workspace and
reach its API, and is refused `~/.ssh`, writes elsewhere, unlisted sites and
`sudo`. `NODE_USE_ENV_PROXY=1` is needed, or it can't connect at all. It signs
in with `cmd login` in a real terminal (its key expires and needs renewing), or
with `COMMAND_CODE_API_KEY`.

The same hidden-test tasks as the local models, through the dispatcher with no
manager, twice each (`agent-bench.py <model> --backend cmd_agent --manager none`):

| Model | Passed all hidden tests | Mean time | Tokens read, 6 runs |
|---|---|---|---|
| `qwen/qwen3.7-max` | 6 of 6 | 91 s | 1.4M |
| `deepseek/deepseek-v4.1-flash` | 5 of 6 | 196 s | 2.7M |
| `zai-org/glm-5.2` | 4 of 6 | 228 s | 1.4M |

Every run finished on its first attempt. On the Studio the day before, local
gpt-oss-120b passed 3 of 8 the same way, and local qwen3.8-27b ran out of a
900-second limit on every run. The task and everything the agent reads go to
Command Code and the model's host, and each run spends the plan's credit.

### Gemini, through Antigravity

A Google AI plan reaches Gemini through the Antigravity CLI, `agy` (Gemini CLI
stopped serving personal plans on 2026-06-18). `[backends.gemini]` in
`config.example.toml` is a reviewer and writer of answers; `[backends.gemini_agent]`
is an agent. Install it with Google's script
(`curl -fsSL https://antigravity.google/cli/install.sh | bash`), then run `agy`
once in a terminal to sign in; over SSH it prints an address and takes the code
you paste back. Put either backend in a role, alone or in a list after the one
you prefer: `agent_review = ["codex", "gemini"]`.

`agy` differs from the other CLIs in ways the two sandbox files allow for:

- It keeps its sign-in in the macOS Keychain, not in a file, so the sandbox
  can't deny `~/Library/Keychains`, and it needs `enableWeakerNetworkIsolation`
  to check certificates. It also listens on a local port.
- It exits 0 when it couldn't sign in or the model failed; `output = "agy-json"`
  reads the status it reports instead.
- It names its conversations itself. `session_args = []` with `resume_args =
  ["--continue"]` continues the last one of the task's workspace.

**As a reviewer** (`srt-agy-review.example.json`) it is as contained as Codex:
without a terminal of its own `agy` can't run any command, so it reads files
and nothing else, writes only `~/.gemini`, and reaches only Google. A probe on
2026-11-18 confirmed each of those. Shown the `slugify` that passed its one
weak test, Gemini 4 Argon and Gemini 3.8 Flash both replied FAIL and named the
faults; shown the fixed one, PASS; 20 to 33 seconds and 19K to 39K tokens each.

**As an agent** (`srt-agy.example.json`) it needs a terminal, and then a
command it runs can ask the Keychain for any entry that doesn't require
approval. In the probe a command inside the sandbox could read Claude Code's
sign-in and GitHub's token as well as `agy`'s own. The rest held: no writing
outside the workspace, no `~/.ssh`, no site off the list, no `sudo`. `agy`'s own
`--sandbox` is no substitute: it kept commands from the Keychain and `~/.ssh`,
but let them write in the home folder and reach any site. Use the agent backend
only on a Mac whose Keychain holds nothing you would mind an agent reading.

The hidden-test tasks, through the dispatcher with no manager, twice each
(`agent-bench.py <model> --backend gemini_agent --manager none`):

| Model | Passed all hidden tests | Mean time | Tokens read, 6 runs |
|---|---|---|---|
| `gemini-4-hydrogen-high` | 6 of 6 | 106 s | 1.0M |
| `gemini-4-argon-medium` | 6 of 6 | 163 s | 0.6M |
| `gemini-3.8-flash-medium` | 6 of 6 | 443 s | 8.8M |

Every run finished on its first attempt. The plan's quota refreshes every five
hours up to a weekly limit; night-elves can't read it, so `max_runs_per_night`
is the brake. The task and what the model reads go to Google.

### Setting up the local agent

[The installer](#install) sets up OpenCode v2, Anthropic's
[sandbox runtime](https://www.npmjs.com/package/@anthropic-ai/sandbox-runtime)
and the `nano_agent` command. For manual setup, copy `srt-settings.example.json`
and `opencode.example.json` to `~/.night-elves/`, removing `.example` from
each filename. Set `roles.local_agent = "nano_agent"`.

`srt-settings.json` matches the sandbox in
`agent-settings.example.json`: writes only in the workspace (`"."`, as srt runs
there), the same denied reads, and the same domain allowlist; keep the two in
step. opencode runs with `--standalone`, so its tools run in srt with it rather
than in opencode's background service, and with `--auto`, as nobody is there to
approve anything. Its config, sessions and caches are pointed into the
workspace by the backend's `env` table.

### Browsers

For browser jobs, install Playwright's Chromium on the worker
(`npx playwright@1.65.0 install chromium`, into `~/Library/Caches/ms-playwright`).
Agents can't download a browser themselves, so their `notes` (added to their
instructions) tell them to use that exact Playwright version, and to launch
Chromium with `--single-process`: inside the sandbox it can't register the Mach
port its helper processes need, and fails with `bootstrap_check_in ...
Permission denied` otherwise. The check sandbox doesn't have that limit.

Images an agent saves in its workspace (screenshots, say) are shown on the
task's page, up to 24 of them; hidden folders, `node_modules` and the like are
left out, and only PNG, JPEG, GIF and WebP files are served.

### Home network

`scripts/allow-lan.py` adds every address on the Mac's local subnets to
`allowedDomains` in `~/.night-elves/agent-settings.json`, and in
`srt-settings.json` for the local agent if it's there (the sandbox has no
CIDR syntax, so it's one entry per host; `--remove` takes them out, and a
re-run refreshes them after the network changes). What agent tasks can then do
on the LAN, as tested on the Studio:

- connect to devices over TCP, but only through the sandbox proxy: the private
  ranges are in `NO_PROXY`, so tools must be told to use the proxy
  (`curl --noproxy ''`, or an HTTP CONNECT in scripts)
- read the ARP table (`arp -an`) to see recently active devices
- not ping, use UDP (mDNS/Bonjour, SSDP, SNMP), capture packets, or read
  per-process traffic stats (`nettop`)

So it can find devices and talk to their web pages and APIs, but it can't
measure how much traffic each device sends; that needs your router's stats.

## Limits to know about

- **Only agent-tier tasks use tools.** The local and API backends do not
  run commands or touch files. A reviewer only reads the answer; only an
  agent's check actually runs anything.
- **A check is only as good as the agent makes it.** night-elves runs it and
  believes its exit code; a weak check (`CHECK: test -f README.md`) passes weak
  work. `--done-when` is the way to say what the check should prove, and a
  manager (`roles.agent_review`) reads the local agent's work as well.
- **Subscription usage is not measured.** Neither Claude nor ChatGPT plan
  limits are read; those backends are held back by a time window and a run
  count. Only the API credit is paced in dollars.
- **The ledger only sees its own spend.** If you use the same API key
  elsewhere, lower `monthly_credit_usd` to what you want night-elves to have.
- **The SMS webhook checks a shared secret and a sender allowlist.** It does
  not verify Twilio's request signature.
- **One task at a time.** A lock file stops two runs overlapping (the nightly run
  waits for a daytime one, such as a long local agent task, to finish), and tasks are
  worked serially. `parent_id` is in the schema for splitting a task into
  subtasks, but the dispatcher does not do that yet.
- **Provider billing rules change.** How `claude -p` and third-party tools are
  billed against subscriptions changed more than once in 2026. Each backend is
  a config block, so repoint or disable one when that happens.

## Tests

```sh
python -m unittest discover -s tests
```

The browser test starts a throwaway queue on loopback and checks a running
task, the moving highlight, the session log and the phone preview. Set
`PYTHON` to your interpreter if needed. Omit `CHROME` to use Playwright's
installed Chromium.

```sh
(cd e2e && npm ci --ignore-scripts)
CHROME="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome" node e2e/live.test.mjs
```
