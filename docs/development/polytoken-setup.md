# Coding Agent Setup

Polytoken is an optional local-first coding agent. It runs in a terminal and sends model requests to the providers you configure. Its permissions control which actions run without approval, which need your approval, and which Polytoken denies. See the [official Polytoken documentation](https://docs.polytoken.dev/) for installation and configuration details.

## Start a session

Follow the official [Installation](https://docs.polytoken.dev/installation/) instructions, then open a terminal in the repository and run:

```sh
polytoken
```

In the configurator, select a provider, complete authentication, and choose a default model. Press `Ctrl+S` to validate and save the configuration, then `Esc` to start the session. For the full workflow and troubleshooting links, see the official [Quick Start](https://docs.polytoken.dev/quick-start/).

Keep credentials out of configuration files. Polytoken supports environment-variable references such as `${PROVIDER_API_KEY}`; set the variable in your environment before you start the session. See [Files, Logs, and Environment](https://docs.polytoken.dev/reference/files-logs-and-env/) for details.

## Working with a coding agent

Follow the repository's `AGENTS.md` and any `AGENTS.md` in the directories you change. Keep submodules out of scope.

**Tests.** Run the tests covering your change before you run the full suite. `uv run pytest` runs the workspace suites; run the public-release contract tests separately:

```sh
uv run pytest tests/test_compose_secrets.py tests/test_example_rules.py \
  tests/test_proto_codegen_fresh.py tests/test_osprey_rpc_package.py tests/test_dependency_pins.py
```

**Documentation.** When a change affects how readers configure or run the software, update the guide or example they use, and keep documentation and examples consistent with the implementation.

Before you accept a change, review the diff and ask the agent which checks passed, which failed, and what it could not verify.
