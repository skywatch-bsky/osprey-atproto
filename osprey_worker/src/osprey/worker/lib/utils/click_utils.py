from enum import Enum
from typing import TypeVar

import click
from click import Context, Parameter

T = TypeVar('T', bound=Enum)


class EnumChoice[T: Enum](click.Choice):
    """For use with `@click.option(...)` in order to support for choosing a single value of an `Enum`.

    Example usage:
    ```
    class MyChoice(Enum):
        OPT_A = auto()
        OPT_B = auto()

    @click.option('--choice', type=EnumChoice(MyChoice), default=MyChoice.OPT_B)
    def func(choice):
        click.echo(f"Your choice was: {choice}")
    ```
    """

    choice_map: dict[str, T]
    enum: type[T]

    def __init__(self, enum: type[T]):
        self.choice_map = {_to_kebab_case(variant.name): variant for variant in enum}
        self.enum = enum
        super().__init__(choices=list(self.choice_map.keys()))

    def convert(self, value: str | T, param: Parameter | None, ctx: Context | None) -> T | None:
        if isinstance(value, self.enum):
            return value

        assert isinstance(value, str)
        try:
            return self.choice_map[_to_kebab_case(value)]
        except KeyError:
            self.fail(
                'invalid choice: {}. (choose from {})'.format(value, ', '.join(self.choices)), param, ctx
            )

        return None


def _to_kebab_case(value: str) -> str:
    return value.lower().replace('_', '-')
