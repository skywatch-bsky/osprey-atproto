"""Discriminating tests for the GitHub → Jira feedback mirror.

Covers the pure decision core (summary/ADF payload boundaries, marker
grammars, prefix-based recovery, the stale-empty-search attempt-marker gate,
fail-closed search handling, dry-run purity), the CLI argument shapes the
workflow passes, the partial-failure healing sequence, and the issue form
schema contract (AC.1).

Transports are injected fakes: no network, no sockets, stdlib plus ``yaml``.

Run explicitly (root ``tests/`` is deliberately outside ``pyproject.toml``'s
``testpaths`` — same pattern as the other public-release contract tests):

    uv run pytest tests/test_feedback_to_jira.py
"""

from __future__ import annotations

import importlib.util
import itertools
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
TEMPLATES_DIR = REPO_ROOT / '.github' / 'ISSUE_TEMPLATE'

_SCRIPT_PATH = REPO_ROOT / 'scripts' / 'feedback_to_jira.py'
_script_spec = importlib.util.spec_from_file_location('feedback_to_jira', _SCRIPT_PATH)
ftj = importlib.util.module_from_spec(_script_spec)
sys.modules[_script_spec.name] = ftj
_script_spec.loader.exec_module(ftj)

BOT = ftj.BOT_LOGIN
REPO = 'skywatch-bsky/osprey-atproto'


@dataclass
class FakeGitHub:
    issue: dict
    comments: list = field(default_factory=list)
    fail_comment_bodies: tuple[str, ...] = ()
    fetch_calls: int = 0
    created_comments: list = field(default_factory=list)
    deleted_ids: list = field(default_factory=list)

    def fetch_issue(self, number: int) -> dict:
        self.fetch_calls += 1
        return self.issue

    def list_comments(self, number: int) -> list:
        return [dict(comment) for comment in self.comments]

    def create_comment(self, number: int, body: str) -> dict:
        if any(fragment in body for fragment in self.fail_comment_bodies):
            raise RuntimeError('simulated comment write failure')
        self.created_comments.append(body)
        return {'id': f'comment-{len(self.created_comments)}'}

    def delete_comment(self, comment_id: str) -> None:
        self.deleted_ids.append(comment_id)


@dataclass
class FakeJira:
    search_results: list | Exception = field(default_factory=list)
    created_payloads: list = field(default_factory=list)
    search_calls: int = 0
    next_key: str = 'OSPFB-123'
    fail_create: bool = False

    def search(self, jql: str) -> list:
        self.search_calls += 1
        if isinstance(self.search_results, Exception):
            raise self.search_results
        return self.search_results

    def create(self, payload: dict) -> dict:
        if self.fail_create:
            raise RuntimeError('simulated Jira create failure')
        self.created_payloads.append(payload)
        return {'id': '10001', 'key': self.next_key}


def make_issue(number=7, title='Worker crashes on empty event', body='Steps:\n1. run\n2. crash') -> dict:
    return {
        'number': number,
        'title': title,
        'body': body,
        'user': {'login': 'reporter'},
        'labels': [{'name': 'bug'}],
        'html_url': f'https://github.com/{REPO}/issues/{number}',
    }


def run_mirror(gh: FakeGitHub, jira: FakeJira, *, argv: list[str] | None = None) -> int:
    env = {'GITHUB_REPOSITORY': REPO, 'GITHUB_RUN_ID': '42'}
    if argv is None:
        argv = ['--issue-number', '7', '--actor', 'reporter']
    return ftj.main(argv, env=env, gh=gh, jira=jira)


def _adf_texts(adf: dict) -> list[str]:
    return [node['text'] for node in adf['content'][0]['content'] if node['type'] == 'text']


def _adf_kinds(adf: dict) -> list[str]:
    return [node['type'] for node in adf['content'][0]['content']]


def test_summary_format_and_truncation():
    assert ftj.build_summary(7, 'Hello world') == '[GH #7] Hello world'
    long_title = 'x' * 400
    summary = ftj.build_summary(12, long_title)
    assert summary == f'[GH #12] {long_title}'[:255]
    assert len(summary) == 255
    assert summary.startswith('[GH #12] ')


