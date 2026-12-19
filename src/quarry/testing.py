"""Recorded exchanges for tests. A request key of method, URL, sorted query and
body, with credential parameters left out; a replaying transport that answers each recording
once, in recorded order, and refuses any request it has none left for; and a recording
transport that scrubs credentials before saving."""
from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable, Mapping, Sequence
from pathlib import Path
from urllib.parse import parse_qsl

import httpx

from quarry import catalog as catalog_mod
from quarry.catalog import Catalog
from quarry.http import REDACTED, Client, Throttle, _scrub, _with_key_param

__all__ = [
    "KEPT_HEADERS",
    "RecordingTransport",
    "ReplayTransport",
    "VirtualClock",
    "exchange",
    "exchange_key",
    "replay_client",
    "secret_params",
]

KEPT_HEADERS = ("content-type", "retry-after", "location", "last-modified", "x-cursor")


def _catalog_credentials() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    cat = catalog_mod.load()
    routes = [r for res in cat.resources.values() for r in res.routes]
    params = frozenset(p for r in routes if (p := getattr(r, "key_param", None)))
    envs = frozenset(e for r in routes if (e := getattr(r, "key_env", None)))
    headers = frozenset(h.lower() for r in routes if (h := getattr(r, "key_header", None)))
    return params, envs, headers


def _scrub_value(value, secret_values: Sequence[str]):
    if isinstance(value, dict):
        return {_scrub(k, secret_values): _scrub_value(v, secret_values) for k, v in value.items()}
    if isinstance(value, list):
        return [_scrub_value(v, secret_values) for v in value]
    return _scrub(value, secret_values) if isinstance(value, str) else value


def _scrub_body(text: str, secret_values: Sequence[str]) -> str:
    try:
        json.loads(text)
    except ValueError:
        return _scrub(text, secret_values)

    def scrub_token(match):
        value = json.loads(match[0]) if match[0].startswith('"') else match[0]
        scrubbed = _scrub(value, secret_values)
        return json.dumps(scrubbed) if scrubbed != value else match[0]

    # Decode tokens, preserving whitespace and untouched escapes for exact replay.
    return re.sub(r'"(?:[^"\\]|\\.)*"|[^{}\[\],:\s]+', scrub_token, text)


class VirtualClock:
    """A clock that advances when slept on, without sleeping: replays wait for nothing."""

    def __init__(self):
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, seconds: float) -> None:
        self.t += seconds


def replay_client(transport: httpx.BaseTransport) -> Client:
    """A client for tests: its own throttle on a virtual clock, never the process throttle."""
    return Client(transport=transport, throttle=Throttle(VirtualClock()))


def secret_params(catalog: Catalog) -> frozenset[str]:
    return frozenset(r.key_param for res in catalog.resources.values() for r in res.routes if r.key_param)


def exchange_key(request: httpx.Request, secrets: frozenset[str]) -> dict:
    url = request.url
    query = sorted([k, v] for k, v in url.params.multi_items() if k not in secrets)
    body = request.content.decode("utf-8") if request.content else None
    path = url.raw_path.split(b"?", 1)[0].decode("ascii")
    # shortcut: catalog routes use default ports; include the port when one needs otherwise.
    key = {"method": request.method, "url": f"{url.scheme}://{url.host}{path}", "query": query, "body": body}
    soap_action = request.headers.get("soapaction")
    if soap_action is not None:
        key["soap_action"] = soap_action
    cursor = request.headers.get("x-cursor")
    if cursor is not None:
        key["x_cursor"] = cursor
    return key


def exchange(method: str, url: str, params: dict | None = None, *, status: int = 200, body: str = "",
             content_type: str = "application/json", headers: dict | None = None,
             request_headers: Mapping[str, str] | None = None, request_content: bytes | None = None,
             json_body: object = None, form: dict | None = None) -> dict:
    """A hand-made exchange, keyed exactly as a live request with these arguments would be.
    `body` is the response body; `request_content`, `json_body` and `form` are the request's."""
    if sum(item is not None for item in (request_content, json_body, form)) > 1:
        raise ValueError("pass at most one of request_content, json_body and form")
    request = httpx.Request(method, url, params=params, headers=request_headers,
                            content=request_content, json=json_body, data=form)
    return {"request": exchange_key(request, frozenset()),
            "response": {"status": status, "headers": {"content-type": content_type, **(headers or {})}, "body": body}}


