# IDE setup

Complete the [development setup](../DEVELOPMENT.md) first. These recommendations cover VS Code on macOS, Linux, and WSL.

## VS Code

Install these extensions:

- **Python** (Microsoft)
- **Ruff** (Astral Software)
- **ty** (astral-sh)

The ty extension adds the [ty type checker and language server](https://docs.astral.sh/ty/editors/) to the editor. Editor diagnostics are a convenience, not the project gate. Before you push, run `uv run ruff check`, `uv run ruff format --diff`, and `uv run ty check` from the repository root.

**Settings** (add to `.vscode/settings.json`):

```jsonc
{
  // macOS and Linux. On Windows: "${workspaceFolder}\\.venv\\Scripts\\python.exe"
  "python.defaultInterpreterPath": "${workspaceFolder}/.venv/bin/python",
  "ruff.enable": true,
  "ruff.organizeImports": true,
  // Keep Pylance for completions and hover. The ty extension handles type checking.
  "python.languageServer": "Pylance",
  "ty.disableLanguageServices": true,
  // Optional editor-level checks from Pylance. This does not replace `uv run ty check`.
  "python.analysis.typeCheckingMode": "basic"
}
```

The ty extension bundles its own ty binary, which can differ from the version pinned in `pyproject.toml`. The CLI run stays authoritative.
