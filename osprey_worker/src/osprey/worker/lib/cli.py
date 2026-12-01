import sys
from pathlib import Path

import click
from osprey.engine.ast.sources import Sources
from osprey.worker.lib.osprey_logging import configure_logging
from osprey.worker.lib.sources_publisher import validate_and_push

configure_logging()


@click.group()
def cli():
    pass


@cli.command()
@click.argument('rules_path', type=click.Path(dir_okay=True, file_okay=False, exists=True))
@click.option('--dry-run/--no-dry-run', is_flag=True, help='Validate rules without pushing.')
@click.option('--suppress-warnings', is_flag=True, help='Skip printing any warnings from validation.')
def push_rules(rules_path: str, dry_run: bool, suppress_warnings: bool) -> None:
    sources_path = Path(rules_path)
    if not validate_and_push(Sources.from_path(sources_path), dry_run, suppress_warnings):
        sys.exit(1)
