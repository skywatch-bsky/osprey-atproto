"""Ordered sink effects compared with a separately reduced eligibility trace."""

import asyncio
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

from hypothesis import example, given
from hypothesis import strategies as st
from output_sinks.async_ozone_label_sink import AsyncOzoneLabelSink
from output_sinks.ozone_label_sink import OzoneLabelSink
from pytest import MonkeyPatch
from udfs.atproto.label import AtprotoLabelEffect
from udfs.atproto.list import AtprotoListEffect
from udfs.atproto.tag import AtprotoTagEffect


@dataclass(frozen=True)
class EffectSpec:
    kind: str
    suppressed: bool = False
    dependent: bool | None = None
    fails: bool = False
    entity: str = 'did:plc:account'
    cid: str | None = None
    value: str = 'spam'
    neg: bool = False
    expiration_in_hours: int | None = None
    comment: str = ''
    list_uri: str = 'at://did:plc:owner/app.bsky.graph.list/list'


TOKEN = st.text(alphabet='abcdefghijklmnopqrstuvwxyz0123456789', min_size=1, max_size=12)
DID = TOKEN.map(lambda token: f'did:plc:{token}')
ENTITY = st.one_of(DID, TOKEN.map(lambda token: f'at://did:plc:author/app.bsky.feed.post/{token}'))
SPECS = st.lists(
    st.builds(
        EffectSpec,
        kind=st.sampled_from(('label', 'tag', 'list')),
        suppressed=st.booleans(),
        dependent=st.sampled_from((None, False, True)),
        fails=st.booleans(),
        entity=ENTITY,
        cid=st.one_of(st.none(), st.just(''), TOKEN.map(lambda token: f'cid-{token}')),
        value=TOKEN,
        neg=st.booleans(),
        expiration_in_hours=st.one_of(st.none(), st.integers(min_value=0, max_value=8760)),
        comment=st.text(max_size=40),
        list_uri=TOKEN.map(lambda token: f'at://did:plc:owner/app.bsky.graph.list/{token}'),
    ),
    max_size=20,
)


