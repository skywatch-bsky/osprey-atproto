# pattern: Functional Core
"""Pure Ozone/AT-Protocol request payload builders shared by the sync and
async Ozone clients.

Extracted so both transports emit byte-identical payloads; a change to the
wire shape lands once here instead of drifting between ``OzoneClient`` and
``AsyncOzoneClient``.
"""

from datetime import datetime, timezone
from typing import Any


def ozone_subject(entity_id: str, cid: str | None) -> dict[str, str]:
    """Build the Ozone event subject for a DID or AT-URI entity.

    For AT-URI subjects, ``cid`` serializes as an empty string when not supplied.
    """
    subject: dict[str, str] = {}
    if entity_id.startswith('did:'):
        subject['$type'] = 'com.atproto.admin.defs#repoRef'
        subject['did'] = entity_id
    elif entity_id.startswith('at://'):
        subject['$type'] = 'com.atproto.repo.strongRef'
        subject['cid'] = cid or ''
        subject['uri'] = entity_id
    return subject


def label_event_payload(
    *,
    subject: dict[str, str],
    created_by: str,
    label: str,
    neg: bool,
    comment: str | None,
    expiration_in_hours: int | None,
    action_id: int,
) -> dict[str, Any]:
    """Build the tools.ozone.moderation.emitEvent payload for a label event."""
    return {
        'subject': subject,
        'createdBy': created_by,
        'subjectBlobCids': [],
        'event': {
            '$type': 'tools.ozone.moderation.defs#modEventLabel',
            'comment': comment or '',
            'createLabelVals': [label] if not neg else [],
            'negateLabelVals': [label] if neg else [],
            'durationInHours': expiration_in_hours or 0,
        },
        'modTool': {'name': 'osprey', 'meta': {'actionId': str(action_id)}},
    }


def tag_event_payload(
    *,
    subject: dict[str, str],
    created_by: str,
    tag: str,
    neg: bool,
    comment: str | None,
) -> dict[str, Any]:
    """Build the tools.ozone.moderation.emitEvent payload for a tag event."""
    return {
        'subject': subject,
        'createdBy': created_by,
        'subjectBlobCids': [],
        'event': {
            '$type': 'tools.ozone.moderation.defs#modEventTag',
            'comment': comment or '',
            'add': [tag] if not neg else [],
            'remove': [tag] if neg else [],
        },
    }


def listitem_record_payload(*, repo_did: str, subject_did: str, list_uri: str) -> dict[str, Any]:
    """Build the com.atproto.repo.createRecord payload for a list item.

    ``repo_did`` is the creating account (the labeler's DID); ``subject_did``
    is the DID being added to the list.
    """
    return {
        'repo': repo_did,
        'collection': 'app.bsky.graph.listitem',
        'validate': True,
        'record': {
            'subject': subject_did,
            'list': list_uri,
            'createdAt': datetime.now(timezone.utc).isoformat(),
        },
    }
