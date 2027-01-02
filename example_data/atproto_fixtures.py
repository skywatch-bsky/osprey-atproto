#!/usr/bin/env python3
"""ATProto-shaped fixture events for the example ruleset and the public smoke.

Emits deterministic events in the exact envelope at-kafka produces (the
worker's Kafka input stream decodes `{"send_time", "data": {"action_id",
"action_name", "data"}}` and the models read `$.did`, `$.eventMetadata.*`,
`$.operation.*` inside `data.data`). The legacy generator
(generate_test_data.sh + template.json) stays for legacy use.

Fixture classes (see `--list`):
- must_match_pattern_post: a post that MUST match PostSpamPatternMatchedRule
  and MUST produce its PLANNED example-spam label effect.
- french_post: unambiguous French text above the documented confidence
  anchor (clear French ≈ 0.899); the language-detection rule is ACTIVE by
  default and MUST fire (planned example-french).
- hate_scorer_post / shield_scorer_post / spam_title_starterpack: events
  that REACH the resource-dependent classifiers, which MUST stay inert with
  no staged checkpoints and no configured url/base_url (scores return
  None; rules never fire).
- no_match_post: matches nothing.
- identity_impersonation: an #identity event whose handle matches the
  fictional impersonation pattern.
- follow_burst_1..6: six follow events from one DID crossing the
  example-bulk-following velocity threshold (the rule fires when the
  5-minute window count reaches 5).
- account_takedown: an #account event exercising the SIGNAL-ONLY status
  rule (evaluates, emits nothing).

All DIDs, handles, and rkeys are fictional (example.invalid). Remote label
application never happens: emission requires credentials the fixtures do
not carry; effects appear as PLANNED in execution results.

Usage:
    uv run example_data/atproto_fixtures.py            # JSONL to stdout
    uv run example_data/atproto_fixtures.py --list     # fixture summary
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import UTC, datetime
from typing import Any

_FIXTURE_DID_PREFIX = 'did:plc:fixture'
_RKEY_COUNTER = 0


def _did(stem: str) -> str:
    padded = (stem + 'aaaaaaaaaaaaaaaaaaaaaa')[:24]
    return f'{_FIXTURE_DID_PREFIX}{padded}'


def _rkey(stem: str) -> str:
    global _RKEY_COUNTER
    _RKEY_COUNTER += 1
    return f'3lkfixture{stem[:8]}{_RKEY_COUNTER:04d}'


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def _envelope(
    *,
    did: str,
    operation: dict[str, Any] | None = None,
    identity: dict[str, Any] | None = None,
    account: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """The `data.data` payload: the AT Protocol event envelope."""
    envelope: dict[str, Any] = {
        'did': did,
        'eventMetadata': {
            'handle': f'user{did[-6:]}.example.invalid',
            'pdsHost': 'https://pds.example.invalid',
            'didCreatedAt': '2025-06-01T00:00:00.000Z',
            'accountAge': 15_778_800,
            'profile': {},
        },
        'time': _now(),
    }
    if operation is not None:
        envelope['operation'] = operation
    if identity is not None:
        envelope['identity'] = identity
    if account is not None:
        envelope['account'] = account
    return envelope


def _record_event(
    *,
    action_id: int,
    collection: str,
    record: dict[str, Any],
    action: str = 'create',
    did: str,
) -> dict[str, Any]:
    """A #commit-style record event in the worker's Kafka envelope."""
    return {
        'send_time': _now(),
        'data': {
            'action_id': action_id,
            'action_name': collection,
            'data': _envelope(
                did=did,
                operation={
                    'action': action,
                    'collection': collection,
                    'path': f'{collection}/{_rkey(collection.split(".")[-1])}',
                    'cid': f'bafyreifixture{action_id:06d}',
                    'record': record,
                },
            ),
        },
    }


def _identity_event(*, action_id: int, did: str, handle: str) -> dict[str, Any]:
    return {
        'send_time': _now(),
        'data': {
            'action_id': action_id,
            'action_name': 'identity',
            'data': _envelope(did=did, identity={'handle': handle}),
        },
    }


def _account_event(*, action_id: int, did: str, status: str, active: bool) -> dict[str, Any]:
    return {
        'send_time': _now(),
        'data': {
            'action_id': action_id,
            'action_name': 'account',
            'data': _envelope(
                did=did,
                account={'status': status, 'active': active},
            ),
        },
    }


