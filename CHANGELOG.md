# Changelog

## Unreleased

- **Fix: `crashtest selftest` failed in GitHub Codespaces** with "runtime directory /tmp/runtime-1000 has writable mode 0756; set XDG_RUNTIME_DIR instead" (reported by a tester, 11 December 2026). The bundled PostgreSQL (pgserver) asks platformdirs for a per-user runtime folder when it is imported. Without a usable `XDG_RUNTIME_DIR`, platformdirs falls back to `<tmp>/runtime-<uid>`, and newer releases (4.14.8 here) refuse that folder when other users can write to it. Some machines, Codespaces among them, already have it with such a mode (0756). crashtest now checks before importing pgserver; if the folder is refused, it uses a private folder of its own (`<tmp>/crashtest-runtime-<uid>`, mode 0700) and says so on stderr. It does not loosen platformdirs' check or touch the other folder. The test suite gets the same fix, so `pytest` no longer stops at collection there. In a Codespace, `git pull` (the install is editable) or a new Codespace picks up the fix; elsewhere, until this is released, `chmod 700 /tmp/runtime-$(id -u)` before `crashtest selftest` works around it.

## 0.6.4 (9 December 2026): a password on the bundled database, secrets kept out of reports, Codespaces, and a Google ADK example

No verdict, checker or contract change. Every existing command behaves as before, apart from clearer report text and a password on the bundled database. Upgrade with `pip install -U "agent-crashtest[local]"`.

- **Security: the bundled PostgreSQL now requires a password.** pgserver creates its data folder with trust authentication, so any process that reached the server (over TCP on `127.0.0.1` on Windows, a Unix socket elsewhere) could connect with no password and change the refunds a verdict is read from; SECURITY.md lists that as a vulnerability. On first start crashtest creates a random password and keeps it in `crashtest-password` in the data folder; on every start it accepts only password connections and stops if a connection without the password still works. Existing data folders are converted on their next start; `--database-url` is unchanged. This stops accidental access and other users on the machine; an agent running as your user can still read your files, so run an agent you do not trust in its own account or container (SECURITY.md). Found by a technical audit, 9 December 2026.

