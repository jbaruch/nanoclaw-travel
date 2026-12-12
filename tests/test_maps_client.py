"""Tests for skills/flight-assist/maps_client.py.

Mocks `urllib.request.urlopen` so the tests exercise URL building,
response parsing, and error branching without touching the live Google
Maps Distance Matrix API. Synthetic fixtures only (no real API keys,
fixture address strings).
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.parse
from email.message import Message
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "skills" / "flight-assist"))

from maps_client import MapsClient, MapsError, TomTomClient, TravelTime  # noqa: E402

SYNTH_KEY = "AIzaSy_synthetic_test_key"
SYNTH_TOMTOM_KEY = "synthetic_tomtom_test_key"


class _FakeResponse:
    """Stand-in for the urlopen context manager: yields .read()."""

    def __init__(self, body: bytes):
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _ok_response(
    *,
    duration_value: int = 1800,
    in_traffic_value: int | None = 2400,
    distance_value: int = 60000,
    origin_resolved: str = "1 Fixture Loop, Cupertino, CA 95014, USA",
    destination_resolved: str = "San Francisco International Airport, San Francisco, CA, USA",
) -> _FakeResponse:
    element: dict = {
        "status": "OK",
        "duration": {"text": "30 mins", "value": duration_value},
        "distance": {"text": "60 km", "value": distance_value},
    }
    if in_traffic_value is not None:
        element["duration_in_traffic"] = {"text": "40 mins", "value": in_traffic_value}
    body = json.dumps(
        {
            "status": "OK",
            "origin_addresses": [origin_resolved],
            "destination_addresses": [destination_resolved],
            "rows": [{"elements": [element]}],
        }
    ).encode()
    return _FakeResponse(body)


def _error_response(status: str, error_message: str = "synthetic error") -> _FakeResponse:
    body = json.dumps({"status": status, "error_message": error_message}).encode()
    return _FakeResponse(body)


@pytest.fixture(autouse=True)
def daily_state(monkeypatch, tmp_path):
    monkeypatch.setenv("FLIGHT_ASSIST_STATE_DIR", str(tmp_path))


@pytest.fixture
def client() -> MapsClient:
    return MapsClient(SYNTH_KEY, timeout=5.0)


def test_from_env_raises_when_key_unset(monkeypatch):
    monkeypatch.delenv("GOOGLE_MAPS_API_KEY", raising=False)
    with pytest.raises(ValueError, match="GOOGLE_MAPS_API_KEY"):
        MapsClient.from_env()


def test_from_env_uses_key_from_env_var(monkeypatch):
    """A from_env-constructed client sends the env-var key in the URL."""
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", SYNTH_KEY)
    captured_urls = []

    def fake_urlopen(request, **kwargs):
        captured_urls.append(request.full_url)
        return _ok_response()

    c = MapsClient.from_env()
    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        c.travel_time(origin="home", destination="SFO")

    assert len(captured_urls) == 1
    parsed = urllib.parse.urlparse(captured_urls[0])
    params = dict(urllib.parse.parse_qsl(parsed.query))
    assert params["key"] == SYNTH_KEY


def test_constructor_rejects_empty_key():
    with pytest.raises(ValueError, match="empty"):
        MapsClient("")


def test_travel_time_rejects_empty_origin(client):
    with pytest.raises(ValueError, match="origin and destination"):
        client.travel_time(origin="", destination="SFO")
    assert client.distance_matrix_attempts == 0


def test_travel_time_rejects_empty_destination(client):
    with pytest.raises(ValueError, match="origin and destination"):
        client.travel_time(origin="home", destination="")


def test_travel_time_success_with_traffic(client):
    with patch("urllib.request.urlopen", return_value=_ok_response()):
        result = client.travel_time(
            origin="1 Fixture Loop, Cupertino, CA", destination="SFO airport"
        )

    assert isinstance(result, TravelTime)
    assert result.duration_seconds == 1800
    assert result.in_traffic_seconds == 2400
    assert result.traffic_factor == pytest.approx(2400 / 1800)
    assert result.distance_meters == 60000
    assert "Cupertino" in result.origin_resolved
    assert "Francisco" in result.destination_resolved
    assert result.source == "google"


def test_travel_time_without_traffic_block(client):
    """When the API omits duration_in_traffic, fall back to free-flow values."""
    with patch("urllib.request.urlopen", return_value=_ok_response(in_traffic_value=None)):
        result = client.travel_time(origin="home", destination="SFO")

    assert result.duration_seconds == 1800
    assert result.in_traffic_seconds is None
    assert result.traffic_factor == 1.0


def test_travel_time_url_carries_traffic_args(client):
    """departure_time=now and traffic_model=best_guess must be on every request."""
    captured_urls = []

    def fake_urlopen(request, **kwargs):
        captured_urls.append(request.full_url)
        return _ok_response()

    with patch("urllib.request.urlopen", side_effect=fake_urlopen):
        client.travel_time(origin="home", destination="SFO airport")

    parsed = urllib.parse.urlparse(captured_urls[0])
    params = dict(urllib.parse.parse_qsl(parsed.query))
    assert params["origins"] == "home"
    assert params["destinations"] == "SFO airport"
    assert params["departure_time"] == "now"
    assert params["traffic_model"] == "best_guess"
    assert params["key"] == SYNTH_KEY


def test_top_level_error_raises_maps_error(client):
    with patch("urllib.request.urlopen", return_value=_error_response("REQUEST_DENIED")):
        with pytest.raises(MapsError) as exc_info:
            client.travel_time(origin="home", destination="SFO")
    assert exc_info.value.status == "REQUEST_DENIED"


def test_element_level_error_raises_maps_error(client):
    """An OK top-level status with a per-element NOT_FOUND surfaces as MapsError."""
    body = json.dumps(
        {
            "status": "OK",
            "origin_addresses": [""],
            "destination_addresses": [""],
            "rows": [{"elements": [{"status": "NOT_FOUND"}]}],
        }
    ).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(body)):
        with pytest.raises(MapsError) as exc_info:
            client.travel_time(origin="nowhere", destination="SFO")
    assert exc_info.value.status == "NOT_FOUND"


def test_zero_results_element_raises_maps_error(client):
    """ZERO_RESULTS at the element level (e.g., no driving route) surfaces as MapsError."""
    body = json.dumps(
        {
            "status": "OK",
            "origin_addresses": ["origin"],
            "destination_addresses": ["destination"],
            "rows": [{"elements": [{"status": "ZERO_RESULTS"}]}],
        }
    ).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(body)):
        with pytest.raises(MapsError) as exc_info:
            client.travel_time(origin="origin", destination="destination")
    assert exc_info.value.status == "ZERO_RESULTS"


def test_malformed_response_no_rows_raises_maps_error(client):
    body = json.dumps(
        {"status": "OK", "origin_addresses": [], "destination_addresses": [], "rows": []}
    ).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(body)):
        with pytest.raises(MapsError) as exc_info:
            client.travel_time(origin="home", destination="SFO")
    assert exc_info.value.status == "MALFORMED_RESPONSE"


def test_malformed_response_missing_duration_raises_maps_error(client):
    """An OK element without duration is structurally invalid."""
    body = json.dumps(
        {
            "status": "OK",
            "origin_addresses": ["origin"],
            "destination_addresses": ["destination"],
            "rows": [{"elements": [{"status": "OK", "distance": {"value": 100}}]}],
        }
    ).encode()
    with patch("urllib.request.urlopen", return_value=_FakeResponse(body)):
        with pytest.raises(MapsError) as exc_info:
            client.travel_time(origin="origin", destination="destination")
    assert exc_info.value.status == "MALFORMED_RESPONSE"


# --- TomTom backup -------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "is_quota"),
    [
        (MapsError("OVER_QUERY_LIMIT", "synthetic"), True),
        (urllib.error.HTTPError("https://fixture.invalid", 429, "quota", Message(), None), True),
        (MapsError("REQUEST_DENIED", "not quota: OVER_QUERY_LIMIT"), False),
        (urllib.error.URLError("synthetic timeout"), False),
    ],
)
def test_both_quota_callbacks_observe_google_before_successful_fallback(error, is_quota):
    backup = TomTomClient(SYNTH_TOMTOM_KEY)
    client = MapsClient(SYNTH_KEY, tomtom=backup)
    drive_callback = MagicMock()
    flight_callback = MagicMock()
    estimate = TravelTime(600, 600, 1.0, 10000, "home", "airport", "tomtom")

    def fallback(origin, destination):
        if is_quota:
            drive_callback.assert_called_once_with()
            flight_callback.assert_called_once_with("google")
        else:
            drive_callback.assert_not_called()
            flight_callback.assert_not_called()
        return estimate

    with (
        patch.object(client, "_google_travel_time", side_effect=error) as google,
        patch.object(backup, "travel_time", side_effect=fallback) as tomtom,
    ):
        assert client.routing_providers == ("google", "tomtom")
        assert (
            client.travel_time(
                "home", "airport", on_google_quota=drive_callback, on_quota=flight_callback
            )
            is estimate
        )
        google.assert_called_once_with("home", "airport")
        tomtom.assert_called_once_with("home", "airport")


def test_both_tomtom_only_interfaces_report_429_to_flight_only():
    backup = TomTomClient(SYNTH_TOMTOM_KEY)
    client = MapsClient(SYNTH_KEY, tomtom=backup)
    drive_callback = MagicMock()
    flight_callback = MagicMock()
    quota = urllib.error.HTTPError("https://fixture.invalid", 429, "quota", Message(), None)
    with (
        patch.object(client, "_google_travel_time") as google,
        patch.object(backup, "travel_time", side_effect=quota) as tomtom,
    ):
        with pytest.raises(urllib.error.HTTPError) as drive_error:
            client.travel_time(
                "home", "airport", skip_provider="google", on_google_quota=drive_callback
            )
        with pytest.raises(urllib.error.HTTPError) as flight_error:
            client.travel_time("home", "airport", only_provider="tomtom", on_quota=flight_callback)
        assert drive_error.value is flight_error.value is quota
        google.assert_not_called()
        assert tomtom.call_count == 2
        drive_callback.assert_not_called()
        flight_callback.assert_called_once_with("tomtom")


def test_google_only_reports_quota_without_falling_back():
    backup = TomTomClient(SYNTH_TOMTOM_KEY)
    client = MapsClient(SYNTH_KEY, tomtom=backup)
    report = MagicMock()
    quota = MapsError("OVER_QUERY_LIMIT", "synthetic")
    with (
        patch.object(client, "_google_travel_time", side_effect=quota) as google,
        patch.object(backup, "travel_time") as tomtom,
        pytest.raises(MapsError) as caught,
    ):
        client.travel_time("home", "airport", only_provider="google", on_quota=report)
    assert caught.value is quota
    google.assert_called_once_with("home", "airport")
    tomtom.assert_not_called()
    report.assert_called_once_with("google")


def test_skip_google_without_tomtom_does_not_dispatch(client):
    with pytest.raises(MapsError) as caught:
        client.travel_time("home", "airport", skip_provider="google")
    assert caught.value.status == "NO_BACKUP"
    assert client.routing_providers == ("google",)
    assert client.distance_matrix_attempts == 0


def _tomtom_geocode_response(
    *,
    lat: float = 36.0,
    lon: float = -86.7,
    resolved: str = "1040 Fixture Creek Dr, Arrington, TN 37014",
) -> _FakeResponse:
    body = json.dumps(
        {
            "results": [
                {
                    "position": {"lat": lat, "lon": lon},
                    "address": {"freeformAddress": resolved},
                }
            ]
        }
    ).encode()
    return _FakeResponse(body)


def _tomtom_route_response(
    *,
    travel_time_value: int = 2400,
    no_traffic_value: int | None = 1800,
    length_value: int = 60000,
) -> _FakeResponse:
    summary: dict = {
        "travelTimeInSeconds": travel_time_value,
        "trafficDelayInSeconds": 0,
        "lengthInMeters": length_value,
    }
    if no_traffic_value is not None:
        summary["noTrafficTravelTimeInSeconds"] = no_traffic_value
    body = json.dumps({"routes": [{"summary": summary}]}).encode()
    return _FakeResponse(body)


def _tomtom_dispatch(
    *,
    geocode: _FakeResponse | None = None,
    route: _FakeResponse | None = None,
    google: _FakeResponse | Exception | None = None,
    captured: list | None = None,
):
    """Build a urlopen fake that routes by endpoint in the request URL.

    Geocode is requested twice (origin, destination) per travel_time;
    the same `geocode` response is returned for both.
    """

    def fake_urlopen(request, **kwargs):
        url = request.full_url
        if captured is not None:
            captured.append(url)
        if "distancematrix" in url:
            if isinstance(google, Exception):
                raise google
            return google
        if "/geocode/" in url:
            return geocode
        if "calculateRoute" in url:
            return route
        raise AssertionError(f"unexpected URL in test: {url}")

    return fake_urlopen


@pytest.fixture
def tomtom() -> TomTomClient:
    return TomTomClient(SYNTH_TOMTOM_KEY, timeout=5.0)


def test_tomtom_from_env_raises_when_key_unset(monkeypatch):
    monkeypatch.delenv("TOMTOM_API_KEY", raising=False)
    with pytest.raises(ValueError, match="TOMTOM_API_KEY"):
        TomTomClient.from_env()


def test_tomtom_constructor_rejects_empty_key():
    with pytest.raises(ValueError, match="empty"):
        TomTomClient("")


def test_tomtom_travel_time_success(tomtom):
    fake = _tomtom_dispatch(
        geocode=_tomtom_geocode_response(),
        route=_tomtom_route_response(),
    )
    with patch("urllib.request.urlopen", side_effect=fake):
        result = tomtom.travel_time(origin="home", destination="BNA airport")

    assert result.source == "tomtom"
    assert result.duration_seconds == 1800
    assert result.in_traffic_seconds == 2400
    assert result.traffic_factor == pytest.approx(2400 / 1800)
    assert result.distance_meters == 60000
    assert "Arrington" in result.origin_resolved


def test_tomtom_geocodes_both_endpoints_then_routes(tomtom):
    """Each travel_time is geocode(origin) + geocode(dest) + one route call."""
    captured: list = []
    fake = _tomtom_dispatch(
        geocode=_tomtom_geocode_response(),
        route=_tomtom_route_response(),
        captured=captured,
    )
    with patch("urllib.request.urlopen", side_effect=fake):
        tomtom.travel_time(origin="home", destination="BNA airport")

    geocodes = [u for u in captured if "/geocode/" in u]
    routes = [u for u in captured if "calculateRoute" in u]
    assert len(geocodes) == 2
    assert len(routes) == 1
    route_params = dict(urllib.parse.parse_qsl(urllib.parse.urlparse(routes[0]).query))
    assert route_params["traffic"] == "true"
    assert route_params["travelMode"] == "car"
    assert route_params["computeTravelTimeFor"] == "all"
    assert route_params["key"] == SYNTH_TOMTOM_KEY


def test_tomtom_no_free_flow_baseline_sets_in_traffic_none(tomtom):
    """Without noTrafficTravelTimeInSeconds there is no traffic split."""
    fake = _tomtom_dispatch(
        geocode=_tomtom_geocode_response(),
        route=_tomtom_route_response(no_traffic_value=None),
    )
    with patch("urllib.request.urlopen", side_effect=fake):
        result = tomtom.travel_time(origin="home", destination="BNA")

    assert result.duration_seconds == 2400
    assert result.in_traffic_seconds is None
    assert result.traffic_factor == 1.0


@pytest.mark.parametrize("payload", [{"results": []}, {}])
def test_tomtom_geocode_zero_results_raises(tomtom, payload):
    empty = _FakeResponse(json.dumps(payload).encode())
    fake = _tomtom_dispatch(geocode=empty)
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(MapsError) as exc_info:
            tomtom.travel_time(origin="nowhere", destination="BNA")
    assert exc_info.value.status == "TOMTOM_GEOCODE_ZERO_RESULTS"
    assert exc_info.value.definitive_no_route is ("results" in payload)


@pytest.mark.parametrize("payload", [{"routes": []}, {}])
def test_tomtom_no_route_raises(tomtom, payload):
    no_route = _FakeResponse(json.dumps(payload).encode())
    fake = _tomtom_dispatch(
        geocode=_tomtom_geocode_response(),
        route=no_route,
    )
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(MapsError) as exc_info:
            tomtom.travel_time(origin="home", destination="island")
    assert exc_info.value.status == "TOMTOM_ZERO_RESULTS"
    assert exc_info.value.definitive_no_route is ("routes" in payload)


def test_tomtom_rejects_empty_origin(tomtom):
    with pytest.raises(ValueError, match="origin and destination"):
        tomtom.travel_time(origin="", destination="BNA")


# --- Google → TomTom fallback orchestration ------------------------------


def test_no_backup_propagates_google_error(client):
    """A Google-only client (no TomTom) surfaces the Google MapsError."""
    with patch("urllib.request.urlopen", return_value=_error_response("OVER_QUERY_LIMIT")):
        with pytest.raises(MapsError) as exc_info:
            client.travel_time(origin="home", destination="BNA")
    assert exc_info.value.status == "OVER_QUERY_LIMIT"


def test_fallback_to_tomtom_when_google_fails():
    maps = MapsClient(SYNTH_KEY, timeout=5.0, tomtom=TomTomClient(SYNTH_TOMTOM_KEY, timeout=5.0))
    fake = _tomtom_dispatch(
        google=_error_response("OVER_QUERY_LIMIT"),
        geocode=_tomtom_geocode_response(),
        route=_tomtom_route_response(),
    )
    with patch("urllib.request.urlopen", side_effect=fake):
        result = maps.travel_time(origin="home", destination="BNA airport")

    assert result.source == "tomtom"
    assert result.in_traffic_seconds == 2400


def test_fallback_to_tomtom_when_google_transport_fails():
    """A network failure to Google (URLError), not just a MapsError, triggers fallback."""
    maps = MapsClient(SYNTH_KEY, timeout=5.0, tomtom=TomTomClient(SYNTH_TOMTOM_KEY, timeout=5.0))
    fake = _tomtom_dispatch(
        google=urllib.error.URLError("connection refused"),
        geocode=_tomtom_geocode_response(),
        route=_tomtom_route_response(),
    )
    with patch("urllib.request.urlopen", side_effect=fake) as urlopen:
        result = maps.travel_time(origin="home", destination="BNA airport")
    assert result.source == "tomtom"
    assert urlopen.call_count == 4
    assert maps.distance_matrix_attempts == 1


@pytest.fixture(params=["open", "read"])
def timeout_result(request):
    timeout = TimeoutError("maps timed out")
    if request.param == "open":
        return timeout
    response = MagicMock()
    response.__enter__.return_value.read.side_effect = timeout
    return response


def test_google_timeout_uses_healthy_backup(timeout_result):
    maps = MapsClient(SYNTH_KEY, tomtom=TomTomClient(SYNTH_TOMTOM_KEY))
    with patch(
        "urllib.request.urlopen",
        side_effect=[
            timeout_result,
            _tomtom_geocode_response(),
            _tomtom_geocode_response(),
            _tomtom_route_response(),
        ],
    ):
        result = maps.travel_time(origin="home", destination="BNA")

    assert result.source == "tomtom"
    assert result.in_traffic_seconds == 2400


@pytest.mark.parametrize("backup_call", [0, 1, 2], ids=["origin", "destination", "route"])
def test_tomtom_timeout_combines_both_provider_failures(timeout_result, backup_call):
    maps = MapsClient(SYNTH_KEY, tomtom=TomTomClient(SYNTH_TOMTOM_KEY))
    responses = [_tomtom_geocode_response() for _ in range(backup_call)]
    with patch(
        "urllib.request.urlopen",
        side_effect=[_error_response("REQUEST_DENIED"), *responses, timeout_result],
    ):
        with pytest.raises(MapsError) as exc_info:
            maps.travel_time(origin="home", destination="BNA")

    assert exc_info.value.status == "ALL_PROVIDERS_FAILED"
    assert "Google failed (REQUEST_DENIED" in str(exc_info.value)
    assert "TomTom backup failed (<urlopen error maps timed out>)" in str(exc_info.value)
    transport_error = exc_info.value.__cause__
    assert isinstance(transport_error, urllib.error.URLError)
    assert isinstance(transport_error.reason, TimeoutError)


def test_google_timeout_without_backup_is_url_error(client, timeout_result):
    with patch("urllib.request.urlopen", side_effect=[timeout_result]):
        with pytest.raises(urllib.error.URLError) as exc_info:
            client.travel_time(origin="home", destination="BNA")

    assert isinstance(exc_info.value.reason, TimeoutError)
    assert exc_info.value.__cause__ is exc_info.value.reason


def test_both_providers_fail_raises_combined_error():
    maps = MapsClient(SYNTH_KEY, timeout=5.0, tomtom=TomTomClient(SYNTH_TOMTOM_KEY, timeout=5.0))
    empty_geocode = _FakeResponse(json.dumps({"results": []}).encode())
    fake = _tomtom_dispatch(
        google=_error_response("REQUEST_DENIED"),
        geocode=empty_geocode,
    )
    with patch("urllib.request.urlopen", side_effect=fake):
        with pytest.raises(MapsError) as exc_info:
            maps.travel_time(origin="home", destination="BNA")
    assert exc_info.value.status == "ALL_PROVIDERS_FAILED"
    assert "Google" in str(exc_info.value)
    assert "TomTom" in str(exc_info.value)


def test_google_success_does_not_call_tomtom():
    """When Google answers, TomTom must not be queried at all."""
    maps = MapsClient(SYNTH_KEY, timeout=5.0, tomtom=TomTomClient(SYNTH_TOMTOM_KEY, timeout=5.0))
    captured: list = []
    fake = _tomtom_dispatch(google=_ok_response(), captured=captured)
    with patch("urllib.request.urlopen", side_effect=fake):
        result = maps.travel_time(origin="home", destination="BNA")

    assert result.source == "google"
    assert all("distancematrix" in u for u in captured)


def test_from_env_wires_tomtom_when_key_present(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", SYNTH_KEY)
    monkeypatch.setenv("TOMTOM_API_KEY", SYNTH_TOMTOM_KEY)
    maps = MapsClient.from_env()
    assert maps._tomtom is not None


def test_from_env_no_tomtom_when_key_absent(monkeypatch):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", SYNTH_KEY)
    monkeypatch.delenv("TOMTOM_API_KEY", raising=False)
    maps = MapsClient.from_env()
    assert maps._tomtom is None


def _tomtom_429():
    return urllib.error.HTTPError("https://fixture.invalid", 429, "slow down", Message(), None)


def test_tomtom_retries_a_429_then_succeeds():
    client = TomTomClient(SYNTH_TOMTOM_KEY)
    with (
        patch("maps_client.time.sleep") as sleep,
        patch("maps_client._get_json", side_effect=[_tomtom_429(), {"ok": 1}]) as get,
    ):
        assert client._get("https://fixture.invalid") == {"ok": 1}
    assert get.call_count == 2
    assert 1.0 in [call.args[0] for call in sleep.call_args_list]


def test_tomtom_gives_up_on_a_persistent_429_after_bounded_retries():
    client = TomTomClient(SYNTH_TOMTOM_KEY)
    with (
        patch("maps_client.time.sleep"),
        patch("maps_client._get_json", side_effect=_tomtom_429()) as get,
        pytest.raises(urllib.error.HTTPError) as raised,
    ):
        client._get("https://fixture.invalid")
    assert raised.value.code == 429 and get.call_count == 3


def test_tomtom_does_not_retry_other_http_errors():
    client = TomTomClient(SYNTH_TOMTOM_KEY)
    err = urllib.error.HTTPError("https://fixture.invalid", 500, "boom", Message(), None)
    with (
        patch("maps_client.time.sleep"),
        patch("maps_client._get_json", side_effect=err) as get,
        pytest.raises(urllib.error.HTTPError),
    ):
        client._get("https://fixture.invalid")
    assert get.call_count == 1


def test_tomtom_calls_are_spaced():
    client = TomTomClient(SYNTH_TOMTOM_KEY)
    with patch("maps_client.time.sleep") as sleep, patch("maps_client._get_json", return_value={}):
        client._get("https://fixture.invalid")
        client._get("https://fixture.invalid")
    assert sleep.call_count == 1 and 0 < sleep.call_args.args[0] <= 0.4


@pytest.mark.parametrize("status", ["OVER_QUERY_LIMIT", "OVER_DAILY_LIMIT"])
@pytest.mark.parametrize("element", [False, True])
def test_daily_refusal_survives_new_clients_and_resets_at_pacific_midnight(
    monkeypatch, capsys, status, element
):
    from datetime import UTC, datetime

    import maps_daily

    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", SYNTH_KEY)
    monkeypatch.delenv("TOMTOM_API_KEY", raising=False)
    # Pacific midnight follows 07:59 UTC in winter.
    now = datetime(2026, 1, 16, 7, 59, tzinfo=UTC)

    class Clock:
        @staticmethod
        def now(zone):
            return now.astimezone(zone)

    monkeypatch.setattr(maps_daily, "datetime", Clock)
    refusal = (
        _FakeResponse(
            json.dumps({"status": "OK", "rows": [{"elements": [{"status": status}]}]}).encode()
        )
        if element
        else _error_response(status)
    )
    with patch(
        "urllib.request.urlopen", side_effect=[_ok_response(), refusal, _ok_response()]
    ) as get:
        MapsClient.from_env(caller="flight-assist").travel_time("home", "airport")
        first_sweep = MapsClient.from_env(caller="drive-engine")
        with pytest.raises(MapsError, match=status):
            first_sweep.travel_time("A|B", "C|D|E")
        restarted = MapsClient.from_env(caller="drive-engine")
        restarted._tomtom = TomTomClient(SYNTH_TOMTOM_KEY)
        backup = TravelTime(600, 600, 1, 1000, "home", "airport", "tomtom")
        with patch.object(TomTomClient, "travel_time", return_value=backup):
            assert restarted.travel_time("home", "airport") is backup
        with pytest.raises(MapsError, match="GOOGLE_DAILY_HOLD"):
            restarted.travel_time("home", "airport", only_provider="google")
        assert get.call_count == 2
        assert restarted.distance_matrix_attempts == 0
        assert restarted.distance_matrix_diagnostics() == {
            "pacific_day": "2026-01-15",
            "elements_by_caller": {"flight-assist": 1, "drive-engine": 6},
        }
        now = now.replace(hour=8, minute=0)
        restarted.travel_time("home", "airport")
        assert get.call_count == 3
        assert restarted.distance_matrix_diagnostics() == {
            "pacific_day": "2026-01-16",
            "elements_by_caller": {"drive-engine": 1},
        }
    assert capsys.readouterr().err.count("quota held until midnight Pacific") == 1


@pytest.mark.parametrize("address_resolves", [True, False])
def test_tomtom_retries_unmatched_venue_with_street_address(address_resolves):
    address = "45 Changklan Road, Chiang Mai"
    venue = f"His & Her Tailors House, {address}"
    queried = []
    client = TomTomClient(SYNTH_TOMTOM_KEY)

    def get(request, **_):
        url = urllib.parse.urlsplit(request.full_url)
        if "/geocode/" in url.path:
            query = urllib.parse.unquote(url.path.rsplit("/", 1)[1].removesuffix(".json"))
            queried.append(query)
            if query == address and address_resolves:
                return _tomtom_geocode_response(resolved=address)
            return _FakeResponse(b'{"results": []}')
        return _tomtom_route_response()

    with patch("urllib.request.urlopen", side_effect=get), patch("time.sleep"):
        if address_resolves:
            assert client.travel_time("18.7,98.9", venue).destination_resolved == address
        else:
            with pytest.raises(MapsError, match="TOMTOM_GEOCODE_ZERO_RESULTS"):
                client.travel_time("18.7,98.9", venue)
    assert queried == [venue, address]


def test_bad_daily_store_skips_google(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", SYNTH_KEY)
    (tmp_path / "maps-daily.sqlite3").write_text("invalid database", encoding="utf-8")
    client = MapsClient.from_env()
    with patch("urllib.request.urlopen") as get, pytest.raises(MapsError, match="admission state"):
        client.travel_time("home", "airport", only_provider="google")
    get.assert_not_called()
    assert client.distance_matrix_diagnostics() is None
    assert capsys.readouterr().err.count("daily state unavailable") == 1
