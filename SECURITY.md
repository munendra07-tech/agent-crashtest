# Security

## This is a test rig

`agent-crashtest` is built to run on a developer machine or in CI. It is not a service to expose.

- The sink's control endpoints (`PUT /control/faults`, `GET /control/refunds`, `POST /control/reset`) require a control token (`Authorization: Bearer <token>`) since 0.3.0. `crashtest serve` generates it and keeps it in `.crashtest-stack.json`; it is never sent over MCP and never given to an agent that `crashtest run` starts. An agent that can read that file can read the token, so keep the agent under test out of that folder. `GET /refunds`, which reads the ground truth, stays unauthenticated and read-only by design.
- Docker Compose binds every port to `127.0.0.1` only and refuses to start without `CRASHTEST_CONTROL_TOKEN`; the local stack (`--local`, `crashtest serve`) listens on `127.0.0.1`. Keep it that way.
- The HTTP MCP servers check the `Host` and `Origin` headers (DNS-rebinding protection), allowing only `127.0.0.1`, `localhost` and `[::1]`; Docker Compose adds its container names through `MCP_ALLOWED_HOSTS`. The test controller (`crashtest controller --http`) also requires the control token. Never configure the controller into an agent under test.
- The PostgreSQL password in `docker-compose.yml` (`crashtest`) is for a throwaway local database.
- The bundled PostgreSQL (the `pgserver` package, used by `crashtest serve`, `run` and `selftest` without `--database-url`) requires a password since 0.6.4. pgserver creates its data folder with trust authentication, which let any process that reached the server connect with no password, and so change the refunds a verdict is read from. On first start crashtest creates a random password and keeps it in `crashtest-password` inside the data folder (readable by your user only, where the OS allows). On every start it applies that password, accepts only password connections, and stops if a connection without the password still works. The password stays the same until you delete the data folder.
- **What this does not cover.** The agent under test runs as your user, in your folder. Anything your user can read, it can read too: the data folder with its password file, and `.crashtest-stack.json` with the control token. These protections stop accidental access and other users on the machine; they do not stop an agent written to tamper with the test. Run an agent you do not trust in a separate user account or container, with its own working folder, and pass `--data-dir` outside that folder.

## How to report a problem

Report privately, through GitHub's **"Report a vulnerability"** button on this repository's **Security** tab (private vulnerability reporting). Please do not open a public issue or pull request for any of the cases below. Include what you found, where (file, line or endpoint), and how to reproduce it.

### A secret in the repository

If you find a credential anywhere in this repository or its history (an API key, a token, a password other than the throwaway one above, a private key), report it privately as above. Do not paste the value into the report: give the file and line or commit, and say what kind of credential it is. It will be revoked first and removed afterwards.

### A way around the sink

The sink is this project's source of truth: every result counts the refunds it committed. Report privately anything that would let a refund be made, or the count be changed, without the sink recording it correctly. For example:

- a request that creates a refund without a row in the request log, or the reverse;
- a way to make two refunds for one idempotency key, or to make a replay return a different refund;
- a way for a subject under test to reach the sink's database or control endpoints, so that it could change the ground truth it is judged by.

Any of these could make a published result wrong, so they matter even though the rig runs only locally.

### The rig reachable from outside

Anything that lets the rig be reached or controlled from beyond the local machine, or that lets a test run affect something outside the rig.

## Findings about other projects

If you find, with this rig, a duplicate-effect or lost-effect bug in another project, report it to that project's maintainers through their own security process first. Do not publish it here before they have had a chance to respond.