def must_match_pattern_post() -> dict[str, Any]:
    """MUST match PostSpamPatternMatchedRule; PLANNED example-spam effect."""
    return _record_event(
        action_id=990_101,
        collection='app.bsky.feed.post',
        record={
            'text': 'Examplecoin-airdrop is live! Claim your examplecoin giveaway today.',
            'langs': ['en'],
        },
        did=_did('patternspammer'),
    )


def french_post() -> dict[str, Any]:
    """MUST fire the active language-detection rule; PLANNED example-french."""
    return _record_event(
        action_id=990_102,
        collection='app.bsky.feed.post',
        record={
            'text': 'Le renard brun et rapide saute par-dessus le chien paresseux du quartier.',
            'langs': ['fr'],
        },
        did=_did('frenchposter'),
    )


def hate_scorer_post() -> dict[str, Any]:
    """Reaches ClassifierScore('example-hate'); MUST stay inert without a checkpoint."""
    return _record_event(
        action_id=990_103,
        collection='app.bsky.feed.post',
        record={
            'text': 'This ordinary post reaches the local hate-speech classifier, which is inert without a staged checkpoint.',
            'langs': ['en'],
        },
        did=_did('hatescorertarget'),
    )


def shield_scorer_post() -> dict[str, Any]:
    """Reaches ClassifierScore('example-shield-intolerance'); MUST stay inert without a base_url."""
    return _record_event(
        action_id=990_104,
        collection='app.bsky.feed.post',
        record={
            'text': 'This ordinary post reaches the remote LLM safety classifier, which is inert without a configured endpoint.',
            'langs': ['en'],
        },
        did=_did('shieldscorertgt'),
    )


def spam_title_starterpack() -> dict[str, Any]:
    """Reaches ClassifierScore('example-spam-title'); MUST stay inert without a checkpoint."""
    return _record_event(
        action_id=990_105,
        collection='app.bsky.graph.starterpack',
        record={
            'name': 'Completely ordinary starter pack',
            'list': 'at://did:plc:fixtureexamplestarterpack1/app.bsky.graph.list/3lkfixtures',
        },
        did=_did('starterpackauthr'),
    )


def no_match_post() -> dict[str, Any]:
    """Matches nothing: no pattern, no list hit, English text, single event."""
    return _record_event(
        action_id=990_106,
        collection='app.bsky.feed.post',
        record={'text': 'The quick brown fox jumps over the lazy dog.', 'langs': ['en']},
        did=_did('nomatchuser'),
    )


def identity_impersonation() -> dict[str, Any]:
    """#identity event whose handle matches the fictional impersonation pattern."""
    return _identity_event(
        action_id=990_107,
        did=_did('impersonator'),
        handle='official.example.invalid',
    )


def follow_burst() -> list[dict[str, Any]]:
    """Six follow events from one DID; the velocity rule fires at count 5."""
    events = [
        _record_event(
            action_id=990_110 + i,
            collection='app.bsky.graph.follow',
            record={'subject': _did(f'followtarget{i:02d}'), 'createdAt': _now()},
            did=_did('bulkfollower'),
        )
        for i in range(1, 7)
    ]
    return events


def account_takedown() -> dict[str, Any]:
    """#account event exercising the SIGNAL-ONLY status rule (no effects)."""
    return _account_event(
        action_id=990_120,
        did=_did('takenaccount1'),
        status='takendown',
        active=False,
    )


def actor_link_event(action_id: int, url: str) -> dict[str, Any]:
    """An app.bsky.actor.link create event whose destination URL is `url`."""
    return _record_event(
        action_id=action_id,
        collection='app.bsky.actor.link',
        record={'url': url, 'createdAt': _now()},
        did=_did('linkposter'),
    )


def actor_link_exact_host() -> dict[str, Any]:
    """MUST match ActorLinkHostMatchedRule; PLANNED example-link-domain (exact listed host)."""
    return actor_link_event(990_121, 'https://airdrop.example.invalid/claim')


def actor_link_subdomain() -> dict[str, Any]:
    """MUST match via whole-label suffix; PLANNED example-link-domain (listed subdomain)."""
    return actor_link_event(990_122, 'https://sub.promo.example.invalid/profile')


def actor_link_defanged() -> dict[str, Any]:
    """MUST match after defang normalization; PLANNED example-link-domain."""
    return actor_link_event(990_123, 'hxxps://giveaway.example[.]invalid/start')


