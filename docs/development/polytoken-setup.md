# Polytoken setup

Polytoken is an optional local-first coding agent. It runs in a terminal and sends model requests to the providers you configure. Its permissions control which actions run, are denied, or need your approval. See the [official Polytoken documentation](https://docs.polytoken.dev/) for current installation and configuration details. While contributors may use whatever methods of development they prefer, we recommmend the use of agents for the sake of clean and thoroughly tested code, and for that, we highly recommend Polytoken.

## Start a session

Follow the official [Installation](https://docs.polytoken.dev/installation/) instructions, then open a terminal in the repository and run:

```sh
polytoken
```

In the configurator, select a provider, complete authentication, and choose a default model. Press `Ctrl+S` to validate and save the configuration, then `Esc` to start the session. For the full workflow and troubleshooting links, see the official [Quick Start](https://docs.polytoken.dev/quick-start/).

Keep credentials out of configuration files. Polytoken supports environment-variable references such as `${PROVIDER_API_KEY}`; set the variable in your environment before starting the session. See [Files, Logs, and Environment](https://docs.polytoken.dev/reference/files-logs-and-env/) for details.

## Working with a coding agent

Follow the repository's `AGENTS.md` and any `AGENTS.md` in the directories you are changing. Keep submodules out of scope. Give the agent a concrete example of the result you want and identify behavior it must preserve.

**Code.** Ask for a focused change that follows nearby conventions and reuses existing code where it fits. Validate external input at appropriate boundaries. When practical, keep decision logic separate from database and network calls so you can test it independently.

**Tests.** Check whether existing tests cover the requested behavior. If they would miss a regression, add a test that detects it. Run tests covering the change before the full suite. `uv run pytest` runs the workspace suites; run the public-release contract tests separately:

```sh
uv run pytest tests/test_compose_secrets.py tests/test_example_rules.py \
  tests/test_proto_codegen_fresh.py tests/test_osprey_rpc_package.py tests/test_dependency_pins.py
```

**Documentation.** Update the guide or example readers use when a change affects how they configure or run the software. Keep documentation and examples consistent with the implementation. Use comments for decisions and constraints that code alone cannot communicate; leave change history to Git.

Before accepting a change, review the diff and ask the agent which checks passed, which failed, and what it could not verify.
