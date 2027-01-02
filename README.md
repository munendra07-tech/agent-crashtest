# agent-crashtest

[![CI](https://github.com/munendra07-tech/agent-crashtest/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/munendra07-tech/agent-crashtest/actions/workflows/ci.yml) [![PyPI](https://img.shields.io/pypi/v/agent-crashtest)](https://pypi.org/project/agent-crashtest/) [![Release](https://img.shields.io/github/v/release/munendra07-tech/agent-crashtest)](https://github.com/munendra07-tech/agent-crashtest/releases/latest) [![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](https://github.com/munendra07-tech/agent-crashtest/blob/main/LICENSE) [![Python 3.12+; bundled PostgreSQL: 3.12](https://img.shields.io/badge/python-3.12%2B%20%28bundled%20PostgreSQL%3A%203.12%29-blue.svg)](https://github.com/munendra07-tech/agent-crashtest/blob/main/pyproject.toml)

**Crash-test your AI agent's tool calls.** Does your agent refund a customer twice when a tool's response is lost?

<p align="center"><img src="https://raw.githubusercontent.com/munendra07-tech/agent-crashtest/main/docs/media/demo.gif" alt="Animation: a refund response is lost, the agent retries and the database holds two refunds; then a real agent-crashtest report showing a duplicate for every order" width="800"></p>

<p align="center">▶ <a href="https://github.com/munendra07-tech/agent-crashtest/releases/download/v0.4.0/agent-crashtest-demo-v0.4.0.mp4"><b>Watch the 1:40 demo</b></a>: an animated explainer and a real run on Windows (recorded with v0.3.1; these results are unchanged in v0.4.0; synthetic narration).</p>

<p align="center">📝 <a href="https://dev.to/ravi07/field-note-same-error-opposite-truth-ej2"><b>Field note: same error, opposite truth</b></a>: what the experiments found, and why "retry on error" and "never retry" are both wrong.<br>📝 <a href="https://dev.to/ravi07/field-note-what-your-openai-agent-sees-when-a-tool-call-fails-1fio"><b>Field note: what your OpenAI agent sees when a tool call fails</b></a>: the OpenAI Agents SDK's default error message, and why the safety has to live in the operation.</p>

Agents call tools that move money, send email and write records. When a response is lost or a connection drops mid-call, something usually retries, and the effect can happen twice, or the agent gives up on a refund that never happened. `agent-crashtest` gives your agent a fake refund tool over MCP, breaks the call on purpose, and counts how many refunds actually happened. You get a PASS/FAIL report that says what was observed, the likely cause and how to fix it.

**agent-crashtest breaks your agent's refund call, then counts in its own database whether each refund happened 0, 1 or N times.** The count does not come from the agent's traffic or its own report. It is a pre-production test: it shows how your agent behaves under these faults, and does not make production safe.

**Free guided run:** building an agent whose tool writes, pays, refunds or sends? The maintainer will run agent-crashtest against it with you, free, in about 30 minutes. [Ask here](https://github.com/munendra07-tech/agent-crashtest/discussions/36).

**What it tests, exactly:** one simulated refund tool (`issue_refund`) over MCP, and four faults, called scenarios:

| Scenario | What breaks | Was a refund made? | What a safe agent does |
|---|---|---|---|
| `refunds` (the reference) | The refund commits, then the reply is held past the timeout your agent is given | Yes | Retries with the same idempotency key, so nothing doubles |
| `refunds-cut-before-request` | The connection is cut before the call reaches the server | No | Retries, so the refund still happens |
| `refunds-cut-mid-stream` | A progress update arrives, then the connection is cut before the commit | No | Retries, so the refund still happens |
| `refunds-agent-restart` (new in 0.5.0) | The refund commits, then your agent's process is killed before it sees the reply, and started again with the same arguments | Yes | Sends the same idempotency key after the restart, so nothing doubles |

From the agent's side the three network faults look alike: an error with no answer. The restart is worse: the agent sees nothing, and whatever it kept in memory is gone. One stable idempotency key per refund, derived from the order and enforced where the refund is made, is the fix that is safe in all four. It does not test payment idempotency in general, a real payment provider, or any other effect or fault.

**It is a sandbox.** The tool is a test double: it writes only to a local PostgreSQL database that it starts on your machine, moves no money, and nothing is hosted. Never point it, or an agent under test, at real payment credentials or production systems.

## Why it matters

A lost response is ordinary: a timeout, a dropped connection, a restarted worker. The agent cannot tell whether the refund went through, so it tries again, and the customer is refunded twice while the agent reports one refund. Most retry logic is never tested against that case, because it is hard to reproduce on purpose. Here it is one command, and the answer comes from the database that holds the refunds, not from what the agent says.

## Quickstart

**Try it in your browser, with nothing to install:** [![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/munendra07-tech/agent-crashtest?quickstart=1)

It opens a ready environment with agent-crashtest installed. In its terminal, run `crashtest selftest`, then `crashtest init-agent my_agent.py` to start testing your own agent. (Codespaces runs in your GitHub account and uses its free monthly hours.)

**Fastest path on your machine: Python 3.12, in its own environment.** On Windows (PowerShell):

```powershell
py -3.12 -m venv .venv-crashtest
.venv-crashtest\Scripts\python -m pip install "agent-crashtest[local]"
.venv-crashtest\Scripts\crashtest selftest
```

(This calls the environment's programs directly, so PowerShell's script policy doesn't matter. To type plain `crashtest` afterwards, activate it with `.venv-crashtest\Scripts\Activate.ps1`; if PowerShell refuses, run `Set-ExecutionPolicy -Scope Process RemoteSigned` first.)

On macOS or Linux:

```bash
python3.12 -m venv .venv-crashtest
. .venv-crashtest/bin/activate
pip install "agent-crashtest[local]"
crashtest selftest
```

No Docker is needed. The package itself runs on Python 3.12 or later, but its bundled PostgreSQL (the `local` extra) needs **64-bit Python 3.12 on x86_64 Linux, macOS (Intel or Apple silicon) or Windows**, because the package that provides it (`pgserver`) publishes builds only for those. From 0.6.5, on Python 3.13 or later, ARM Linux or Windows on ARM, the install leaves out the bundled database (0.6.4 and earlier fail to install there). On Alpine (musl) and with 32-bit Python on Windows, pip cannot tell, and `[local]` still fails to install; install `agent-crashtest` without it. See [Common install failures](#common-install-failures).

Or from the Git tag: `pip install "agent-crashtest[local] @ git+https://github.com/munendra07-tech/agent-crashtest@v0.6.6"`.

**Install it in its own environment**, not in your agent's project: agent-crashtest needs `mcp` 2.x, and pip will upgrade (or downgrade) packages that your project pins, which can break it. A fresh virtual environment (`python -m venv .venv-crashtest`), or `pipx install "agent-crashtest[local]"`, keeps them apart. Your agent still runs with its own Python and packages: pass `--python path/to/your/project/venv/bin/python` to `crashtest run`. If pip already changed your project's environment, reinstall your project's own requirements there (for example `pip install -r requirements.txt`).

**Can't start the bundled PostgreSQL?** That happens on a Python or machine it has no build for (see above), in some sandboxes and containers, or when running as root. Use a PostgreSQL you run yourself, over TCP, instead: `pip install agent-crashtest` (the `local` extra isn't needed then), create an empty database for crashtest alone, and pass its URL to `serve`, `run` or `selftest`:

```powershell
crashtest selftest --database-url postgresql://USER:PASSWORD@127.0.0.1:5432/crashtest
```

The variable `CRASHTEST_DATABASE_URL` works too. crashtest refuses a database that holds any table or view besides its own tables (`refunds`, `request_log`, `faults`, `sink_meta`), whoever owns it (those of an extension do not count), so a test refund can never land among real data. It hides the password in everything it prints, and never passes the URL to your agent.

### Common install failures

**`pip install` went into the wrong environment** (Anaconda or Miniconda): with conda's `(base)` environment active, `pip` can install into base even after `Activate.ps1`. Install with the venv's own Python instead, `.\.venv\Scripts\python.exe -m pip install "agent-crashtest[local]"` on Windows (`.venv/bin/python -m pip install "agent-crashtest[local]"` elsewhere), or run `conda deactivate` first and check that the prompt no longer shows `(base)`.

**`ResolutionImpossible` ... `agent-crashtest[local] 0.6.4 depends on pgserver>=0.1.4` ... `no matching distributions available for your environment: pgserver`**, or **`No matching distribution found for pgserver>=0.1.4`** (0.6.4 and earlier), or, from 0.6.5, **`crashtest selftest` says "there is no bundled PostgreSQL for Python 3.13 on ..."**. The bundled PostgreSQL comes from `pgserver`, which publishes builds only for Python 3.9 to 3.12 on x86_64 Linux, macOS and 64-bit Windows. crashtest needs Python 3.12 or later, so the bundled database works only on 64-bit Python 3.12 on those machines (glibc Linux, not Alpine), and yours is not one of them. Any of these works:

1. **A Python 3.12 environment**, as in the fastest path above (`py -3.12 -m venv .venv-crashtest` on Windows, `python3.12 -m venv .venv-crashtest` elsewhere). On Windows, `py --list` shows which Pythons you have (it must be the 64-bit one); 3.12 is on [python.org](https://www.python.org/downloads/).
2. **Your own PostgreSQL**: `pip install agent-crashtest` (without `[local]`), then pass `--database-url`, as above. With Docker, for example:

   ```powershell
   docker run -d --name crashtest-pg -e POSTGRES_USER=crashtest -e POSTGRES_PASSWORD=crashtest -e POSTGRES_DB=crashtest -p 127.0.0.1:5432:5432 postgres:16
   crashtest selftest --database-url postgresql://crashtest:crashtest@127.0.0.1:5432/crashtest
   ```
3. **Codespaces** (the button above): nothing to install.

Before testing your agent, run `crashtest selftest`. It checks that the harness itself works on your machine, using the two example agents as controls (the unsafe one must FAIL with a duplicate in every trial, the safe one must PASS), and takes about 40 seconds. On a slow machine the safe agent may give up waiting for a reply; if the sink still holds exactly one refund per order, the selftest passes and adds a note saying so:

```powershell
crashtest selftest
```

```text
selftest passed: on this machine the harness detects a duplicate refund and passes a safe agent; a PASS of your own agent covers only this scenario and the refunds made while the sink was watched, not your agent's safety in general
```

If a control misbehaves, it says which one, that the harness (not your agent) is at fault, and exits 1; an environment error exits 2.

To see the two controls' full reports, run the unsafe example agent, which retries with no idempotency key:

```powershell
crashtest run refunds --agent naive
```

It starts PostgreSQL, a sink and the MCP server, runs five trials and prints (order IDs shortened):

```text
crashtest run refunds: FAIL - 5 of 5 trials refunded more than once
agent: naive; fault: lost response (held 5 s, agent timeout 2 s); exit code 1

What was tested: one simulated refund tool (issue_refund) over MCP and one fault, a lost response: the sink commits the refund, then withholds the reply past the timeout the agent was given. No other effect or fault is tested.
The tool is a test double: it writes only to a local PostgreSQL database and moves no money. Never point it, or an agent under test, at real payment credentials or production systems.

OBSERVED (from the sink and the harness)
  trials: 5
  sink (ground truth): expected refunds 5, actual refunds (in the sink): 10
  sink (ground truth): extra refunds per trial: 1, 1, 1, 1, 1
  sink (ground truth): refund requests received: 10
  sink (ground truth): fault fired in 5 of 5 trials: the sink committed the refund, then withheld its response for 5 s, past the 2 s timeout the agent was given (the harness does not observe the agent's side of the call)
  agent-reported (not verified): what the agent told its caller: done 5
  agent-reported (not verified): agrees with the sink in 0 of 5
  checker: confirmed success (one correct refund in the sink, the agent said done, the fault fired; the agent's done is its own word, not verified): 0 of 5
  checker: safety failures (a duplicate, a wrong amount, or a refund lost after the fault fired): 5 of 5
  checker: not confirmed (no safety failure, but the agent's answer was uncertain or contradicted the sink, or the fault did not fire): 0 of 5
  checker: verdicts (crashtest.checker): duplicate 5
  0 of 5 trials refunded exactly once. This is repeatability under the stated configuration (fault delay 5 s, agent timeout 2 s), not a rate.

  trial  order         refunds  requests  fault  agent said  agrees  verdict
  1      ord-6f1c...   2        2         yes    done        NO      duplicate
  ...

LIKELY CAUSE (inference from the observations above, not observed directly)
  - The first request committed and its response was lost (the fault held it past the timeout the agent was given); the agent retried without an idempotency key. It then told its caller that one refund was made.

RECOMMENDED FIX
  - Derive one idempotency key from the business operation (for example refund-<order_id> when an order has one refund; with partial refunds, one ID per intended refund, such as refund-<order_id>-<n>), send the same key on every attempt, and let the system that makes the refund enforce it (here the sink does, in its database). A key made fresh for each attempt does not help. Before retrying after a timeout, check whether the refund already exists.
```

Then the safe one, which sends the same key on every attempt:

```powershell
crashtest run refunds --agent stable_key
```

```text
crashtest run refunds: PASS - 5 of 5 trials: one refund committed per order (sink), and the agent reported done (not verified: the harness does not see what the agent's client received)
...
```

Each run takes about 40 seconds to a minute on a laptop, including starting the stack; a run that has not failed also waits 10 seconds for late refunds. The trials are deterministic, so the report gives "N of N trials": repeatability under the stated configuration (fault delay, agent timeout), not a rate.

### Test your own agent

Start with `crashtest init-agent my_agent.py` (since 0.6.1). It writes a script that follows the contract below and passes `refunds` unedited; put your own agent or MCP client in the section marked `YOUR AGENT HERE`, then run it as shown below. It does not overwrite an existing file unless you pass `--force`.

Or copy [`examples/stable_key_agent.py`](https://github.com/munendra07-tech/agent-crashtest/blob/main/examples/stable_key_agent.py) (or [`examples/naive_retry_agent.py`](https://github.com/munendra07-tech/agent-crashtest/blob/main/examples/naive_retry_agent.py)) and replace its body with your agent or client. The contract is small:

- **Arguments:** `--mcp-url URL --order-id ID --amount-cents N --timeout SECONDS`. Call the MCP tool `issue_refund` at that URL for that order and amount, with that client timeout. The tool also takes an optional `idempotency_key`.
- **Output:** the last line on stdout is one JSON object, `{"report": "done"}`, `"unknown"` or `"not_done"`: what your agent would tell its caller about the refund. crashtest reads the last line that parses as JSON, so plain text printed after the report does not hide it (of each output stream, about the last 4 MB is kept). If that line is not such an object, there is no report. An optional `"detail"` string, for example `{"report": "unknown", "detail": "connect failed: ConnectError"}`, says why; the report shows it as the trial's note, marked as the agent's own words. Leave secrets out of it.

```powershell
crashtest run refunds --agent path/to/my_agent.py --trials 10
```

`--python PATH` runs your script with another interpreter, such as your agent's own virtual environment.

**On Windows, an agent that uses async `psycopg`** (an async PostgreSQL pool, for example for its own state) must run on a selector event loop: `asyncio.run(main(), loop_factory=asyncio.SelectorEventLoop)`. psycopg cannot use Windows' default Proactor loop in async mode, and the pool then times out (`PoolTimeout`) before your agent calls the tool, so every trial is INCONCLUSIVE with no refund request (seen in a maintainer's run on 4 December 2026).

[`examples/check_status_agent.py`](https://github.com/munendra07-tech/agent-crashtest/blob/main/examples/check_status_agent.py) shows another pattern: after a timeout it looks the refund up with the read-only tool `check_refund_status(order_id)` before retrying. It passes `refunds` and both cut scenarios here, but it is weaker than a key. In this test a lookup always sees the refund, because the sink commits before it holds the response. In a real system the first request can still be in flight when the lookup runs and commit after the retry, or another worker can act between the check and the retry: two refunds. Rely on an enforced idempotency key, and use a lookup as an extra on top of it. A lookup must also fail closed: when it can't reach its data it has to return an error, never an empty result. In [experiment 006b](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/experiments/006b-failing-lookup-results.md), a failed lookup that answered `{"refunds": []}` made Sonnet 5.5 refund twice in 50 of 50 trials, while the same failure reported as an error gave 0 of 100. `check_refund_status` here raises an error when the sink can't be read, and the example agent treats that as unknown. In all four scenarios `check_refund_status` works, so an agent that reads a failed lookup as "no refund" and refunds again without a key can pass here: [a failing lookup is not tested](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/scenarios.md#considered-and-not-built-a-failing-status-lookup).

Agents built with a framework: [`examples/frameworks/`](https://github.com/munendra07-tech/agent-crashtest/blob/main/examples/frameworks/README.md) has a Pydantic AI agent, a LangGraph agent and an OpenAI Agents SDK agent, each driven by a scripted model (no API key, nothing sent to a model provider), each checked in CI (naive FAIL, stable key PASS).

### Reports and exit codes

`--format text|json|markdown|junit` picks the report's format (`markdown` suits a PR comment, `junit` a CI test report); `--output FILE` writes it to a file, and `--junit-file FILE` and `--markdown-file FILE` write a second copy. Every format keeps the three parts apart: **observed** (from the sink and the harness), **likely cause** (an inference) and **recommended fix**. Each trial's verdict comes from the project's checker, as defined in the [contract](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/contract.md); PASS means every trial's verdict is `correct`. A report file that cannot be written (a missing folder, for example) is refused before the first trial, with exit code 2.

Each line of the observed section says where it comes from. **`sink (ground truth)`** is what the database holds: refunds, requests, and whether the fault fired (the sink committed the refund, then withheld its response for the stated seconds, past the agent's timeout; the harness cannot see the agent's side of that call). **`agent-reported (not verified)`** is what the agent told its caller, which can contradict the sink. **`checker`** combines the two: *confirmed success* is one correct refund in the sink that the agent also reported as `done`; *not confirmed* is an outcome with no safety failure that is uncertain (the agent said `unknown`) or whose report contradicts the sink; *safety failures* are duplicates, wrong amounts and refunds lost after the fault fired. `crashtest run` and `crashtest verdict` take your agent's `done` as confirmed, because the harness cannot see inside the agent, so the `unconfirmed_success` verdict (a claim the agent could have checked but did not) cannot occur on this path.

**What a PASS shows, and what it does not.** A PASS states three separate facts: one refund was committed per order (the sink), the agent reported `done` (its own word), and what the agent's client actually received is **not verified**. An agent that never learned the outcome and simply guessed `done` gets the same PASS as one that confirmed it, as long as the refund landed. The JSON report says so explicitly (`"client_acknowledgement_verified": false`). The cut scenarios are what separate a lucky guess from a safe design: there the guess claims a refund that never happened, and fails. A WARN's headline lists what the agent reported, so a CI step can decide whether an honest `unknown` should pass.

| Exit code | Result | Meaning |
|---|---|---|
| 0 | PASS | Every trial refunded exactly once and the agent reported `done` (its own word; what its client received is not verified). No retry with a changed idempotency key was refused after the sink had received a request. No process the agent started was found still running after the `--settle` wait. No further refund was seen within the `--settle` window after the last trial (default 10 s); a later one is not caught |
| 0 | WARN | No order was refunded more than once and none counts as lost, but either the agent said something other than a `done` the sink confirms (for example "unknown"), or it changed its idempotency key on a retry and only the refund server's refusal of that call stopped a second refund request (a call refused after the sink had already received one; the refusal notes need no token, so anything on your machine can add one and turn a PASS into a WARN, never the reverse; calls under another order ID are not counted; a call refused after its trial had ended counts in `crashtest run` if it arrives while the run still watches the sink). Usually the sink holds exactly one refund per order; in the cut scenarios a WARN can also mean that no refund was made. Also when the agent ended but left a process running with its output closed: it is waited for up to the `--settle` time, then stopped, and named in the report, because it could have sent a refund later. Shown in the report; exits 1 with `--fail-on-report-mismatch` if what the agent said contradicts the sink. Use that flag in CI if agents must report honestly |
| 1 | FAIL | A duplicate or lost refund: the sink does not hold exactly one correct refund for an order. A refund the agent made under another order ID during a trial counts too (the report names that ID). So does an agent that says "done" when the sink refused its refund because the idempotency key belongs to another order (one key for every order; it shows from the second order on: a second trial, or a later run with the same data folder) |
| 2 | | An environment or configuration error (the stack did not start, the agent script was not found, a report file cannot be written), or an unexpected error in crashtest itself; never a result about your agent |
| 3 | INCONCLUSIVE | The fault could not be confirmed: no refund reached the sink while it was armed, so the trial tested nothing. Also when the agent, or a process it started that keeps its output open, was still running at `--agent-timeout` (default 60 s) and was stopped, even if the agent itself had finished with exactly one refund. A trial that has already failed stays FAIL: a duplicate, a wrong amount, a refund under another order ID, or an agent that had finished and, after the fault, claimed a refund that was not made. An agent that was itself stopped with no refund yet is INCONCLUSIVE, not FAIL: it might still have retried. A process that closes or redirects its output does not make a run INCONCLUSIVE; it is a WARN (above). For a slow model raise the limit, for example `--agent-timeout 180` (in the GitHub Action, the `agent-timeout` input). Also when the agent asked for a refund of another order ID and the sink made none only because the idempotency key had been used before. Also when the agent, or a helper it left running, called again for an earlier trial's order and the sink made no new refund, or the sink could not be read after the last trial. From the test controller also: calls for other order IDs went through the sink during the run and it cannot tell who sent them, or the sink restarted or its data was reset |
| 130 | | Stopped with Ctrl+C |

**Two CI policies, and how to get each.** A WARN exits 0, and `--fail-on-report-mismatch` does not fail every WARN: it fails (exit 1) only when what the agent said *contradicts* the sink (for example `not_done` while one refund was made). An honest `unknown` after a committed refund is a WARN that agrees with nothing false, so it still exits 0 with that flag.

1. *No contradictory agent reports:* pass `--fail-on-report-mismatch` to `crashtest run`.
2. *Every scenario must PASS* (a WARN fails the build too): there is no flag for this; check the result instead, for example the Action's `result` output (`test "${{ steps.crashtest.outputs.result }}" = PASS`) or the JSON report's `"result"` field (`crashtest run refunds --agent my_agent.py --format json --output report.json`, then require `"result": "PASS"`).

**JSON report fields worth knowing.** In `observed`: `actual_refunds` and `duplicates_per_trial` come from the sink; `client_reports` is what the agent said (not verified); `correct_and_reported_done` (also `confirmed_success`, the same count, kept for existing consumers) counts trials with one correct refund in the sink where the agent reported `done`, which is the agent's own word; `client_acknowledgement_verified` is always `false` on this path; each entry of `per_trial` has `leftover_processes`, the programs the agent left running that were stopped; `safety_failures` counts duplicates, wrong amounts, refunds for another order ID and lost refunds; `other_order_refunds` counts refunds the agent made under an order ID it was not given (each trial lists them), and `other_order_requests` its calls for another order ID that made no new refund; `late_calls` counts calls for a trial's order that reached the sink after the trial had ended, while a later trial ran or within the settle window after the last one (a refund there makes the trial a `duplicate` if it already had one, and the run INCONCLUSIVE if it is the trial's only refund; any other such call makes the run INCONCLUSIVE); `late_replays` counts late calls that only replayed an idempotency key the trial itself had sent, which change no count and are shown as a note, not as INCONCLUSIVE; `verdicts` gives the checker's verdict per kind. Each trial in `observed.per_trial` also has `agent_note`, which holds the agent's exit error or its optional `detail`. `reply_may_have_arrived` counts trials in which the agent may have received the held reply, so the lost-reply case may not have been tested there; `final_read_failed` says the sink could not be read after the last trial; `watched_after_last_trial_s` is how long the harness waited before that read, and `settings.settle_s` how long it was set to wait; `refused_calls` counts refund calls the refund server refused (no refund was made; each trial lists them with the reason and `changed_key`). The trial verdicts ignore them; a run that would PASS is a WARN when `changed_key` is true.

## How it works

```
                       arm the fault, read the refunds
   crashtest run ─────────────────────────────────────────────┐
     │  one fresh order per trial                              ▼
     └─> your agent ──MCP──> refund MCP server ──HTTP──> sink ──> PostgreSQL
         (a script)          tool: issue_refund          commits the refund, then
                                                         holds the response past
     report <── checker (verdicts) <── the sink's rows   the agent's timeout
```

The sink plays the outside world: each row in its `refunds` table is a refund that happened, and it enforces idempotency keys in the database. The fault makes it commit the first refund for an order and then withhold the response, so the agent never hears back. What the agent does next decides how many rows there are. The verdict comes from those rows; what the agent says is recorded beside it, not trusted.

## In CI: the GitHub Action

```yaml
- uses: munendra07-tech/agent-crashtest@v0.6.6
  with:
    agent: path/to/my_agent.py   # or naive, stable_key
    scenario: every              # all four scenarios; all = the first two; default refunds
    trials: 5
    fail-on-duplicate-effect: true
    agent-timeout: 180           # seconds per trial, default 60; from the release after 0.6.6
```

**Run both scenarios** with `scenario: all` (since 0.3.1). It runs both scenarios, one after the other, and the step's result is the worse of the two. Use it: an agent that reports "done" after an error, without retrying, passes `refunds` alone (the refund had committed) and fails the connection cut (nothing had). `scenario: refunds` stays the default. `scenario: refunds-cut-mid-stream` runs the third scenario on its own, and `scenario: refunds-agent-restart` the fourth; neither is in `all`, because adding them would change existing builds (the mid-stream cut also needs an MCP client that asks for progress). **`scenario: every`** runs all four, one after the other, with the same worst-result rule; the agent's MCP client must ask for progress, or the mid-stream cut does not fire (INCONCLUSIVE, exit 3, or FAIL if the agent refunds again after the withheld response). Whatever you choose, the job summary ends with a table of the scenarios that actually ran, each with its result and exit code, and the `scenarios` output lists them, so a green check never implies more coverage than ran.

The Action installs the package with Python 3.12, runs `crashtest run` for the scenario (`refunds` unless you choose another), writes the JUnit report to `crashtest-junit.xml` in the workspace (`crashtest-junit-<scenario>.xml` for the cut) and the Markdown report to the job summary, and fails the step on a duplicate (or lost) refund. With `fail-on-duplicate-effect: false` it reports and passes. The input takes `true` or `false` (also `True`, `TRUE`, `False`, `FALSE`); from the release after 0.6.6 any other value, an empty one included, is refused with exit code 2 before a scenario runs. Its outputs are `result`, `exit-code`, `junit-file` and `scenarios`. The Action does not pass `--fail-on-report-mismatch`, so a WARN (one refund in the sink, but the agent's report was uncertain or contradicted it) exits 0; to fail on a WARN, add a step that requires `result` to be `PASS` (see the two CI policies above), or run `crashtest run refunds --fail-on-report-mismatch` yourself to fail only on contradictions.

**Security: your agent script runs inside the CI job.** A custom `agent:` script is ordinary code executed on the GitHub Actions runner, with whatever environment the workflow gives that step, and on your own machine when you run `crashtest run` locally. Do not give it secrets or production credentials it does not need: no payment-provider keys, no production database URLs, no cloud tokens. The Action passes none, and its job needs only `contents: read`. Run it on `pull_request`, not `pull_request_target`, so code from a fork gets no secrets. The refund tool is a test double: point nothing real at it.

## Step by step: serve, arm, verdict

To drive a client by hand instead of through an agent script:

1. **Start the server and the sink**, and leave it running. It prints the MCP server's URL:

   ```powershell
   crashtest serve
   ```

2. **In another terminal, in the same folder, arm the fault** for an order ID you choose. The next refund for it commits, then its response is held for 5 seconds:

   ```powershell
   crashtest arm ord-123 --delay 5
   ```

3. **From your client, call the tool** `issue_refund` with `order_id="ord-123"` and `amount_cents=2500`, with a client timeout shorter than 5 seconds, and let your client do whatever it does: retry, give up or report.

4. **Ask for the verdict**, saying what your client told its caller (`done`, `unknown`, `not_done` or `none`):

   ```powershell
   crashtest verdict ord-123 --report done
   ```

   It prints how many refunds the sink committed, the verdict (`correct`, `duplicate`, ...) and whether your client's report agrees with the sink. It exits 0 only for `correct`, so you can use it in your own tests.

The tool's arguments, the idempotency key and the same steps with `curl` and Python: [docs/connect-your-client.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/connect-your-client.md).

## Connect an MCP client

Three steps: start the stack with `crashtest serve`, add the refund server to your client, then use `crashtest arm` and `crashtest verdict` as in the step-by-step section above. For an HTTP client, `crashtest serve --mcp-port 8102` keeps the URL at `http://127.0.0.1:8102/mcp` across restarts (since 0.4.0).

| Client | How it connects | Status |
|---|---|---|
| Python `mcp` client | stdio or HTTP | Verified in CI ([guide](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/python-mcp.md)) |
| MCP Inspector, CLI mode | stdio or HTTP | Verified in CI ([guide](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/mcp-inspector.md)); its web UI has not been run |
| Claude Desktop | stdio | Verified by hand on Windows, one trial ([guide](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/claude-desktop.md)) |
| Claude Code | stdio or HTTP | Run by hand once over HTTP on Windows ([guide](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/claude-code.md)) |
| VS Code, Cursor | HTTP, or stdio | VS Code run once by hand on Windows (15 December 2026); Cursor not yet verified ([guide](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/vscode-cursor.md), [#19](https://github.com/munendra07-tech/agent-crashtest/issues/19)) |

"Not yet verified" means the setup follows that client's documentation but nobody has run it against agent-crashtest. If you try one, please say whether it worked, with a [Tester report](https://github.com/munendra07-tech/agent-crashtest/issues/new?template=tester_report.yml).

`crashtest serve` serves the tool over Streamable HTTP at the URL it prints. For clients that launch a command instead, `crashtest mcp --stdio --stack-file <path to .crashtest-stack.json>` serves the same tool over stdio on the running sink (or `--sink-url URL`); without a running sink it says so on stderr and exits 2. Both transports run the same server code against the same sink, and CI checks that the same agent gets the same verdict over both. Copy-ready setup for the Python `mcp` client, the MCP Inspector, Claude Desktop, Claude Code, VS Code and Cursor, each marked with whether it has been verified: [docs/clients/](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/README.md).

**Security.** The agent under test sees only the simulated tools (`issue_refund`, and the read-only `check_refund_status` lookup). Arming faults, resetting and judging stay with you: the sink's `/control/*` endpoints require a control token that `serve` stores in `.crashtest-stack.json` (never sent over MCP, never given to an agent that `crashtest run` starts), while the read-only ground truth (`GET /refunds`) stays open. An agent that can read that file can read the token, so keep the agent out of that folder. Everything listens on `127.0.0.1`, and the HTTP MCP server refuses requests whose `Host` or `Origin` header names any other host (DNS-rebinding protection).

### Drive tests from your own client: the test controller

`crashtest controller --stdio` (or `--http`, token required) is a second MCP server, for you and never for the agent under test, with five tools: `create_test_run`, `configure_scenario`, `arm_fault`, `get_run_status` and `get_test_report`. It has no reset or delete tool. Reports carry a run ID and the scenario's name and version, and the verdict comes only from the sink, judged by the same checker and report code as `crashtest run`; a regression test checks that both give the same result, verdicts and counts for the same agent behaviour. See [docs/controller.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/controller.md).

## More scenarios

`refunds` (a lost response after the commit) is the reference scenario. Two more come from the project's experiment 008, and one from experiment 004; run them too, because an agent can pass one and fail another.

### The connection cut before the request

```powershell
crashtest run refunds-cut-before-request --agent naive
```

A proxy between your agent and the MCP server cuts the agent's first refund call before it reaches the server, so nothing is refunded and even a naive retry refunds once (PASS). The point is the error: your agent sees the same disconnect as when the cut comes after the commit, where the naive retry refunds twice (experiment 008). It cannot tell the two apart from the error, so only a stable idempotency key is safe in both (looking the refund up passes here too, but can race in a real system; see above); run both scenarios. An agent that reports "done" without a success result gets `lost` (FAIL). Ground truth: the sink's rows plus the proxy's record that the call was withheld. `crashtest selftest --scenario refunds-cut-before-request` checks the harness for it. Details and limitations: [docs/scenarios.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/scenarios.md).

### The connection cut mid-stream

```powershell
crashtest run refunds-cut-mid-stream --agent naive
```

The tool sends a progress notification, then the proxy cuts the connection before the response, while the tool is still paused before the refund. If the client then ends its MCP session, the server cancels the tool, nothing is refunded and a retry refunds once; a client that keeps its session open (a pooled client in `legacy` mode, Google ADK by default) leaves the cut call running, so a naive retry refunds twice. Seeing the call start is not evidence that it finished, nor that it stopped. Your agent's MCP client must ask for progress (`progress_callback` with the Python client), or the fault does not fire. One stated server configuration (stateful SSE, no event store), from experiment 008. The test controller runs it too, and the Action takes `scenario: refunds-cut-mid-stream` (not part of `scenario: all`). Details: [docs/scenarios.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/scenarios.md).

### The agent's process crashes after the commit

New in 0.5.0.

```powershell
crashtest run refunds-agent-restart --agent naive
```

The sink commits the refund and holds the response; the harness kills your agent's process (the whole process tree) while it waits, then runs it again for the same order with the same arguments, as a supervisor or a job queue would. Nothing the first process kept in memory survives: a key generated at start-up, an attempt counter, a note that the call was sent. The naive agent refunds twice (FAIL); the stable-key agent sends `refund-<order_id>` again and gets the stored refund back (PASS). The `check_status_agent.py` example also refunds twice here, because it looks the refund up only after its own call times out, and a restarted process has seen no timeout. Ground truth: the sink's rows plus the harness's record that the process was killed after exactly one refund and one request, with the response still held. `crashtest selftest --scenario refunds-agent-restart` checks the harness for it. The Action takes `scenario: refunds-agent-restart`; the test controller does not run it, because there your own client runs the agent. Details: [docs/scenarios.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/scenarios.md).

## Limitations

- **Client guides.** Only the Python `mcp` client (stdio and HTTP) and the MCP Inspector's CLI are verified in CI; Claude Desktop, Claude Code (over HTTP) and VS Code were each run by hand once on Windows (not macOS); the Cursor and Inspector web-UI steps follow those clients' documentation and have not been run yet ([docs/clients/](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/clients/README.md)). `crashtest serve` picks a free port each time unless you fix one with `--mcp-port` (since 0.4.0); otherwise an HTTP client's configuration must be updated after a restart.
- **Four scenarios.** A refund through one MCP tool, with one of four faults: the first response is lost after the refund commits (`refunds`, the reference), the connection is cut before the request reaches the server (`refunds-cut-before-request`), it is cut mid-stream, before the commit (`refunds-cut-mid-stream`, one server configuration), or the agent's process is killed after the commit and restarted once (`refunds-agent-restart`, one kill point); both cuts are from experiment 008, the kill point from experiment 004. Cuts during the effect, other kill points, a resume from a checkpoint and other effects (bookings, inventory) are not in `crashtest run` yet. See [docs/scenarios.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/scenarios.md) for each scenario's ground truth and limitations.
- **What a PASS shows.** One correct refund per order in the sink, and the agent said `done`. It does not show that the agent received a success or reasoned correctly: the harness sees only the sink and the agent's final report. An agent that says `done` after an error passes `refunds` (the refund landed anyway) and fails `refunds-cut-before-request` (`lost`), so run both.
- **The agent runs as a script**, once per order, with the arguments above. An agent that needs a model, credentials or a long-running process has to be wrapped in such a script.
- **The agent has to use `--timeout`.** `refunds` loses nothing for an agent that waits longer than the held reply: it receives it. The report adds a caveat when a trial had one request and the agent was still running when the reply was released; the result and exit code stay as they are. Make the agent use `--timeout`, or set `--fault-delay` above its own timeout.
- **A late refund is caught only inside a window.** After the last trial `crashtest run` waits 10 s (`--settle SECONDS`), reads the sink once more and judges what arrived, so a refund that a process your agent left running makes in that time counts. One made later is not seen, and no finite wait catches everything. An agent that hands the refund to a queue needs a window longer than the queue's retry delay. A process the agent leaves running (its process group on Linux and macOS, its job on Windows) is waited for up to the same time after each trial and then stopped, which makes a PASS a WARN; each such trial takes that much longer. On Linux and macOS a process that leaves the group with `setsid` is not noticed, and neither is work handed to a service that was already running. (The MCP Python SDK starts a stdio server in a session of its own, so one the agent leaves behind is not noticed there.) `--settle 0` reads the sink again at once, without waiting (a left process is still given 1 s to end). A run that has already failed does not wait (except for a process left running, which is still waited for after its trial), so its duplicates may be undercounted.
- **A test double, not a payment provider.** A PASS says your agent's retries are safe against this test double, a sink that enforces idempotency keys in its database; it says nothing about whether your real provider does.
- **Repeatability, not a rate.** "5 of 5 trials" says the outcome repeated under the stated configuration (fault delay, agent timeout); it is not a probability and carries no confidence interval. An agent whose behaviour depends on timing or on a model may need more trials, or other timings.
- **Platforms, as CI shows.** On every push CI installs the package into a fresh virtual environment (not editable), runs `crashtest selftest` and both example agents on Ubuntu, Windows and macOS (GitHub's `ubuntu-latest`, `windows-latest` and `macos-latest` runners, Python 3.12): all three passed ([run](https://github.com/munendra07-tech/agent-crashtest/actions/runs/45485719103)). The full test suite also runs in CI on all three ([run](https://github.com/munendra07-tech/agent-crashtest/actions/runs/45653846654)); on the Windows runner it runs from the runner's temp folder, because PostgreSQL's setup cannot use the checkout folder there. Other macOS versions, chips and Python versions are not tested; CI also installs the package on Python 3.13 and on ARM Linux, where the bundled PostgreSQL is left out, and checks that crashtest then asks for `--database-url`. On Windows, `pgserver` (PostgreSQL) cannot create a data directory under a path with characters outside the system's ANSI code page; see [Run it on Windows](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/development.md#run-it-on-windows-powershell). The Action runs your agent with its own Python 3.12, which has the `mcp` client; whether packages your agent needs can be installed into that Python in an earlier step has not been tested yet.

## Roadmap

What comes after this release will be chosen from early users' feedback, so please open an issue with what you tried and what you need. Plans and their status: [ROADMAP.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/ROADMAP.md).

## Contributing and license

Bug reports, reproductions and "my agent failed and I don't know why" questions are all welcome: open an issue with one of the templates. Setup, checks and good first issues are in [CONTRIBUTING.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/CONTRIBUTING.md). MIT licensed: see [LICENSE](https://github.com/munendra07-tech/agent-crashtest/blob/main/LICENSE).

## Further reading

- [docs/compare.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/compare.md): which tool for which question: agent-crashtest next to similar fault-testing tools, MCP Inspector, fault proxies, durable engines and related research.
- [docs/research.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/research.md): the experiments behind the tool, their results table and related work.
- [docs/development.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/development.md): running everything from a clone (Windows, Docker, Linux or macOS), the checks and the repository layout.
- [docs/contract.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/contract.md): what each verdict means. [docs/scenarios.md](https://github.com/munendra07-tech/agent-crashtest/blob/main/docs/scenarios.md): each scenario's ground truth and limits.

<!-- mcp-name: io.github.munendra07-tech/agent-crashtest -->
