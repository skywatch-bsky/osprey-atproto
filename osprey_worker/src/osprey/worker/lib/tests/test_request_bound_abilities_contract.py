"""Pins the attribute contract between the worker-local request models and the
request-bound abilities that read them.

The abilities must keep reading exactly these fields — a drift on either side
would surface as a request-time AttributeError or silently wrong authorization.
"""

from osprey.engine.language_types.entities import EntityT
from osprey.worker.lib.abilities import (
    Ability,
    CanMutateEntities,
    CanMutateLabels,
    CanViewEventsByEntity,
    CanViewLabelsForEntity,
    EntityLabelMutation,
    EventQueryBase,
    GetLabelsForEntityRequest,
    ManualEntityLabelMutationRequest,
)
from osprey.worker.lib.osprey_shared.labels import LabelStatus


def test_get_labels_request_model_satisfies_ability() -> None:
    ability = Ability.validate({'name': 'CAN_VIEW_LABELS_FOR_ENTITY', 'allow_all': True})
    assert isinstance(ability, CanViewLabelsForEntity)
    request = GetLabelsForEntityRequest(entity=EntityT(id='did:plc:abc', type='did'))
    assert ability._request_is_allowed(request) is True


def test_manual_mutation_request_model_satisfies_abilities() -> None:
    request = ManualEntityLabelMutationRequest(
        entity=EntityT(id='did:plc:abc', type='did'),
        mutations=[
            EntityLabelMutation(
                label_name='spam',
                status=LabelStatus.MANUALLY_ADDED,
                reason='contract test',
                expires_at=None,
            )
        ],
    )
    mutate_entities = Ability.validate({'name': 'CAN_MUTATE_ENTITIES', 'allow_all': True})
    assert isinstance(mutate_entities, CanMutateEntities)
    assert mutate_entities._request_is_allowed(request) is True

    mutate_labels = Ability.validate({'name': 'CAN_MUTATE_LABELS', 'allow_all': True})
    assert isinstance(mutate_labels, CanMutateLabels)
    assert mutate_labels._request_is_allowed(request) is True


def test_event_query_model_satisfies_entity_ability() -> None:
    ability = Ability.validate({'name': 'CAN_VIEW_EVENTS_BY_ENTITY', 'allow_all': True})
    assert isinstance(ability, CanViewEventsByEntity)
    assert (
        ability._request_is_allowed(EventQueryBase(entity=EntityT(id='did:plc:abc', type='did'))) is True
    )
    assert ability._request_is_allowed(EventQueryBase()) is False
