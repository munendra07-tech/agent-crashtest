# Releasing

Releases are tagged GitHub releases. From 0.4.1 the package is also on PyPI (`pip install "agent-crashtest[local]"`), uploaded from the tag by the `Publish` workflow (see "Publishing to PyPI" below); it can still be installed from a tag with `pip install "agent-crashtest[local] @ git+https://github.com/munendra07-tech/agent-crashtest@vX.Y.Z"`. Only the maintainer publishes a release.

## Gates

A release is published only when all of these hold:

1. The verdict tests (`tests/test_verdict_properties.py`) pass.
2. CI is green on the release commit, every job, on Ubuntu, Windows and macOS.
3. The README's install command has been run from an empty environment, followed by `crashtest selftest`.
4. Every MCP client the docs call verified has been run, in CI or by hand, and the docs say which.
5. The docs agree with the code: the README, `docs/`, `SECURITY.md` and the CLI's help.
6. Existing CLI behaviour is preserved, or each change is in the changelog as a breaking change, with what to do about it.
7. `CHANGELOG.md` has a complete entry for the version.

## Steps

1. Set `version` in `pyproject.toml`, both `version` fields in `server.json`, and `version` and `date-released` in `CITATION.cff`. Add the `CHANGELOG.md` entry, headed `## X.Y.Z (prepared, not released): ...`.
2. Push to `main` and wait for CI.
3. In the release commit, date the changelog heading, and point the README's install command and Action usage (`uses: munendra07-tech/agent-crashtest@vX.Y.Z`) at the new tag. Push, and wait for CI on that commit.
4. Tag and publish from that exact commit. The release notes are the changelog entry plus install and upgrade notes:

   ```bash
   gh release create vX.Y.Z --target <full commit SHA> --title "agent-crashtest X.Y.Z: ..." --notes-file notes.md --latest
   ```

5. From an empty environment, install from the tag, check `crashtest --version`, and run `crashtest selftest` (and each scenario's selftest).

Never move or delete a published tag. Fix forward with a patch release, as 0.2.1 fixed 0.2.0's Docker build.

## Publishing to PyPI

After a release's tag exists and its checks above have passed. The trusted publisher and both GitHub environments (`testpypi`, `pypi`, each with the owner as a required reviewer) are set up; 0.4.1 went straight to PyPI (run 46237799155) because the TestPyPI publisher was not, so TestPyPI is optional. The `Publish` workflow (`.github/workflows/publish.yml`) builds the tag and uploads it with trusted publishing, so no API token is created or stored. It runs only by hand.

**One-time setup, by the owner** (needs a PyPI account and a TestPyPI account, each with two-factor authentication):

1. On https://test.pypi.org/manage/account/publishing/ add a pending publisher: PyPI project name `agent-crashtest`, owner `munendra07-tech`, repository `agent-crashtest`, workflow `publish.yml`, environment `testpypi`.
2. Do the same on https://pypi.org/manage/account/publishing/ with environment `pypi`.
3. In the repository's Settings, Environments, create `testpypi` and `pypi`. For `pypi`, add yourself as a required reviewer, so nothing reaches PyPI without your click.

**Each publish:**

1. Actions, Publish, Run workflow: target `testpypi`, ref the tag (for example `v0.4.1`). The workflow refuses a tag that doesn't match the version in `pyproject.toml`.
2. From an empty environment: `pip install --index-url https://test.pypi.org/simple/ --extra-index-url https://pypi.org/simple/ "agent-crashtest[local]==<version>"`, then `crashtest --version` and `crashtest selftest`.
3. If that passes, run it again with target `pypi` and approve the environment when asked. Then check `pip install "agent-crashtest[local]==<version>"` the same way.

A version can be uploaded to PyPI only once, even if it is deleted later. Fix a bad upload with a new patch version.
