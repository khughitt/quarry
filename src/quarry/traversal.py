"""Build acquisition plans and expand held responses using a source-bound provider."""
from __future__ import annotations

import hashlib
import json
import sys
import tomllib
from datetime import date, datetime, timezone
from pathlib import Path
from types import ModuleType
from urllib.parse import urlsplit

from quarry.catalog import CATALOG_ROOT

__all__ = ["Adapter", "make_plan", "serve"]

_FIELDS = {"hek": {"event_types", "windows"}, "donki": {"catalogs", "windows"},
           "goes-xrs": {"observatory", "product", "start", "end"}, "silso": {"series", "formats"},
           "biostudies": {"facet.organism", "pageSize"}}


def _strings(values):
    if not isinstance(values, list) or not values or not all(isinstance(x, str) and x for x in values):
        raise ValueError("expected a nonempty list of names")
    if len(values) != len(set(values)):
        raise ValueError("duplicate selector")
    return sorted(values)


def _instant(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise ValueError("HEK windows require UTC offsets")
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _windows(values, resource):
    windows = []
    if not isinstance(values, list) or not values:
        raise ValueError("expected explicit windows")
    for window in values:
        if not isinstance(window, list) or len(window) != 2 or not all(isinstance(x, str) for x in window):
            raise ValueError("each window needs start and end")
        if resource == "hek":
            start, end = map(_instant, window)
            if datetime.fromisoformat(start) >= datetime.fromisoformat(end):
                raise ValueError("empty HEK window")
        else:
            start, end = (date.fromisoformat(x).isoformat() for x in window)
            if end < start:
                raise ValueError("reversed DONKI window")
        windows.append((start, end))
    if len(windows) != len(set(windows)):
        raise ValueError("duplicate window")
    return [list(pair) for pair in sorted(windows)]


class Adapter:
    def __init__(self, resource):
        if resource not in _FIELDS:
            raise ValueError(f"unsupported traversal resource {resource!r}")
        self.resource = resource
        self.name = resource + "-v1"
        stem = resource.replace("-", "_")
        self.module_path = Path(__file__).with_name("adapters") / (stem + ".py")
        self.catalog_path = CATALOG_ROOT / "resources" / (resource + ".toml")
        source, catalog = self._bytes()
        self.identity = self._digest(source, catalog)
        self.route = tomllib.loads(catalog.decode())["routes"][0]
        # Execute only the allowlisted local module, from exactly the bytes hashed
        # above. An imported module or cached pyc could predate a source edit.
        self.provider = ModuleType("quarry.adapters." + stem)
        exec(compile(source, str(self.module_path), "exec"), self.provider.__dict__)

    def _bytes(self):
        return self.module_path.read_bytes(), self.catalog_path.read_bytes()

    def _digest(self, source, catalog):
        digest = hashlib.sha256()
        for data in (self.name.encode(), source, catalog):
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
        return "sha256:" + digest.hexdigest()

    def current_identity(self):
        return self._digest(*self._bytes())

    def plan(self, raw):
        if not isinstance(raw, dict) or raw.keys() != _FIELDS[self.resource]:
            raise ValueError(f"{self.resource} expects {sorted(_FIELDS[self.resource])}")
        params = dict(raw)
        for field in ("series", "formats", "event_types"):
            if field in params:
                params[field] = _strings(params[field])
        if "windows" in params:
            params["windows"] = _windows(params["windows"], self.resource)
        if self.resource == "goes-xrs":
            sat = self.provider._resolve_satellite(params["observatory"])
            products = self.provider._resolve_products(params["product"])
            if not isinstance(sat, tuple) or not isinstance(products, tuple) or len(products) != 1:
                raise ValueError("select one GOES satellite and product")
            params.update(observatory=sat[2], product=products[0])
            for field in ("start", "end"):
                params[field] = date.fromisoformat(params[field]).isoformat()
            if params["end"] < params["start"]:
                raise ValueError("reversed GOES date range")
        if self.resource == "donki" and not isinstance(params["catalogs"], dict):
            raise ValueError("catalogs must map endpoint names to catalogs")
        seeds = self.provider.acquisition_seeds(self.route["url"], params)
        if not seeds:
            raise ValueError("a plan must select at least one seed")
        # Sorted compact JSON is RFC 8785 for these ASCII strings, integers,
        # arrays and objects.
        key = hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode("ascii")).hexdigest()
        return dict(title=f"{self.resource} acquisition", locator=f"instrument:quarry/{self.resource}/{key}",
                    resource=self.resource, native=[seed["url"] for seed in seeds], parameters=params,
                    seeds=seeds, traversal=self.name, traversal_identity=self.identity,
                    politeness={urlsplit(self.route["url"]).hostname: self.route["min_interval"]})

    def expand(self, plan, request, path):
        return self.provider.successors(plan, request, path)


def make_plan(resource, parameters):
    return Adapter(resource).plan(parameters)


def serve(inp=None, out=None):
    inp = sys.stdin if inp is None else inp
    out = sys.stdout if out is None else out
    def send(frame):
        print(json.dumps(frame, separators=(",", ":")), file=out, flush=True)

    plan = json.loads(inp.readline())["plan"]
    adapter = Adapter(plan["resource"])
    if plan["traversal"] != adapter.name:
        raise ValueError("traversal name does not match resource")
    if plan["traversal_identity"] != adapter.identity:
        send({"identity": adapter.identity})
        return
    if adapter.plan(plan["parameters"]) != plan:
        send({"identity": adapter.identity, "drift": "plan seeds or metadata differ"})
        return
    send({"identity": adapter.identity})
    for line in inp:
        frame = json.loads(line)
        if frame == {"sync": True}:
            send({"identity": adapter.current_identity(), "synced": True})
            continue
        items = frame["items"]
        if not isinstance(items, list) or not 1 <= len(items) <= 128:
            raise ValueError("expected 1 to 128 held responses")
        identity = adapter.current_identity()
        send({"identity": identity, "count": len(items)})
        if identity != adapter.identity:
            return
        for item in items:
            seq = item["seq"]
            try:
                children = adapter.expand(plan, item["request"], Path(item["path"]))
            except (ValueError, UnicodeError) as exc:
                send({"seq": seq, "error": str(exc)})
                continue
            for child in children:
                send({"seq": seq, "child": child})
            send({"seq": seq, "done": True})
