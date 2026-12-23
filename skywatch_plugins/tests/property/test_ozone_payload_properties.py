"""Wire-level parity with expected fields independent of the shared builders."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from hypothesis import example, given
from hypothesis import strategies as st
from pytest import MonkeyPatch
from services.ozone_client import AsyncOzoneClient, OzoneClient
from services.ozone_payloads import label_event_payload, ozone_subject, tag_event_payload


@given(
    record=st.booleans(),
    cid=st.one_of(st.none(), st.text(max_size=20)),
    value=st.text(max_size=30),
    neg=st.booleans(),
    comment=st.one_of(st.none(), st.text(max_size=40)),
    duration=st.one_of(st.none(), st.integers(0, 100000)),
    action=st.integers(),
)
@example(record=True, cid=None, value='', neg=True, comment='', duration=0, action=0)
@example(record=False, cid='', value='spam', neg=False, comment=None, duration=None, action=-1)
def test_builders_and_clients_preserve_wire_semantics(
    record: bool,
    cid: str | None,
    value: str,
    neg: bool,
    comment: str | None,
    duration: int | None,
    action: int,
) -> None:
    entity = 'at://did:plc:a/app.bsky.feed.post/x' if record else 'did:plc:a'
    subject = (
        {'$type': 'com.atproto.repo.strongRef', 'uri': entity, 'cid': cid or ''}
        if record
        else {'$type': 'com.atproto.admin.defs#repoRef', 'did': entity}
    )
    assert ozone_subject(entity, cid) == subject
    common = {'subject': subject, 'createdBy': 'did:plc:moderator', 'subjectBlobCids': []}
    label = {
        **common,
        'event': {
            '$type': 'tools.ozone.moderation.defs#modEventLabel',
            'comment': comment or '',
            'createLabelVals': [] if neg else [value],
            'negateLabelVals': [value] if neg else [],
            'durationInHours': duration or 0,
        },
        'modTool': {'name': 'osprey', 'meta': {'actionId': str(action)}},
    }
    tag = {
        **common,
        'event': {
            '$type': 'tools.ozone.moderation.defs#modEventTag',
            'comment': comment or '',
            'add': [] if neg else [value],
            'remove': [value] if neg else [],
        },
    }
    assert (
        label_event_payload(
            subject=subject,
            created_by='did:plc:moderator',
            label=value,
            neg=neg,
            comment=comment,
            expiration_in_hours=duration,
            action_id=action,
        )
        == label
    )
    assert (
        tag_event_payload(
            subject=subject, created_by='did:plc:moderator', tag=value, neg=neg, comment=comment
        )
        == tag
    )

    async def check() -> None:
        with MonkeyPatch.context() as patch:
            sync = OzoneClient.__new__(OzoneClient)
            asynchronous = AsyncOzoneClient.__new__(AsyncOzoneClient)
            sync._pds_url = asynchronous._pds_url = 'https://ozone.invalid'
            sync._session = SimpleNamespace(
                get_did=lambda: 'did:plc:moderator',
                get_headers_with_moderation=lambda: {'authorization': 'test'},
            )
            asynchronous._session = SimpleNamespace(
                get_did=lambda: 'did:plc:moderator',
                get_headers_with_moderation=AsyncMock(return_value={'authorization': 'test'}),
            )
            sync_post = MagicMock(return_value=SimpleNamespace(raise_for_status=lambda: None))
            async_post = AsyncMock(return_value=SimpleNamespace(raise_for_status=lambda: None))
            patch.setattr('services.ozone_client.requests.post', sync_post)
            patch.setattr(
                'services.ozone_client.get_shared_session',
                AsyncMock(return_value=SimpleNamespace(post=async_post)),
            )
            kwargs = dict(entity_id=entity, neg=neg, comment=comment, cid=cid)
            sync.add_or_remove_label(
                **kwargs, action_id=action, label=value, expiration_in_hours=duration
            )
            await asynchronous.add_or_remove_label(
                **kwargs, action_id=action, label=value, expiration_in_hours=duration
            )
            sync.add_or_remove_tag(**kwargs, tag=value)
            await asynchronous.add_or_remove_tag(**kwargs, tag=value)
            for calls in (sync_post.call_args_list, async_post.call_args_list):
                assert [call.kwargs['json'] for call in calls] == [label, tag]
                assert all(
                    call.args == ('https://ozone.invalid/xrpc/tools.ozone.moderation.emitEvent',)
                    for call in calls
                )
                assert all(call.kwargs['headers'] == {'authorization': 'test'} for call in calls)

    asyncio.run(check())