def test_adf_multiline_body_uses_hard_breaks():
    adf = ftj.build_description_adf(
        f'https://github.com/{REPO}/issues/7', 'reporter', ['bug'], 'line one\nline two\n\nline four'
    )
    assert adf['type'] == 'doc' and adf['version'] == 1
    kinds = _adf_kinds(adf)
    for first, second in itertools.pairwise(kinds):
        assert not (first == 'text' and second == 'text'), 'text runs must be hardBreak-separated'
    texts = _adf_texts(adf)
    assert texts[:3] == [
        f'Source: https://github.com/{REPO}/issues/7',
        'Author: reporter',
        'Labels: bug',
    ]
    assert 'line one' in texts and 'line two' in texts and 'line four' in texts
    # 7 lines (3 source lines + 4 body lines incl. the empty one) → 6 separators
    assert kinds.count('hardBreak') == 6
    assert _adf_texts(ftj.build_description_adf('u', 'a', [], 'body'))[2] == 'Labels: (none)'


def test_adf_body_truncation_at_25k():
    oversized = 'a' * (ftj.BODY_MAX_CHARS + 5_000)
    texts = _adf_texts(ftj.build_description_adf('u', 'a', [], oversized))
    assert texts[3] == 'a' * ftj.BODY_MAX_CHARS
    assert '[Truncated by mirror]' in texts
    within_limit = 'b' * (ftj.BODY_MAX_CHARS - 100)
    texts = _adf_texts(ftj.build_description_adf('u', 'a', [], within_limit))
    assert '[Truncated by mirror]' not in texts


def test_marker_requires_bot_author_and_exact_format():
    assert ftj.is_valid_marker(BOT, 'Mirrored to Jira: OSPFB-123')
    assert ftj.is_valid_marker(BOT, 'Mirrored to Jira: OSPFB-1')
    assert not ftj.is_valid_marker('alice', 'Mirrored to Jira: OSPFB-123')
    assert not ftj.is_valid_marker(BOT, 'Mirrored to Jira: OSPFB-OSPFB-123')
    assert not ftj.is_valid_marker(BOT, 'Mirrored to Jira: OSPFB-abc')
    assert not ftj.is_valid_marker(BOT, 'Mirrored to Jira: OSPFB-123\n')
    assert not ftj.is_valid_marker(BOT, 'Mirrored to Jira: OSPFB-123 plus context')
    assert not ftj.is_valid_marker(BOT, '')
    assert not ftj.is_attempt_marker('alice', 'Mirror to Jira in progress (attempt 1)')
    assert ftj.is_attempt_marker(BOT, 'Mirror to Jira in progress (attempt 12345)')


def test_forged_marker_does_not_suppress_creation():
    gh = FakeGitHub(
        issue=make_issue(),
        comments=[{'author': 'alice', 'body': 'Mirrored to Jira: OSPFB-999', 'id': 'forged'}],
    )
    jira = FakeJira(search_results=[])
    code = run_mirror(gh, jira)
    assert code == 0
    assert len(jira.created_payloads) == 1
    assert gh.created_comments == [
        'Mirror to Jira in progress (attempt 42)',
        'Mirrored to Jira: OSPFB-123',
    ]
    assert gh.deleted_ids == ['comment-1']


def test_recovery_heals_single_prefix_match():
    gh = FakeGitHub(
        issue=make_issue(),
        comments=[{'author': BOT, 'body': 'Mirror to Jira in progress (attempt 77)', 'id': 'stale-77'}],
    )
    jira = FakeJira(
        search_results=[{'key': 'OSPFB-55', 'summary': '[GH #7] Worker crashes on empty event'}]
    )
    code = run_mirror(gh, jira)
    assert code == 0
    assert jira.created_payloads == []
    assert gh.created_comments == ['Mirrored to Jira: OSPFB-55']
    assert gh.deleted_ids == ['stale-77']