- **Try it in the browser:** an "Open in GitHub Codespaces" button in the README, backed by `.devcontainer/devcontainer.json` (Python 3.12, the package installed from the checkout, the image's non-root user). There's nothing to install. CI's new `devcontainer` job builds the container as Codespaces would, and runs `crashtest selftest` plus a generated `init-agent` script inside it.

- **Reports no longer copy likely secrets from your agent's output.** When an agent exits with an error, the end of its stderr goes into the report, and from there into files, JUnit and the GitHub Actions job summary. So does the optional `detail` in its last JSON line. Both are now redacted first: passwords in URLs (also ones containing `/` or `@`), `Bearer` tokens, bare JSON Web Tokens, private key blocks, common API-key formats (OpenAI, Anthropic, GitHub, Slack, AWS, Google, Stripe, Hugging Face), `api_key=`/`token:`-style values (quoted values with spaces included), and the values of environment variables whose names look secret. This is best effort, so agents still shouldn't print secrets.

- **Dependencies:** `filelock` 4.3.0 in `subjects/requirements/crewai.txt` (Dependabot #30), which clears 30 low and medium advisories. That file is only the isolated environment for re-running experiment 003's CrewAI subject; the `agent-crashtest` package does not depend on it.

- **`agent-crashtest` is also a command name,** the same as `crashtest`, so `uvx agent-crashtest controller --stack-file=PATH --stdio` works. With a new `server.json` and a hidden `mcp-name` line in the README, this lets the test controller be listed in the official MCP Registry, described as a test harness that needs `crashtest serve` running. The listing asks for the full path of `.crashtest-stack.json`, because an MCP client starts the controller in a folder of its own, and `docs/controller.md` says to install it only in your own client, never in the app whose agent you are testing.

- **`refunds-cut-mid-stream`: corrected what a duplicate can mean.** The docs said a naive retry after a mid-stream cut refunds once, because the server cancels the cut call. That holds only when the client ends its MCP session or uses protocol 2026-07-28. A client that keeps a 2025-11-25 session open and reuses it (Google ADK 2.16.0 by default, or a pooled reference `mcp` client) leaves the cut call running: it commits after its pause, and a naive retry refunds twice (found 8 December 2026 by running framework agents with scripted models). The scenario's limitations, `docs/scenarios.md`, the README and the report's likely cause now say so. The verdict was already right; only the explanation changes. A stable key gives one refund either way.

- **A FAIL in which the scenario's fault never fired now says so.** The failure is real, but that fault did not cause it, so the report adds a caveat naming those trials. The docs also now say what happens to a client that sends no progress token in the mid-stream scenario: the fault cannot fire, the proxy withholds the response instead, and the run is INCONCLUSIVE, or FAIL if the agent refunds again.

- **A Google ADK example** (`examples/frameworks/adk_agent.py`) (towards #9): ADK 2.16.0's `LlmAgent` with its own MCP client and a scripted model, so no Gemini key. CI checks naive FAIL and stable key PASS. Settings cover ADK's modern protocol, a SQLite session and resumability for the restart scenario.

- **The OpenAI Agents SDK example takes `REFUND_SDK_RETRIES`** (the SDK's own `max_retry_attempts`, default 0) and `REFUND_MODEL_RETRY`. With retries on, the SDK resends a timed-out call before the model sees an error: 2 refunds without a key, 1 with one. The default behaviour is unchanged.

- Docs: the README says in one line what sets agent-crashtest apart: it counts the side effect where it lands (0, 1 or N times), and it is a pre-production test.

## 0.6.3 (6 December 2026): a narrower dependency pin

- **Only the one broken `opentelemetry-api` release is excluded now.** 0.6.2 required `opentelemetry-api<1.46` after 1.46.0 broke FastAPI 0.165.1. Both projects have since fixed it: `opentelemetry-api` 1.46.1 works with FastAPI 0.165.1, and FastAPI 0.165.2 works with `opentelemetry-api` 1.46.0 (each checked with `crashtest selftest`, 6 December 2026). agent-crashtest now requires `opentelemetry-api!=1.46.0`, so it no longer holds back newer releases or conflicts with packages that need them.

- Docs: the Claude Code guide is verified by hand once over HTTP on Windows (#18): Claude Code 2.1.335 found both tools, called `issue_refund` once with an idempotency key it made up, checked the status, and the verdict was `correct`. Its tool timeout outlasted the 30 s hold, so the run shows that the setup works, not what Claude Code does after a lost reply.

## 0.6.2 (4 December 2026): hotfix for fresh installs

- **Fresh installs work again.** `opentelemetry-api` 1.46.0, released on 4 December 2026, is incompatible with FastAPI 0.165: every request to the sink raised `TypeError` in `get_logger()`, so `crashtest selftest` and `run` failed on any new install of 0.6.1 or earlier. agent-crashtest now requires `opentelemetry-api<1.46` until the two agree. Existing environments with an older `opentelemetry-api` were not affected. If you installed after that release, upgrade: `pip install -U "agent-crashtest[local]"`.
- **`crashtest run --agent-timeout SECONDS`**: how long the agent process may run in one trial before it is stopped. The default stays 60 seconds, so nothing changes without it. A model running on a CPU can need much longer.
- **An example agent on a local model through Ollama** (`examples/frameworks/ollama_agent.py`), prompted by feedback that people running local models are underrepresented. The model decides the tool calls, the key, the retries and the report. **Community-run: not yet run end to end on a local model.** CI tests its plumbing against a stand-in for Ollama. By hand on 4 December 2026, with `qwen3:4b` on a CPU-only Windows laptop, no run reached a tool call (the runs that finished were INCONCLUSIVE); the details are in `examples/frameworks/README.md`.
- Docs: on Windows, an agent that uses async `psycopg` must run on `asyncio.SelectorEventLoop`; otherwise its pool times out before the tool call and every trial is INCONCLUSIVE.

## 0.6.1 (4 December 2026): `init-agent`, and your own PostgreSQL with `--database-url`

A patch release from tester and community feedback. No verdict, checker or contract change, and every existing command behaves as before. Upgrade with `pip install -U "agent-crashtest[local]"`.

- **Dependencies:** setup-node 7 in CI; httpx 0.29.0, pyyaml 6.0.4, sse-starlette 3.7.1, httpcore2 2.16.2 and ruff 0.17.6 in the lock file (Dependabot #23 to #28).
- **`crashtest init-agent my_agent.py` writes a ready-to-edit agent script,** prompted by community feedback asking for an easier way to wrap an existing agent. It follows the `crashtest run` contract, passes `refunds` unedited, and marks where your own agent or MCP client goes. An existing file is overwritten only with `--force`.
- **`--database-url`: use your own PostgreSQL instead of the bundled one** (`serve`, `run` and `selftest`, or `CRASHTEST_DATABASE_URL`). This is for sandboxes, containers and root shells where pgserver cannot start, as two testers hit in December 2026. With it the `local` extra isn't needed, and CI's new `external-database` job runs all four scenarios' selftests against a PostgreSQL service over TCP, installed without pgserver. Safety:
  - crashtest refuses a database that holds any table besides the sink's own (`refunds`, `request_log`, `faults`), or a `refunds` table that is not the sink's, so a test refund can never land among real data;
  - the password is hidden in everything it prints;
  - the agent under test never receives `CRASHTEST_DATABASE_URL`, because an agent that could reach the database could write refunds past the sink.

  The startup error for a forbidden Unix socket, or for root, now points to this option.
- **CI runs on pushes to `main` only**; other branches are tested through their pull requests. This ends the duplicate runs on every Dependabot update.

## 0.6.0 (1 December 2026): honest PASS reports, strict example settings, an OpenAI Agents SDK example

Shaped by three independent reviews: two by Sai (#22) and a third review of `main`. No verdict, checker or contract change: every trial is still judged from the sink's rows, and existing JSON keys are unchanged (some are added). Upgrade with `pip install -U "agent-crashtest[local]"`. Two things read differently: the PASS headline now says the agent's `done` is not verified, and the OpenAI Agents SDK example's settings must be spelt exactly (a typo stops it with exit code 2).

From a third independent review of `main` at 904d366 (1 December 2026). It confirmed the OpenAI Agents SDK default text, the sink's idempotency (repeats replay the same row, a changed body gets 409, a null key is never deduplicated), the lost-response window, the example's connect-failure detail and the typo exit, and 123 tests that need no PostgreSQL. Its live trial could not run, because the bundled PostgreSQL failed on `chown`/`setuid`:
- **The OpenAI Agents SDK example's own error handler no longer passes the exception's message to the model,** only its type, as the SDK's default does. A message can carry URLs, headers or other details a model should not see.
- **Running as root gets the right startup advice.** As root, pgserver creates a `pgserver` user, `chown`s the data directory to it and starts PostgreSQL as that user (`setuid`), because PostgreSQL refuses to run as root. A container or sandbox that does not allow that fails, often with "Invalid argument". The error now says so and says to run as a normal, non-root user, instead of suggesting `--data-dir`.
- **The typo checks no longer depend on PostgreSQL.** New tests run each framework example directly with a misspelt setting and an address with no server: exit code 2 and the error, before any connection. The stack-based tests, which also count zero requests at the sink, stay.
- **The docs say what a green framework check means:** a model that retries the opaque error without a stable key doubles the refund. It does not mean that the SDK, or any real model, is safe.

- **The VS Code and Cursor guide is brought up to date** (#19; still not verified in an editor). VS Code's MCP documentation (25 November 2026) now puts new configurations in a workspace-root `.mcp.json` with a top-level `mcpServers` object; the guide's `.vscode/mcp.json` with `servers` is the Local harness's format, deprecated for removal in February 2027. The guide now gives the current format first and the old one as a fallback, uses the fixed URL `http://127.0.0.1:8102/mcp` throughout (it showed a `PORT` placeholder in the files while telling readers to use 8102), and adds numbered steps, the prompt to send once, how to choose `--report`, and what to report. Its server side was checked on Windows with 0.5.0 from PyPI: a Streamable HTTP MCP client found both tools at that URL, an armed call lost its response, and `crashtest verdict` judged the trial. The README also says to install agent-crashtest in its own environment and run the agent with `--python`.

Changes from Sai's retest of 8fc9019 (1 December 2026; Linux, Python 3.12.14, OpenAI Agents SDK 0.26.0). He confirmed the previous fixes: the guessed-`done` headline and `client_acknowledgement_verified: false` in JSON and JUnit; an honest `unknown` giving WARN with exit 0; the SDK default handler with naive keying FAILing (5 orders, 10 refunds) and with keying unset PASSing (5 orders, 5 refunds). Thank you, Sai:
- **A misspelt example setting stops the run instead of silently testing the other configuration.** In the framework examples, any `REFUND_KEYING` other than `naive` used to mean the stable key, so a typo such as `naiev` ran the safe configuration and passed; likewise `REFUND_ERROR_HANDLER=sdk-default` ran the custom handler. All three examples (Pydantic AI, LangGraph, OpenAI Agents SDK) now accept only the listed values (unset keeps the default), print the chosen settings on stderr, and exit with code 2 before connecting, so no refund request is sent; `crashtest run` then reports INCONCLUSIVE with the error. Tests check that each misspelling sends zero requests.
- **An agent can say why it reported what it did.** The agent's JSON line may carry an optional `"detail"` string; `crashtest run` keeps it as the trial's note (`agent detail: ...`), marked as the agent's own words. The OpenAI Agents SDK example uses it to tell a failed MCP connection (`connect failed: <exception type>`) from a run that gave up after failed tool calls (`issue_refund failed N time(s)`); it reports exception types only, never messages.
- **Clearer JSON.** `observed` gains `correct_and_reported_done`, the same count as `confirmed_success` under a name that says what it is (one correct refund in the sink, and the agent reported `done`, its own word); `confirmed_success` stays. The text and JUnit reports use the same label. The README documents the main JSON fields.
- **The PostgreSQL startup advice no longer promises a fix it can't give.** On Linux and macOS, pgserver serves PostgreSQL only over a Unix socket (TCP is off), so a sandbox that forbids Unix sockets fails whatever the data directory. For that error the message now says so, and says to run where Unix sockets are allowed; `crashtest run` and `selftest` have no TCP-only option yet (on the roadmap). Other start errors keep the `--data-dir` hint.
- **The Action can run all four scenarios, and says what ran.** `scenario: all` is unchanged (the first two scenarios); the new `scenario: every` runs all four. Whatever the input, the job summary starts with a table of the scenarios that actually ran, each with its result and exit code, and a new `scenarios` output lists them. CI checks that `every` writes four PASS reports for the stable-key agent.
- **Two CI policies, documented apart:** `--fail-on-report-mismatch` fails only when the agent's report contradicts the sink (an honest `unknown` still exits 0); requiring every scenario to PASS means checking the `result` output or the JSON report's `result`, as no flag does it.
- **A design for independent workers and partial refunds** (`docs/proposals/independent-workers.md`, Sai's proposal): whether two workers handling the same refund job derive the same key. A proposal only; not implemented.

Changes from the second independent tester report, by Sai (1 December 2026; OpenAI Agents SDK 0.26.0 example and the v0.5.0 harness on Linux; #22). Thank you, Sai:
- **A PASS says what it does not verify.** An agent that guessed `done` after the lost reply got the same PASS (`confirmed_success`) as one that knew. The verdicts are unchanged (the harness cannot see what an agent's client received; `docs/decisions.md`), but the report now states three facts apart: the PASS headline reads "one refund committed per order (sink), and the agent reported done (not verified: ...)", the checker line says the agent's `done` is its own word, and the JSON `observed` object and the JUnit properties gain `client_acknowledgement_verified: false`. A WARN's headline now lists what the agent reported, so a CI step can decide whether an honest `unknown` should pass. JSON keys are only added; none is renamed.
- **A startup failure names PostgreSQL.** When the bundled PostgreSQL (pgserver) cannot start, the error now names it, the failed operation and its path (for example a Unix socket a sandbox forbids), and what to try, instead of a bare "Operation not permitted". A failed `pg_ctl` shows its command and last output line.
- **The OpenAI Agents SDK example runs with the SDK's default error handler too** (`REFUND_ERROR_HANDLER=sdk_default`), where the model sees only "An error occurred while running the tool."; CI checks naive FAIL and stable key PASS with both handlers. Its docs say plainly that the scripted model chooses to retry: the example shows the consequence of that choice, not how often a live model makes it.
- **One key per intended refund.** The recommended fix and the README say that `refund-<order_id>` fits an order with one refund; with partial refunds, each intended refund needs its own ID, reused on every attempt.

- **An OpenAI Agents SDK example** (issue #9): `examples/frameworks/openai_agents_agent.py`, an `Agent` run by `Runner.run` with the refund tool through the SDK's own MCP client (`MCPServerStreamableHttp`). Its model is a scripted class implementing the SDK's `Model` interface, and tracing is off, so it needs no OpenAI key and sends nothing to OpenAI. A failed MCP call reaches the model as the tool's output (the SDK's `failure_error_function`), and the model asks again. `REFUND_KEYING=naive` must FAIL with a duplicate and the default stable key must PASS; CI's `framework-examples` job checks both, pinned to openai-agents 0.26.0.

## 0.5.0 (30 November 2026): an agent-restart scenario, fixes from the first tester report

A fourth scenario, in which the agent's own process crashes after the refund committed and is restarted, and three fixes from the first independent tester report. No verdict, checker or contract change, and no change of result or exit code in the existing scenarios: every trial is still judged from the sink's rows by `crashtest.checker`. Upgrade with `pip install -U "agent-crashtest[local]"`; nothing else to change.

Fixes from the first independent tester report on 0.4.1 (five agents, three scenarios, three trials each; tracked in #21):
- **A WARN's headline says what the sink holds.** It always said "the sink holds exactly one refund per order", even in a cut scenario where nothing was refunded. It now says "no refund was made in any trial" when every trial has 0 refunds, and "no order was refunded more than once" when the counts differ. The result and exit code are unchanged.
- **The mid-stream cut has its own caveat.** A PASS without an idempotency key in `refunds-cut-mid-stream` reused the caveat of `refunds-cut-before-request`, which said the connection was cut before the request; it now says the cut came after a progress notification and before the commit.
- **`examples/check_status_agent.py` asks for progress**, so `refunds-cut-mid-stream` cuts its call. Without a progress callback the fault never fired and the run was INCONCLUSIVE (exit 3). `tests/test_scenario_mid_stream.py` now runs it: one refund per trial, the cut confirmed, PASS with the no-key caveat.

- The harness reads the sink's rows again once when the connection to the sink drops (`httpx.TransportError`). The read changes nothing; an idle keep-alive connection closed by the sink while an agent was killed and restarted had failed a `refunds-agent-restart` test on macOS CI.
- **On PyPI.** Since 0.4.1 (29 November 2026) the package is at https://pypi.org/project/agent-crashtest/, so `pip install "agent-crashtest[local]"` works; the README's quickstart and `docs/connect-your-client.md` use it, with the Git tag as the alternative.
- **A fourth scenario, `refunds-agent-restart`**: the agent's own process crashes after the commit and is restarted. The sink commits the refund and holds the response; `crashtest run` kills the agent's process tree while it waits (as soon as the sink holds the refund), then runs the agent again once with the same arguments. The verdict comes from the sink, as in every scenario: the naive example agent refunds twice (FAIL), the stable-key agent once (PASS). The fault is confirmed by the harness's record (`fault_record` in the JSON report): at the kill, the sink held exactly one refund and one request for the order, with the response still held. Defaults: a 5 s hold and a 10 s agent timeout, so the first process is waiting, not retrying, when it is killed. `crashtest selftest --scenario refunds-agent-restart` (the naive agent must FAIL with a duplicate, the stable-key one PASS, the kill confirmed in every trial), and the Action takes `scenario: refunds-agent-restart`; `scenario: all` is unchanged. The test controller does not run it (there the developer's client runs the agent, so the harness has no process to kill) and says so. From experiment 004's `during_tool` kill point, without a framework. No verdict or checker change; the other scenarios are unchanged.

## 0.4.1 (29 November 2026): the first PyPI upload, startup errors reported once

A patch release. No verdict, checker or contract change, and no change of result or exit code: every trial is still judged from the sink's rows by `crashtest.checker`. The first release meant to be installable from PyPI as well as from the Git tag.

- The README's links and demo GIF are absolute URLs, so they also work on pypi.org.
- Docs: [docs/compare.md](docs/compare.md), which tool for which question; the README opens with a demo GIF and a link to the demo video, and its first screen lists all three scenarios.
- `CITATION.cff`, so GitHub offers "Cite this repository".
- **Ready for PyPI**: `pyproject.toml` has the project's readme, author, links, keywords and classifiers; a manual `publish.yml` workflow uploads to TestPyPI or PyPI with trusted publishing; `docs/RELEASING.md` has a "Publishing to PyPI" section. No dependency or version change.
- **An agent that fails before calling the tool is reported once** (issue 11; based on PR 14 by deosiree). When the agent script exits with an error before any refund request in every trial, for example an `ImportError` because a package is missing in the agent's Python, the summary now says so once, with the error, and the report gives one likely cause and one fix (`--python` to select the interpreter that has the agent's packages). The text and Markdown reports no longer repeat the same error per trial; the JSON and JUnit reports keep every trial's note. When the errors differ, or only some trials fail, the per-trial notes are shown as before. Result and exit code are unchanged (INCONCLUSIVE, 3).

## 0.4.0 (28 November 2026): a mid-stream cut scenario, fixed ports, Claude Desktop verified by hand

A minor release. No verdict, checker or contract change: every trial is still judged from the sink's rows by `crashtest.checker`. Existing commands, the Action's `scenario: all` and the first two scenarios' results are unchanged.


- **`crashtest serve --mcp-port N` and `--sink-port N`** fix the MCP server's HTTP port and the sink's port, so an HTTP client's configuration (VS Code, Cursor, Claude Code over HTTP) survives a restart. Without them, ports are free ones, as before. A port that is in use, out of range, or given for both is refused before anything starts (exit code 2, with the reason).
- **`crashtest serve` prints the test controller's command** beside the agent-facing server, labelled "for you, never for the agent".
- **A third scenario, `refunds-cut-mid-stream`** (experiment 008's `mid_stream` cut): the tool sends a progress notification and pauses; a proxy lets the notification through and cuts before the response; the server (stateful SSE, no event store, stated in the scenario) cancels the tool, so nothing is refunded. `crashtest run refunds-cut-mid-stream` and `crashtest selftest --scenario refunds-cut-mid-stream` (both example agents must PASS with the cut confirmed). The agent's client must ask for progress, or the trial is INCONCLUSIVE with that fix in the report. Its default agent timeout is 10 s. No verdict or checker change.
- **The test controller runs `refunds-cut-mid-stream`.** `crashtest serve` now also starts the mid-stream MCP server and lists every server's URL under `mcp_urls` in `.crashtest-stack.json` (`mcp_url` is unchanged). With a stack file from an older `serve`, `create_test_run` says to restart it.
- **The Action takes `scenario: refunds-cut-mid-stream`.** `scenario: all` is unchanged (refunds and the cut before the request), so existing builds do not change.
- **The example agents ask for progress** on `issue_refund` (a no-op `progress_callback`), which the mid-stream scenario needs; the other scenarios' servers send no progress, so their results are unchanged.
- `crashtest run --client-timeout` now defaults to the scenario's value (2 s, as before, for the first two scenarios).
- **`crashtest serve` survives a slow PostgreSQL recovery.** After an unclean shutdown (a closed terminal, sleep or power-off), PostgreSQL first recovers its data directory, which on Windows can take longer than the 10 s that pgserver gives `pg_ctl start`; `serve` then failed with a `TimeoutExpired` traceback while the server kept starting in the background. It now says it is waiting and connects once PostgreSQL is ready (up to 3 minutes). Found in a manual Claude Desktop trial.
- **Claude Desktop: verified by hand on Windows, one trial.** Claude Desktop (Microsoft Store) launched `crashtest mcp --stdio`, listed both tools and called `issue_refund`. The guide now gives the Store version's config location, says to merge `mcpServers` into a file that already has settings, and to switch the tool on in the chat. The trial's result, with what it does not show, is in `docs/clients/claude-desktop.md`. macOS has not been run.
- Dependencies: `actions/upload-artifact` v7 in the workflows; in `requirements-lock.txt`, fastapi 0.165.0, librt 0.17.0, httpx2 2.16.2, python-multipart 0.0.34 and platformdirs 4.14.8.
- A slow-response scenario was considered and not added: `refunds` already is one (docs/scenarios.md, docs/decisions.md).

## 0.3.1 (27 November 2026): the Action runs both scenarios, honest PASS reports, quieter output

A patch release. No verdict, checker or contract change, and no change of result or exit code for any run: every trial is still judged from the sink's rows by `crashtest.checker` (the verdict-property tests check every case).

From a maintainer-side test run of v0.3.0 (not counted as an independent tester report):
- **The Action takes a `scenario` input:** `refunds` (the default, unchanged), `refunds-cut-before-request`, or `all`. With `all` it runs both scenarios one after the other; its `result` is the worst of the two, its `exit-code` the most serious, and `junit-file` lists both reports. CI shows why it matters: a test agent that reports "done" after an error passes `refunds` alone and fails with `all`.
- **A PASS that never sent an idempotency key says so.** When no request in any trial carried a key, the report's recommended-fix section carries a caveat instead of "nothing to fix". In the refunds scenario: the agent avoided the duplicate some other way (for example a lookup), which can race with a commit in a real system. In the cut scenario: nothing was committed before the retry. The caveat is in all four formats (`caveats` in JSON, a `caveat` property in JUnit).
- **`crashtest selftest`'s passing line no longer says your agent's result "can be trusted".** It now says the harness's counts are reliable on this machine, and that a PASS covers only the scenario.
- **The connection cut no longer prints a traceback.** In `refunds-cut-before-request` the refund MCP server used to log a full `ClientDisconnect` traceback ("Exception in ASGI application") on every trial, which read like a crash. It now logs one line: the client disconnected before its request was read, and no tool was called. Other errors keep their traceback.

Also:
- **`crashtest --version`** prints the installed version.
- **Reports say what ran the test**: the JSON report has `report_schema` (the layout's version; keys are only added within a version) and `environment` (the agent-crashtest, `mcp` and Python versions, the OS, its release and the machine type), and the JUnit report has the same as `env_*` properties. No host name, user name, path or environment variable is recorded. The text and Markdown reports are unchanged.
- **A stack file left by a killed `crashtest serve` is cleaned up.** `serve` now records its process ID in `.crashtest-stack.json`; when a later command finds that the process is gone, it removes the file and says so on stderr, instead of using URLs that point at nothing.
- **CI runs the full test suite on Windows and macOS**, not only on Ubuntu.
- Docs: a status lookup before retrying (`check_refund_status`) is no longer presented as equal to an idempotency key; the README, `docs/scenarios.md`, `docs/connect-your-client.md` and the example say it can race in a real system. The README's limitations say what a PASS does and does not show, and that the full suite runs in CI on all three systems.
- New: a **Tester report** issue form for sharing any result, pass or fail: self-test only or a completed run, both scenarios' results, setup, MCP client or framework, full output, suggestions, and permission to quote.
- New: `CODE_OF_CONDUCT.md` (Contributor Covenant 2.1), a pull-request template, [docs/testing.md](docs/testing.md), [docs/RELEASING.md](docs/RELEASING.md) and [docs/decisions.md](docs/decisions.md). `CONTRIBUTING.md`'s good first issues are brought up to date.
- For maintainers: `tools/triage_report.py` reads the issues labelled `tester-report` and prints the tracker, applying the counting rules and checking that the pasted output supports the chosen result. `.github/workflows/reproduce.yml` (started by hand) installs a release on a chosen OS and Python version and runs the self-tests and both example agents. Neither posts, labels or closes anything; see [docs/testing.md](docs/testing.md).

**Compatibility.** Nothing is removed and no default changes. If you parse output:
- `crashtest selftest`'s passing line has new wording (exit code 0, as before).
- A PASS report's recommended-fix section can show the caveat where it said "nothing to fix in this scenario" (text and Markdown).
- The JSON report has a new `caveats` key (a list, empty unless the caveat applies) under the same `report_schema`; keys are only ever added within a schema version.
- JUnit reports can carry a new `caveat` property.

## 0.3.0 (25 November 2026): connect over stdio, a control token, a test controller, a second scenario

Easier to connect, harder for the agent under test to tamper with, and a second fault taken from experiment 008. No verdict, checker or contract change: every trial is still judged from the sink's rows by `crashtest.checker`, and the reference scenario's reports are byte-identical to 0.2.1's apart from the additive run metadata below.

- **`crashtest mcp --stdio`** serves the same refund MCP server over stdio, for clients that launch a command (Claude Desktop, IDEs, the MCP Inspector). It finds the running sink from `--sink-url`, `CRASHTEST_SINK_URL` or the stack file (`--stack-file`), and exits 2 with a message on stderr when no sink answers. CI checks on Ubuntu, Windows and macOS that the same agent gets the same verdict over stdio and over HTTP.
- **A control token on the sink.** `/control/*` (arming faults, reset) now requires `Authorization: Bearer <token>`; `GET /refunds` (the read-only ground truth) stays open. `crashtest serve` generates the token and stores it in `.crashtest-stack.json`, never in MCP output; `arm`, `run`, `selftest`, the Action and the experiment runners pass it automatically, and agents started by `crashtest run` get an environment without it. **Docker Compose now requires `CRASHTEST_CONTROL_TOKEN`** to be set before `docker compose up`; scripts or `curl` commands that call `/control/*` directly must send the token.
- **DNS-rebinding protection** is on by default for the HTTP MCP server: the `Host` and `Origin` headers must name `127.0.0.1`, `localhost` or `[::1]` (421 / 403 otherwise). Docker keeps it on and lists its container names in `MCP_ALLOWED_HOSTS`.
- **Client guides** in `docs/clients/`, each marked with its verification status: the Python `mcp` client and the MCP Inspector's CLI are verified in CI (a new `inspector` job); Claude Desktop, Claude Code, VS Code, Cursor and the Inspector's web UI are not yet verified.
- **`crashtest controller --stdio | --http`**: a separate MCP server for the developer, never for the agent, with `create_test_run`, `configure_scenario`, `arm_fault`, `get_run_status` and `get_test_report`. No reset or delete tool; token-protected over HTTP; verdicts only from the sink through the same checker and report code as `crashtest run` (a regression test checks both give the same result, verdicts and counts). `docs/controller.md`.
- **Scenarios.** `crashtest run <scenario>` and `crashtest selftest --scenario <scenario>`: `refunds` (the reference, unchanged) and **`refunds-cut-before-request`** from experiment 008: a proxy cuts the agent's first call before it reaches the server, so nothing is refunded, yet the agent sees the same error as after a cut that follows the commit. Ground truth: the sink's rows plus the proxy's record, reported per trial as `fault_record`. `docs/scenarios.md` has its results table and limitations.
- **Reports** carry a run ID, the scenario's name and version, and which driver produced them (`crashtest run` or the controller): additive JSON keys and JUnit properties, and one extra line in the text and Markdown reports.
- **Framework examples** in `examples/frameworks/`: a Pydantic AI agent and a LangGraph agent, each driven by a scripted model (no API key), checked in CI (naive FAIL, stable key PASS). Frameworks that need a model key are not included.
- **A read-only lookup tool**, contributed in PR #15: `check_refund_status(order_id)` on the refund MCP server says whether a refund exists, changing nothing, and `examples/check_status_agent.py` looks the refund up after a timeout before retrying.
- `subjects/requirements/crewai.txt` warns that it pins a chromadb version with open critical and high advisories, used only to reproduce experiment 003.

## 0.2.1: the Docker images build again

The three Dockerfiles copy `examples/`, which the 0.2.0 package build needs; `docker compose up` failed at v0.2.0. No other change: `pip install`, `crashtest run refunds`, `crashtest selftest` and the GitHub Action behave as in 0.2.0. The README's install command and Action usage now name `@v0.2.1`.

## 0.2.0: crashtest run refunds, a PASS/FAIL report and a GitHub Action

One command now tells a developer whether their agent refunds twice when a tool's response is lost, and why. No experiment, results file, verdict or contract text changed; the server, sink, checker and the 0.1.0 commands are reused as they were.

- **`crashtest run refunds --agent naive|stable_key|PATH`** starts the local stack, arms the lost-response fault for a fresh order per trial (`--trials`, default 5), runs the agent once per order and prints the report.
- **`crashtest selftest`** checks the harness itself before you trust a result about your own agent: it runs `crashtest run refunds` with both example agents as controls (3 trials each) and passes only if the naive agent FAILs with a duplicate and the fault confirmed in every trial and the stable-key agent PASSes. Exit 0 when both controls behave, 1 when one misbehaves (the harness is at fault, not your agent), 2 for an environment error. No new verdicts.
- **Two example agents** in `examples/`, both short scripts on the plain `mcp` client and templates for your own: `naive_retry_agent.py` retries with no idempotency key (FAIL), `stable_key_agent.py` sends one key per order (PASS). They are installed with the package.
- **The report** keeps three parts apart: what was observed (from the sink and the harness), the likely cause (labelled as an inference) and the recommended fix. PASS means every trial's verdict from the checker is `correct`. Every report states what was tested (one simulated refund tool over MCP and one fault, a lost response), that the tool is a test double writing only to a local PostgreSQL, and the result as "N of N trials": repeatability under the stated configuration, not a rate. `--format text|json|markdown|junit`, `--output`, `--junit-file`, `--markdown-file`.
- **Exit codes:** 0 PASS; 1 a duplicate or lost refund; 2 an environment or configuration error; 3 the fault could not be confirmed. When the sink is correct but the agent's report contradicts it, the run shows WARN and exits 0, or 1 with `--fail-on-report-mismatch`.
- **A GitHub Action** (`action.yml`): `uses: munendra07-tech/agent-crashtest@v0.2.0` with `agent`, `trials` and `fail-on-duplicate-effect`. It writes a JUnit report and the Markdown report to the job summary, and fails on a duplicate refund.
- **CI** installs the package from scratch on a clean Ubuntu runner and runs `crashtest selftest` and both example agents (FAIL, then PASS), and runs the Action itself on both.
- **Tests:** the five connection-drop tests in `tests/test_client_matrix.py` that raced the client's timeout against the proxy's cut now give the client a 10-second timeout, so the cut always comes first. New tests cover `crashtest run refunds`, its formats and exit codes.
- **The README is a landing page** (what, why, quickstart with expected output, how it works, the Action, limitations); the research results follow, unchanged. Issue templates (bug, question, "my agent failed"), good first issues in `CONTRIBUTING.md`, and Dependabot for pip and GitHub Actions.

## 0.1.0: the crash-test connector

A developer can now install agent-crashtest and crash-test their own MCP client in four commands. No experiment, results file or contract text changed.

- **`crashtest serve`** starts PostgreSQL, the sink and the MCP server with its fake `issue_refund` tool on this machine, and prints their URLs.
- **`crashtest arm ORDER_ID`** makes the next refund for an order lose its response: the sink commits it, then holds the response past the client's timeout.
- **`crashtest verdict ORDER_ID`** reads the sink and prints how many refunds were committed, the checker's verdict, and whether the client's report agrees with the sink. It exits 0 only for `correct`.
- **`pip install "agent-crashtest[local]"`**: the `local` extra installs a pip-packaged PostgreSQL, so no Docker is needed.
- The README opens with a "Use it" section, and `docs/connect-your-client.md` leads with the commands.

## Fifth public snapshot

Documentation only: the local MCP refund server as a connector a developer can run. No code, experiment, results file or contract text changed.

- `docs/connect-your-client.md` says the refund tool is a test double that moves no real money and that everything runs locally, and opens with the two examples (an unsafe retry with no key, and a stable key) with their commands and the sink's verdicts. Both commands were re-run on 24 November 2026 with the documented counts.
- The README's "Try it" section names the local MCP refund server and links the guide.

## Fourth public snapshot

A results table and documentation fixes. No experiment, results file, verdict or contract text changed.

**Results tables.** `python -m crashtest.results.table --write` writes a summary table into the README (one row per experiment, machine and run conditions) and every cell into `docs/results.md`, from the run files listed in `results/PUBLIC_RUNS.txt` and only for experiments 001 to 008. Verdicts are re-derived with the current checker, taking every refund's amount as correct (amounts can be checked only against the sink database, with `python -m crashtest.results.reverdict`); they differ from the recorded verdicts in 0 trials. Experiment 006 shows its recorded verdicts and links its hand-checked corrections. Rows never pool machines or run conditions. A test checks that both tables match the results files.

**Documentation.** Status updates to `docs/architecture.md` (the result store and the DBOS subject exist), a dated note on `docs/research-gaps.md`, a status note on section 4 of the implementation gap report, the arXiv replication marked not scheduled in the roadmap, and in the README a note that 008 did not test a silent drop and a date on the 19-test check.

## Third public snapshot

Experiment 008, contract version 0.4, and `sink_retries` for experiment 003. No earlier verdict or results file changed.

**Experiment 008: a connection cut before the request, and mid-stream.** The write-up, its pre-registered plan, the runner (`src/crashtest/experiment/cut_points.py`), its tests (`tests/test_cut_points.py`), the experiment workflow option, and the two runs of record (Windows and Linux, 480 trials each; every one of 48 cells matched its prediction on both). The proxy gains two cut points, `before_request` and `mid_stream`; the MCP server can send a progress event and pause before its effect; the local stack serves two stateful SSE servers that do.

**Contract version 0.4.** `fault_confirmed` now means the fault fired where its fault point says, decided for every connection drop by `DropRecord.landed_as_intended`. For 008's two new cuts that is before the commit. For experiments 001 to 007 every fault point is after the commit, so no earlier value or verdict changes (`docs/audits/contract-v0.4-review.md`).

**`sink_retries` for experiment 003.** Its records now carry the field, as 002 and 007's do. A new test fails the proxy's first sink read and checks that a 003 trial counts the retry. Earlier 003 files do not have it.

**Evidence: 008 and the proxy change.** 008's runs of record used the proxy from before the second snapshot's fix. Two re-runs on the maintainer's development tree, one after each of the proxy's two changes, matched every one of the 48 cells at 5 trials per cell (the runs of record used 10). That shows no outcome changed at that sample size, not a rate. In the second re-run, two trials' second attempts hung for 130.8 s and 40.4 s while the laptop was in Windows Modern Standby; their outcomes were unaffected. The re-runs are not published (`PROVENANCE.md`).

## Second public snapshot

A harness fix and tests. No experiment, result or contract text changed: `docs/contract.md` is still v0.3, and every results file is unchanged.

**Fixed: the fault proxy's reads of the sink.** The connection-drop proxy (`src/crashtest/faults/drop_proxy.py`) waits for a refund to commit before it cuts a connection, by polling the sink.
- It now keeps one HTTP client to the sink for its whole life. Before, it created a client for each commit wait; that took about 150 ms, and up to about 750 ms on a loaded machine, and could lose the race with a client's timeout.
- That client drops idle connections after 1 second (`SINK_KEEPALIVE_S`), before the sink's server does (5 seconds). Without this, a read could reuse a connection the server had just closed.
- A read that fails at the connection level is retried once. This is a second race, between a read and the sink closing an idle connection; it was found by code review, not seen in a run. A timeout or an HTTP error status is not retried, so a slow or failing sink still shows as one.

**New trial field: `sink_retries`.** In the trial records of experiments 002 and 007: the number of sink reads the proxy retried during the trial, or `null` when the trial ran without the proxy. Results files written before this change do not have the field, and experiment 003's records (`single_call`) do not carry it yet, although its trials go through the proxy.

**Tests.**
- `tests/test_drop_proxy_sink.py`: the retry, what is not retried, the idle expiry, and a read across the expiry against the real sink.
- `tests/test_runner_smoke.py`: one trial through the 003, 004 and 005 runners' real code paths. The 004 and 005 tests run only when their subject environments are named (see the module's docstring).
- `tests/test_sink.py`: the fault-delay test allows 50 ms of slack, because a Windows timer can fire up to one clock tick (about 15.6 ms) early.

**Evidence.** Re-runs of experiments 002 and 007 with this fix, on the maintainer's development tree, matched their recorded outcomes in every cell, at 5 trials per cell (the recorded runs used 20). That shows no outcome changed at that sample size; it does not show either race is fixed, and rare changes are not ruled out. The evidence for the keep-alive fix is `tests/test_drop_proxy_sink.py` (the retry, what is not retried, and the idle expiry). No test measures the client-creation delay directly.
