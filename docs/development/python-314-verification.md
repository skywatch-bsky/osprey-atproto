# Python 3.14 migration verification

Verified locally on 2026-11-15 for issue #47. CI was not run, per the operator decision.

## Baseline and scope

The parent revision was `3939d17127642226e731b9a8630687d0b3a2e32b`, after #46 merged.
The Python 3.11.15 baseline used uv 0.11.8. The legacy greenlet runtime was already absent, the entrypoint used plain pytest, and the Compose test overlay parsed.
Ruff check and format passed before the migration.

At verification time (2026-11-15), the workspace had four members — the asyncio runtime was a separate fourth member, later folded into `osprey_worker`. References below to four members, four source roots, or four manifests reflect that historical layout. The workspace now has three members, and the runtime suite lives inside `osprey_worker` and runs with bare `uv run pytest`.
The table preserves the separate engine and runtime counts from the Python 3.14 migration (`osprey_worker` 904 + `skywatch_plugins` 526 + `osprey_rpc` 0 = 1430 root-collected tests; the fourth member's 143 tests ran in a separate explicit async suite).
`osprey_rpc` contains generated test-message modules but no pytest cases.

| Member | Base collected | Python 3.14 collected | Delta |
| --- | ---: | ---: | ---: |
| osprey_worker | 904 | 904 | 0 |
| skywatch_plugins | 526 | 526 | 0 |
| osprey_rpc | 0 | 0 | 0 |
| asyncio runtime (separate member at verification time; later folded into osprey_worker) | 143 | 143 | 0 |

Root results are identical between the Python 3.11.15 baseline and Python 3.14 runs: **21 failed, 1388 passed, 17 skipped, 4 xfailed**.
An exact comparison of failed node IDs found no additions or removals.
The existing failures comprise eight query-language cases, eleven saved-query cases, the abilities registry, and the seeded Ozone-label row check.
The explicit async suite has **143 passed**, including startup audit and recorder-mutation cases.

The running PostgreSQL container retained the fixed name from the completed #46 worktree.
The initial Compose startup encountered that name conflict. The existing container was reused on `127.0.0.1:5433`.
Both `osprey` and `ozone_db` were created before the valid baseline run.

Both historical suite runs passed the deployment `.env` password into `POSTGRES_HOSTS` (see
`.env.example` — compose interpolation uses the same `POSTGRES_PASSWORD` variable; double quotes allow shell expansion):

```bash
export POSTGRES_HOSTS="{\"osprey_db\":\"postgresql://osprey:${POSTGRES_PASSWORD}@127.0.0.1:5433/osprey\",\"ozone_db\":\"postgresql://osprey:${POSTGRES_PASSWORD}@127.0.0.1:5433/ozone_db\"}"
uv run pytest -q
```

The fork still carried the private production-rules submodule at verification time (later removed in #8).
It was initialized read-only because the startup audit compiles its rules.
This corrected the original dispatch's no-initialization instruction. No submodule contents or pointers changed.

- `sidecars`: `8e22ab0d2118d5bcdb85f0c2e00f53cb47267c19`, uninitialized. (The private production-rules submodule's gitlink was omitted from this record when that submodule was removed in #8.)

## Dependency changes

Changes followed resolver, native-build, import, or image-build failures. Wheel minimums refer to Linux x86_64 CPython 3.14 GIL wheels.

| Dependency | Previous | Selected | Reason |
| --- | --- | --- | --- |
| erlpack | git b25ebd5 | removed | Authorized removal: zero imports in four trees, zero reverse dependencies, incompatible generated C++ build. |
| python-levenshtein | 0.12.2 | 0.27.3 | Old C extension fails. First matching Levenshtein cp314 wheel. |
| grpcio / status / tools | 1.49.1 x86_64, 1.53.x other | 1.75.1 | First cp314 tools/runtime wheels. Unified architecture pins. |
| grpcio-health-checking / reflection | 1.44.0 | 1.75.1 | Coordinated grpc/protobuf versions. |
| protobuf | 4.25.8 | 6.31.1 | Minimum required by grpc tools/status. Generated code refreshed with the new tools. |
| tink | 1.9.0 | 1.14.0 | First cp314 wheel avoids unsupported Bazel source fallback. |
| google-api-core | 2.19.2 | 2.24.2 | First release admitting protobuf 6. |
| google-cloud-bigquery | 3.27.0 | 3.31.0 | First release admitting protobuf 6. |
| google-cloud-logging | 3.4.0 | 3.12.0 | First release admitting protobuf 6. |
| Google Cloud topic-messaging client | 2.15.2 | 2.29.0 | First release admitting protobuf 6. |
| python-dateutil | 2.8.0 | 2.8.2 | BigQuery's new minimum. |
| typing-extensions | 4.10.0 | 4.12.0 | grpcio's new minimum. |
| numpy | 1.24.4 | 2.3.2 | Old build requires removed distutils. First cp314 wheel. |
| scipy | 1.15.3 | 1.16.1 | Coordinated NumPy ABI and first cp314 wheel. |
| pywavelets | 1.8.0 | 1.9.0 | Coordinated NumPy ABI and first cp314 wheel. |
| pillow | 9.5.0 | 11.3.0 | Old metadata build fails. First cp314 wheel. |
| psycopg2-binary | 2.9.10 | 2.9.11 | First cp314 wheel avoids pg_config source fallback. |
| ddtrace | manifest 2.21.11, resolved 2.21.12 | 3.16.0 | First cp314 wheel. Old source build fails. Override cap updated and imports smoke-tested. |
| envier | 0.5.2 | 0.6.1 | ddtrace's new minimum. |
| bytecode | 0.16.2 | 0.17.0 | ddtrace's new minimum. |
| pydantic | 1.10.19 | 1.10.27 | Current v1 patch fixes collection-time annotation validation under 3.14. |
| kafka-python | 1.4.7 | 2.0.3 | Old vendored six importer fails under modern import machinery. Isolated import and audit pass. |
| memray | 1.17.2 | 1.18.0 | First cp314 wheel. Local source build worked, but slim image lacked make/pkg-config. |
| ty | 0.0.23 | 0.0.104 | Plan requires current ty. Old release lacks baseline support. |

New transitives are `Levenshtein 0.27.3`, `rapidfuzz 3.14.6`, `bazel-runfiles 2.5.1`, and Google telemetry dependencies `opentelemetry-sdk 1.36.0` and `opentelemetry-semantic-conventions 0.57b0`.
The interpreter marker removes `async-timeout 5.0.1` from this lock.

Successful source builds kept their pins, including MarkupSafe 2.0.1, maxminddb 1.5.4, google-crc32c 1.7.1, msgpack 1.0.8, PyYAML 6.0.1, mmh3 3.0.0, pdqhash 0.2.5, and SQLAlchemy 1.4.31.
The image build also proves the retained archive dependencies install in the deployment environment.

## Compatibility dispositions

| Surface | Disposition |
| --- | --- |
| datetime.utcnow | Kept. It is deprecated, not removed. An aware timestamp changes log and fixture semantics. |
| ast.Str / Num / NameConstant | Removed obsolete handlers and used ast.Constant with explicit value checks. |
| Optional/Union generic parameters | Used runtime __parameters__ metadata because typing-inspect returns empty parameters for Python 3.14 unions. |
| Union display origin | Normalized the union origin to preserve existing diagnostic text. |
| LogRecord.taskName | Excluded the new reserved field from automatic JSON extras to preserve the output shape. |
| ddtrace span/filter imports | Moved to public ddtrace.trace exports. |
| pin_override | Removed dead helper with zero callers across all four member trees, including tests. It called ddtrace.Pin, removed in 3.x. |
| First-party fixture utcnow warnings | The bulk of the root suite's 443 warnings. Kept under the naive-timestamp disposition above. |
| Tink protobuf UserWarnings | Eleven third-party warnings: gencode 5.29.5 with runtime 6.31.1. Compatible, but one major version old. Rebuild Tink's generated code in a dependency follow-up, not this migration. Repository-owned protobuf code was regenerated with the matching tools. |
| tld codecs.open DeprecationWarning | Third-party deprecated API use. Dependency cleanup remains a follow-up. |
| Collection and unknown-mark warnings | Pre-existing pytest collection and unregistered-mark warnings. They do not change collection counts or test outcomes. |
| Third-party utcfromtimestamp and Pydantic deprecations | Recorded warnings, not runtime failures. Dependency-wide deprecation cleanup remains separate. |

## Type-checking baseline

At verification time, the four source roots had an explicit Python 3.14 target. Tests and generated protobuf files remained excluded.
The initial baseline was committed with tooling adoption and refreshed after compatibility fixes.
The final baseline records 136 existing diagnostics across 48 files. Plain `uv run ty check` exits 0 without `--preview`.
No whole-rule demotions were added.

The direct mypy dependencies, SQLAlchemy extra/stubs, config, hook, cache ignores, and protoc generation flag were removed.
All eighteen generated mypy-protobuf `.pyi` files were deleted. PEP 561 `types-*` dependencies remain.
`uv tree --invert --package mypy-extensions` shows only:

```text
mypy-extensions v1.0.0
└── typing-inspect v0.9.0
```

Mypy limitation comments in otherwise untouched files are outside this change's scope.

## Local gate transcript

| Gate | Result and evidence |
| --- | --- |
| G1 | All four manifests require >=3.14. `.python-version` is 3.14. Image base and sync command use 3.14. Entrypoint has no 3.11 pin. Pre-commit uses python3.14. Runtime is CPython 3.14.4. |
| G2 | `uv lock` and `uv sync` exit 0, resolving 222 packages. Dependency changes appear above. Only the documented transitive mypy-extensions remains. |
| G3 | Root collection 1430 and explicit async collection 143, no delta. Root retains the exact 21 pre-existing failures. Async 143 passed. No new failure IDs. |
| G4 | `uv run ruff check .` exits 0. `uv run ruff format --check .` exits 0, 427 files formatted, target py314. |
| G5 | `uv run ty check` exits 0 against the committed refreshed baseline and explicit 3.14 target. |
| G6 | Config/hook/generator/ignore scans contain no mypy tooling. Docs have no `uv run mypy` or `tool.mypy`. No tracked pb2 pyi artifacts remain. |
| G7 | `docker compose build osprey-worker` exits 0 on second run. First run exposed memray's source-build requirements, resolved by its first cp314 wheel. No worker runtime smoke was required. |
| G8 | Diff from the recorded parent for both submodules is empty. Both gitlink SHAs match the baseline. |
| G9 | All-files pre-commit passes with ruff and full-project ty hooks on python3.14. |

Local raw transcripts were captured at verification time in `/tmp/issue47-base-suite.log`, `/tmp/issue47-g3-root-final.log`, `/tmp/issue47-g3-async-final.log`, `/tmp/issue47-g3-collection.log`, `/tmp/issue47-g3-async-collection.log`, `/tmp/issue47-g7-build2.log`, and `/tmp/issue47-g9-final.log`.

## Post-review verification

Removed the unused `pin_override` helper after confirming no callers or test imports across all four members.
The root rerun retained exactly 21 failed, 1388 passed, 17 skipped, and 4 xfailed, with no changed failure IDs.
The explicit async suite passed all 143 tests. Ruff check, format check, and ty check passed.
The helper deletion did not change the ty baseline. The eleven Tink version-warning blocks remain third-party warnings.

## Acceptance mapping

- Issue-body aggregate: **adapted**. Local 3.14, ruff, ty, image, and suite-delta evidence is complete. CI execution remains the operator-approved post-merge check.
- AC.1: **verified**, G1, four-member scope correction.
- AC.2: **verified**, G1 and G7.
- AC.3: **adapted**, G2 and G3. Zero new failures, unchanged collection, and the exact accepted baseline failure set.
- AC.4: **verified**, G4.
- AC.5: **verified**, G5.
- AC.6: **verified**, G6 and documented transitive exception.
- AC.7: **verified**, G3 and compatibility dispositions above.
- AC.8: **verified**, G8.
- AC.9: **verified**, G9.

CI workflow edits are unnecessary: integration tests build the updated image, while code-quality and RPC release read `.python-version`.
Dependabot's grpc ignore remains unchanged. Free-threaded Python 3.14t remains issue #49, not this migration.
