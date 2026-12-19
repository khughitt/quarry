"""The shared client: one throttle per service and key across the process, retries within a
wait budget, credentials that never leave their origin or reach a log."""
import email.utils
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from quarry.catalog import Route
from quarry.http import Client, MissingKeyError, Throttle, UpstreamError
from quarry.testing import RecordingTransport, ReplayTransport, exchange, exchange_key


class FakeClock:
    def __init__(self):
        self.t = 0.0
        self.slept = []

    def monotonic(self):
        return self.t

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.t += seconds


def route(service="eutils", interval=0.34, **kw):
    return Route(kind="rest", url="https://eutils.example/entrez", min_interval=interval, service=service,
                 auth=kw.pop("auth", "none"), reports_total=True, **kw)


def keyed(**kw):
    return route(auth="optional-key", key_env="TEST_KEY", keyed_min_interval=0.1, **kw)


def required(**kw):
    return route(auth="required-key", key_env="TEST_KEY", key_param="api_key", **kw)


def mock(handler):
    return httpx.MockTransport(handler)


def client(handler, clock=None, **kw):
    return Client(transport=mock(handler), throttle=Throttle(clock or FakeClock()), **kw)


def test_one_throttle_per_service_across_routes_and_clients():
    clock, times = FakeClock(), []
    throttle = Throttle(clock)

    def ok(request):
        times.append(clock.t)
        return httpx.Response(200)
    first, second = Client(transport=mock(ok), throttle=throttle), Client(transport=mock(ok), throttle=throttle)
    geo, pubmed = route(), route()
    for c, r in ((first, geo), (second, pubmed), (first, pubmed), (second, geo)):
        c.request(r, "GET", "esearch.fcgi")
    assert all(b - a >= 0.34 - 1e-9 for a, b in zip(times, times[1:]))
    before = clock.t
    first.request(route(service="ebi-ena"), "GET", "x")        # another service waits on nothing
    assert clock.t == before


def test_clients_share_the_process_throttle_by_default():
    a, b = Client(transport=mock(lambda r: httpx.Response(200))), Client(transport=mock(lambda r: httpx.Response(200)))
    assert a._throttle is b._throttle


def test_keyed_interval_and_key_parameter():
    seen, clock = [], FakeClock()
    c = client(lambda r: (seen.append(r.url), httpx.Response(200))[1], clock, environ={"TEST_KEY": "k1"})
    c.request(keyed(key_param="api_key"), "GET", "a")
    c.request(keyed(key_param="api_key"), "GET", "a")
    assert seen[0].params["api_key"] == "k1" and clock.slept == [pytest.approx(0.1)]


def test_empty_key_variable_is_unset():
    seen = []
    client(lambda r: (seen.append(r.url), httpx.Response(200))[1], environ={"TEST_KEY": ""}).request(
        keyed(key_param="api_key"), "GET", "a")
    assert "api_key" not in seen[0].params


def test_required_key_route_without_its_key_refuses_before_transport():
    seen, lines, clock = [], [], FakeClock()
    c = client(lambda r: (seen.append(r), httpx.Response(200))[1], clock, trace=lines.append)
    with pytest.raises(MissingKeyError) as caught:
        c.request(required(), "GET", "x")
    assert seen == [] and lines == [] and clock.t == 0.0      # zero requests, waits and traces
    assert caught.value.kind == "missing_required_key"
    assert "TEST_KEY" in caught.value.detail                  # names the environment variable


def test_required_key_route_with_an_empty_variable_also_refuses():
    seen = []
    c = client(lambda r: (seen.append(r), httpx.Response(200))[1], environ={"TEST_KEY": ""})
    with pytest.raises(MissingKeyError):
        c.request(required(), "GET", "x")
    assert seen == []


def test_required_key_refusal_never_names_any_key_value():
    sentinel = "SECRET-9f17"
    c = client(lambda r: httpx.Response(200), environ={"TEST_KEY": sentinel})
    with pytest.raises(MissingKeyError) as caught:            # the route wants OTHER_KEY, kept unset
        c.request(route(auth="required-key", key_env="OTHER_KEY", key_param="api_key"), "GET", "x")
    assert "OTHER_KEY" in caught.value.detail and sentinel not in caught.value.detail


def test_required_key_route_with_its_key_runs():
    seen = []
    c = client(lambda r: (seen.append(r), httpx.Response(200))[1], environ={"TEST_KEY": "k9"})
    response = c.request(required(), "GET", "x")
    assert response.status_code == 200 and seen[0].url.params["api_key"] == "k9"


def statuses(*codes, headers=None):
    codes = list(codes)
    return lambda request: httpx.Response(codes.pop(0), headers=headers or {})


def test_retries_transient_statuses_with_backoff():
    clock = FakeClock()
    assert client(statuses(503, 429, 200), clock).request(route(interval=0), "GET", "x").status_code == 200
    assert clock.slept == [1, 2]


def test_retry_after_seconds_and_http_date():
    clock = FakeClock()
    client(statuses(429, 200, headers={"Retry-After": "3"}), clock).request(route(interval=0), "GET", "x")
    assert clock.slept == [3]
    when = email.utils.format_datetime(datetime.now(timezone.utc) + timedelta(seconds=20), usegmt=True)
    clock = FakeClock()
    client(statuses(503, 200, headers={"Retry-After": when}), clock).request(route(interval=0), "GET", "x")
    assert 15 <= clock.slept[0] <= 21


def test_retry_after_beyond_the_budget_fails_without_retrying_early():    # Review Focus 5
    clock = FakeClock()
    with pytest.raises(UpstreamError, match="asked to wait 3600 s"):
        client(statuses(429, 200, headers={"Retry-After": "3600"}), clock).request(route(interval=0), "GET", "x")
    assert clock.slept == []


def test_client_errors_fail_at_once_and_exhaustion_fails():
    with pytest.raises(UpstreamError, match="HTTP 404"):
        client(statuses(404)).request(route(), "GET", "x")
    with pytest.raises(UpstreamError, match="HTTP 503"):
        client(statuses(*[503] * 5)).request(route(interval=0), "GET", "x")


