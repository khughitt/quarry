"""Commands for building plans and expanding locally held responses."""
import json
from pathlib import Path

import click

from quarry import traversal
from quarry.commands._state import reports_errors
from quarry.errors import QuarryError
from quarry.output import CONTEXT, emit, output_options

__all__ = ["plan_command", "successors_command"]


@click.command("plan", context_settings=CONTEXT)
@output_options
@click.argument("resource")
@click.option("--parameters", type=click.Path(exists=True, dir_okay=False, path_type=Path), required=True)
@click.pass_context
@reports_errors
def plan_command(ctx, resource, parameters):
    """Describe a provider traversal and its seed requests."""
    try:
        plan = traversal.make_plan(resource, json.loads(parameters.read_bytes()))
    except (ValueError, KeyError, TypeError, AttributeError, OSError) as exc:
        raise QuarryError("invalid_plan", str(exc)) from exc
    emit(ctx, plan, json.dumps(plan, indent=2))


@click.command("successors", context_settings=CONTEXT)
@reports_errors
def successors_command():
    """Expand held responses into ordered successor requests."""
    try:
        traversal.serve()
    except (ValueError, KeyError, TypeError, OSError) as exc:
        raise QuarryError("invalid_traversal", str(exc)) from exc
