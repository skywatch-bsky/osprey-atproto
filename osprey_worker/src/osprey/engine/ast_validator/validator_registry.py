from typing import TYPE_CHECKING, ClassVar

if TYPE_CHECKING:
    from collections.abc import Iterator

    from .base_validator import BaseValidator


class ValidatorRegistry:
    """Holds all the registered validators."""

    _instance: ClassVar[ValidatorRegistry | None] = None

    @classmethod
    def get_instance(cls) -> ValidatorRegistry:
        """Gets the singleton instance of the validator registry.

        This is generally the one you'd want to use when executing osprey AST validation, however, for the purpose of
        tests, you can create your own validator registry, to only run a subset of validations."""
        if cls._instance is None:
            cls._instance = ValidatorRegistry()

        return cls._instance

    @classmethod
    def register_to_instance(cls, validator_class: type[BaseValidator]) -> type[BaseValidator]:
        """Register a validator to the global validator registry."""
        return cls.get_instance().register(validator_class)

    @classmethod
    def instance_with_additional_validators(
        cls, *additional_validators: type[BaseValidator]
    ) -> ValidatorRegistry:
        instance_clone = ValidatorRegistry()
        instance_clone._validators = cls.get_instance()._validators.copy()
        instance_clone._validators.update(additional_validators)

        return instance_clone

    def __init__(self) -> None:
        self._validators: set[type[BaseValidator]] = set()

    def get_validators(self) -> Iterator[type[BaseValidator]]:
        """Return the registered validators."""
        return iter(self._validators)

    def register(self, validator_class: type[BaseValidator]) -> type[BaseValidator]:
        """Registers a given validator."""
        self._validators.add(validator_class)
        return validator_class

    def is_registered(self, validator_class: type[BaseValidator]) -> bool:
        """Checks to see if the given validator class was registered."""
        return validator_class in self._validators

    @classmethod
    def from_validator_classes(cls, validator_classes: set[type[BaseValidator]]) -> ValidatorRegistry:
        """Convenience method to construct a validator registry from a list of validator classes."""
        validator_registry = cls()
        for validator_class in validator_classes:
            validator_registry.register(validator_class)

        return validator_registry