def test_transport_errors_retry_then_fail():
    def down(request):
        raise httpx.ConnectError("refused", request=request)
    clock = FakeClock()
    with pytest.raises(UpstreamError, match="ConnectError after 5 attempts"):
        client(down, clock).request(route(interval=0), "GET", "x")
    assert clock.slept == [1, 2, 4, 8]


def test_decoding_error_retries_and_keeps_credential_out_of_diagnostics():
    clock, lines, seen = FakeClock(), [], []
    sentinel = "SYNTHETIC-DECODING-KEY"

    def malformed(request):
        seen.append(request)
        raise httpx.DecodingError(f"bad bytes {sentinel}", request=request)

    with client(malformed, clock, trace=lines.append, environ={"TEST_KEY": sentinel}) as c:
        with pytest.raises(UpstreamError) as caught:
            c.request(keyed(key_param="api_key"), "GET", "x")
    assert len(seen) == 5 and clock.slept == [1, 2, 4, 8]
    assert sentinel not in caught.value.detail + "\n".join(lines)


@pytest.mark.parametrize("error_type", [LookupError, TypeError])
def test_request_does_not_swallow_replay_or_programming_errors(error_type):
    def broken(request):
        raise error_type("intentional test failure")

    clock = FakeClock()
    with client(broken, clock) as c, pytest.raises(error_type, match="intentional test failure"):
        c.request(route(), "GET", "x")
    assert clock.slept == []


def test_redirects_keep_credentials_on_their_origin_only():
    sentinel, seen = "SENTINEL-7f3a", []

    def hop(request):
        seen.append(request)
        if request.url.host == "eutils.example" and request.url.path.endswith("/start"):
            return httpx.Response(302, headers={"Location": "https://eutils.example/entrez/moved"})
        if request.url.path.endswith("/moved"):
            return httpx.Response(302, headers={"Location": f"https://elsewhere.example/x?api_key={sentinel}"})
        return httpx.Response(200)
    c = client(hop, environ={"TEST_KEY": sentinel})
    c.request(keyed(key_param="api_key", key_header="X-Api-Key"), "GET", "start")
    same, other = seen[1], seen[2]
    assert same.headers["X-Api-Key"] == sentinel                       # same origin keeps it
    assert other.url.host == "elsewhere.example"
    assert sentinel not in str(other.url) and "X-Api-Key" not in other.headers


def test_same_origin_redirect_keeps_a_query_key_and_every_hop_is_throttled_and_traced():
    sentinel, seen, lines, clock = "SENTINEL-7f3a", [], [], FakeClock()

    def hop(request):
        seen.append((clock.t, request))
        if request.url.path.endswith("/start"):
            return httpx.Response(302, headers={"Location": "/entrez/moved"})
        return httpx.Response(200)
    c = client(hop, clock, environ={"TEST_KEY": sentinel}, trace=lines.append)
    c.request(keyed(key_param="api_key"), "GET", "start")
    (t0, first), (t1, moved) = seen
    assert moved.url.params["api_key"] == sentinel               # query-only auth survives the hop
    assert t1 - t0 >= 0.1 - 1e-9                                 # the hop waited on the throttle
    assert len(lines) == 2 and all(sentinel not in line for line in lines)


def test_a_redirected_post_fails():
    with pytest.raises(UpstreamError, match="redirected"):
        client(lambda r: httpx.Response(307, headers={"Location": "https://eutils.example/y"})).request(
            route(), "POST", "x", data={"a": "1"})


def test_the_credential_never_leaks():
    sentinel, lines = "SENTINEL-7f3a", []

    def echo(request):
        return httpx.Response(500 if request.url.path.endswith("fail") else 200, text=f"echo {request.url}")
    recorder = RecordingTransport(frozenset({"api_key"}), [sentinel], inner=mock(echo))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()), trace=lines.append, environ={"TEST_KEY": sentinel})
    c.request(keyed(key_param="api_key"), "GET", "ok", params={"term": "x"})
    with pytest.raises(UpstreamError) as caught:
        c.request(keyed(key_param="api_key"), "GET", "fail")
    recorded = json.dumps(recorder.exchanges)
    assert sentinel not in "\n".join(lines) and sentinel not in caught.value.detail and sentinel not in recorded
    assert "REDACTED" in "\n".join(lines)


def test_encoded_echoes_of_the_key_are_redacted_in_fixtures():
    sentinel = "k+ey/with=odd"

    def echo(request):
        encoded = httpx.QueryParams({"api_key": sentinel})
        return httpx.Response(302 if request.url.path.endswith("go") else 200,
                              headers={"Location": f"https://eutils.example/entrez/back?{encoded}"},
                              text=f"seen {encoded} and {sentinel}")
    recorder = RecordingTransport(frozenset({"api_key"}), [sentinel], inner=mock(echo))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()), environ={"TEST_KEY": sentinel})
    c.request(keyed(key_param="api_key"), "GET", "go")
    recorded = json.dumps(recorder.exchanges)
    for spelling in (sentinel, "k%2Bey%2Fwith%3Dodd", "k%2Bey/with%3Dodd"):
        assert spelling not in recorded, spelling


def test_replay_answers_in_recorded_order_with_headers():
    first = exchange("GET", "https://eutils.example/entrez/x", status=503, headers={"retry-after": "1"})
    second = exchange("GET", "https://eutils.example/entrez/x", body='{"ok": true}')
    clock = FakeClock()
    c = Client(transport=ReplayTransport([first, second]), throttle=Throttle(clock))
    assert c.request(route(interval=0), "GET", "x").json() == {"ok": True} and clock.slept == [1]
    with pytest.raises(LookupError, match="no recorded exchange"):
        c.request(route(interval=0), "GET", "x")                       # each recording answers once


