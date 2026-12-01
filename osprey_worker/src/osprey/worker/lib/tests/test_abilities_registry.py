import json
from pathlib import Path
from typing import Any, Set
from unittest.mock import Mock

import pytest
from osprey.worker.lib.abilities import Ability, _ability_registry
from osprey.worker.lib.acls.acls import ACL_ABILITY_GROUPS_DIR, ACL_DEFINITIONS_DIR
from osprey.worker.lib.osprey_shared import abilities as osprey_shared_abilities


def _ability_names_from_acl_jsons() -> Set[str]:
    names: Set[str] = set()
    for directory in (ACL_DEFINITIONS_DIR, ACL_ABILITY_GROUPS_DIR):
        for path in Path(directory).iterdir():
            if path.is_file() and path.suffix == '.json':
                with open(path) as acl_file:
                    payload: dict[str, Any] = json.load(acl_file)
                names.update(entry['name'] for entry in payload.get('acl', []))
    return names


def test_acl_json_ability_names_resolve() -> None:
    names = _ability_names_from_acl_jsons()
    assert names, 'expected the ACL JSON definitions to reference at least one ability name'
    for name in names:
        ability = Ability.validate({'name': name, 'allow_all': True})
        assert ability.name == name
        assert _ability_registry.get_ability_model(name).class_name == name


@pytest.mark.parametrize('bulk', [False, True])
def test_osprey_shared_forwards_registered_abilities(monkeypatch: pytest.MonkeyPatch, bulk: bool) -> None:
    abilities = [{'name': name, 'allow_all': True} for name in sorted(_ability_names_from_acl_jsons())]
    assert abilities
    signer = Mock()
    signer.sign.return_value = {'signature': 'test-signature'}
    response = Mock()
    response.json.return_value = {'ability_tokens': ['test-token']}
    post = Mock(return_value=response)
    monkeypatch.setattr(osprey_shared_abilities.requests, 'post', post)

    if bulk:
        result = osprey_shared_abilities.bulk_create_temporary_ability_token(
            'https://example.test/', signer, 'registry-test', [abilities]
        )
        assert result.ability_tokens == ['test-token']
    else:
        assert (
            osprey_shared_abilities.create_temporary_ability_token(
                'https://example.test/', signer, 'registry-test', abilities
            )
            == 'test-token'
        )

    post.assert_called_once()
    args, kwargs = post.call_args
    assert args == ('https://example.test/ability_tokens/bulk_create',)
    payload = json.loads(kwargs['data'])
    assert payload == {
        'creation_origin': 'registry-test',
        'create_temporary_ability_token_requests': [{'abilities': abilities}],
    }
    for ability in payload['create_temporary_ability_token_requests'][0]['abilities']:
        assert Ability.validate(ability).name == ability['name']
    signer.sign.assert_called_once_with(kwargs['data'])
    assert kwargs['headers'] == {'signature': 'test-signature', 'content-type': 'application/json'}
    assert kwargs['timeout'] == 2
    response.raise_for_status.assert_called_once_with()