def test_decide_outcomes():
    match = ftj.SearchOutcome('match', 'OSPFB-9')
    duplicates = ftj.SearchOutcome('duplicates')
    empty = ftj.SearchOutcome('empty')
    error = ftj.SearchOutcome('error')
    assert ftj.decide(True, match, False) == ('skip', None)
    assert ftj.decide(True, error, True) == ('skip', None)
    assert ftj.decide(False, match, False) == ('heal', 'OSPFB-9')
    assert ftj.decide(False, duplicates, False) == ('abort_duplicate', None)
    assert ftj.decide(False, empty, True) == ('abort_manual', None)
    assert ftj.decide(False, empty, False) == ('create', None)
    assert ftj.decide(False, error, False) == ('abort_uncertain', None)
    assert ftj.decide(False, error, True) == ('abort_uncertain', None)


def test_recovery_matches_prefix_after_title_edit():
    gh = FakeGitHub(issue=make_issue(title='Renamed by the reporter after opening'))
    jira = FakeJira(
        search_results=[{'key': 'OSPFB-56', 'summary': '[GH #7] Worker crashes on empty event'}]
    )
    code = run_mirror(gh, jira)
    assert code == 0
    assert jira.created_payloads == []
    assert gh.created_comments == ['Mirrored to Jira: OSPFB-56']
    # the filter is prefix-scoped, not full-title equality
    candidates = ftj.find_mirror_candidates(
        [
            {'key': 'OSPFB-56', 'summary': '[GH #7] Worker crashes on empty event'},
            {'key': 'OSPFB-57', 'summary': '[GH #8] unrelated number'},
            {'key': 'OSPFB-58', 'summary': 'GH #7 missing the bracket prefix'},
        ],
        7,
    )
    assert [candidate['key'] for candidate in candidates] == ['OSPFB-56']


def test_attempt_marker_blocks_create_on_stale_empty_search():
    gh = FakeGitHub(
        issue=make_issue(),
        comments=[{'author': BOT, 'body': 'Mirror to Jira in progress (attempt 999)', 'id': 'stale'}],
    )
    jira = FakeJira(search_results=[])
    code = run_mirror(gh, jira)
    assert code != 0
    assert jira.created_payloads == []
    assert gh.created_comments == []


def test_duplicate_search_hits_abort_without_create():
    gh = FakeGitHub(issue=make_issue())
    jira = FakeJira(
        search_results=[
            {'key': 'OSPFB-60', 'summary': '[GH #7] first'},
            {'key': 'OSPFB-61', 'summary': '[GH #7] second'},
        ]
    )
    code = run_mirror(gh, jira)
    assert code != 0
    assert jira.created_payloads == []
    assert gh.created_comments == []


def test_search_error_fails_closed_without_create():
    gh = FakeGitHub(issue=make_issue())
    jira = FakeJira(search_results=RuntimeError('jira unavailable'))
    code = run_mirror(gh, jira)
    assert code != 0
    assert jira.created_payloads == []
    assert gh.created_comments == []
    # a failed search must not create even when an attempt-marker exists
    gh = FakeGitHub(
        issue=make_issue(),
        comments=[{'author': BOT, 'body': 'Mirror to Jira in progress (attempt 999)', 'id': 'stale'}],
    )
    jira = FakeJira(search_results=RuntimeError('jira unavailable'))
    assert run_mirror(gh, jira) != 0
    assert jira.created_payloads == []