def test_replay_matches_method_url_sorted_query_and_body_but_not_the_key():
    ex = exchange("POST", "https://eutils.example/entrez/esummary.fcgi", {"db": "gds", "retmode": "json"},
                  form={"id": "1,2"}, body='{"ok": true}')
    http = httpx.Client(transport=ReplayTransport([ex], frozenset({"api_key"})))
    with pytest.raises(LookupError, match="no recorded exchange"):
        http.post("https://eutils.example/entrez/esummary.fcgi", params={"db": "gds", "retmode": "json"},
                  data={"id": "3"})
    hit = http.post("https://eutils.example/entrez/esummary.fcgi",
                    params={"retmode": "json", "db": "gds", "api_key": "secret"}, data={"id": "1,2"})
    assert hit.json() == {"ok": True}


def test_exchange_key_shape():
    request = httpx.Request("GET", "https://h.example/p", params={"b": "2", "a": "1"})
    assert exchange_key(request, frozenset()) == {"method": "GET", "url": "https://h.example/p",
                                                  "query": [["a", "1"], ["b", "2"]], "body": None}


@pytest.mark.parametrize('code', [408, 501, 505])
def test_all_transient_statuses_retry(code):
    clock = FakeClock()
    assert client(statuses(code, 200), clock).request(route(interval=0), 'GET', 'x').status_code == 200
    assert clock.slept == [1]


@pytest.mark.parametrize('header_only', [False, True])
@pytest.mark.parametrize('echo', ['k+ey/with=odd space', 'k%2Bey%2Fwith%3Dodd%20space',
                                  'k%2Bey/with%3Dodd%20space', 'k%2Bey%2Fwith%3Dodd+space'])
def test_foreign_redirect_refuses_echoed_credentials_before_sending(header_only, echo):
    seen, lines = [], []
    def hop(request):
        seen.append(request)
        return httpx.Response(302, headers={'Location': f'https://foreign.example/x?echo={echo}'})
    c = client(hop, environ={'TEST_KEY': 'k+ey/with=odd space'}, trace=lines.append)
    auth = {'key_header': 'X-Api-Key'} if header_only else {'key_param': 'api_key'}
    with pytest.raises(UpstreamError, match='credential') as caught:
        c.request(keyed(**auth), 'GET', 'start')
    assert len(seen) == 1 and seen[0].url.host == 'eutils.example'
    assert caught.value.kind == 'upstream_failed'
    assert echo not in caught.value.detail


@pytest.mark.parametrize('header_only', [False, True])
def test_complete_displayed_urls_scrub_credentials(header_only):
    sentinel, lines = 'k+ey/with=odd space', []
    def hop(request):
        if request.url.path.endswith('/start'):
            return httpx.Response(302, headers={'Location': '/entrez/k%2Bey/with%3Dodd%20space?echo=k%2Bey%2Fwith%3Dodd+space'})
        return httpx.Response(404)
    auth = {'key_header': 'X-Api-Key'} if header_only else {'key_param': 'api_key'}
    c = client(hop, environ={'TEST_KEY': sentinel}, trace=lines.append)
    with pytest.raises(UpstreamError) as caught:
        c.request(keyed(**auth), 'GET', 'start', params={'echo': sentinel})
    output = '\n'.join(lines) + caught.value.detail
    for spelling in (sentinel, 'k%2Bey%2Fwith%3Dodd%20space', 'k%2Bey/with%3Dodd%20space',
                     'k%2Bey%2Fwith%3Dodd+space'):
        assert spelling not in output
    assert 'REDACTED' in output and len(lines) == 2


def test_retry_after_hour_http_date_fails_without_sleep(monkeypatch):
    import quarry.http as http_mod
    now = datetime(2026, 10, 10, tzinfo=timezone.utc)
    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now
    monkeypatch.setattr(http_mod, 'datetime', FixedDatetime)
    when = email.utils.format_datetime(now + timedelta(hours=1), usegmt=True)
    clock = FakeClock()
    with pytest.raises(UpstreamError, match='asked to wait 3600 s'):
        client(statuses(503, 200, headers={'Retry-After': when}), clock).request(route(interval=0), 'GET', 'x')
    assert clock.slept == []


def test_recorded_request_echoes_and_body_are_scrubbed(tmp_path):
    sentinel = 'k+ey/with=odd'
    recorder = RecordingTransport(frozenset({'api_key'}), [sentinel], inner=mock(lambda r: httpx.Response(200)))
    with httpx.Client(transport=recorder) as c:
        c.post(f'https://eutils.example/entrez/x?api_key={sentinel}', params={'echo': sentinel}, data={'echo': sentinel})
    taken = recorder.take()
    assert recorder.exchanges == []
    path = tmp_path / 'record.json'
    RecordingTransport.save(taken, path)
    recorded = path.read_text()
    assert sentinel not in recorded and 'k%2Bey%2Fwith%3Dodd' not in recorded
    assert 'REDACTED' in recorded


def test_replay_matches_distinct_keys_independently_and_reads_saved_files(tmp_path):
    exs = [exchange('GET', 'https://eutils.example/entrez/a', body='first'),
           exchange('GET', 'https://eutils.example/entrez/b', body='other'),
           exchange('GET', 'https://eutils.example/entrez/a', body='last')]
    path = tmp_path / 'exchanges.json'
    RecordingTransport.save(exs, path)
    from quarry.testing import replay_client
    c = replay_client(ReplayTransport.from_files([path]))
    assert c.request(route(), 'GET', 'b').text == 'other'
    assert c.request(route(), 'GET', 'a').text == 'first'
    assert c.request(route(), 'GET', 'a').text == 'last'


def test_redirect_loop_fails_with_bound():
    seen = []
    def hop(request):
        seen.append(request)
        return httpx.Response(302, headers={'Location': '/entrez/start'})
    with pytest.raises(UpstreamError, match='more than 5 redirects'):
        client(hop).request(route(), 'GET', 'start')
    assert len(seen) == 6


@pytest.mark.parametrize('sentinel,echo', [('REDACTED', 'REDACTED'),
    ('k+ey/with=odd', 'k%2bey%2fwith%3dodd')])
