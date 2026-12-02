"""Record live exchanges for one resource: `just record <resource>`. A deliberate act of a
person or agent, never part of a test run."""
from __future__ import annotations

import importlib
import os
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from quarry import catalog as catalog_mod
from quarry.adapters import base
from quarry.http import Client
from quarry.testing import RecordingTransport, secret_params

__all__ = ["FIXTURES_ROOT", "REPO", "main"]

FIXTURES_ROOT = REPO / "tests" / "fixtures"


def main(resource_id: str, scenario_names: tuple[str, ...] = ()) -> None:
    cat = catalog_mod.load()
    resource = cat.resources[resource_id]
    scenarios = importlib.import_module(f"tests.recordings.{resource_id.replace('-', '_')}").SCENARIOS
    selected = dict.fromkeys(scenario_names or scenarios)
    for name in selected:
        if name not in scenarios:
            raise SystemExit(f"{resource_id}: unknown scenario {name!r}")
    out = FIXTURES_ROOT / resource_id
    out.mkdir(parents=True, exist_ok=True)
    values = [os.environ[r.key_env] for r in resource.routes if r.key_env and os.environ.get(r.key_env)]
    recorder = RecordingTransport(secret_params(cat), values)
    adapter = base.make(resource)
    with Client(transport=recorder) as client:          # one client: one throttle across scenarios
        for name in selected:
            scenarios[name](adapter, client)
            taken = recorder.take()
            RecordingTransport.save(taken, out / f"{name}.json")
            print(f"recorded {resource_id}/{name}: {len(taken)} exchanges", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1], tuple(sys.argv[2:]))
