---
Osprey: true
---
# Writing the Osprey Docs

This is the Osprey user manual; what follows are the ground rules for writing it — follow them exactly.

## What this is
A user manual. It documents what Osprey does and how to use it. Assume
fluency with coding-agent basics and spend words on what is specific to Osprey.

The manual has two readers: The person using osprey; the second is
an agent developing in this repo and writing sml rules: a future facet is pre-prompted with this manual and answers questions from it. Write for both. In practice that means each section must stand on its own — a reader
(human or model) who lands in the middle of the manual should make sense of it without
having read the ones before it. Give sections descriptive headings, define terms where first
used, and avoid back-references that only resolve in reading order. Self-contained sections
serve the person scrolling on a phone and the model retrieving a single passage equally.
Self-contained does not mean link-free. A section may describe something briefly
and link to its full treatment elsewhere — correct when the section is a list of
features that each have a deeper home (for example, the slash commands on the
Prompting and Input page, each linking to the page that owns it). The test is
whether the section makes sense on its own, not whether it avoids links: the rule
forbids reliance on reading sequence, not enrichment links. "`/compact` summarizes
your working context — see Sessions" stands on its own.

The manual describes the product as a user experiences it. It does not describe
how Osprey is built, and it does not discuss the project itself — its nature,
licensing, or where to ask questions. Document the product surface, nothing
behind it.

## Manual structure
The sidebar groups, in order: **What is Osprey?**, **Getting Started**
(Installation, Quick Start, Changelog),
**Using Osprey** (grouped by task: Data Flow, Rule Development, Work and Automation, Integrations,
Troubleshooting), **Development** (Tools, Workflow, Osprey Setup), and
**Licensing**.

Creating rules is part of **Using Osprey**, not development. Knowing how to set-up and run Osprey with their own rules is a key item the reader needs to work effectively, not a development or advance tuning topic. `/example_rules` exists to provide examples, not as a default installation or ruleset.

## Voice

- **"You"** is the reader.
- **"The model"** is only the used when
- **"Osprey"** is the actor for everything else.
- Default to writing "Osprey" rather than naming internal pieces.
- Write clear, unambiguous English. Lead with what something does.
- **Active voice, always.** Use passive voice only when the actor is genuinely
  unknown or irrelevant and no active phrasing reads naturally. "Osprey labels the account" not "the account is labeled." This is a hard rule a draft will not satisfy on its own — the review pass exists partly to catch it.
- **Every pronoun needs a clear antecedent.** A reader landing on a sentence
  cold must be able to say what "it," "this," "that," or "they" points to. "The
  rules system controls…," not "Understanding it…". When the referent is
  even slightly ambiguous, name the thing instead of pronouning it.
- **No em-dashes.** Do not use the em-dash. It is one of the loudest
  machine-writing tells, and the manual bans it outright. Every em-dash you are
  tempted to write is a period, a comma, a colon, or parentheses; use one of
  those. A sentence built around a pair of em-dashes is usually two sentences or
  a parenthetical. This is a hard rule with no per-paragraph allowance.
- **Frontmatter is one word.** In prose, write `frontmatter`, never
  `front-matter` or `front matter`. Schema and file names such as
  `facet-frontmatter.schema.json` keep their literal names.

## Scope

- No implementation detail. Describe behavior as seen from outside — no
  internal architecture in the "using" sections.
- the actor is "Osprey".
- Do not publish exact internal limits or counts. Describe capacity qualitatively.
- Frame in positive terms. Omit limitations unless they bear on security.

## Changelog entries

Changelog entries are product release notes, not commit summaries. Start from
what changed for the user, then choose the level of detail that helps someone
decide whether the release matters to their work.

- Keep bug-fix bullets less specific than implementation notes. Prefer a plain
  product-level summary such as "fixed some bugs in the Jobs viewer" or "fixed
  some bugs around canceling interrogatives" over the exact trigger, state
  transition, or internal component that changed.
- Name concrete user-visible improvements when the detail is useful. For
  example, "typeahead stays up when backspacing into a model reasoning suffix"
  describes a behavior a user can recognize without explaining how the prompt
  editor works.
- Do not turn every commit into a bullet. Group related fixes and omit internal
  maintenance unless users need to know about the behavior.
- **Breaking changes are labeled.** Prefix any breaking change bullet with
  `**Breaking change:**` in bold so users can scan for them quickly.

## Flag every documentation change to the human

When you modify documentation — here or anywhere in the repository — as a result
of other work, you **must** flag it to the human, prominently and proactively,
in the same turn you make the change. Name the files you touched and say plainly
that the change needs human review. Machine-written doc changes are a starting
point, not a finished product: they will almost certainly need to be rewritten,
or at least read and corrected, by a human. That step is not optional and it is
not yours to skip or to assume done.