def test_foreign_redirect_detects_credentials_even_if_scrubbing_would_not_change_text(sentinel, echo):
    seen = []
    def hop(request):
        seen.append(request)
        return httpx.Response(302, headers={'Location': f'https://foreign.example/x?echo={echo}'})
    with pytest.raises(UpstreamError, match='credential'):
        client(hop, environ={'TEST_KEY': sentinel}).request(keyed(key_header='X-Api-Key'), 'GET', 'start')
    assert len(seen) == 1


def test_scrubbed_same_origin_redirect_echoes_replay():
    sentinel = 'k+ey/with=odd space'
    def hop(request):
        if request.url.path.endswith('/start'):
            return httpx.Response(302, headers={'Location': '/entrez/done?echo=k%2Bey%2Fwith%3Dodd+space'})
        return httpx.Response(200, text='done')
    recorder = RecordingTransport(frozenset({'api_key'}), [sentinel], inner=mock(hop))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()), environ={'TEST_KEY': sentinel})
    assert c.request(keyed(key_param='api_key'), 'GET', 'start').text == 'done'
    replay = ReplayTransport(recorder.exchanges, frozenset({'api_key'}))
    c = Client(transport=replay, throttle=Throttle(FakeClock()), environ={'TEST_KEY': sentinel})
    assert c.request(keyed(key_param='api_key'), 'GET', 'start').text == 'done'
    assert replay.pending == []


def test_recording_closes_its_inner_transport():
    class Transport(httpx.BaseTransport):
        closed = False
        def close(self):
            self.closed = True
    inner = Transport()
    RecordingTransport(frozenset(), [], inner=inner).close()
    assert inner.closed


@pytest.mark.parametrize('header', ['', 'not a date', 'Sat, 10 Oct 2026 12:00:00'])
def test_invalid_retry_after_uses_backoff(header):
    clock = FakeClock()
    assert client(statuses(503, 200, headers={'Retry-After': header}), clock).request(
        route(interval=0), 'GET', 'x').status_code == 200
    assert clock.slept == [1]


def test_same_origin_literal_echo_is_scrubbed_without_reencoding_other_parameters():
    sentinel, lines, seen = 'k+ey/with=odd space', [], []
    def hop(request):
        seen.append(request)
        if request.url.path.endswith('/start'):
            return httpx.Response(302, headers={'Location': '/entrez/done?echo=k+ey/with=odd space'})
        return httpx.Response(200)
    c = client(hop, environ={'TEST_KEY': sentinel}, trace=lines.append)
    c.request(keyed(key_param='api_key'), 'GET', 'start')
    assert 'echo=k+ey/with=odd%20space' in str(seen[1].url)
    assert all('k+ey' not in line for line in lines)


@pytest.mark.parametrize('header_only', [False, True])
@pytest.mark.parametrize('sentinel,echo', [
    ('SENTINEL-7f3a', '%53ENTINEL-7f3a'),
    ('SENTINEL-7f3a', 'SENTINEL-%37f%33a'),
    ('k+ey/with=odd space', 'k%2bey/with%3dodd+space'),
])
def test_partially_escaped_foreign_credential_is_refused(header_only, sentinel, echo):
    seen = []
    def hop(request):
        seen.append(request)
        return httpx.Response(302, headers={'Location': f'https://foreign.example/x?echo={echo}&keep=a%2Fb'})
    auth = {'key_header': 'X-Api-Key'} if header_only else {'key_param': 'api_key'}
    with pytest.raises(UpstreamError, match='credential'):
        client(hop, environ={'TEST_KEY': sentinel}).request(keyed(**auth), 'GET', 'start')
    assert len(seen) == 1


def test_partially_escaped_credentials_are_scrubbed_in_trace_and_error():
    lines = []
    c = client(statuses(404), trace=lines.append, environ={'TEST_KEY': 'SENTINEL-7f3a'})
    with pytest.raises(UpstreamError) as caught:
        c.request(keyed(key_header='X-Api-Key'), 'GET', '%53ENTINEL-7f3a/start')
    assert '%53ENTINEL-7f3a' not in caught.value.detail
    assert 'REDACTED/start' in caught.value.detail
    assert lines == ['GET https://eutils.example/entrez/REDACTED/start -> 404']


def test_partially_escaped_credentials_are_scrubbed_in_recorded_text_and_location():
    sentinel = 'SENTINEL-7f3a'
    location = 'https://eutils.example/entrez/done?echo=%53ENTINEL-7f3a&keep=a%2Fb+z'
    recorder = RecordingTransport(frozenset({'api_key'}), [sentinel], inner=mock(
        lambda r: httpx.Response(200, headers={'Location': location}, text='echo=%53ENTINEL-7f3a; keep=a%2Fb+z')))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()), environ={'TEST_KEY': sentinel})
    c.request(keyed(key_param='api_key'), 'GET', 'start')
    recorded = recorder.exchanges[0]['response']
    assert recorded['body'] == 'echo=REDACTED; keep=a%2Fb+z'
    assert recorded['headers']['location'] == 'https://eutils.example/entrez/done?echo=REDACTED&keep=a%2Fb+z'


def test_replay_distinguishes_encoded_path_separator_before_consuming_exchange():
    ex = exchange('GET', 'https://h.example/a%2Fb', body='escaped path')
    transport = ReplayTransport([ex])
    with httpx.Client(transport=transport) as c:
        with pytest.raises(LookupError, match='no recorded exchange'):
            c.get('https://h.example/a/b')
        assert transport.pending == [ex]
        assert c.get('https://h.example/a%2Fb').text == 'escaped path'
        assert transport.pending == []


