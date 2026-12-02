"""DOI registry lookup through the CLI and the shared HTTP client."""
import json
from pathlib import Path

import httpx
import pytest
from click.testing import CliRunner

from quarry import catalog as catalog_mod, context
from quarry.adapters import base
from quarry.cli import main
from quarry.testing import ReplayTransport, replay_client
from tests.recordings import doi as controls

MEDIA = "application/vnd.citationstyles.csl+json"
DOI = "10.1000/Ab/c?d#e"
RESOLVER = "https://doi.org/10.1000/Ab%2Fc%3Fd%23e"
CROSSREF = "https://api.crossref.org/v1/works/10.1000%2FAb%2Fc%3Fd%23e/transform"


def invoke(*args):
    return CliRunner().invoke(main, ["--json", *args], catch_exceptions=False)


def install_transport(monkeypatch, handler):
    monkeypatch.setattr(context, "make_client", lambda trace: replay_client(httpx.MockTransport(handler)))


def test_show_preserves_agency_doi_spelling_and_only_emits_bibliographic_fields(monkeypatch):
    def handle(request):
        assert request.method == "GET" and request.headers["accept"] == MEDIA
        if request.url.host == "doi.org":
            assert str(request.url) == RESOLVER
            return httpx.Response(302, headers={"Location": CROSSREF})
        assert str(request.url) == CROSSREF
        return httpx.Response(200, headers={"Content-Type": f"{MEDIA}; charset=utf-8"}, json={
            "DOI": "10.1000/aB/C?D#E", "type": "journal-article", "title": "Metadata title",
            "container-title": "Test journal",
            "publisher": "Test publisher", "issued": {"date-parts": [[2020, 2]]},
            "abstract": "Abstract must stay out of the result.",
        })

    install_transport(monkeypatch, handle)
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 0, out.stderr
    assert json.loads(out.stdout) == {
        "id": "doi:10.1000/aB/C?D#E", "resource": "doi", "kind": "publication",
        "title": "Metadata title", "summary": "Test journal", "date": "2020-02",
        "xrefs": [], "domain_fields": {"core": {"publisher": "Test publisher"}},
    }


@pytest.mark.parametrize(("status", "content_type", "body", "kind"), [
    (404, "text/html", "<html>DOI not found</html>", "not_found"),
    (204, MEDIA, "", "metadata_unavailable"),
    (406, "text/plain", "Not acceptable", "metadata_unavailable"),
    (200, "application/json", '{"DOI":"10.1000/Ab/c?d#e"}', "metadata_unavailable"),
    (200, MEDIA, "invalid JSON", "upstream_failed"),
    (200, MEDIA, "[]", "upstream_failed"),
    (200, MEDIA, '{"title":"Missing DOI"}', "upstream_failed"),
    (200, MEDIA, '{"DOI":"10.1000/Ab-c?d#e","title":"Different DOI"}', "upstream_failed"),
    (200, MEDIA, '{"DOI":"10.1000/K"}', "upstream_failed"),
    (429, "text/plain", "Slow down", "rate_limited"),
])
def test_show_distinguishes_response_failures(monkeypatch, status, content_type, body, kind):
    install_transport(monkeypatch, lambda request: httpx.Response(
        status, headers={"Content-Type": content_type}, content=body.encode(),
    ))
    curie = "doi:10.1000/K" if "K" in body else f"doi:{DOI}"
    out = invoke("show", curie)
    assert out.exit_code == 1 and out.stdout == ""
    assert json.loads(out.stderr)["error"]["kind"] == kind


@pytest.mark.parametrize("target", [
    "https://publisher.example/landing",
    "http://api.crossref.org/transform",
])
def test_show_refuses_redirects_outside_supported_metadata_services(monkeypatch, target):
    def handle(request):
        assert request.url.host == "doi.org"
        return httpx.Response(302, headers={"Location": target})

    install_transport(monkeypatch, handle)
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 1
    assert json.loads(out.stderr)["error"]["kind"] == "metadata_unavailable"


def test_show_distinguishes_missing_agency_metadata_from_unregistered_doi(monkeypatch):
    def handle(request):
        if request.url.host == "doi.org":
            return httpx.Response(302, headers={"Location": CROSSREF})
        return httpx.Response(404)

    install_transport(monkeypatch, handle)
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 1
    assert json.loads(out.stderr)["error"]["kind"] == "metadata_unavailable"


def test_show_reports_crossref_503_after_retries(monkeypatch):
    agency_attempts = []

    def handle(request):
        if str(request.url) == RESOLVER:
            return httpx.Response(302, headers={"Location": CROSSREF})
        assert str(request.url) == CROSSREF
        agency_attempts.append(request)
        return httpx.Response(503, text="Service unavailable")

    install_transport(monkeypatch, handle)
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 1 and out.stdout == ""
    error = json.loads(out.stderr)["error"]
    assert error["kind"] == "upstream_failed" and "HTTP 503" in error["detail"]
    assert len(agency_attempts) > 1


def test_show_reports_transport_failure(monkeypatch):
    def handle(request):
        raise httpx.ConnectError("connection failed", request=request)

    install_transport(monkeypatch, handle)
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 1
    error = json.loads(out.stderr)["error"]
    assert error["kind"] == "upstream_failed" and "ConnectError" in error["detail"]


@pytest.mark.parametrize("query", [("text",), ("--native", "text")])
def test_search_in_doi_refuses_without_requests(monkeypatch, query):
    install_transport(monkeypatch, lambda request: pytest.fail("DOI search sent a request"))
    out = invoke("search", "--in", "doi", *query)
    assert out.exit_code == 1
    error = json.loads(out.stderr)["error"]
    assert error["kind"] == "unsupported_filter" and "quarry show doi:" in error["detail"]


@pytest.mark.parametrize("name", controls.SCENARIOS)
def test_recorded_doi_lookup(name):
    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "doi"
    transport = ReplayTransport.from_files([fixtures / f"{name}.json"])
    adapter = base.make(catalog_mod.load().resources["doi"])
    with replay_client(transport) as client:
        controls.SCENARIOS[name](adapter, client)
    assert transport.pending == []


def test_files_has_no_payload_locators(monkeypatch):
    fixtures = Path(__file__).resolve().parents[1] / "fixtures" / "doi"
    transport = ReplayTransport.from_files([fixtures / "show-crossref.json"])
    monkeypatch.setattr(context, "make_client", lambda trace: replay_client(transport))
    out = invoke("files", str(controls.CROSSREF))
    assert out.exit_code == 0, out.stderr
    assert json.loads(out.stdout) == {"id": str(controls.CROSSREF), "resource": "doi", "files": []}


@pytest.mark.parametrize("headers", [{}, {"Location": "https://api.crossref.org:invalid/"}])
def test_malformed_redirect_is_an_upstream_failure(monkeypatch, headers):
    install_transport(monkeypatch, lambda request: httpx.Response(302, headers=headers))
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 1
    assert json.loads(out.stderr)["error"]["kind"] == "upstream_failed"


@pytest.mark.parametrize("csl_type", ["software", "graphic", "future-type"])
def test_nonpublication_dois_emit_record_kind(monkeypatch, csl_type):
    install_transport(monkeypatch, lambda request: httpx.Response(
        200, headers={"Content-Type": MEDIA},
        json={"DOI": DOI, "title": "Registered work", "type": csl_type},
    ))
    out = invoke("show", f"doi:{DOI}")
    assert out.exit_code == 0, out.stderr
    assert json.loads(out.stdout)["kind"] == "record"
