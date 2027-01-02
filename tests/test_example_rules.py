"""Example-ruleset contract tests for the public release.

These run by explicit path only (root ``tests/`` is deliberately outside
``pyproject.toml``'s ``testpaths``, matching ``tests/freethreading/``):

    uv run pytest tests/test_example_rules.py

They verify AC.4: the exemplar compiles, every capability in the matrix
maps to a real construct in a file reachable from ``main.sml`` through the
Require/Import chain, the SIGNAL-ONLY rule is the only unwired rule, and
every emitted label is declared in ``config/labels.yaml``.

Comment lines are stripped before construct matching, so token presence
in comments never passes.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RULES_DIR = REPO_ROOT / 'example_rules'

IMPORT_PATH_RE = re.compile(r"'([^']+\.sml)'")
REQUIRE_PATH_RE = re.compile(r"Require\(\s*rule='([^']+)'", re.DOTALL)
IMPORT_BLOCK_RE = re.compile(r'Import\(\s*rules=\s*\[(.*?)\]', re.DOTALL)
RULE_DEF_RE = re.compile(r'^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*Rule\(', re.MULTILINE)
RULES_ANY_BLOCK_RE = re.compile(r'rules_any=\[(.*?)\]', re.DOTALL)
WHEN_ALL_BLOCK_RE = re.compile(r'when_all=\[(.*?)\]', re.DOTALL)
APPLY_IF_RE = re.compile(r'apply_if=([A-Za-z_][A-Za-z0-9_]*)')
IDENT_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]*')
ATPROTO_LABEL_BLOCK_RE = re.compile(r'AtprotoLabel\((.*?)\n\)', re.DOTALL)
LABEL_NAME_RE = re.compile(r"label='([^']+)'")
CLASSIFIER_ID_RE = re.compile(r"classifier_id='([^']+)'")


def _strip_comments(text: str) -> str:
    return '\n'.join(line for line in text.splitlines() if not line.lstrip().startswith('#'))


def _read(rel: str) -> str:
    path = RULES_DIR / rel
    if not path.is_file():
        pytest.fail(f'expected ruleset file is missing: {path}')
    return path.read_text(encoding='utf-8')


def _reachable_files() -> set[Path]:
    """Files reachable from main.sml through Import rules= and Require rule= references."""
    reachable: set[Path] = set()
    queue: list[Path] = [RULES_DIR / 'main.sml']
    while queue:
        current = queue.pop()
        if current in reachable or not current.is_file():
            continue
        reachable.add(current)
        text = _strip_comments(current.read_text(encoding='utf-8'))
        queue.extend(
            RULES_DIR / path.group(1)
            for match in IMPORT_BLOCK_RE.finditer(text)
            for path in IMPORT_PATH_RE.finditer(match.group(1))
        )
        queue.extend(RULES_DIR / match.group(1) for match in REQUIRE_PATH_RE.finditer(text))
    return reachable


def _rule_definitions(reachable: set[Path]) -> dict[str, Path]:
    """All Rule variable definitions in reachable files: name -> defining file."""
    definitions: dict[str, Path] = {}
    for path in sorted(reachable):
        text = _strip_comments(path.read_text(encoding='utf-8'))
        for match in RULE_DEF_RE.finditer(text):
            definitions[match.group(1)] = path
    return definitions


def _wired_rule_names(reachable: set[Path]) -> set[str]:
    """Rule names referenced from rules_any, when_all (rules and counters), or apply_if."""
    wired: set[str] = set()
    for path in sorted(reachable):
        text = _strip_comments(path.read_text(encoding='utf-8'))
        for block in RULES_ANY_BLOCK_RE.finditer(text):
            wired.update(IDENT_RE.findall(block.group(1)))
        for block in WHEN_ALL_BLOCK_RE.finditer(text):
            wired.update(IDENT_RE.findall(block.group(1)))
        for match in APPLY_IF_RE.finditer(text):
            wired.add(match.group(1))
    return wired


def _relative(path: Path) -> str:
    return str(path.relative_to(RULES_DIR))


CAPABILITIES: list[tuple[str, str, str, str | None]] = [
    (
        'model idioms: EntityJson entity extraction',
        'models/base.sml',
        r'EntityJson\(',
        None,
    ),
    (
        'model idioms: Optional[str] with required=False',
        'models/base.sml',
        r'Optional\[str\] = JsonData\(',
        None,
    ),
    (
        'model hierarchy: per-collection record model imports the base model',
        'models/record/post.sml',
        r"Import\(\s*rules=\[.*'models/base\.sml'",
        None,
    ),
    (
        'plain pattern rule: inline RegexMatch with case_insensitive',
        'rules/record/post/pattern_rule.sml',
        r'RegexMatch\(\s*target=PostText,.*case_insensitive=True',
        'PostSpamPatternMatchedRule',
    ),
    (
        'plain pattern rule: infix or between conditions',
        'rules/record/post/pattern_rule.sml',
        r'\)\s+or\s+\w+\(',
        'PostSpamPatternMatchedRule',
    ),
    (
        'plain pattern rule: not label guard',
        'rules/record/post/pattern_rule.sml',
        r'not\s+HasExampleBulkFollowingLabel',
        'PostSpamPatternMatchedRule',
    ),
    (
        'velocity: IncrementWindow with time constants',
        'rules/record/post/velocity_rule.sml',
        r"IncrementWindow\(\s*key=f'example-post-ct-10m-\{UserId\}',\s*window_seconds=10 \* Minute",
        'ExamplePostFloodRule',
    ),
    (
        'velocity: follow counter with kebab-case key',
        'rules/record/follow/velocity_rule.sml',
        r"key=f'example-follow-ct-5m-\{UserId\}'",
        'ExampleBulkFollowRule',
    ),
    (
        'label reads: HasLabel any trusted source',
        'models/label_guards.sml',
        r"HasLabel\(entity=UserId, label='example-bulk-following'\)",
        None,
    ),
    (
        'label reads: HasLabel with labeler= restriction',
        'models/label_guards.sml',
        r"labeler='did:plc:e4elbtctnfqocyfcml6h2lf7'",
        None,
    ),
    (
        'label guards: NotHas RuleT wrapper used via apply_if',
        'models/label_guards.sml',
        r'NotHasExampleBulkFollowingLabelRule = Rule\(',
        'NotHasExampleBulkFollowingLabelRule',
    ),
    (
        'effects: AtprotoLabel with comment, expiration_in_hours, apply_if',
        'rules/record/follow/velocity_rule.sml',
        r'expiration_in_hours=24,\s*apply_if=NotHasExampleBulkFollowingLabelRule',
        'ExampleBulkFollowRule',
    ),
    (
        'effects: AtprotoList',
        'rules/record/follow/velocity_rule.sml',
        r'AtprotoList\(',
        'ExampleBulkFollowRule',
    ),
    (
        'list-backed matching: CensorizedListContains over a YAML list',
        'rules/record/profile/display_name_rule.sml',
        r"CensorizedListContains\(\s*list='example_impersonation_terms',",
        'ImpersonationTermProfileRule',
    ),
    (
        'list-backed matching: ListContains exact-match over a YAML list',
        'rules/record/post/pattern_rule.sml',
        r"ListContains\(\s*list='example_domains',",
        'PostSpamPatternMatchedRule',
    ),
    (
        'host matching: ListContainsHost whole-label matching over a YAML list',
        'rules/record/link/host_rule.sml',
        r"ListContainsHost\(\s*list='example_domains',",
        'ActorLinkHostMatchedRule',
    ),
    (
        'shared pattern constants from models/*_patterns.sml',
        'rules/record/post/pattern_rule.sml',
        r'pattern=ExamplecoinPattern,',
        'PostSpamPatternMatchedRule',
    ),
    (
        'ML classifier: ClassifierScore over a local sequence-classification checkpoint',
        'rules/record/post/hate_score_rule.sml',
        r"ClassifierScore\(\s*classifier_id='example-hate',\s*text=PostTextCleaned,",
        'HateScoredPostRule',
    ),
    (
        'ML classifier: ClassifierScore over a local pooled-student checkpoint',
        'rules/record/starterpack/spam_title_rule.sml',
        r"ClassifierScore\(\s*classifier_id='example-spam-title',\s*text=StarterpackName,",
        'SpamTitledStarterpackRule',
    ),
    (
        'remote classifier: ClassifierScore via the llm backend',
        'rules/record/post/shield_rule.sml',
        r"ClassifierScore\(\s*classifier_id='example-shield-intolerance',",
        'ShieldFlaggedPostRule',
    ),
    (
        'remote classifier: ClassifierScore via the systemone backend',
        'rules/record/post/jev_classifier_rule.sml',
        r"ClassifierScore\(\s*classifier_id='example-jev-intolerance',",
        'JevFlaggedPostRule',
    ),
    (
        'language detection: SkywatchDetectLanguage (active by default)',
        'rules/record/post/lang_detect_rule.sml',
        r'SkywatchDetectLanguage\(\s*text=PostText,',
        'FrenchPostRule',
    ),
    (
        'identity-event rule over $.identity.handle',
        'rules/identity/impersonation_handle.sml',
        r'RegexMatch\(\s*target=IdentityEventHandle,',
        'ImpersonationHandleRule',
    ),
    (
        'record-event separation: record dispatch on IsOperation',
        'rules/index.sml',
        r'require_if=IsOperation',
        None,
    ),
    (
        'record-event separation: identity dispatch on ActionName',
        'rules/index.sml',
        r"require_if=ActionName == 'identity'",
        None,
    ),
    (
        'record-event separation: account dispatch on ActionName',
        'rules/index.sml',
        r"require_if=ActionName == 'account'",
        None,
    ),
]

REQUIRED_COLLECTIONS = [
    'app.bsky.feed.post',
    'app.bsky.actor.profile',
    'app.bsky.actor.link',
    'app.bsky.graph.follow',
    'app.bsky.feed.repost',
    'app.bsky.feed.like',
    'app.bsky.graph.block',
    'app.bsky.graph.list',
    'app.bsky.graph.listitem',
    'app.bsky.graph.starterpack',
    'social.grain.actor.profile',
]

SIGNAL_ONLY_RULE = 'AccountStatusSignalRule'
SIGNAL_ONLY_MARKER = '# SIGNAL-ONLY:'


def test_example_rules_compile() -> None:
    """AC.4: `osprey-cli push-rules example_rules --dry-run` exits 0."""
    proc = subprocess.run(
        ['uv', 'run', '--no-sync', 'osprey-cli', 'push-rules', 'example_rules', '--dry-run'],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        timeout=600,
    )
    assert proc.returncode == 0, (
        f'example rules failed validation:\nstdout: {proc.stdout[-3000:]}\nstderr: {proc.stderr[-3000:]}'
    )


def test_capability_coverage() -> None:
    """AC.4: every capability maps to a construct in a REACHABLE file, with designated rules wired."""
    reachable = _reachable_files()
    assert RULES_DIR / 'main.sml' in reachable, 'main.sml is its own entry point'
    reachable_rel = {_relative(path) for path in reachable}
    wired = _wired_rule_names(reachable)
    definitions = _rule_definitions(reachable)

    failures: list[str] = []
    for capability, file_rel, pattern, designated in CAPABILITIES:
        if file_rel not in reachable_rel:
            failures.append(f'{capability}: {file_rel} is not reachable from main.sml')
            continue
        text = _strip_comments(_read(file_rel))
        if not re.search(pattern, text, re.DOTALL):
            failures.append(f'{capability}: construct {pattern!r} not found in {file_rel}')
        if designated is not None:
            if designated not in definitions:
                failures.append(
                    f'{capability}: designated rule {designated} is not defined in any reachable file'
                )
            elif designated not in wired:
                failures.append(
                    f'{capability}: designated rule {designated} is not wired (no rules_any/when_all/apply_if reference)'
                )

    dispatch_text = _strip_comments(_read('rules/record/index.sml'))
    failures.extend(
        f'record-event separation: collection {collection} has no Require dispatch'
        for collection in REQUIRED_COLLECTIONS
        if collection not in dispatch_text
    )

    assert not failures, 'capability coverage failures:\n' + '\n'.join(failures)


def test_signal_only_is_the_only_unwired_rule() -> None:
    """AC.4: exactly one SIGNAL-ONLY rule; it is reachable but referenced nowhere."""
    reachable = _reachable_files()
    definitions = _rule_definitions(reachable)
    wired = _wired_rule_names(reachable)

    unwired = [name for name in definitions if name not in wired]
    assert unwired == [SIGNAL_ONLY_RULE], (
        f'expected only {SIGNAL_ONLY_RULE} to be unwired; found: {unwired}. '
        'Wire stray rules or mark them SIGNAL-ONLY (with the mandatory comment).'
    )

    defining_file = definitions[SIGNAL_ONLY_RULE]
    raw_text = defining_file.read_text(encoding='utf-8')
    match = re.search(rf'(?:^|\n)(.*)\n{SIGNAL_ONLY_RULE} = Rule\(', raw_text)
    assert match is not None, f'{SIGNAL_ONLY_RULE} definition not found in {_relative(defining_file)}'
    assert SIGNAL_ONLY_MARKER in match.group(1), (
        f"{SIGNAL_ONLY_RULE} lacks the mandatory '{SIGNAL_ONLY_MARKER}' comment directly above it"
    )


def test_emitted_labels_declared() -> None:
    """AC.4: emitted labels and config/labels.yaml declarations match exactly."""
    import yaml

    labels_doc = yaml.safe_load(_read('config/labels.yaml'))
    declared = set(labels_doc['labels'])

    emitted: set[str] = set()
    reachable = _reachable_files()
    for path in sorted(reachable):
        text = _strip_comments(path.read_text(encoding='utf-8'))
        for block in ATPROTO_LABEL_BLOCK_RE.finditer(text):
            for name in LABEL_NAME_RE.finditer(block.group(1)):
                emitted.add(name.group(1))

    undeclared = emitted - declared
    unused = declared - emitted
    assert not undeclared, (
        f'labels emitted by rules but not declared in config/labels.yaml: {sorted(undeclared)}'
    )
    assert not unused, (
        f'labels declared in config/labels.yaml but never emitted by any rule: {sorted(unused)}'
    )


def test_classifier_ids_declared() -> None:
    """Every ``classifier_id=`` the rules reference is declared in
    ``config/classifiers.yaml`` (the classifier mirror of the label
    declaration check). The inverse direction is deliberately NOT required:
    a ruleset may declare classifiers no rule currently references (the
    shipped exemplar declares example-pii as a shape example)."""
    import yaml

    doc = yaml.safe_load(_read('config/classifiers.yaml'))
    classifiers = doc.get('classifiers') if isinstance(doc, dict) else None
    assert isinstance(classifiers, dict) and classifiers, (
        'config/classifiers.yaml must declare a non-empty classifiers mapping'
    )

    referenced: set[str] = set()
    for path in sorted(_reachable_files()):
        text = _strip_comments(path.read_text(encoding='utf-8'))
        for match in CLASSIFIER_ID_RE.finditer(text):
            referenced.add(match.group(1))

    assert referenced, 'the example ruleset must reference at least one classifier_id'
    undeclared = referenced - set(classifiers)
    assert not undeclared, (
        f'classifier ids referenced by rules but not declared in config/classifiers.yaml: {sorted(undeclared)}'
    )


if __name__ == '__main__':
    sys.exit(pytest.main([__file__, '-v']))
