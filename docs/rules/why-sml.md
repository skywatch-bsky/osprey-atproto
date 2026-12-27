# Why SML

Why does Osprey use SML ("Some Madeup Language") instead of plain Python? Rules are small programs you write and change quickly, and they run against live traffic. SML keeps that loop safe: rules written in SML always terminate, they cannot overwrite each other's features, and Osprey validates them completely before they ever run.

- **The grammar is intentionally small.** SML accepts assignments, function calls, comparisons, boolean, unary, and binary operators, literals, list literals, attribute access, and f-strings. Constructs outside that subset, including `for`, `while`, `def`, `class`, and Python `import`, fail with a syntax error at parse time. With no loops and no function definitions, rule logic cannot recurse or iterate without bound: every rule evaluation terminates.

- **Every name is assign-once.** You cannot re-declare a feature name anywhere in a ruleset. Underscore-prefixed names are file-private locals: each must be unique within its file, may repeat across files, and validation rejects a local that nothing reads. With one definition per name, a feature always means the same thing no matter which file imports it, and Osprey can build the whole ruleset into a static dependency graph instead of an imperative script with mutable state.

- **The static graph makes evaluation fast and inspectable.** Because every feature declares its dependencies and nothing loops, Osprey knows which features are ready to evaluate at every step. Independent features evaluate concurrently, so a ruleset with many independent checks stays fast. Osprey can also inspect rule dependencies without executing rule logic. See [Async Runtime](../integration/async-runtime.md) for execution details.

- **Osprey checks types before rules run.** Validation verifies feature types, argument types, and call return values. A type mismatch or a misused return value fails at validation time instead of surfacing in production the first time a rare branch executes.

Because SML uses a restricted subset of Python syntax, an editor's Python mode can provide basic highlighting for `.sml` files. Highlighting does not validate SML; validate syntax and types with `uv run osprey-cli push-rules <rules_path> --dry-run` (see [Rule Development](index.md) and [Validating a ruleset](examples.md#validating-a-ruleset)).