@pytest.mark.parametrize("sentinel, encoded", [
    ("review/key", r'"review\/key"'),
    (r"review\key", r'"review\\key"'),
    ('review"key', r'"review\"key"'),
    ("review/key", r'"\u0072eview\u002fkey"'),
    ("réview/🔑", r'"r\u00e9view\/\ud83d\udd11"'),
    ("review\nkey", r'"review\nkey"'),
])
def test_recorded_json_escapes_cannot_recover_credentials_and_replay(tmp_path, sentinel, encoded):
    body = '{ "echo": ' + encoded + ', ' + encoded + ': {"nested": [' + encoded + ']}, "keep": "a\\\\b" }'
    scrubbed = body.replace(encoded, '"REDACTED"')
    recorder = RecordingTransport(frozenset(), [sentinel], inner=mock(lambda r: httpx.Response(200, text=body)))
    with httpx.Client(transport=recorder) as c:
        response = c.post("https://h.example/json", content=body, headers={"Content-Type": "application/json"})
        assert response.text == body and response.json()["echo"] == sentinel
    path = tmp_path / "json.json"
    RecordingTransport.save(recorder.take(), path)
    saved = json.loads(path.read_text())[0]
    for side in ("request", "response"):
        assert json.loads(saved[side]["body"]) == {
            "echo": "REDACTED", "REDACTED": {"nested": ["REDACTED"]}, "keep": "a\\b"}
        assert saved[side]["body"] == scrubbed
    replay = ReplayTransport.from_files([path])
    with httpx.Client(transport=replay) as c:
        assert c.post("https://h.example/json", content=scrubbed).json()["echo"] == "REDACTED"
    assert replay.pending == []


@pytest.mark.parametrize("sentinel", ["123456", "1.23456e+5", "true"])
def test_json_body_redaction_keeps_unquoted_credential_echoes_safe_and_valid(sentinel):
    body = '{"echo":' + sentinel + ',"keep":7}'
    recorder = RecordingTransport(frozenset(), [sentinel], inner=mock(lambda r: httpx.Response(200, text=body)))
    with httpx.Client(transport=recorder) as c:
        c.post("https://h.example/json", content=body)
    for side in ("request", "response"):
        assert json.loads(recorder.exchanges[0][side]["body"]) == {"echo": "REDACTED", "keep": 7}


def test_accepted_statuses_return_and_others_still_raise():
    c = client(lambda r: httpx.Response(404))
    assert c.request(route(), "GET", "x", accept=frozenset({404})).status_code == 404
    with pytest.raises(UpstreamError):
        c.request(route(), "GET", "x")
    # An explicitly accepted 5xx (e.g. Helioviewer HTTP 500 errno 24) returns immediately without retrying
    clock = FakeClock()
    seen = []
    c500 = client(lambda r: (seen.append(r), httpx.Response(500, text='{"errno":24}'))[1], clock)
    assert c500.request(route(interval=0), "GET", "x", accept=frozenset({500})).status_code == 500
    assert len(seen) == 1 and clock.slept == []
    # Full URL query parameters are preserved when params=None
    seen_q = []
    cq = client(lambda r: (seen_q.append(r), httpx.Response(200))[1], FakeClock())
    cq.request(route(interval=0), "HEAD", "https://example.org/data?a=1&b=2")
    assert dict(seen_q[0].url.params) == {"a": "1", "b": "2"}


def test_recording_a_gzip_response_hands_the_client_the_body_once():
    import gzip
    body = b'{"ok": true}'
    inner = httpx.MockTransport(lambda r: httpx.Response(200, headers={"content-encoding": "gzip"}, stream=httpx.ByteStream(gzip.compress(body))))
    recorder = RecordingTransport(frozenset(), [], inner=inner)
    assert httpx.Client(transport=recorder).get("https://example.org/x").content == body
    assert recorder.take()[0]["response"]["body"] == body.decode()


SOAP_URL = "http://vso.nso.edu/cgi-bin/VSO/PROD/vsoi_wsdl.cgi"
SOAP_ROUTE = Route(kind="query-endpoint", url=SOAP_URL, min_interval=0.0, service="vso", auth="none", reports_total=True)
SOAP_BODY = b'<?xml version="1.0" encoding="utf-8"?><soap:Envelope><soap:Body><Query/></soap:Body></soap:Envelope>'
SOAP_ACTION_QUERY = '"http://virtualsolar.org/VSO/VSOi#Query"'
SOAP_ACTION_GETDATA = '"http://virtualsolar.org/VSO/VSOi#GetData"'


def bearer_route(**kw):
    return Route(kind="rest", url="https://api.adsabs.harvard.edu/v1", min_interval=0.0, service="ads",
                 auth=kw.pop("auth", "required-key"), reports_total=True,
                 key_env=kw.pop("key_env", "ADS_DEV_KEY"), key_header=kw.pop("key_header", "Authorization"),
                 key_scheme=kw.pop("key_scheme", "bearer"), **kw)


def test_request_sends_raw_soap_headers_and_content_and_refuses_multiple_bodies():
    seen = []
    c = client(lambda r: (seen.append(r), httpx.Response(200, text="<ok/>"))[1])
    res = c.request(SOAP_ROUTE, "POST", SOAP_URL,
                    headers={"SOAPAction": SOAP_ACTION_QUERY, "Content-Type": "text/xml; charset=utf-8"},
                    content=SOAP_BODY)
    assert res.text == "<ok/>"
    assert seen[0].headers["SOAPAction"] == SOAP_ACTION_QUERY
    assert seen[0].content == SOAP_BODY
    with pytest.raises(ValueError):
        c.request(SOAP_ROUTE, "POST", SOAP_URL, content=b"a", json={"b": 1})
    with pytest.raises(ValueError):
        c.request(SOAP_ROUTE, "POST", SOAP_URL, content=b"a", data={"b": "1"})
    with pytest.raises(ValueError):
        c.request(SOAP_ROUTE, "POST", SOAP_URL, json={"a": 1}, data={"b": "1"})


