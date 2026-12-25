# Getting help and reporting issues

Osprey for AT Protocol uses its public issue tracker for bugs, feature ideas, and documentation problems: <https://github.com/skywatch-bsky/osprey-atproto/issues>. You do not need an account to read the tracker, and you can subscribe to issues you care about.

## Report a bug

Open a bug report with the [Bug report form](https://github.com/skywatch-bsky/osprey-atproto/issues/new?template=bug_report.yml). Blank issues are disabled, and the form asks for the details maintainers need to reproduce and fix a problem:

- What went wrong, and the exact steps to reproduce it, including the commands you ran.
- The component: `worker`, `ruleset`, `plugins/UDFs`, the compose setup, `tooling`, or `documentation`.
- How you deployed the stack: the public default stack, a local Compose override, the isolated smoke script, or local commands only.
- Relevant service logs (for example `docker compose logs osprey-worker`) or console output.
- Your OS, Docker and Docker Compose versions, and the commit or release you are running.

The [README](https://github.com/skywatch-bsky/osprey-atproto/blob/main/README.md) documents the supported install and run steps. Reports that follow those steps can be reproduced as written; if your setup differs, describe what you changed.

## Suggest a feature

Open a feature request with the [Feature request form](https://github.com/skywatch-bsky/osprey-atproto/issues/new?template=feature_request.md). Describe the problem you are trying to solve, who benefits, and the solution you have in mind.

## Report a security vulnerability

Never report a security vulnerability in a public issue. See [SECURITY.md](https://github.com/skywatch-bsky/osprey-atproto/blob/main/SECURITY.md): reports go through GitHub's private vulnerability reporting, where only maintainers can read them, at <https://github.com/skywatch-bsky/osprey-atproto/security/advisories/new>.

## Fix or report a documentation problem

Documentation fixes are welcome. Follow the editing process in [Edit the documentation](docs.md) and open a pull request. If you would rather point at the problem, open a bug report with the [Bug report form](https://github.com/skywatch-bsky/osprey-atproto/issues/new?template=bug_report.yml) and set the component to `documentation`.

## Statistical sidecars

The statistical sidecars under `sidecars/` live in a separate repository, [skywatch-bsky/osprey-sidecars](https://github.com/skywatch-bsky/osprey-sidecars). Report their issues there, not in this tracker.
