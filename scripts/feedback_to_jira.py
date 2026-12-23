# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""Mirror a newly opened public GitHub issue into the Jira feedback project (OSPFB).

Invoked by the ``Feedback to Jira`` workflow on ``issues.opened``, and by
``workflow_dispatch`` for dry runs, recovery, and re-checks. One-way sync: the
ticket records the issue at open time and links back to GitHub for live state.

Ticket shape (matches the feedback triage pipeline's expectations):

- project ``OSPFB`` (id ``10003``), Task issue type (id ``10022``), top level —
  FB tickets are not children of the feedback epic.
- summary ``[GH #<number>] <title>``, truncated to 255 chars. The
  ``[GH #<n>]`` prefix is the mirror's immutable identity: recovery matches on
  the prefix, so a reporter editing the title cannot orphan the ticket.
- description: ADF with a source line (GitHub URL, author, labels) followed by
  the issue body verbatim, capped at 25,000 chars.
- label ``github``.

Decision logic, evaluated in this order (fail-closed):

1. ``--dry-run`` builds and prints the payload only: no writes, no Jira call,
   no credentials read.
2. Actor ``github-actions[bot]`` → exit 0 (loop guard).
3. Empty issue body → exit 0 (blank submissions are not mirrored).
4. A bot-authored done-marker comment (``Mirrored to Jira: OSPFB-<n>``)
   suppresses mirroring. The same text posted by any other account is ignored.
5. Before every create, Jira is searched for ``[GH #<n>]``-prefixed
   summaries. Exactly one match → heal: post the done-marker for the found
   key, clear any stale attempt-marker, and create nothing (a prior run
   created the ticket but died before the done-marker). Two or more → abort
   for manual reconciliation. Zero matches is only trustworthy when no
   bot-authored attempt-marker exists, because Jira search can return stale
   empty results during indexing lag: with an attempt-marker present the run
   aborts instead of creating.
6. A search request or index error never creates; it aborts.
7. Create: post the attempt-marker first, then the ticket, then the
   done-marker (``Mirrored to Jira: <returned key>`` — the plain key, no URL:
   the project requires auth, so a link would 404 for outsiders), then delete
   the attempt-marker best-effort. If the done-marker write fails, the run
   fails loudly and the created key is recorded in the error and in
   ``$GITHUB_STEP_SUMMARY``; a rerun heals via the prefix search.

Transports (GitHub via the ``gh`` CLI, Jira via ``urllib``) are injected so
the logic runs against fakes; ``tests/test_feedback_to_jira.py`` feeds fakes
through the same entry points the workflow uses. The script is stdlib-only,
so the Actions runner's plain ``python3`` can run it without a venv.

Required environment: ``GITHUB_REPOSITORY`` and ``GH_TOKEN`` (used by ``gh``);
live mode additionally needs ``ATLASSIAN_EMAIL``, ``ATLASSIAN_API_TOKEN``, and
``ATLASSIAN_BASE_URL`` (never read in dry-run mode).

Run locally (the dry run performs no writes):
    python3 scripts/feedback_to_jira.py --issue-number 7 --dry-run
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

BOT_LOGIN = 'github-actions[bot]'

# Jira feedback project coordinates (team-managed): OSPFB, Task issue type.
JIRA_PROJECT_KEY = 'OSPFB'
JIRA_PROJECT_ID = '10003'
JIRA_TASK_TYPE_ID = '10022'
GITHUB_LABEL = 'github'

SUMMARY_MAX_CHARS = 255
BODY_MAX_CHARS = 25_000

DONE_MARKER_RE = re.compile(r'^Mirrored to Jira: OSPFB-\d+$')
ATTEMPT_MARKER_RE = re.compile(r'^Mirror to Jira in progress \(attempt .+\)$')

DEFAULT_REPOSITORY = 'skywatch-bsky/osprey-atproto'


def build_summary(gh_number: int, title: str) -> str:
    """Return the deterministic ticket summary: ``[GH #<n>] <title>``, 255 chars max."""
    return f'[GH #{gh_number}] {title}'[:SUMMARY_MAX_CHARS]


def build_description_adf(source_url: str, author: str, labels: list[str], body: str) -> dict:
    """Build the ADF description: source lines, then the body verbatim.

    One text run per line separated by ``hardBreak`` nodes; empty lines emit a
    lone break. A body longer than ``BODY_MAX_CHARS`` is truncated with a
    ``[Truncated by mirror]`` suffix.
    """
    lines = [
        f'Source: {source_url}',
        f'Author: {author}',
        f'Labels: {", ".join(labels) if labels else "(none)"}',
    ]
    body = body or ''
    if len(body) > BODY_MAX_CHARS:
        body = body[:BODY_MAX_CHARS] + '\n[Truncated by mirror]'
    lines.extend(body.splitlines())

    content: list[dict] = []
    for line in lines:
        if content:
            content.append({'type': 'hardBreak'})
        if line:
            content.append({'type': 'text', 'text': line})
    return {
        'type': 'doc',
        'version': 1,
        'content': [{'type': 'paragraph', 'content': content}],
    }


def is_valid_marker(author: str, body: str) -> bool:
    """True only for the automation's own done-marker: exact grammar, bot author."""
    return author == BOT_LOGIN and DONE_MARKER_RE.fullmatch(body or '') is not None


def is_attempt_marker(author: str, body: str) -> bool:
    """True for a bot-authored attempt-marker (``Mirror to Jira in progress (attempt …)``)."""
    return author == BOT_LOGIN and ATTEMPT_MARKER_RE.fullmatch(body or '') is not None


def find_mirror_candidates(results: list[dict], gh_number: int) -> list[dict]:
    """Filter Jira search results to tickets whose summary starts with ``[GH #<n>]``."""
    prefix = f'[GH #{gh_number}]'
    return [result for result in results if str(result.get('summary', '')).startswith(prefix)]


@dataclass(frozen=True)
class SearchOutcome:
    """Result of the authoritative Jira search, before any create is attempted.

    ``status`` is one of ``match`` (exactly one candidate, ``key`` set),
    ``duplicates`` (two or more), ``empty`` (trustworthy zero), or ``error``
    (the search itself failed; emptiness cannot be proven).
    """

    status: str
    key: str | None = None


def decide(
    done_marker_present: bool,
    search_outcome: SearchOutcome,
    attempt_marker_present: bool,
) -> tuple[str, str | None]:
    """Return ``(action, key)`` for the mirror decision.

    Actions: ``skip`` (already mirrored), ``heal`` (finish a prior partial
    run), ``abort_duplicate``, ``abort_manual`` (stale empty search with a
    prior attempt), ``abort_uncertain`` (search failed), ``create``.
    """
    if done_marker_present:
        return 'skip', None
    if search_outcome.status == 'match':
        return 'heal', search_outcome.key
    if search_outcome.status == 'duplicates':
        return 'abort_duplicate', None
    if search_outcome.status == 'empty':
        if attempt_marker_present:
            return 'abort_manual', None
        return 'create', None
    return 'abort_uncertain', None


def build_create_payload(summary: str, description_adf: dict) -> dict:
    """Build the REST v3 create payload for an OSPFB Task ticket."""
    return {
        'fields': {
            'project': {'id': JIRA_PROJECT_ID},
            'issuetype': {'id': JIRA_TASK_TYPE_ID},
            'summary': summary,
            'description': description_adf,
            'labels': [GITHUB_LABEL],
        }
    }


@dataclass
class GitHubTransports:
    """GitHub side effects, normalized to plain dicts.

    ``fetch_issue`` returns the raw issue JSON (``title``, ``body``, ``user``,
    ``labels``). ``list_comments`` returns normalized comments:
    ``{'author': str, 'body': str, 'id': str}``. ``create_comment`` returns the
    created comment (``id`` included); ``delete_comment`` takes that id.
    """

    fetch_issue: Callable[[int], dict]
    list_comments: Callable[[int], list]
    create_comment: Callable[[int, str], dict]
    delete_comment: Callable[[str], None]


@dataclass
class JiraTransports:
    """Jira side effects. ``search`` maps JQL to ``[{'key', 'summary'}, …]``
    (following pagination); ``create`` maps a create payload to the response
    (``key`` included). Any failure raises."""

    search: Callable[[str], list]
    create: Callable[[dict], dict]


class TransportUnavailable(RuntimeError):
    """A transport could not be built from the environment."""


def _gh_api(*gh_args: str) -> object:
    completed = subprocess.run(
        ['gh', 'api', *gh_args],
        check=True,
        capture_output=True,
        text=True,
    )
    if not completed.stdout.strip():
        return None
    return json.loads(completed.stdout)


def normalize_gh_comments(pages: object) -> list[dict]:
    """Flatten paginated comment JSON into the documented ``{'id', 'author', 'body'}`` shape."""
    return [
        {
            'id': comment.get('id'),
            'author': (comment.get('user') or {}).get('login') or '',
            'body': comment.get('body') or '',
        }
        for page in pages or []
        for comment in page
    ]


def build_github_transports() -> GitHubTransports:
    repo = os.environ.get('GITHUB_REPOSITORY', '')
    if not repo:
        raise TransportUnavailable('GITHUB_REPOSITORY is not set')
    base = f'repos/{repo}'

    def fetch_issue(number: int) -> dict:
        return _gh_api(f'{base}/issues/{number}')

    def list_comments(number: int) -> list:
        # --slurp wraps every page into one JSON array of pages.
        pages = _gh_api('--paginate', '--slurp', f'{base}/issues/{number}/comments')
        return normalize_gh_comments(pages)

    def create_comment(number: int, body: str) -> dict:
        return _gh_api('-X', 'POST', f'{base}/issues/{number}/comments', '-f', f'body={body}')

    def delete_comment(comment_id: str) -> None:
        _gh_api('-X', 'DELETE', f'{base}/issues/comments/{comment_id}')

    return GitHubTransports(fetch_issue, list_comments, create_comment, delete_comment)


def build_jira_transports(env: dict[str, str]) -> JiraTransports:
    """Build the urllib-based Jira transport from credentials in ``env``.

    Credentials are read here and only here: dry runs never reach this
    builder, so they never read the secrets.
    """
    email = env.get('ATLASSIAN_EMAIL')
    token = env.get('ATLASSIAN_API_TOKEN')
    base_url = env.get('ATLASSIAN_BASE_URL', '').rstrip('/')
    if not (email and token and base_url):
        raise TransportUnavailable(
            'Live mode requires ATLASSIAN_EMAIL, ATLASSIAN_API_TOKEN and ATLASSIAN_BASE_URL'
        )
    auth_header = 'Basic ' + base64.b64encode(f'{email}:{token}'.encode()).decode()

    def request_json(url: str, payload: dict | None = None) -> dict:
        headers = {
            'Authorization': auth_header,
            'Accept': 'application/json',
        }
        data = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            data = json.dumps(payload).encode()
        request = urllib.request.Request(url, data=data, headers=headers)
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode())

    def search(jql: str) -> list:
        issues: list[dict] = []
        params = {'jql': jql, 'maxResults': '100', 'fields': 'summary'}
        while True:
            url = f'{base_url}/rest/api/3/search/jql?' + urllib.parse.urlencode(params)
            data = request_json(url)
            issues.extend(data.get('issues') or [])
            if data.get('isLast') is True:
                break
            next_token = data.get('nextPageToken')
            if not next_token:
                break
            params = {**params, 'nextPageToken': next_token}
        return [
            {
                'key': issue.get('key'),
                'summary': (issue.get('fields') or {}).get('summary'),
            }
            for issue in issues
        ]

    def create(payload: dict) -> dict:
        return request_json(f'{base_url}/rest/api/3/issue', payload=payload)

    return JiraTransports(search, create)


def jira_search_outcome(jira: JiraTransports, gh_number: int) -> SearchOutcome:
    """Run the authoritative search; any error becomes ``SearchOutcome('error')``."""
    jql = f'project = {JIRA_PROJECT_KEY} AND summary ~ "\\"GH #{gh_number}\\""'
    try:
        results = jira.search(jql)
    except Exception:
        return SearchOutcome('error')
    candidates = find_mirror_candidates(results, gh_number)
    if len(candidates) == 1:
        key = candidates[0].get('key')
        if key:
            return SearchOutcome('match', str(key))
        return SearchOutcome('error')
    if len(candidates) > 1:
        return SearchOutcome('duplicates')
    return SearchOutcome('empty')


def _annotate(kind: str, message: str) -> None:
    escaped = message.replace('%', '%25').replace('\r', '%0D').replace('\n', '%0A')
    print(f'::{kind}::{escaped}')


def emit_error(message: str) -> None:
    _annotate('error', message)


def emit_notice(message: str) -> None:
    _annotate('notice', message)


def record_step_summary(env: dict[str, str], text: str) -> None:
    """Append to ``$GITHUB_STEP_SUMMARY`` when present (best effort)."""
    path = env.get('GITHUB_STEP_SUMMARY')
    if not path:
        return
    try:
        with open(path, 'a', encoding='utf-8') as handle:
            handle.write(text + '\n')
    except OSError:
        pass


def issue_url(number: int, env: dict[str, str]) -> str:
    repo = env.get('GITHUB_REPOSITORY') or DEFAULT_REPOSITORY
    return f'https://github.com/{repo}/issues/{number}'


def label_names(issue: dict) -> list[str]:
    names = [
        label.get('name') if isinstance(label, dict) else str(label)
        for label in issue.get('labels') or []
    ]
    return [name for name in names if name]


def run_dry(args: argparse.Namespace, env: dict[str, str], gh: GitHubTransports) -> int:
    """Build and print the payload. No writes, no Jira access, no secrets read."""
    issue = gh.fetch_issue(args.issue_number)
    summary = build_summary(args.issue_number, issue.get('title') or '')
    adf = build_description_adf(
        issue_url(args.issue_number, env),
        (issue.get('user') or {}).get('login') or 'unknown',
        label_names(issue),
        issue.get('body') or '',
    )
    payload = build_create_payload(summary, adf)
    emit_notice('Dry run: payload built; no writes performed and no Jira call attempted.')
    print(json.dumps(payload, indent=2, sort_keys=True))
    return 0


def run_live(
    args: argparse.Namespace,
    env: dict[str, str],
    gh: GitHubTransports,
    jira: JiraTransports,
) -> int:
    issue = gh.fetch_issue(args.issue_number)

    if args.actor == BOT_LOGIN:
        print(f'Actor is {BOT_LOGIN}; skipping to avoid mirror loops.')
        return 0

    body = issue.get('body') or ''
    if not body.strip():
        emit_notice(f'Issue #{args.issue_number} has an empty body; not mirrored.')
        return 0

    comments = gh.list_comments(args.issue_number)
    if any(is_valid_marker(c.get('author', ''), c.get('body', '')) for c in comments):
        emit_notice(f'Issue #{args.issue_number} is already mirrored (done-marker present).')
        return 0
    attempt_present = any(is_attempt_marker(c.get('author', ''), c.get('body', '')) for c in comments)

    outcome = jira_search_outcome(jira, args.issue_number)
    action, existing_key = decide(False, outcome, attempt_present)

    if action == 'heal':
        emit_notice(f'Found existing mirror ticket {existing_key}; posting done-marker.')
        try:
            gh.create_comment(args.issue_number, f'Mirrored to Jira: {existing_key}')
        except Exception as exc:
            emit_error(f'Failed to post done-marker for existing ticket {existing_key}: {exc}')
            return 1
        stale_attempt_ids = [
            str(comment['id'])
            for comment in comments
            if comment.get('id')
            and is_attempt_marker(comment.get('author', ''), comment.get('body', ''))
        ]
        _delete_comments_best_effort(gh, stale_attempt_ids)
        return 0

    if action == 'abort_duplicate':
        emit_error(
            f'Duplicate mirror tickets for [GH #{args.issue_number}] found in Jira; not '
            'creating. Reconcile the duplicates manually.',
        )
        return 1
    if action == 'abort_manual':
        emit_error(
            'No mirror ticket found, but a prior attempt-marker exists: a previous run may '
            'have created a ticket that search cannot see yet. Not creating. Reconcile '
            'manually (check the Jira project, then delete the attempt-marker comment to retry).',
        )
        return 1
    if action == 'abort_uncertain':
        emit_error(
            'Cannot confirm absence of an existing mirror because the Jira search failed; '
            'aborting without creating.',
        )
        return 1

    return create_mirror(args, env, gh, jira, issue)


def create_mirror(
    args: argparse.Namespace,
    env: dict[str, str],
    gh: GitHubTransports,
    jira: JiraTransports,
    issue: dict,
) -> int:
    number = args.issue_number
    summary = build_summary(number, issue.get('title') or '')
    adf = build_description_adf(
        issue_url(number, env),
        (issue.get('user') or {}).get('login') or 'unknown',
        label_names(issue),
        issue.get('body') or '',
    )

    # The attempt-marker is the duplicate guard: any rerun that sees it and
    # cannot find the ticket stops instead of creating.
    run_id = env.get('GITHUB_RUN_ID') or 'local'
    try:
        attempt_comment = gh.create_comment(number, f'Mirror to Jira in progress (attempt {run_id})')
    except Exception as exc:
        emit_error(f'Failed to post the attempt-marker; refusing to create the ticket: {exc}')
        return 1

    try:
        created = jira.create(build_create_payload(summary, adf))
    except Exception as exc:
        emit_error(f'Jira create failed for [GH #{number}]: {_describe_error(exc)}')
        return 1

    key = (created or {}).get('key')
    if not key:
        emit_error(f'Jira create returned no key for [GH #{number}]: {created!r}')
        return 1

    try:
        gh.create_comment(number, f'Mirrored to Jira: {key}')
    except Exception as exc:
        emit_error(
            f'Mirror ticket {key} was created but posting the done-marker failed: {_describe_error(exc)}. '
            f'The ticket key is {key}; a rerun of this workflow for issue #{number} will heal.',
        )
        record_step_summary(env, f'Mirror ticket created: **{key}** (done-marker comment failed).')
        return 1

    attempt_id = (attempt_comment or {}).get('id')
    if attempt_id:
        _delete_comments_best_effort(gh, [str(attempt_id)])

    emit_notice(f'Issue #{number} mirrored to Jira as {key}.')
    return 0


def _delete_comments_best_effort(gh: GitHubTransports, comment_ids: list[str]) -> None:
    for comment_id in comment_ids:
        try:
            gh.delete_comment(comment_id)
        except Exception as exc:
            emit_notice(f'Comment {comment_id} cleanup failed (non-fatal): {_describe_error(exc)}')


def _describe_error(exc: Exception) -> str:
    """Best-effort single-line description, including Jira API response bodies."""
    if isinstance(exc, urllib.error.HTTPError):
        try:
            response_body = exc.read().decode('utf-8', 'replace')
        except Exception:
            response_body = ''
        return f'HTTP {exc.code}: {response_body or exc.reason}'
    return ' '.join(str(exc).split())


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description='Mirror a public GitHub issue into the Jira OSPFB feedback project.',
    )
    parser.add_argument('--issue-number', type=int, required=True, help='GitHub issue number')
    parser.add_argument(
        '--dry-run',
        action='store_true',
        default=False,
        help='Build and print the payload only; no writes, no Jira access, no secrets read',
    )
    parser.add_argument(
        '--actor',
        default='',
        help='Login of the user who triggered the run (loop guard skips the bot)',
    )
    return parser.parse_args(argv)


def main(
    argv: list[str] | None = None,
    *,
    env: dict[str, str] | None = None,
    gh: GitHubTransports | None = None,
    jira: JiraTransports | None = None,
) -> int:
    env = os.environ if env is None else env
    args = parse_args(argv)

    if gh is None:
        try:
            gh = build_github_transports()
        except TransportUnavailable as exc:
            emit_error(f'GitHub transport unavailable: {exc}')
            return 1

    if args.dry_run:
        return run_dry(args, env, gh)

    if jira is None:
        try:
            jira = build_jira_transports(env)
        except TransportUnavailable as exc:
            emit_error(str(exc))
            return 1

    return run_live(args, env, gh, jira)


if __name__ == '__main__':
    sys.exit(main())