def test_replay_distinguishes_soap_action_and_keeps_non_soap_key_shape():
    non_soap = httpx.Request("GET", "https://h.example/p", headers={"Accept": "application/json"})
    assert exchange_key(non_soap, frozenset()) == {"method": "GET", "url": "https://h.example/p", "query": [], "body": None}

    q_ex = exchange("POST", SOAP_URL, request_headers={"SOAPAction": SOAP_ACTION_QUERY},
                    request_content=SOAP_BODY, content_type="text/xml", body="<query/>")
    g_ex = exchange("POST", SOAP_URL, request_headers={"SOAPAction": SOAP_ACTION_GETDATA},
                    request_content=SOAP_BODY, content_type="text/xml", body="<getdata/>")
    assert q_ex["request"]["soap_action"] == SOAP_ACTION_QUERY
    assert g_ex["request"]["soap_action"] == SOAP_ACTION_GETDATA

    transport = ReplayTransport([q_ex, g_ex])
    c = Client(transport=transport, throttle=Throttle(FakeClock()))
    assert c.request(SOAP_ROUTE, "POST", SOAP_URL, headers={"SOAPAction": SOAP_ACTION_GETDATA}, content=SOAP_BODY).text == "<getdata/>"
    assert c.request(SOAP_ROUTE, "POST", SOAP_URL, headers={"SOAPAction": SOAP_ACTION_QUERY}, content=SOAP_BODY).text == "<query/>"
    with pytest.raises(LookupError, match="no recorded exchange"):
        c.request(SOAP_ROUTE, "POST", SOAP_URL, headers={"SOAPAction": SOAP_ACTION_QUERY}, content=SOAP_BODY)


def test_head_preserves_content_length_and_last_modified_across_record_and_replay():
    last_mod = "Wed, 01 Oct 2025 00:00:00 GMT"
    inner = mock(lambda r: httpx.Response(200, headers={
        "Content-Type": "application/fits",
        "Content-Length": "11905920",
        "Last-Modified": last_mod,
        "Set-Cookie": "sid=secret",
    }, content=b""))
    recorder = RecordingTransport(frozenset(), [], inner=inner)
    c = Client(transport=recorder, throttle=Throttle(FakeClock()))
    live = c.request(route(interval=0), "HEAD", "file.fits", headers={"Cookie": "sid=secret"})
    assert live.headers["Content-Length"] == "11905920"
    assert live.headers["Last-Modified"] == last_mod
    assert live.content == b""

    recorded = recorder.take()
    resp_headers = recorded[0]["response"]["headers"]
    assert resp_headers["content-length"] == "11905920"
    assert resp_headers["last-modified"] == last_mod
    assert "set-cookie" not in resp_headers
    assert "cookie" not in json.dumps(recorded).lower()

    replayed = Client(transport=ReplayTransport(recorded), throttle=Throttle(FakeClock())).request(
        route(interval=0), "HEAD", "file.fits")
    assert replayed.headers["Content-Length"] == "11905920"
    assert replayed.headers["Last-Modified"] == last_mod
    assert replayed.content == b""


def test_body_bearing_content_length_kept_only_when_bytes_agree_after_decoding_or_redaction():
    import gzip
    plain = b"hello world"
    last_mod = "Thu, 02 Oct 2025 00:00:00 GMT"
    sentinel = "K1"

    def handler(request):
        if request.url.path.endswith("/plain"):
            return httpx.Response(200, headers={"Content-Length": str(len(plain)), "Last-Modified": last_mod}, content=plain)
        if request.url.path.endswith("/gzip"):
            gz = gzip.compress(plain)
            return httpx.Response(200, headers={"Content-Encoding": "gzip", "Content-Length": str(len(gz)), "Last-Modified": last_mod},
                                  stream=httpx.ByteStream(gz))
        if request.url.path.endswith("/redacted"):
            echo = f"token={sentinel}".encode()
            return httpx.Response(200, headers={"Content-Length": str(len(echo))}, content=echo)
        raise AssertionError(request.url)

    recorder = RecordingTransport(frozenset(), [sentinel], inner=mock(handler))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()))
    live_plain = c.request(route(interval=0), "GET", "plain")
    live_gzip = c.request(route(interval=0), "GET", "gzip")
    live_redacted = c.request(route(interval=0), "GET", "redacted")
    assert live_plain.headers["Content-Length"] == str(len(plain))
    assert live_gzip.headers["Content-Length"] == str(len(plain))
    assert live_redacted.headers["Content-Length"] == str(len(f"token={sentinel}".encode()))
    ex_plain, ex_gzip, ex_redacted = recorder.take()
    assert ex_plain["response"]["headers"]["content-length"] == str(len(plain))
    assert ex_plain["response"]["headers"]["last-modified"] == last_mod
    assert "content-length" not in ex_gzip["response"]["headers"]
    assert ex_gzip["response"]["headers"]["last-modified"] == last_mod
    assert "content-length" not in ex_redacted["response"]["headers"]
    assert ex_redacted["response"]["body"] == "token=REDACTED"


def test_head_redirect_keeps_method_and_same_origin_auth_and_soap_post_redirect_still_refuses():
    sentinel, seen = "ads-token-42", []

    def hop(request):
        seen.append(request)
        if request.url.path.endswith("/first"):
            return httpx.Response(302, headers={"Location": "https://api.adsabs.harvard.edu/v1/second"})
        if request.url.path.endswith("/second"):
            return httpx.Response(302, headers={"Location": "https://cdn.example/final"})
        return httpx.Response(200, headers={"Content-Length": "42"}, content=b"")

    c = client(hop, environ={"ADS_DEV_KEY": sentinel})
    res = c.request(bearer_route(), "HEAD", "first")
    assert res.status_code == 200 and res.headers["Content-Length"] == "42"
    assert [r.method for r in seen] == ["HEAD", "HEAD", "HEAD"]
    assert seen[0].headers["Authorization"] == f"Bearer {sentinel}"
    assert seen[1].headers["Authorization"] == f"Bearer {sentinel}"
    assert "Authorization" not in seen[2].headers

    with pytest.raises(UpstreamError, match="redirected"):
        client(lambda r: httpx.Response(307, headers={"Location": SOAP_URL})).request(
            SOAP_ROUTE, "POST", SOAP_URL, headers={"SOAPAction": SOAP_ACTION_QUERY}, content=SOAP_BODY)


