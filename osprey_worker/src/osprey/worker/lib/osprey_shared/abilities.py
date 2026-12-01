from typing import Any, List, Mapping

import requests
from osprey.worker.lib.utils.flask_signing import Signer
from pydantic.main import BaseModel


class CreateTemporaryAbilityTokenRequest(BaseModel):
    abilities: List[Mapping[str, Any]]


class BulkCreateTemporaryAbilityTokenRequest(BaseModel):
    create_temporary_ability_token_requests: List[CreateTemporaryAbilityTokenRequest]
    creation_origin: str


class BulkCreateTemporaryAbilityTokenResponse(BaseModel):
    ability_tokens: List[str]


def bulk_create_temporary_ability_token(
    endpoint: str, signer: Signer, creation_origin: str, abilities_list: List[List[Mapping[str, Any]]]
) -> BulkCreateTemporaryAbilityTokenResponse:
    request = BulkCreateTemporaryAbilityTokenRequest(
        creation_origin=creation_origin,
        create_temporary_ability_token_requests=[
            CreateTemporaryAbilityTokenRequest(abilities=abilities) for abilities in abilities_list
        ],
    )
    url = f'{endpoint}ability_tokens/bulk_create'
    payload = request.json().encode()
    headers = signer.sign(payload)
    headers['content-type'] = 'application/json'
    raw_resp = requests.post(url, headers=headers, timeout=2, data=payload)
    raw_resp.raise_for_status()
    return BulkCreateTemporaryAbilityTokenResponse.parse_obj(raw_resp.json())


def create_temporary_ability_token(
    endpoint: str, signer: Signer, creation_origin: str, abilities: List[Mapping[str, Any]]
) -> str:
    request = BulkCreateTemporaryAbilityTokenRequest(
        creation_origin=creation_origin,
        create_temporary_ability_token_requests=[CreateTemporaryAbilityTokenRequest(abilities=abilities)],
    )
    url = f'{endpoint}ability_tokens/bulk_create'
    payload = request.json().encode()
    headers = signer.sign(payload)
    headers['content-type'] = 'application/json'
    raw_resp = requests.post(url, headers=headers, timeout=2, data=payload)
    raw_resp.raise_for_status()
    return BulkCreateTemporaryAbilityTokenResponse.parse_obj(raw_resp.json()).ability_tokens[0]
