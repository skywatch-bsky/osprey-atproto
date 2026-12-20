---
name: Bug report
about: Report a problem with the stack, rules, plugins, or tooling
title: ''
labels: ''
assignees: ''

---

**Problem description**
A clear and concise description of what went wrong.

**To reproduce**
Steps to reproduce the behavior, including the commands you ran:
1. Started the stack with `docker compose ...` (or ran the command that failed)
2. Rule, UDF, or service involved
3. What you observed

**Expected behavior**
A clear and concise description of what you expected to happen.

**Logs**
Attach the relevant service logs (for example `docker compose logs osprey-worker`) or console output.

**Environment (please complete the following information):**
 - Component: [worker, ruleset, plugins/UDFs, compose setup, tooling, documentation]
 - Deployment: [public default stack, operator override, isolated smoke script, local commands only]
 - OS: [e.g. Ubuntu 24.04]
 - Docker and Docker Compose version:
 - Python and uv version (if the problem involves local commands):
 - Commit or release version:
 - Browser (only for documentation site issues):

**Additional context**
Add any other context about the problem here.

> Statistical sidecars under `sidecars/` are a separate repository. Report their issues in that repository.
