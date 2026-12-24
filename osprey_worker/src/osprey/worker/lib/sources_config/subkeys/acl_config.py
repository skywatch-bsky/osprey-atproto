from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from typing import Any

from osprey.worker.lib.abilities import Ability
from osprey.worker.lib.acls.acls import ACL, DEV_ACL_ASSIGNMENTS_FILE
from osprey.worker.lib.instruments import metrics
from osprey.worker.lib.singletons import CONFIG
from osprey.worker.lib.sources_config import register_config_subkey
from osprey.worker.lib.storage.temporary_ability_token import TemporaryAbilityToken
from pydantic import BaseModel, validator

OKTA_GROUP_PREFIX = 'App-Osprey-'


class UsersConfig(BaseModel):
    roles: list[str] = []
    abilities: list[Ability[Any, Any]] = []


@register_config_subkey('acl')
class AclConfig(BaseModel):
    """
    hold the `acl` config

    Validates that the config is valid on being loaded
    """

    roles: Mapping[str, list[Ability[Any, Any]]] = {}
    users: Mapping[str, UsersConfig] = {}

    @validator('users', pre=False)
    def validate_user_roles(
        cls, users: Mapping[str, UsersConfig], values: Mapping[str, Any]
    ) -> Mapping[str, UsersConfig]:
        roles = values.get('roles')
        if roles is None:
            raise ValueError('`acl.roles` subkey failed to parse')
        registered_roles = set(roles.keys())
        for user in users.values():
            for role in user.roles:
                if role not in registered_roles:
                    raise ValueError(f'`{role}` is not defined in the `roles` acl config')
        return users

    def get_abilities_for_unregistered_user(self, user_email: str) -> list[Ability[BaseModel, Any]]:
        user_abilities = TemporaryAbilityToken.get_abilities(user_email)
        if user_abilities:
            metrics.increment('osprey.get_abilities_for_unregistered_user', tags=['success:true'])
            return user_abilities

        metrics.increment('osprey.get_abilities_for_unregistered_user', tags=['success:false'])
        return []

    def get_abilities_for_dev_user(self, user_email: str) -> list[Ability[BaseModel, Any]]:
        try:
            with open(DEV_ACL_ASSIGNMENTS_FILE) as acl_assignments_file:
                acl_assignments = json.load(acl_assignments_file)
                acl_user = acl_assignments.get(user_email, [])
                if acl_user:
                    return [
                        ability for user_role in acl_user['roles'] for ability in ACL.get_one(user_role)
                    ]

                return []
        except FileNotFoundError:
            # otherwise, enforce super user by default if file not found
            return [ability for ability in ACL.get_one('SUPER_USER')]

    def get_abilities_for_user(self, user_email: str) -> list[Ability[BaseModel, Any]]:
        if CONFIG.instance().debug:
            return self.get_abilities_for_dev_user(user_email)

        acl_user = self.users.get(user_email)
        if acl_user is None:
            return self.get_abilities_for_unregistered_user(user_email)

        return [
            ability for user_role in acl_user.roles for ability in self.roles[user_role]
        ] + acl_user.abilities

    def _get_role_name_from_okta_group(self, okta_role: str) -> str:
        _trim = len(OKTA_GROUP_PREFIX)
        okta_role_parts: list[str] = []

        okta_role_parts = [role_part.upper() for role_part in okta_role[_trim:].split('-')]

        role_name = '_'.join(okta_role_parts)

        return role_name

    def get_abilities_for_okta_groups(self, okta_roles: Iterable[str]) -> list[Ability[BaseModel, Any]]:
        okta_roles = (
            self._get_role_name_from_okta_group(role)
            for role in okta_roles
            if (
                # note that individual abilities are not granted from okta yet
                role.startswith(OKTA_GROUP_PREFIX)
                and self._get_role_name_from_okta_group(role) in ACL.get_roles()
            )
        )
        return [ability for role in okta_roles for ability in ACL.get_one(role)]