def test_real_transport_comment_normalization_feeds_marker_gates():
    """Regression: the live transport normalizes raw GitHub comment JSON
    (``user.login``) into the documented ``author`` shape; without it the
    done-marker and attempt-marker gates go blind on reruns."""
    raw_pages = [[{'id': 11, 'user': {'login': BOT}, 'body': 'Mirrored to Jira: OSPFB-1'}]]
    normalized = ftj.normalize_gh_comments(raw_pages)
    assert normalized == [{'id': 11, 'author': BOT, 'body': 'Mirrored to Jira: OSPFB-1'}]
    assert ftj.is_valid_marker(normalized[0]['author'], normalized[0]['body'])

    def no_writes(*_args):
        raise AssertionError('marker gate must short-circuit before any write')

    gh = ftj.GitHubTransports(
        fetch_issue=lambda number: make_issue(),
        list_comments=lambda number: ftj.normalize_gh_comments(raw_pages),
        create_comment=no_writes,
        delete_comment=no_writes,
    )
    jira = FakeJira(search_results=[])
    assert run_mirror(gh, jira) == 0
    assert jira.search_calls == 0
    assert jira.created_payloads == []

    attempt_pages = [
        [{'id': 12, 'user': {'login': BOT}, 'body': 'Mirror to Jira in progress (attempt 99)'}]
    ]
    gh = ftj.GitHubTransports(
        fetch_issue=lambda number: make_issue(),
        list_comments=lambda number: ftj.normalize_gh_comments(attempt_pages),
        create_comment=no_writes,
        delete_comment=no_writes,
    )
    jira = FakeJira(search_results=[])
    assert run_mirror(gh, jira) != 0
    assert jira.created_payloads == []


def test_bot_actor_runs_are_skipped():
    gh = FakeGitHub(issue=make_issue())
    jira = FakeJira()
    code = run_mirror(gh, jira, argv=['--issue-number', '7', '--actor', BOT])
    assert code == 0
    assert jira.search_calls == 0
    assert jira.created_payloads == []
    assert gh.created_comments == []


def test_empty_body_issue_is_not_mirrored():
    gh = FakeGitHub(issue=make_issue(body='   \n'))
    jira = FakeJira()
    code = run_mirror(gh, jira)
    assert code == 0
    assert jira.search_calls == 0
    assert jira.created_payloads == []


def test_dry_run_performs_no_writes_and_needs_no_secrets(capsys):
    gh = FakeGitHub(issue=make_issue())
    jira = FakeJira()
    env = {'GITHUB_REPOSITORY': REPO}
    code = ftj.main(
        ['--issue-number', '7', '--actor', 'someone', '--dry-run'], env=env, gh=gh, jira=jira
    )
    assert code == 0
    assert gh.fetch_calls == 1
    assert gh.created_comments == []
    assert gh.deleted_ids == []
    assert jira.search_calls == 0
    assert jira.created_payloads == []

    out = capsys.readouterr().out
    assert 'no writes performed and no Jira call attempted' in out
    payload = json.loads(out[out.index('{') :])
    fields = payload['fields']
    assert fields['project'] == {'id': ftj.JIRA_PROJECT_ID}
    assert fields['issuetype'] == {'id': ftj.JIRA_TASK_TYPE_ID}
    assert fields['summary'] == '[GH #7] Worker crashes on empty event'
    assert fields['labels'] == ['github']
    description_text = ' '.join(_adf_texts(fields['description']))
    assert f'https://github.com/{REPO}/issues/7' in description_text

    with pytest.raises(ftj.TransportUnavailable):
        ftj.build_jira_transports({'GITHUB_REPOSITORY': REPO})


def test_cli_argument_shapes():
    # issues-event shape: live run (no --dry-run flag)
    gh, jira = FakeGitHub(issue=make_issue()), FakeJira(search_results=[])
    assert run_mirror(gh, jira) == 0
    assert len(jira.created_payloads) == 1

    gh, jira = FakeGitHub(issue=make_issue()), FakeJira(search_results=[])
    code = ftj.main(
        ['--issue-number', '7', '--actor', 'someone', '--dry-run'],
        env={'GITHUB_REPOSITORY': REPO},
        gh=gh,
        jira=jira,
    )
    assert code == 0
    assert jira.created_payloads == []
    assert gh.created_comments == []

    gh, jira = FakeGitHub(issue=make_issue()), FakeJira(search_results=[])
    code = ftj.main(
        ['--issue-number', '7', '--actor', 'someone'],
        env={'GITHUB_REPOSITORY': REPO, 'GITHUB_RUN_ID': '42'},
        gh=gh,
        jira=jira,
    )
    assert code == 0
    assert len(jira.created_payloads) == 1