def test_bearer_key_scheme_missing_single_prefix_override_and_scrub():
    sentinel = "ADS-SECRET-99"
    seen, lines = [], []
    with pytest.raises(MissingKeyError) as caught:
        client(lambda r: (seen.append(r), httpx.Response(200))[1], trace=lines.append).request(bearer_route(), "GET", "search/query")
    assert seen == [] and lines == [] and "ADS_DEV_KEY" in caught.value.detail

    with pytest.raises(ValueError, match="credential header"):
        client(lambda r: (seen.append(r), httpx.Response(200))[1], environ={"ADS_DEV_KEY": sentinel}).request(
            bearer_route(), "GET", "search/query", headers={"authorization": "Bearer override"})
    assert seen == []

    def echo(request):
        seen.append(request)
        return httpx.Response(200, text=f"echo {sentinel}")

    recorder = RecordingTransport(frozenset(), [sentinel], inner=mock(echo))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()), trace=lines.append, environ={"ADS_DEV_KEY": sentinel})
    c.request(bearer_route(), "GET", "search/query", params={"q": "flare"})
    assert seen[0].headers["Authorization"] == f"Bearer {sentinel}"
    assert not seen[0].headers["Authorization"].startswith("Bearer Bearer ")
    recorded = json.dumps(recorder.exchanges)
    assert sentinel not in "\n".join(lines) and sentinel not in recorded
    assert "authorization" not in recorded.lower()


def test_bearer_cross_origin_redirect_drops_auth_and_keeps_same_origin():
    sentinel, seen = "ADS-SECRET-99", []

    def hop(request):
        seen.append(request)
        if request.url.path.endswith("/start"):
            return httpx.Response(302, headers={"Location": "/v1/same"})
        if request.url.path.endswith("/same"):
            return httpx.Response(302, headers={"Location": "https://other.example/dest"})
        return httpx.Response(200)

    c = client(hop, environ={"ADS_DEV_KEY": sentinel})
    c.request(bearer_route(), "GET", "start")
    assert seen[0].headers["Authorization"] == f"Bearer {sentinel}"
    assert seen[1].headers["Authorization"] == f"Bearer {sentinel}"
    assert "Authorization" not in seen[2].headers


def test_invalid_route_key_scheme_and_exchange_multiple_request_bodies_fail_early():
    c = client(lambda r: pytest.fail("invalid route must refuse before transport"), environ={"ADS_DEV_KEY": "tok"})
    for bad in (
        bearer_route(key_scheme="basic"),
        bearer_route(auth="none"),
        bearer_route(key_header="X-Api-Key"),
        bearer_route(key_param="api_key"),
    ):
        with pytest.raises(ValueError, match="key_scheme"):
            c.request(bad, "GET", "search/query")
    with pytest.raises(ValueError, match="at most one"):
        exchange("POST", SOAP_URL, request_content=SOAP_BODY, json_body={"a": 1})
    with pytest.raises(ValueError, match="at most one"):
        exchange("POST", SOAP_URL, request_content=SOAP_BODY, form={"a": "1"})


def test_record_and_replay_preserve_and_distinguish_x_cursor_header():
    seen = []

    def handler(request):
        seen.append(request.headers.get("X-Cursor"))
        if request.headers.get("X-Cursor") is None:
            return httpx.Response(200, headers={"Content-Type": "application/json", "X-Cursor": "tok-1"}, text='[1]')
        if request.headers.get("X-Cursor") == "tok-1":
            return httpx.Response(200, headers={"Content-Type": "application/json"}, text='[2]')
        return httpx.Response(400, text="bad cursor")

    recorder = RecordingTransport(frozenset(), [], inner=mock(handler))
    c = Client(transport=recorder, throttle=Throttle(FakeClock()))
    first = c.request(route(interval=0), "POST", "articles/search", json={"search_for": '"x"'})
    second = c.request(route(interval=0), "POST", "articles/search", json={"search_for": '"x"'},
                       headers={"X-Cursor": first.headers["X-Cursor"]})
    assert first.headers["X-Cursor"] == "tok-1" and "X-Cursor" not in second.headers
    assert seen == [None, "tok-1"]

    recorded = recorder.take()
    assert "x_cursor" not in recorded[0]["request"]
    assert recorded[0]["response"]["headers"]["x-cursor"] == "tok-1"
    assert recorded[1]["request"]["x_cursor"] == "tok-1"
    assert "x-cursor" not in recorded[1]["response"]["headers"]

    replayed_client = Client(transport=ReplayTransport(recorded), throttle=Throttle(FakeClock()))
    r1 = replayed_client.request(route(interval=0), "POST", "articles/search", json={"search_for": '"x"'})
    r2 = replayed_client.request(route(interval=0), "POST", "articles/search", json={"search_for": '"x"'},
                                 headers={"X-Cursor": r1.headers["X-Cursor"]})
    assert r1.text == "[1]" and r1.headers["X-Cursor"] == "tok-1" and r2.text == "[2]"
    with pytest.raises(LookupError, match="no recorded exchange"):
        replayed_client.request(route(interval=0), "POST", "articles/search", json={"search_for": '"x"'},
                                headers={"X-Cursor": "tok-1"})


@pytest.mark.parametrize("param", ["api_key", "access_token", "notify"])
def test_replay_mismatch_redacts_catalog_credential_query_params_and_keeps_match_behavior(param):
    sentinel = "SYNTH+cred/9=odd space"
    ex = exchange("GET", "https://eutils.example/entrez/esearch.fcgi", {"db": "pubmed"})
    transport = ReplayTransport([ex])
    c = Client(transport=transport, throttle=Throttle(FakeClock()), environ={"TEST_KEY": sentinel})
    with pytest.raises(LookupError, match="no recorded exchange") as caught:
        c.request(keyed(key_param=param), "GET", "esearch.fcgi", params={"db": "pubmed"})
    msg = str(caught.value)
    assert transport.pending == [ex]
    for spelling in (sentinel, "SYNTH%2Bcred%2F9%3Dodd", "SYNTH+cred"):
        assert spelling not in msg
    assert f'["{param}", "REDACTED"]' in msg

    # Match behavior is unchanged: an exchange carrying the unstripped param still matches only that exact value.
    exact = exchange("GET", "https://eutils.example/entrez/esearch.fcgi", {"db": "pubmed", param: sentinel})
    exact_transport = ReplayTransport([exact])
    assert Client(transport=exact_transport, throttle=Throttle(FakeClock()), environ={"TEST_KEY": sentinel}).request(
        keyed(key_param=param), "GET", "esearch.fcgi", params={"db": "pubmed"}
    ).status_code == 200
    assert exact_transport.pending == []