class ReplayTransport(httpx.BaseTransport):
    def __init__(self, exchanges: list[dict], secrets: frozenset[str] = frozenset()):
        self.pending = list(exchanges)
        self.secrets = secrets

    @classmethod
    def from_files(cls, paths: Iterable[Path], secrets: frozenset[str] = frozenset()) -> ReplayTransport:
        return cls([e for p in paths for e in json.loads(Path(p).read_text())], secrets)

    def _diagnostic_key(self, request: httpx.Request, key: dict) -> dict:
        catalog_params, catalog_envs, catalog_headers = _catalog_credentials()
        redact_params = self.secrets | catalog_params
        secret_values: list[str] = []
        for name, value in request.url.params.multi_items():
            if name in redact_params and value:
                secret_values.append(value)
        for env_name in catalog_envs:
            value = os.environ.get(env_name)
            if value:
                secret_values.append(value)
        for header_name, value in request.headers.multi_items():
            if header_name.lower() in catalog_headers and value:
                secret_values.append(value)
                if value.lower().startswith("bearer "):
                    token = value[7:].strip()
                    if token:
                        secret_values.append(token)
        body = key["body"]
        if body is not None:
            content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if content_type == "application/x-www-form-urlencoded":
                for name, value in parse_qsl(body, keep_blank_values=True):
                    if name in redact_params and value:
                        secret_values.append(value)
        shown = {
            **key,
            "query": [
                [name, REDACTED] if name in redact_params else [name, value]
                for name, value in key["query"]
            ],
        }
        if secret_values:
            shown = {
                k: (_scrub_body(v, secret_values) if k == "body" and v is not None else _scrub_value(v, secret_values))
                for k, v in shown.items()
            }
        return shown

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        key = exchange_key(request, self.secrets)
        for index, ex in enumerate(self.pending):
            if ex["request"] == key:
                del self.pending[index]
                r = ex["response"]
                return httpx.Response(r["status"], headers=r["headers"], content=r["body"].encode("utf-8"), request=request)
        raise LookupError(f"no recorded exchange left for {json.dumps(self._diagnostic_key(request, key))}")


class RecordingTransport(httpx.BaseTransport):
    def __init__(self, secrets: frozenset[str], secret_values: Iterable[str], inner: httpx.BaseTransport | None = None):
        self.secrets = secrets
        self.secret_values = [v for v in secret_values if v]
        self.inner = inner or httpx.HTTPTransport()
        self.exchanges: list[dict] = []

    def _scrub(self, text: str) -> str:
        """Replace each credential in every spelling a response can echo it in: as is, and
        percent- or form-encoded (a key with `+` or `/` comes back as `%2B` or `%2F`)."""
        return _scrub(text, self.secret_values)

    def _scrub_request(self, value):
        return _scrub_value(value, self.secret_values)

    def _scrub_body(self, text: str) -> str:
        return _scrub_body(text, self.secret_values)

    def _scrub_url(self, text: str) -> str:
        url = httpx.URL(text)
        for name in self.secrets & set(url.params):
            url = _with_key_param(url, name, REDACTED)
        return self._scrub(str(url))

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        response = self.inner.handle_request(request)
        content = response.read()
        recorded_request = self._scrub_request(exchange_key(request, self.secrets))
        if request.content:
            recorded_request["body"] = self._scrub_body(request.content.decode("utf-8"))
        recorded_body = self._scrub_body(content.decode(errors="replace"))
        recorded_headers = {h: (self._scrub_url if h == "location" else self._scrub)(response.headers[h])
                            for h in KEPT_HEADERS if h in response.headers}
        raw_length = response.headers.get("content-length")
        if raw_length is not None:
            stripped = raw_length.strip()
            if request.method == "HEAD":
                recorded_headers["content-length"] = self._scrub(stripped)
            elif stripped.isdigit() and int(stripped) == len(recorded_body.encode("utf-8")):
                recorded_headers["content-length"] = stripped
        self.exchanges.append({
            "request": recorded_request,
            "response": {"status": response.status_code, "headers": recorded_headers, "body": recorded_body},
        })
        # `content` is already decoded; keeping content-encoding would make the client decode it again.
        # For HEAD preserve Content-Length as the remote representation length; for body-bearing responses
        # keep it only when it agrees with the decoded bytes.
        drop = {"content-encoding"}
        if request.method != "HEAD" and not (
            raw_length is not None and raw_length.strip().isdigit() and int(raw_length.strip()) == len(content)
        ):
            drop.add("content-length")
        headers = [(k, v) for k, v in response.headers.multi_items() if k.lower() not in drop]
        return httpx.Response(response.status_code, headers=headers, content=content, request=request)

    def close(self) -> None:
        self.inner.close()

    def take(self) -> list[dict]:
        """The exchanges recorded since the last take, for one scenario's file."""
        taken, self.exchanges = self.exchanges, []
        return taken

    @staticmethod
    def save(exchanges: list[dict], path: Path) -> None:
        path.write_text(json.dumps(exchanges, indent=1, sort_keys=True) + "\n")