def test_create_success_comment_failure_fails_loud_records_key_and_heals_on_rerun(tmp_path, capsys):
    summary_path = tmp_path / 'step-summary.md'
    env = {
        'GITHUB_REPOSITORY': REPO,
        'GITHUB_RUN_ID': '42',
        'GITHUB_STEP_SUMMARY': str(summary_path),
    }
    gh = FakeGitHub(issue=make_issue(), fail_comment_bodies=('Mirrored to Jira',))
    jira = FakeJira(search_results=[])
    code = ftj.main(['--issue-number', '7', '--actor', 'reporter'], env=env, gh=gh, jira=jira)
    assert code == 1
    assert len(jira.created_payloads) == 1
    assert gh.created_comments == ['Mirror to Jira in progress (attempt 42)']
    assert gh.deleted_ids == []
    assert 'OSPFB-123' in summary_path.read_text()
    assert 'OSPFB-123' in capsys.readouterr().out

    healed_gh = FakeGitHub(issue=make_issue())
    healed_jira = FakeJira(
        search_results=[{'key': 'OSPFB-123', 'summary': '[GH #7] Worker crashes on empty event'}]
    )
    assert run_mirror(healed_gh, healed_jira) == 0
    assert healed_jira.created_payloads == []
    done_marker = 'Mirrored to Jira: OSPFB-123'
    assert healed_gh.created_comments == [done_marker]

    # the posted done-marker satisfies the validator grammar: a following run skips
    settled_gh = FakeGitHub(
        issue=make_issue(), comments=[{'author': BOT, 'body': done_marker, 'id': 'done'}]
    )
    settled_jira = FakeJira(search_results=[])
    assert run_mirror(settled_gh, settled_jira) == 0
    assert settled_jira.created_payloads == []
    assert settled_gh.created_comments == []
    assert settled_gh.deleted_ids == []


def test_bug_form_schema():
    form = yaml.safe_load((TEMPLATES_DIR / 'bug_report.yml').read_text(encoding='utf-8'))
    assert form['name'] == 'Bug report'
    assert form['labels'] == ['bug']
    body = form['body']

    required_textarea_labels = {
        item['attributes']['label']
        for item in body
        if item['type'] == 'textarea' and item.get('validations', {}).get('required')
    }
    assert {'Problem description', 'To reproduce'} <= required_textarea_labels

    dropdown_options = {
        item['attributes']['label']: item['attributes']['options']
        for item in body
        if item['type'] == 'dropdown'
    }
    assert dropdown_options['Component'] == [
        'worker',
        'ruleset',
        'plugins/UDFs',
        'compose setup',
        'tooling',
        'documentation',
    ]
    assert dropdown_options['Deployment'] == [
        'public default stack',
        'operator override',
        'isolated smoke script',
        'local commands only',
    ]

    optional_inputs = {item['attributes']['label'] for item in body if item['type'] == 'input'}
    assert {
        'OS',
        'Docker and Docker Compose version',
        'Python and uv version',
        'Commit or release version',
        'Browser',
    } <= optional_inputs

    markdown_text = ' '.join(item['attributes']['value'] for item in body if item['type'] == 'markdown')
    assert 'sidecars/' in markdown_text


def test_issue_template_config_and_security():
    config = yaml.safe_load((TEMPLATES_DIR / 'config.yml').read_text(encoding='utf-8'))
    assert config['blank_issues_enabled'] is False
    contact_links = config['contact_links']
    assert any(
        'security' in link['name'].lower() and link['url'].endswith('/security/advisories/new')
        for link in contact_links
    )

    assert not (TEMPLATES_DIR / 'bug_report.md').exists()
    assert not (TEMPLATES_DIR / 'submit-an-egg-idea.md').exists()
    assert (TEMPLATES_DIR / 'feature_request.md').exists()

    security = (REPO_ROOT / 'SECURITY.md').read_text(encoding='utf-8')
    assert 'security/advisories/new' in security
    assert 'private vulnerability reporting' in security.lower()
