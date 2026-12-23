# Development Workflow

## Branch Management

- **Branch naming convention**: Use `github_username/description` format (e.g., `caidanw/feature-auth`, `caidanw/fix-database-timeout`)
- **Base branch**: Always branch from `main`
- **Worktree safety on a live host**: When the live stack runs from the main checkout, its containers bind-mount `./osprey_worker`, `./skywatch_plugins`, and `./entrypoint.sh` from that directory. Never create or switch branches in the live checkout. Create a detached git worktree from `main` and create your feature branch inside it:

  ```bash
  git worktree add --detach .worktrees/<worktree-name> main
  cd .worktrees/<worktree-name>
  git checkout -b username/feature-name
  ```

  Do not run `docker compose up` or `docker compose down` from a worktree against unmodified compose files, because the fixed `container_name` values and host ports belong to the live stack. Verify worktree changes with `docker compose config`, `build`, or `pull`, and `./scripts/smoke_public_boot.sh`.
- **Standalone clone (no live stack running)**: `git checkout -b username/feature-name` from `main`

## Code Quality Standards

### Automated Checks

Once installed (`uv run pre-commit install`, see [Development Tools Overview](tools.md#pre-commit---git-hooks)), every commit runs the hooks configured in `.pre-commit-config.yaml` (`fail_fast: true`, `python3.14`):

1. **File and syntax checks** (`pre-commit-hooks`): `check-case-conflict`, `check-merge-conflict`, `debug-statements`, `check-json`, `check-toml`, and `mixed-line-ending` (`--fix=lf`, excluding test `.txt` files)
2. **Ruff linting and formatting**: `ruff` (`--fix --exit-non-zero-on-fix`) and `ruff-format`
3. **Type checking**: `ty` (`uv run ty check` across the workspace when Python or `.pyi` files change)
4. **Protobuf codegen freshness**: `proto-codegen-fresh` (`uv run python scripts/check_proto_codegen.py` when files under `proto/` or `osprey_rpc/` change)

### Manual Checks

Before pushing, run:

```bash
# Comprehensive linting check
uv run ruff check

# Format all code
uv run ruff format

# Check all three workspace source trees against the committed baseline
uv run ty check

# Run all pre-commit hooks
uv run pre-commit run --all-files
```

## Commit Standards

Follow [Conventional Commits](https://www.conventionalcommits.org/) format:

```
feat: add user authentication system
fix: resolve database connection timeout
docs: update API documentation
refactor: simplify rule evaluation logic
```

**Examples:**

- `feat:` - New features
- `fix:` - Bug fixes
- `docs:` - Documentation changes
- `refactor:` - Code refactoring
- `test:` - Adding or updating tests
- `chore:` - Maintenance tasks

## Making Changes

1. **Create a new branch** (inside a detached worktree from `main` if the live stack runs from the main checkout, or directly from `main` on a standalone clone):

   ```bash
   git worktree add --detach .worktrees/<worktree-name> main
   cd .worktrees/<worktree-name>
   git checkout -b username/feature-name
   ```

2. **Make your changes**

3. **Run quality checks:**

   ```bash
   uv run ruff check --fix
   uv run ruff format
   ```

4. **Test your changes:** `uv run pytest` (runs all workspace members). Database-backed tests require a disposable PostgreSQL instance configured via `POSTGRES_HOSTS` — see `osprey_worker/AGENTS.md`.

5. **Commit your changes:**

   ```bash
   git add .
   git commit -m "feat: descriptive commit message"
   ```

   Pre-commit hooks will run automatically and may fix formatting issues. If a hook rewrites files, the commit fails; stage the fixes with `git add` and commit again.

6. **Push your branch:**

   ```bash
   git push origin username/feature-name
   ```