def actor_link_prefix_lookalike() -> dict[str, Any]:
    """MUST NOT match: listed host is only a prefix of the destination label."""
    return actor_link_event(990_124, 'https://notairdrop.example.invalid/')


def actor_link_suffix_lookalike() -> dict[str, Any]:
    """MUST NOT match: the listed host is not a whole-label suffix of the destination."""
    return actor_link_event(990_125, 'https://airdrop.example.invalid.evil.invalid/')


def actor_link_path_host() -> dict[str, Any]:
    """MUST NOT match: the listed host appears only in the path."""
    return actor_link_event(990_126, 'https://attacker.example.invalid/airdrop.example.invalid')


def actor_link_query_host() -> dict[str, Any]:
    """MUST NOT match: the listed host appears only in a query suffix without a slash."""
    return actor_link_event(990_127, 'https://attacker.example.invalid?url=airdrop.example.invalid')


FIXTURES: list[tuple[str, str]] = [
    (
        'must_match_pattern_post',
        'MUST match PostSpamPatternMatchedRule → PLANNED example-spam',
    ),
    (
        'french_post',
        'MUST fire FrenchPostRule (language detection active by default) → PLANNED example-french',
    ),
    (
        'hate_scorer_post',
        "reaches ClassifierScore('example-hate') → inert (no staged checkpoint)",
    ),
    (
        'shield_scorer_post',
        "reaches ClassifierScore('example-shield-intolerance') → inert (no configured base_url)",
    ),
    (
        'spam_title_starterpack',
        "reaches ClassifierScore('example-spam-title') → inert (no staged checkpoint)",
    ),
    (
        'no_match_post',
        'matches nothing',
    ),
    (
        'identity_impersonation',
        'fires ImpersonationHandleRule → PLANNED example-impersonation',
    ),
    (
        'follow_burst',
        'six follows from one DID; ExampleBulkFollowRule fires at window count 5 → PLANNED example-bulk-following + list effect',
    ),
    (
        'account_takedown',
        'evaluates the SIGNAL-ONLY AccountStatusSignalRule (no effects)',
    ),
    (
        'actor_link_exact_host',
        'MUST match ActorLinkHostMatchedRule (exact listed host) → PLANNED example-link-domain',
    ),
    (
        'actor_link_subdomain',
        'MUST match ActorLinkHostMatchedRule (listed subdomain) → PLANNED example-link-domain',
    ),
    (
        'actor_link_defanged',
        'MUST match ActorLinkHostMatchedRule (defanged listed host) → PLANNED example-link-domain',
    ),
    (
        'actor_link_prefix_lookalike',
        'MUST NOT match: notairdrop.example.invalid is not the listed airdrop.example.invalid',
    ),
    (
        'actor_link_suffix_lookalike',
        'MUST NOT match: airdrop.example.invalid.evil.invalid is not a listed host',
    ),
    (
        'actor_link_path_host',
        'MUST NOT match: the listed host appears only in the URL path',
    ),
    (
        'actor_link_query_host',
        'MUST NOT match: the listed host appears only in the URL query',
    ),
]


def build_fixtures() -> list[dict[str, Any]]:
    builders: dict[str, Any] = {
        'must_match_pattern_post': must_match_pattern_post,
        'french_post': french_post,
        'hate_scorer_post': hate_scorer_post,
        'shield_scorer_post': shield_scorer_post,
        'spam_title_starterpack': spam_title_starterpack,
        'no_match_post': no_match_post,
        'identity_impersonation': identity_impersonation,
        'follow_burst': follow_burst,
        'account_takedown': account_takedown,
        'actor_link_exact_host': actor_link_exact_host,
        'actor_link_subdomain': actor_link_subdomain,
        'actor_link_defanged': actor_link_defanged,
        'actor_link_prefix_lookalike': actor_link_prefix_lookalike,
        'actor_link_suffix_lookalike': actor_link_suffix_lookalike,
        'actor_link_path_host': actor_link_path_host,
        'actor_link_query_host': actor_link_query_host,
    }
    events: list[dict[str, Any]] = []
    for name, _expectation in FIXTURES:
        built = builders[name]()
        if isinstance(built, list):
            events.extend(built)
        else:
            events.append(built)
    return events


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        '--list', action='store_true', help='print the fixture summary instead of events'
    )
    args = parser.parse_args()

    if args.list:
        for name, expectation in FIXTURES:
            print(f'{name}: {expectation}')
        return 0

    for event in build_fixtures():
        print(json.dumps(event, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