## Review before shipping a page

A first draft is not a finished page. Machine-written prose has recognizable
tells, and you will not remove them in one pass.

After drafting, send the page to independent reviewers:

- Use more than one reviewer.
- Dispatch the reviewers with explicit models:
  <Osprey-ref type="model" name="codex/gpt-6-sol-1m(medium)"/> and
  <Osprey-ref type="model" name="zai/glm-5.3(high)"/>. At least one reviewer
  must be a different model from the one that drafted.
- Reviewers look for machine-writing tells and check the page against these
  rules. Specific things they should flag:
  - **Passive voice** that could be active.
  - **Pronouns with unclear antecedents** — any "it," "this," "that," or "they"
    whose referent is not obvious from the sentence alone.
  - **Structure-preview sentences** ("This page covers…," "Commands fall into
    three groups…") that restate what headings already say.
  - **Reassurance/summary sentences** that restate a list or fact the reader
    just read ("so you can queue follow-ups without losing your place").
  - **Repetition rhythms** — anaphora and triples that mimic emphasis ("you
    write there, you reference there, you reach back there").
  - **Over-packed list-sentences** — many examples crammed into one sentence so
    the verb arrives late. Split them.
  - **Any em-dash.** The manual bans the em-dash outright. Flag every one and
    recast it as a period, comma, colon, or parentheses. It is better to rewrite
    such a sentence than to attempt to edit it with search-and-replace or a
    patch.
  - **Informal verbs** drifting from the page's register ("wave through," "point
    at" where "reference" is the established verb).
  - **Salesmanship** — competitive-comparison tails ("which those tools do not
    offer"). State the capability; let the reader draw the contrast.
  - **False equations** — an "X is Y" sentence that equates two things of
    different kinds, usually a thing with the machinery behind it ("That
    decision is the permission system" — a decision is not a system). The real
    relation is almost always *produces*, *computes*, or *controls*, not
    identity. Replace the copula with the verb that states the actual relation.
  - **Spatial-metaphor words where a concrete one fits** — "wide," "narrow,"
    "broad," "reach" used for things that have a specific property name. "The
    wider choices" → "the persistent choices" (they outlast the call; they are
    not wider). Prefer the word that names the actual property over the
    spatial stand-in.
  - **Clause barf** — a sentence built from a string of comma-clauses that each
    add a sliver, forcing the reader to assemble the meaning from fragments
    ("approve a recurring action once, at the scope you choose, and stop being
    asked"). Commit to one declarative shape and put the concrete detail inline.
    Deferring a detail to a vague clause ("at the scope you choose") instead of
    naming it ("once, for every session in this project, or everywhere you use
    Osprey") is the usual culprit. Rewrite, don't just trim.
  - **Hedge-alternative tails** — an "...or [secondary path]" appended to a
    complete instruction, where the alternative is obvious and adds nothing
    ("type `/` as the first character of an empty prompt, or type a command in
    full"). Cut the tail; keep the primary instruction.
  - **Cross-reference circumlocution** — a wordy wind-up around a link instead
    of a direct pointer. "rendered the way [Templating] describes," "behaves the
    way [Sessions] covers," "as the [X] page explains" all pad a simple "see
    [X]." Write "as described in [Templating]" or "see [Templating]". Likewise,
    do not leak the way the docs were built into the prose or frontmatter:
    phrases like "the diff against the Facets page," "this section mirrors," or
    "as covered above" describe the manual's construction, not the product. The
    reader does not know or care how the page was assembled.
  - **Mechanism without reason** — a counterintuitive behavior stated as bare
    mechanism, so an experienced reader balks before the justification arrives.
    When a claim will read as surprising or wrong, give the reason *before* the
    mechanism, not after and not at all. Tightening a passage must not delete the
    clause that makes a surprising fact make sense. (Beware the inverse trap: a
    reason invented to justify a surprising claim can itself be wrong. Verify the
    behavior against source before reaching for a justification — a confident
    wrong reason is worse than none.)
  - **Comma splices.**
  - **Repetitive sentence starts** - we should avoid starting multiple sentences
    in a row with the same word. This includes particles such as "the", but also
    names like "Osprey".
  - **Repetitive sentence structure** - we should try to avoid multiple sentences
    in a row with similar structure. For example, two sentences in a row with
    a leading dependent clause is sometimes, though not always, problematic.
    Three sentences in a row with similar structure is always wrong.
  - **Leaked AI thinking** — content that reflects what the agent was thinking
    or was told to do, not what a user of the product needs to know. This
    includes meta-commentary about style decisions, references to internal
    process or build steps, operator runbooks, verification matrices, or any
    content that a person using Osprey would never search for or care
    about. If a sentence reads like it was written for the agent that produced
    it rather than for a person who wants to get work done, cut it. The manual
    documents the product as the user experiences it, not the engineering
    process behind it.
  - **Compression that drops behavior** — tightening prose must not silently
    remove a user-visible choice, default, limit, or failure condition that
    matters to most users. Hyper-power users who need edge-case detail will
    ask in Discord. Cut phrasing, not contract.
  - **Repairs that create a new defect** — after a rewrite, reread the full
    paragraph and neighboring paragraphs as new prose. Rewriting an entire
    paragraph or multiple paragraphs is better than leaving it defective.
    A fix is incomplete if it removes one tell but introduces repetition,
    passive voice, or a new unclear pronoun nearby.
  - **Word-collision sentences** — one sentence using the same word for two
    different referents ("the type and model the model chooses"). Rename one
    use or restructure so each meaning gets its own word.
  - **Dismissal openers** — sentences that tell the reader not to care ("You
    do not need to think about this"). State the behavior; the reader decides
    what to ignore.
  - **Two subjects in one paragraph** — a paragraph that alternates between
    two distinct features or entities. Split into one paragraph per subject,
    each leading with what its subject does.
  - **Context-free key bindings** — when one key does different things in
    different UI states, name the state for each use. Never list the same key
    twice without its context.
  - **Link-recap sections** — a "Further reading" or "Related" section that
    repeats links already given inline. Delete it; inline links in context
    are the manual's linking convention.

Revise from their findings before the page is considered done. A reviewer
finding is input, not a verdict — reject a finding that is wrong (see the
self-contained-vs-link note above for an example of a finding worth rejecting).

When you act on a finding, **rewrite the sentence or paragraph from its intended
meaning rather than patch-editing the existing one.** Editing in place tends to
extend a sentence — you append a qualifier, splice in a clause — and that is
what produces clause barf and awkward grafts in the first place. Start from what
the sentence should say and write it fresh. A rewrite from intent always beats
a steered version of the original.

## Keeping the docs current

The manual is load-bearing. A page documents a behavior, and readers use that
page as the product contract. When that behavior changes, the page must change
with it. Treat the docs site as part of the acceptance criteria for observable
product changes, not as an optional follow-up.

Wire the code/docs link in both directions:

- **Code → docs.** When a page documents a behavior, add a note to the
  `AGENTS.md` nearest the code that owns it: "if you change this, update
  `<page>`." This is the same discipline the config reference already uses.
- **Docs → code.** Keep the inverse map below — each page and the behavior
  areas it documents — so the link is discoverable from this side too.

Finding and wiring these links is part of building a page, not a later cleanup.

## Inverse map: sidebar pages to owning code

The table lists every page on the approved sidebar (`docs/SUMMARY.md`, sidebar
order) with the behavior areas it documents and the code that owns them. The
last column names the instruction file carrying the matching code-to-docs
note. Update a row when a page documents new behavior or when ownership moves,
in the same change as the page or the code.

| Sidebar page | Documents | Owned by | Instruction file |
|---|---|---|---|
| `README.md` (What is Osprey?) | Product overview: real-time SML rules over AT Protocol events, ClickHouse execution results, Ozone labels | Whole stack; Compose wiring in `docker-compose.yaml.example`; root `README.md` | root `AGENTS.md` |
| `concepts.md` | Events and actions, features, entities, rules, effects, labels, verdicts, and the three execution-result surfaces | `osprey_worker/src/osprey/engine/`, `osprey_worker/src/osprey/async_worker/` | `osprey_worker/AGENTS.md` |
| `getting-started/installation.md` | Requirements, Compose provisioning from the tracked templates, first boot, default-ruleset confirmation | Root `README.md` install-and-run steps, `docker-compose.yaml.example`, `.env.example` | root `AGENTS.md` |
| `getting-started/quick-start.md` | First-run walkthrough: sending test events (compose `test_data` profile and `example_data/atproto_fixtures.py`), inspecting execution results in ClickHouse, editing and validating an example rule | `example_data/` fixture generator, the compose `test_data` profile, `example_rules/` with `osprey-cli push-rules --dry-run`, the ClickHouse results table | root `AGENTS.md`, `example_rules/README.md` |
| `changelog.md` | Product release notes and their format | `docs/changelog.md` itself; the release workflow | `docs/AGENTS.md` (Changelog entries) |
| `integration/data-flow.md` | Pipeline topology, Kafka input envelope, file replay, execution-result outputs (ClickHouse plus optional Kafka), label read and write paths, pipeline environment variables | `osprey_worker/src/osprey/async_worker/` input stream and CLI replay, `tools/entrypoint.sh`, compose templates; sinks in `skywatch_plugins/src/output_sinks/`; write-through and cache in `skywatch_plugins/src/services/` | `osprey_worker/AGENTS.md`, `skywatch_plugins/src/output_sinks/AGENTS.md`, `skywatch_plugins/src/services/AGENTS.md` |
| `rules/index.md` | SML syntax and rule structuring, models, effects with WhenRules, UDF calls, list-backed matching, label reads with read-source trust, label guards, None-value propagation | Engine language semantics in `osprey_worker/src/osprey/engine/`; plugin UDFs in `skywatch_plugins/src/udfs/`; read-trust resolution in `skywatch_plugins/src/services/`; examples from `example_rules/` | `osprey_worker/AGENTS.md`, `skywatch_plugins/src/udfs/AGENTS.md`, `skywatch_plugins/src/services/AGENTS.md` |
| `rules/examples.md` | File-by-file walkthrough of the public ruleset: dispatch chain, models, capability examples, labels as state, multi-file organization, validation | `example_rules/` and its contract tests in `tests/test_example_rules.py` | `example_rules/README.md`, `skywatch_plugins/src/udfs/AGENTS.md` |
| `rules/configuration.md` | Ruleset configuration discovery and merge rules, `config/labels.yaml`, `config/classifiers.yaml`, the `lists/*.yaml` contrast, applying updates | `osprey_worker/src/osprey/engine/ast/sources.py`, `engine/config/config_registry.py`, `engine/stdlib/configs/labels_config.py`; classifier registry in `skywatch_plugins/src/udfs/classifiers/`; list UDFs in `skywatch_plugins/src/udfs/list.py` | `osprey_worker/AGENTS.md`, `skywatch_plugins/src/udfs/AGENTS.md`, `example_rules/README.md` |
| `rules/why-sml.md` | Why SML: restricted AST subset, assign-once names, static execution graph, static typing | `osprey_worker/src/osprey/engine/ast/py_ast.py`, `engine/ast_validator/`, `engine/executor/execution_graph.py`, `async_worker/executor.py` | `osprey_worker/AGENTS.md` |
| `integration/integrations.md` | Plugin loading (pluggy entry points, the five hooks), writing UDFs, effect UDFs, async output sinks, labels service helpers, classifiers and language detection, list lookups, plugin packaging | Hook machinery in `osprey_worker/src/osprey/async_worker/adaptor/`; reference plugin `skywatch_plugins/` (`register_async_plugins.py`, `udfs/`, `output_sinks/`, `services/`) | `osprey_worker/AGENTS.md` plus the three plugin `AGENTS.md` files |
| `development/troubleshooting.md` | Development environment failures: uv missing, pre-commit failures, protobuf type-check issues | Development gates: ruff, ty, pre-commit, proto codegen freshness | root `AGENTS.md` |
| `DEVELOPMENT.md` | Development setup: prerequisites, `uv sync`, pre-commit install, running the stack, plugin and rules development, releases, test data | Root `README.md` developer setup, the uv workspace, `.github` release workflows, `example_data/` | root `AGENTS.md` |
| `development/workflow.md` | Branch management, quality gates, commit standards | Root `AGENTS.md` branch model and gates; `tools/` | root `AGENTS.md` |
| `development/tools.md` | ruff, ty, pre-commit, uv, PEP 723 single-file scripts | `.pre-commit-config.yaml`, `pyproject.toml`, `scripts/` | root `AGENTS.md` |
| `development/polytoken-setup.md` | Coding-agent session setup | `.polytoken/` configuration | root `AGENTS.md` |
| `docs.md` | Editing and building the manual: mdBook, `docs/SUMMARY.md`, the publish workflow | `book.toml`, `docs/SUMMARY.md`, `.github/workflows/docs-pages.yml` | `docs/AGENTS.md` |
| `integration/async-runtime.md` | Startup sequence, Kafka thread bridge and manual acknowledgement, per-event execution and concurrency, async UDF timeouts, labels Redis cache, sink fan-out contracts | `osprey_worker/src/osprey/async_worker/` (`cli/main.py`, `sinks/`, `executor.py`, `adaptor/`); sink registration in `skywatch_plugins/src/register_async_plugins.py`; cache contract in `skywatch_plugins/src/services/`; sinks in `skywatch_plugins/src/output_sinks/` | `osprey_worker/AGENTS.md`, `skywatch_plugins/src/services/AGENTS.md`, `skywatch_plugins/src/output_sinks/AGENTS.md` |
| `licensing.md` | License terms for Osprey and the sidecars repo boundary | `LICENSE.md` (Apache-2.0), referenced from root `README.md`; sidecars maintained in `skywatch-bsky/osprey-sidecars` | root `AGENTS.md` |
| `support.md` | Issue tracker, bug and feature forms, private security reporting, the sidecars repo boundary | `SECURITY.md`, `.github` issue templates, root `README.md` | root `AGENTS.md` |