def test_replay_mismatch_scrubs_echoed_credentials_in_url_query_form_and_json_body(monkeypatch):
    # 1. Custom secret param value echoed in path, another query param, and JSON body (including JSON escapes)
    custom = "SYNTH/key-7f3a"
    t1 = ReplayTransport([], secrets=frozenset({"custom_tok"}))
    with httpx.Client(transport=t1) as c:
        with pytest.raises(LookupError, match="no recorded exchange") as caught1:
            c.post(
                "https://h.example/SYNTH%2Fkey-7f3a/go",
                params={"custom_tok": custom, "echo": custom},
                content=r'{"echo": "SYNTH\/key-7f3a", "u": "\u0053YNTH/key-7f3a"}',
                headers={"Content-Type": "application/json"},
            )
    msg1 = str(caught1.value)
    assert custom not in msg1 and "SYNTH%2Fkey-7f3a" not in msg1 and "key-7f3a" not in msg1
    assert r"\u0053YNTH" not in msg1 and "custom_tok" not in msg1
    shown1 = json.loads(msg1.removeprefix("no recorded exchange left for "))
    assert shown1["url"] == "https://h.example/REDACTED/go"
    assert shown1["query"] == [["echo", "REDACTED"]]
    assert json.loads(shown1["body"]) == {"echo": "REDACTED", "u": "REDACTED"}

    # 2. Bearer Authorization token echoed in query/body
    bearer = "SYNTH-ADS-TOKEN-42"
    t2 = ReplayTransport([])
    with pytest.raises(LookupError, match="no recorded exchange") as caught2:
        Client(transport=t2, throttle=Throttle(FakeClock()), environ={"ADS_DEV_KEY": bearer}).request(
            bearer_route(), "POST", "search/query", params={"q": bearer}, json={"echo": bearer}
        )
    msg2 = str(caught2.value)
    assert bearer not in msg2 and "REDACTED" in msg2
    shown2 = json.loads(msg2.removeprefix("no recorded exchange left for "))
    assert shown2["query"] == [["q", "REDACTED"]]
    assert json.loads(shown2["body"]) == {"echo": "REDACTED"}

    # 3. Form-encoded body carrying a catalog credential parameter and env-var credential echo
    env_key = "SYNTH+NCBI/ENV=99"
    form_key = "SYNTH+FORM/KEY=88"
    monkeypatch.setenv("NCBI_API_KEY", env_key)
    t3 = ReplayTransport([])
    with httpx.Client(transport=t3) as c:
        with pytest.raises(LookupError, match="no recorded exchange") as caught3:
            c.post(
                "https://eutils.example/entrez/esummary.fcgi",
                params={"note": env_key},
                data={"db": "pubmed", "api_key": form_key},
            )
    msg3 = str(caught3.value)
    for leaked in (env_key, form_key, "SYNTH%2BFORM", "SYNTH%2BNCBI"):
        assert leaked not in msg3
    shown3 = json.loads(msg3.removeprefix("no recorded exchange left for "))
    assert shown3["query"] == [["note", "REDACTED"]]
    assert "api_key=REDACTED" in shown3["body"]


def test_replay_mismatch_redaction_survives_catalog_load_monkeypatch(monkeypatch):
    from quarry import catalog as catalog_mod

    class MinimalRoute:
        url = "https://a"

    class MinimalResource:
        routes = (MinimalRoute(),)

    class MinimalCatalog:
        resources = {"a": MinimalResource()}

    # Trigger a replay mismatch while catalog.load is monkeypatched to a minimal test catalog
    with monkeypatch.context() as mp:
        mp.setattr(catalog_mod, "load", lambda *a, **kw: MinimalCatalog())
        with httpx.Client(transport=ReplayTransport([])) as c:
            with pytest.raises(LookupError, match="no recorded exchange"):
                c.get("https://eutils.example/entrez/esearch.fcgi", params={"db": "pubmed"})

    # After monkeypatch restores catalog.load, real catalog credentials must still be redacted
    sentinel = "SYNTH-AFTER-MONKEYPATCH-77"
    with httpx.Client(transport=ReplayTransport([])) as c:
        with pytest.raises(LookupError, match="no recorded exchange") as caught:
            c.get("https://eutils.example/entrez/esearch.fcgi", params={"db": "pubmed", "api_key": sentinel})
    msg = str(caught.value)
    assert sentinel not in msg
    shown = json.loads(msg.removeprefix("no recorded exchange left for "))
    assert shown["query"] == [["api_key", "REDACTED"], ["db", "pubmed"]]

    # A later monkeypatch adding a custom credential param takes effect immediately (no stale cache)
    class CustomRoute:
        key_param = "custom_cat_key"
        key_env = None
        key_header = None

    class CustomResource:
        routes = (CustomRoute(),)

    class CustomCatalog:
        resources = {"custom": CustomResource()}

    custom_val = "SYNTH-CUSTOM-CAT-88"
    with monkeypatch.context() as mp:
        mp.setattr(catalog_mod, "load", lambda *a, **kw: CustomCatalog())
        with httpx.Client(transport=ReplayTransport([])) as c:
            with pytest.raises(LookupError, match="no recorded exchange") as caught_custom:
                c.get("https://custom.example/api", params={"custom_cat_key": custom_val})
    msg_custom = str(caught_custom.value)
    assert custom_val not in msg_custom
    shown_custom = json.loads(msg_custom.removeprefix("no recorded exchange left for "))
    assert shown_custom["query"] == [["custom_cat_key", "REDACTED"]]