@given(specs=SPECS, available=st.booleans(), action_id=st.integers(min_value=0, max_value=2**63 - 1))
@example(specs=[], available=True, action_id=0)
@example(
    specs=[
        EffectSpec('label', fails=True),
        EffectSpec(
            'label',
            dependent=True,
            cid='cid-next',
            value='other',
            expiration_in_hours=24,
            comment='next',
        ),
        EffectSpec('tag', suppressed=True, dependent=True),
        EffectSpec('list', dependent=False),
    ],
    available=True,
    action_id=123,
)
@example(specs=[EffectSpec('label', neg=True)], available=True, action_id=321)
@example(specs=[EffectSpec('label')], available=False, action_id=456)
@example(specs=[EffectSpec('label', suppressed=True, dependent=True)], available=True, action_id=789)
@example(specs=[EffectSpec('tag', dependent=False)], available=True, action_id=12)
@example(
    specs=[
        EffectSpec(
            'tag',
            entity='at://did:plc:a/app.bsky.feed.post/one',
            cid='cid-one',
            value='review',
            neg=True,
        ),
        EffectSpec(
            'list',
            fails=True,
            entity='did:plc:member',
            list_uri='at://did:plc:owner/app.bsky.graph.list/one',
        ),
        EffectSpec('tag', value='follow-up', comment='after list failure'),
        EffectSpec('label', value='final', expiration_in_hours=0),
    ],
    available=True,
    action_id=42,
)
def test_sync_async_sinks_match_eligible_effect_trace(
    specs: list[EffectSpec],
    available: bool,
    action_id: int,
) -> None:
    effects = []
    expected = []
    failures = []
    for spec in specs:
        kwargs = dict(
            suppressed=spec.suppressed,
            dependent_rule=None if spec.dependent is None else SimpleNamespace(value=spec.dependent),
        )
        if spec.kind == 'label':
            effect = AtprotoLabelEffect(
                entity=spec.entity,
                cid=spec.cid,
                label=spec.value,
                neg=spec.neg,
                comment=spec.comment,
                expiration_in_hours=spec.expiration_in_hours,
                **kwargs,
            )
            payload = dict(
                action_id=action_id,
                entity_id=spec.entity,
                label=spec.value,
                neg=spec.neg,
                comment=spec.comment,
                expiration_in_hours=spec.expiration_in_hours,
                cid=spec.cid,
            )
        elif spec.kind == 'tag':
            effect = AtprotoTagEffect(
                entity=spec.entity,
                cid=spec.cid,
                tag=spec.value,
                neg=spec.neg,
                comment=spec.comment,
                **kwargs,
            )
            payload = dict(
                entity_id=spec.entity, tag=spec.value, neg=spec.neg, comment=spec.comment, cid=spec.cid
            )
        else:
            effect = AtprotoListEffect(did=spec.entity, list_uri=spec.list_uri, **kwargs)
            payload = dict(did=spec.entity, list_uri=spec.list_uri)
        effects.append(effect)
        if available and not spec.suppressed and spec.dependent is not False:
            expected.append((spec.kind, payload))
            failures.append(spec.fails)
            if spec.kind == 'label' and not spec.fails:
                expected.append(
                    (
                        'delete' if spec.neg else 'write',
                        dict(
                            entity=spec.entity,
                            cid=spec.cid,
                            label=spec.value,
                            comment=spec.comment,
                            expiration_in_hours=spec.expiration_in_hours,
                            suppressed=spec.suppressed,
                            dependent=spec.dependent,
                        ),
                    )
                )
    result = SimpleNamespace(
        action=SimpleNamespace(action_id=action_id),
        effects={index: [effect] for index, effect in enumerate(effects)},
    )

    async def check() -> None:
        for sink_type, asynchronous in ((OzoneLabelSink, False), (AsyncOzoneLabelSink, True)):
            sink = sink_type.__new__(sink_type)
            trace = []
            failure_schedule = iter(failures)

            def record(kind: str, **kwargs: Any) -> None:
                trace.append((kind, kwargs))
                if next(failure_schedule, False):
                    raise RuntimeError('recorded emit failure')

            client = SimpleNamespace()
            for method, kind in (
                ('add_or_remove_label', 'label'),
                ('add_or_remove_tag', 'tag'),
                ('add_did_to_list', 'list'),
            ):

                def emit(_kind: str = kind, **kwargs: Any) -> None:
                    return record(_kind, **kwargs)

                setattr(client, method, AsyncMock(side_effect=emit) if asynchronous else emit)
            sink._client = client if available else None

            def mutate(effect: AtprotoLabelEffect, kind: str) -> None:
                trace.append(
                    (
                        kind,
                        dict(
                            entity=effect.entity,
                            cid=effect.cid,
                            label=effect.label,
                            comment=effect.comment,
                            expiration_in_hours=effect.expiration_in_hours,
                            suppressed=effect.suppressed,
                            dependent=None
                            if effect.dependent_rule is None
                            else effect.dependent_rule.value,
                        ),
                    )
                )

            def write(effect: AtprotoLabelEffect) -> None:
                mutate(effect, 'delete' if effect.neg and not asynchronous else 'write')

            def delete(effect: AtprotoLabelEffect) -> None:
                mutate(effect, 'delete')

            sink._write_through_label = AsyncMock(side_effect=write) if asynchronous else write
            sink._delete_through_label = AsyncMock(side_effect=delete) if asynchronous else delete
            assert sink.will_do_work(result) == bool(effects)
            if asynchronous:
                await sink.push(result)
                await sink.stop()
            else:
                sink.push(result)
            assert trace == expected

    with MonkeyPatch.context() as patch:
        patch.setattr('output_sinks.ozone_label_sink.logger', MagicMock())
        patch.setattr('output_sinks.async_ozone_label_sink.logger', MagicMock())
        asyncio.run(check())
