"""Server-level tests for tool input validation, helpers, and lazy client init."""
from __future__ import annotations

import json

import pytest
import responses

import callrail_mcp.server as server_mod
from callrail_mcp.client import CallRailClient
from callrail_mcp.server import (
    VALID_SOURCE_TYPES,
    _clamp_per_page,
    _clean_tag_list,
    _date_window,  # noqa: F401 (used by v0.4.7 regression test)
    _require_non_empty,
    _validate_area_code,
    _validate_date,
    _validate_id_shape,
    _validate_length,
    _validate_phone,
    _validate_pool_size,
    _validate_tracker_status,
    _validate_window,
)

# Re-export for use in v0.4.6 tests
__all__ = ["_clean_tag_list"]


@pytest.fixture
def server_with_mock_client(monkeypatch: pytest.MonkeyPatch) -> None:
    """Install a real CallRailClient (no retries) backed by `responses` mocks.

    Use the `responses` decorator on individual tests to register URL stubs.
    """
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    # v1.3.0: the env override would bypass every a.json stub below if a
    # developer's shell happened to export it.
    monkeypatch.delenv("CALLRAIL_ACCOUNT_ID", raising=False)
    server_mod._client = CallRailClient(max_retries=0)


@pytest.fixture(autouse=True)
def _reset_module_warning_dedup_state() -> None:
    """v0.5.3 (audit r4 F4): `_pick_account_tz` dedupes warnings via
    module-level sets. Reset them before EACH test so warning-asserting
    tests aren't polluted by earlier tests' fixtures (pytest doesn't
    guarantee test order)."""
    if hasattr(server_mod, "_warned_tzs"):
        server_mod._warned_tzs.clear()
    if hasattr(server_mod, "_warned_multi_tz_signature"):
        server_mod._warned_multi_tz_signature.clear()

# ---- helpers ----

def test_clamp_per_page_floor_and_ceiling() -> None:
    assert _clamp_per_page(0) == 1
    assert _clamp_per_page(-5) == 1
    assert _clamp_per_page(1) == 1
    assert _clamp_per_page(100) == 100
    assert _clamp_per_page(250) == 250
    assert _clamp_per_page(300) == 250
    assert _clamp_per_page(99999) == 250


def test_clean_tag_list_filters_and_dedupes() -> None:
    assert _clean_tag_list(["a", "", "b", "  ", "a", " c "]) == ["a", "b", "c"]
    assert _clean_tag_list([]) == []
    assert _clean_tag_list(None) == []
    assert _clean_tag_list(["", "  ", "\t"]) == []


def test_validate_date_accepts_iso() -> None:
    ok, msg = _validate_date("2026-04-23", "start_date")
    assert ok and msg == ""


def test_validate_date_rejects_garbage() -> None:
    ok, msg = _validate_date("not-a-date", "start_date")
    assert not ok
    assert "start_date" in msg

    ok, msg = _validate_date("2026/04/23", "start_date")  # wrong separator
    assert not ok

    ok, msg = _validate_date("2026-13-99", "start_date")  # impossible date
    assert not ok


def test_validate_date_treats_empty_as_not_provided() -> None:
    ok, _ = _validate_date("", "start_date")
    assert ok


def test_validate_window_rejects_swapped_dates() -> None:
    ok, msg = _validate_window(None, "2026-04-23", "2026-04-01")
    assert not ok
    assert "before start_date" in msg


def test_validate_window_rejects_negative_days() -> None:
    ok, msg = _validate_window(-7, None, None)
    assert not ok
    assert "negative" in msg


def test_date_window_ignores_zero_or_negative_days() -> None:
    """days=0 should NOT silently include the entire history."""
    assert _date_window(0, None, None) == {}
    assert _date_window(-5, None, None) == {}
    # Positive value still works.
    out = _date_window(7, None, None)
    assert "start_date" in out and "end_date" in out


# ---- lazy client init ----

def test_module_imports_without_api_key(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    """Critical: importing the server module must NOT require an API key.

    This exercise simulates a clean environment and ensures we don't regress
    the lazy-init behavior.
    """
    monkeypatch.delenv("CALLRAIL_API_KEY", raising=False)
    monkeypatch.setenv("CALLRAIL_API_KEY_FILE", str(tmp_path / "nonexistent"))

    # Reset the singleton so get_client would build fresh.
    server_mod._client = None

    # Module attributes are accessible without instantiating the client.
    assert hasattr(server_mod, "list_calls")
    assert hasattr(server_mod, "get_client")
    # Calling get_client() WOULD raise (no key available); but importing
    # / referencing the proxy does not.
    assert server_mod.client is not None


# ---- search_calls_by_number guard ----

def test_search_phone_rejects_empty_input(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None  # force lazy rebuild
    out = json.loads(server_mod.search_calls_by_number(phone_number=""))
    assert out["error"] is True
    assert "at least 7 digits" in out["message"]


def test_search_phone_rejects_letters_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.search_calls_by_number(phone_number="abcdef"))
    assert out["error"] is True
    assert "at least 7 digits" in out["message"]


def test_search_phone_rejects_too_few_digits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.search_calls_by_number(phone_number="123-45"))
    assert out["error"] is True
    assert "at least 7 digits" in out["message"]


# ---- empty tag list guard ----

def test_add_call_tags_rejects_empty_list(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.add_call_tags(call_id="CAL_x", tags=[]))
    assert out["error"] is True

    out2 = json.loads(server_mod.add_call_tags(call_id="CAL_x", tags=["", "  "]))
    assert out2["error"] is True


# ---- update_call no-op guard ----

def test_update_call_with_no_fields_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_call(call_id="CAL_x"))
    assert out["error"] is True
    assert "No fields supplied" in out["message"]


# ============================================================
# Tracker validation helpers (pure functions, no env required)
# ============================================================

def test_require_non_empty() -> None:
    ok, msg = _require_non_empty("hello", "name")
    assert ok and msg == ""
    ok, msg = _require_non_empty("", "name")
    assert not ok and "name" in msg
    ok, msg = _require_non_empty("   ", "name")
    assert not ok and "name" in msg
    ok, msg = _require_non_empty(None, "name")
    assert not ok and "name" in msg


@pytest.mark.parametrize("phone,ok", [
    ("+14125551234", True),
    ("14125551234", True),
    ("+18005551234", True),
    ("18005551234", True),
    ("4125551234", True),       # 10 digits, no plus
    ("+44123456789012", True),  # 14 digits w/ plus
    ("412555", False),           # too short
    ("garbage", False),          # non-digits
    ("+1-412-555-1234", False),  # dashes break it (CallRail wants no formatting)
    ("+1 412 555 1234", False),  # spaces break it
    ("", False),
])
def test_validate_phone(phone: str, ok: bool) -> None:
    got_ok, _msg = _validate_phone(phone, "destination_number")
    assert got_ok is ok


@pytest.mark.parametrize("ac,ok", [
    ("412", True),
    ("800", True),
    ("4125", False),  # 4 digits
    ("41", False),    # 2 digits
    ("abc", False),
    ("", False),
    ("4-1", False),
])
def test_validate_area_code(ac: str, ok: bool) -> None:
    got_ok, _ = _validate_area_code(ac)
    assert got_ok is ok


@pytest.mark.parametrize("size,ok", [
    # CallRail enforces 4-50 for session pools (docs + live 400 otherwise).
    (4, True), (10, True), (50, True),
    (0, False), (-1, False), (1, False), (3, False), (51, False), (10000, False),
])
def test_validate_pool_size(size: int, ok: bool) -> None:
    got_ok, _ = _validate_pool_size(size)
    assert got_ok is ok


def test_validate_length() -> None:
    ok, _ = _validate_length("ok", "name", 10)
    assert ok
    ok, msg = _validate_length("A" * 11, "name", 10)
    assert not ok and "exceeds max" in msg


def test_validate_tracker_status() -> None:
    assert _validate_tracker_status(None)[0]
    assert _validate_tracker_status("")[0]
    assert _validate_tracker_status("active")[0]
    assert _validate_tracker_status("disabled")[0]
    ok, msg = _validate_tracker_status("garbage")
    assert not ok and "garbage" in msg


@pytest.mark.parametrize("value,ok", [
    ("TRK019abc123", True),
    ("COM019abc123", True),
    ("TRK_xyz/admin", False),           # slash = multi-segment
    ("TRK_xyz/../../admin", False),     # deeper slash injection
    (".", False),                        # dots-only
    ("..", False),                       # dots-only
    ("...", False),                      # dots-only (the ..json slipway)
    ("   .", False),                     # whitespace + dot
])
def test_validate_id_shape_no_prefix(value: str, ok: bool) -> None:
    got_ok, _ = _validate_id_shape(value, "tracker_id")
    assert got_ok is ok


def test_validate_id_shape_with_prefix() -> None:
    ok, _ = _validate_id_shape("TRK_x", "tracker_id", prefix="TRK")
    assert ok
    ok, msg = _validate_id_shape("COM_x", "tracker_id", prefix="TRK")
    assert not ok and "TRK" in msg


def test_valid_source_types_includes_live_observed() -> None:
    """Round 2 live stress across 5 companies found Facebook + Bing ads
    using these source types. If they get removed, legitimate tracker
    creation breaks."""
    assert "facebook_all" in VALID_SOURCE_TYPES
    assert "bing_all" in VALID_SOURCE_TYPES


# ============================================================
# list_trackers + get_tracker validation
# ============================================================

def test_list_trackers_rejects_invalid_status(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.list_trackers(status="garbage"))
    assert out["error"] is True
    assert "garbage" in out["message"]


def test_get_tracker_rejects_empty_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.get_tracker(tracker_id=""))
    assert out["error"] is True
    assert "tracker_id" in out["message"]

    out2 = json.loads(server_mod.get_tracker(tracker_id="   "))
    assert out2["error"] is True


# ============================================================
# create_tracker validation: billing + required + format + conflicts
# ============================================================

def _create_call(monkeypatch: pytest.MonkeyPatch, **overrides) -> dict:
    """Build a baseline create_tracker call and apply overrides; return parsed JSON."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    base = dict(
        name="Test Tracker",
        company_id="COM1",
        destination_number="+14129548337",
        confirm_billing=True,
        type="source",
        source_type="all",
        area_code="412",
    )
    base.update(overrides)
    return json.loads(server_mod.create_tracker(**base))


def test_create_tracker_blocks_without_billing_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _create_call(monkeypatch, confirm_billing=False)
    assert out["error"] is True
    assert "confirm_billing" in out["message"]


def test_create_tracker_rejects_empty_name(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, name="")
    assert out["error"] is True
    assert "name" in out["message"]


def test_create_tracker_rejects_empty_company_id(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, company_id="")
    assert out["error"] is True
    assert "company_id" in out["message"]


def test_create_tracker_rejects_empty_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, destination_number="")
    assert out["error"] is True


def test_create_tracker_rejects_oversize_name(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, name="A" * 256)
    assert out["error"] is True
    assert "name" in out["message"] and "256" in out["message"]


def test_create_tracker_rejects_oversize_whisper(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, whisper_message="W" * 501)
    assert out["error"] is True
    assert "whisper" in out["message"].lower()


def test_create_tracker_rejects_oversize_greeting(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, greeting_text="G" * 501)
    assert out["error"] is True
    assert "greeting" in out["message"].lower()


def test_create_tracker_rejects_garbage_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, destination_number="not-a-phone")
    assert out["error"] is True


def test_create_tracker_rejects_dashed_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, destination_number="412-555-1234")
    assert out["error"] is True


def test_create_tracker_rejects_unknown_type(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, type="garbage")
    assert out["error"] is True
    assert "type" in out["message"]


def test_create_tracker_rejects_unknown_source_type(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, source_type="google_ads")
    assert out["error"] is True
    assert "source_type" in out["message"]


def test_create_tracker_rejects_toll_free_with_area_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """C1-style flag conflict: toll_free + area_code is ambiguous."""
    out = _create_call(monkeypatch, toll_free=True, area_code="412")
    assert out["error"] is True
    assert "both" in out["message"].lower()


def test_create_tracker_source_requires_area_or_toll_free(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _create_call(monkeypatch, area_code=None, toll_free=False)
    assert out["error"] is True
    assert "area_code" in out["message"] or "toll_free" in out["message"]


def test_create_tracker_rejects_letters_in_area_code(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, area_code="abc")
    assert out["error"] is True
    assert "area_code" in out["message"]


def test_create_tracker_rejects_4digit_area_code(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, area_code="4125")
    assert out["error"] is True


def test_create_tracker_session_requires_pool_size(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, type="session", area_code="412", pool_size=None)
    assert out["error"] is True
    assert "pool_size" in out["message"]


def test_create_tracker_session_rejects_zero_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, type="session", area_code="412", pool_size=0)
    assert out["error"] is True


def test_create_tracker_session_rejects_negative_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _create_call(monkeypatch, type="session", area_code="412", pool_size=-5)
    assert out["error"] is True


def test_create_tracker_session_rejects_huge_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    """Safety cap prevents accidental 5-figure provisioning bills."""
    out = _create_call(monkeypatch, type="session", area_code="412", pool_size=10000)
    assert out["error"] is True
    assert "50" in out["message"]


# ============================================================
# update_tracker validation, including C1 (greeting_text alone)
# ============================================================

def test_update_tracker_rejects_empty_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_tracker(tracker_id=""))
    assert out["error"] is True


def test_update_tracker_rejects_no_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1"))
    assert out["error"] is True
    assert "No fields supplied" in out["message"]


def test_update_tracker_rejects_empty_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", name=""))
    assert out["error"] is True
    assert "name" in out["message"]


def test_update_tracker_rejects_empty_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", destination_number=""))
    assert out["error"] is True


def test_update_tracker_rejects_garbage_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(
        server_mod.update_tracker(tracker_id="TRK1", destination_number="not-a-phone")
    )
    assert out["error"] is True


@responses.activate
def test_update_tracker_greeting_text_alone_merges_current_call_flow(
    server_with_mock_client,
) -> None:
    """CallRail's PUT replaces the whole call_flow object. v0.3.2 refused
    greeting_text without destination_number; v1.3.0 reads the current flow
    and merges, so the destination and recording flag survive."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "call_flow": {
            "type": "basic", "recording_enabled": True,
            "destination_number": "+14129548337",
            "greeting_text": None, "greeting_recording_url": None,
        }},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1"},
        status=200,
    )
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", greeting_text="Hello"))
    assert out.get("error") is not True
    body = json.loads(responses.calls[-1].request.body)
    assert body == {"call_flow": {
        "type": "basic", "recording_enabled": True,
        "destination_number": "+14129548337",
        "greeting_text": "Hello", "greeting_recording_url": None,
    }}


def test_update_tracker_oversize_name_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", name="A" * 256))
    assert out["error"] is True


# ============================================================
# delete_tracker validation
# ============================================================

def test_delete_tracker_rejects_empty_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.delete_tracker(tracker_id=""))
    assert out["error"] is True


# ============================================================
# Happy-path tests using `responses` library to mock CallRail.
# Verify the request body shape we send is what we expect.
# ============================================================

@responses.activate
def test_create_tracker_source_local_happy_path(server_with_mock_client) -> None:
    """End-to-end: build the request body correctly for a local source tracker."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"id": "TRK_NEW", "name": "Test Tracker"},
        status=201,
    )
    out = json.loads(
        server_mod.create_tracker(
            name="Test Tracker",
            company_id="COM1",
            destination_number="+14129548337",
            confirm_billing=True,
            area_code="412",
            whisper_message="Test lead",
        )
    )
    assert "TRK_NEW" in json.dumps(out)
    # Inspect what we POSTed.
    body = json.loads(responses.calls[1].request.body)
    assert body["name"] == "Test Tracker"
    assert body["company_id"] == "COM1"
    assert body["type"] == "source"
    assert body["destination_number"] == "+14129548337"
    assert body["call_flow"]["destination_number"] == "+14129548337"
    assert body["call_flow"]["type"] == "basic"
    assert body["call_flow"]["recording_enabled"] is True
    assert body["source"]["type"] == "all"
    assert body["tracking_number"] == {"area_code": "412"}
    assert body["whisper_message"] == "Test lead"
    assert body["sms_enabled"] is True


@responses.activate
def test_create_tracker_session_pool_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"id": "TRK_POOL"},
        status=201,
    )
    json.loads(
        server_mod.create_tracker(
            name="DNI Pool",
            company_id="COM1",
            destination_number="+14129548337",
            confirm_billing=True,
            type="session",
            area_code="412",
            pool_size=8,
        )
    )
    body = json.loads(responses.calls[1].request.body)
    # Session schema per CallRail "Creating a Session Tracker": top-level
    # pool_size, constraints under pool_numbers, required source. The old
    # shape (pool_size nested in tracking_number) returned a 400.
    assert body["type"] == "session"
    assert body["pool_size"] == 8
    assert body["pool_numbers"]["area_code"] == "412"
    assert body["pool_numbers"]["local"] == "+14129548337"
    assert "tracking_number" not in body
    assert body["source"] == "all"


@responses.activate
def test_create_tracker_toll_free_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"id": "TRK_TF"},
        status=201,
    )
    json.loads(
        server_mod.create_tracker(
            name="Toll Free",
            company_id="COM1",
            destination_number="+14129548337",
            confirm_billing=True,
            toll_free=True,
        )
    )
    body = json.loads(responses.calls[1].request.body)
    assert body["tracking_number"] == {"toll_free": True}
    assert "area_code" not in body["tracking_number"]


@responses.activate
def test_update_tracker_name_only_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "name": "New Name"},
        status=200,
    )
    json.loads(server_mod.update_tracker(tracker_id="TRK1", name="New Name"))
    body = json.loads(responses.calls[1].request.body)
    assert body == {"name": "New Name"}


@responses.activate
def test_update_tracker_greeting_with_destination_happy_path(
    server_with_mock_client,
) -> None:
    """C1 fix verified: greeting_text + destination_number works."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "call_flow": {
            "type": "basic", "recording_enabled": False,
            "destination_number": "+14125550000", "greeting_text": None,
        }},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1"},
        status=200,
    )
    json.loads(
        server_mod.update_tracker(
            tracker_id="TRK1",
            destination_number="+14129548337",
            greeting_text="Welcome",
        )
    )
    body = json.loads(responses.calls[2].request.body)
    assert body["call_flow"]["recording_enabled"] is False  # carried over from the current flow
    # Both destination_number AND greeting_text are inside the same call_flow.
    assert body["call_flow"]["destination_number"] == "+14129548337"
    assert body["call_flow"]["greeting_text"] == "Welcome"


@responses.activate
def test_delete_tracker_captures_response(server_with_mock_client) -> None:
    """H1 fix verified: delete_tracker now returns CallRail's body in `response`."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "status": "disabled", "disabled_at": "2026-04-24T12:00:00Z"},
        status=200,
    )
    out = json.loads(server_mod.delete_tracker(tracker_id="TRK1"))
    assert out["deleted"] is True
    assert out["tracker_id"] == "TRK1"
    assert out["response"]["status"] == "disabled"
    assert "disabled_at" in out["response"]


@responses.activate
def test_delete_tracker_handles_204_no_body(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        status=204,
    )
    out = json.loads(server_mod.delete_tracker(tracker_id="TRK1"))
    assert out["deleted"] is True
    assert out["response"] == {}


@responses.activate
def test_get_tracker_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "name": "Foo"},
        status=200,
    )
    out = json.loads(server_mod.get_tracker(tracker_id="TRK1"))
    assert out["id"] == "TRK1"


@responses.activate
def test_list_trackers_with_status_filter(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": []},
        status=200,
    )
    json.loads(server_mod.list_trackers(status="active"))
    # Verify the status query param was forwarded.
    assert "status=active" in responses.calls[1].request.url


# ============================================================
# v0.4.0: usage_summary
# ============================================================

def test_is_toll_free_helper() -> None:
    from callrail_mcp.server import _is_toll_free
    assert _is_toll_free("+18005551234") is True
    assert _is_toll_free("+18885551234") is True
    assert _is_toll_free("+18775551234") is True
    assert _is_toll_free("+18335551234") is True
    assert _is_toll_free("+14125551234") is False
    assert _is_toll_free("+17245551234") is False
    assert _is_toll_free(None) is False
    assert _is_toll_free("") is False


@responses.activate
def test_usage_summary_aggregates_correctly(server_with_mock_client) -> None:
    """End-to-end usage_summary: 2 companies, mix of trackers + calls."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Companies
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_BIG", "name": "Big Client", "status": "active"},
            {"id": "COM_SMALL", "name": "Small Client", "status": "active"},
            {"id": "COM_DEAD", "name": "Dead Client", "status": "disabled"},
        ], "total_pages": 1},
        status=200,
    )
    # Big Client trackers (4 numbers in a session pool + 1 GMB local)
    # NOTE: total_pages=1 required after v0.4.2 paginate fix; without it
    # the iterator keeps fetching until empty page or max_pages.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": [
            {"tracking_numbers": ["+14125551001", "+14125551002", "+14125551003", "+14125551004"]},
            {"tracking_numbers": ["+14125551005"]},
        ], "total_pages": 1},
        status=200,
    )
    # Big Client calls (10 calls totaling 600 seconds = 10 minutes)
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60} for _ in range(10)], "total_pages": 1},
        status=200,
    )
    # Small Client trackers (1 toll-free)
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": [{"tracking_numbers": ["+18005556666"]}], "total_pages": 1},
        status=200,
    )
    # Small Client calls (2 calls × 30s = 1 minute)
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 30}, {"duration": 30}], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.usage_summary(days=30))
    assert "agency" in out
    agency = out["agency"]
    assert agency["active_local_numbers"] == 5
    assert agency["active_tollfree_numbers"] == 1
    assert agency["active_total_numbers"] == 6
    assert agency["minutes_used"] == 11.0  # 10 + 1
    # Disabled company excluded.
    assert len(out["by_company"]) == 2
    # Big Client should be biggest cost driver.
    assert out["biggest_cost_driver"] == "Big Client"
    # Sorted: Big Client first.
    assert out["by_company"][0]["name"] == "Big Client"


def test_usage_summary_rejects_negative_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.usage_summary(days=-7))
    assert out["error"] is True
    assert "negative" in out["message"]


def test_usage_summary_rejects_swapped_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.usage_summary(start_date="2026-04-30", end_date="2026-04-01"))
    assert out["error"] is True
    assert "before start_date" in out["message"]


# ============================================================
# v0.4.0: call_eligibility_check
# ============================================================

def test_call_eligibility_check_rejects_empty_id(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.call_eligibility_check(call_id=""))
    assert out["error"] is True


def test_call_eligibility_check_rejects_negative_threshold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(
        server_mod.call_eligibility_check(call_id="CAL_x", google_ads_min_duration_seconds=-1)
    )
    assert out["error"] is True
    assert "non-negative" in out["message"]


def test_call_eligibility_check_rejects_path_traversal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_x/../admin"))
    assert out["error"] is True
    assert "may not contain" in out["message"]


@responses.activate
def test_call_eligibility_check_eligible_call(server_with_mock_client) -> None:
    """A 90s answered call from Google with a gclid: should pass all checks."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_GOOD.json",
        json={
            "gclid": "CjwK_test",
            "utm_source": "google",
            "utm_medium": "cpc",
            "duration": 90,
            "answered": True,
            "source_name": "Alan Construction Website Pool",
        },
        status=200,

    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_GOOD"))
    assert out["google_ads_eligible"] is True
    assert out["checks"]["has_gclid"] is True
    assert out["checks"]["answered"] is True
    assert out["checks"]["duration_meets_threshold"] is True
    assert out["checks"]["is_google_source"] is True
    assert out["rejection_reasons"] == []


@responses.activate
def test_call_eligibility_check_short_call_rejected(server_with_mock_client) -> None:
    """The exact Pittsburgh Z PA scenario from 2026-04-24: 58s answered with
    valid gclid → should fail on duration_meets_threshold."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_PGH.json",
        json={
            "gclid": "CjwKCAjw_real",
            "utm_source": None,
            "duration": 58,
            "answered": True,
            "source_name": "Alan Construction Website Pool",
        },
        status=200,

    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_PGH"))
    assert out["google_ads_eligible"] is False
    assert out["checks"]["duration_meets_threshold"] is False
    # All other checks pass.
    assert out["checks"]["has_gclid"] is True
    assert out["checks"]["answered"] is True
    assert out["checks"]["is_google_source"] is True
    # Targeted rejection reason mentions duration + threshold.
    reasons_str = " ".join(out["rejection_reasons"])
    assert "58s" in reasons_str
    assert "60s" in reasons_str


@responses.activate
def test_call_eligibility_check_no_gclid_rejected(server_with_mock_client) -> None:
    """A GMB-organic call (no gclid): cannot upload to Google Ads."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_GMB.json",
        json={
            "gclid": None,
            "utm_source": "google",
            "duration": 120,
            "answered": True,
            "source_name": "GMB Alan Construction",
        },
        status=200,

    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_GMB"))
    assert out["google_ads_eligible"] is False
    assert out["checks"]["has_gclid"] is False
    reasons_str = " ".join(out["rejection_reasons"])
    assert "gclid" in reasons_str.lower()


def test_usage_summary_rejects_zero_days_without_dates(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.1 fix: days<=0 with no dates would aggregate all-time history,
    blowing up the cost estimate."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.usage_summary(days=0))
    assert out["error"] is True
    assert "days" in out["message"] or "start_date" in out["message"]


@responses.activate
def test_usage_summary_paginates_calls(server_with_mock_client) -> None:
    """v0.4.1 CRITICAL fix: previously truncated at 250 calls per company,
    silently undercounting heavy clients (Malick at ~800 minutes hit this
    in production)."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [{"id": "COM_BIG", "name": "Big Client", "status": "active"}], "total_pages": 1},
        status=200,
    )
    # Trackers: single page, 1 number.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": [{"tracking_numbers": ["+14125551001"]}], "total_pages": 1},
        status=200,
    )
    # Calls: page 1 with 250 calls (each 60s = 1 min) + total_pages=2.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60} for _ in range(250)], "page": 1, "total_pages": 2},
        status=200,
    )
    # Page 2 with 50 more calls.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60} for _ in range(50)], "page": 2, "total_pages": 2},
        status=200,
    )
    out = json.loads(server_mod.usage_summary(days=30))
    # 300 calls × 1 min = 300 minutes. Pre-fix this would have been 250.
    assert out["agency"]["minutes_used"] == 300.0
    assert out["by_company"][0]["calls_in_window"] == 300


@responses.activate
def test_usage_summary_partial_failure_per_company(server_with_mock_client) -> None:
    """v0.4.1 fix: one company's API failure shouldn't poison the whole report."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_OK", "name": "Working", "status": "active"},
            {"id": "COM_FAIL", "name": "Broken", "status": "active"},
        ], "total_pages": 1},
        status=200,
    )
    # Working company: trackers + calls succeed.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": [{"tracking_numbers": ["+14125551001"]}], "total_pages": 1},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60}], "total_pages": 1},
        status=200,
    )
    # Broken company: trackers fail with 503.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"error": "service unavailable"},
        status=503,
    )
    out = json.loads(server_mod.usage_summary(days=30))
    # Working company in by_company; broken in partial_failures.
    assert len(out["by_company"]) == 1
    assert out["by_company"][0]["name"] == "Working"
    assert len(out["partial_failures"]) == 1
    assert out["partial_failures"][0]["company_name"] == "Broken"


@responses.activate
def test_call_eligibility_check_safe_duration_coercion(server_with_mock_client) -> None:
    """v0.4.1 fix: duration arrives as float-string instead of int."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_FLOAT.json",
        json={
            "duration": "75.5",  # float string
            "answered": "true",  # string boolean
            "gclid": "x",
            "source_name": "google",
        },
        status=200,
    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_FLOAT"))
    assert out["call_facts"]["duration_seconds"] == 75
    assert out["call_facts"]["answered"] is True
    assert out["checks"]["duration_meets_threshold"] is True


def test_call_eligibility_check_requires_CAL_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.1 fix: validate CAL prefix to fail fast on bogus IDs."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.call_eligibility_check(call_id="TRK_wrong_prefix"))
    assert out["error"] is True
    assert "CAL" in out["message"]


# ============================================================
# v0.4.2: ID validation across all tools (audit pass 6 findings)
# ============================================================

@pytest.mark.parametrize("tool_name,kwargs,id_field", [
    ("get_call", {"call_id": ""}, "call_id"),
    ("get_call", {"call_id": "TRK_wrong"}, "call_id"),
    ("get_call_recording", {"call_id": ""}, "call_id"),
    ("get_call_recording", {"call_id": "wrong/prefix"}, "call_id"),
    ("get_call_transcript", {"call_id": ""}, "call_id"),
    ("update_call", {"call_id": "", "note": "x"}, "call_id"),
    ("update_call", {"call_id": "../admin", "note": "x"}, "call_id"),
    ("add_call_tags", {"call_id": "", "tags": ["lead"]}, "call_id"),
    ("remove_call_tags", {"call_id": "", "tags": ["lead"]}, "call_id"),
    ("update_form_submission", {"submission_id": "", "note": "x"}, "submission_id"),
    ("update_form_submission", {"submission_id": "../admin", "note": "x"}, "submission_id"),
    ("update_tag", {"tag_id": "", "name": "x"}, "tag_id"),
    ("update_tag", {"tag_id": "..", "name": "x"}, "tag_id"),
    ("delete_tag", {"tag_id": ""}, "tag_id"),
    ("delete_tag", {"tag_id": "tag/../admin"}, "tag_id"),
])
def test_v042_id_validation_across_tools(
    tool_name: str,
    kwargs: dict,
    id_field: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All tools that interpolate an ID into a URL path now fail-fast on
    empty / dots / slashes / wrong-prefix instead of burning an API call."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    tool = getattr(server_mod, tool_name)
    out = json.loads(tool(**kwargs))
    assert out["error"] is True


def test_v042_update_call_rejects_empty_note(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_call(call_id="CAL_x", note=""))
    assert out["error"] is True
    assert "note" in out["message"]


def test_v042_update_call_rejects_empty_customer_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_call(call_id="CAL_x", customer_name="   "))
    assert out["error"] is True


def test_v042_call_summary_rejects_zero_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.2 fix: call_summary now requires a window."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.call_summary(days=0))
    assert out["error"] is True
    assert "days" in out["message"] or "start_date" in out["message"]


def test_v042_search_calls_rejects_zero_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.2 fix: search_calls_by_number now requires a window."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.search_calls_by_number(phone_number="4125551234", days=0))
    assert out["error"] is True


# ============================================================
# v0.4.2: Client-level fixes (POST no-retry, negative retry-after, paginate)
# ============================================================

def test_v042_clamp_delay_floors_negative() -> None:
    """v0.4.2 fix: time.sleep() crashes on negative values; clamp at 0."""
    assert CallRailClient._clamp_delay(-30) == 0.0
    assert CallRailClient._clamp_delay(-0.001) == 0.0
    assert CallRailClient._clamp_delay(5.5) == 5.5
    assert CallRailClient._clamp_delay(99999) == 60.0  # MAX_RETRY_DELAY_SECONDS


def test_v042_parse_retry_after_floors_negative() -> None:
    """v0.4.2 fix: server sends Retry-After: -30, was crashing time.sleep."""
    # Negative seconds value clamps to 0 instead of being passed to time.sleep.
    assert CallRailClient._parse_retry_after("-30", attempt=0) == 0.0


@responses.activate
def test_v042_post_does_NOT_retry_on_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.2 CRITICAL fix: POST retries could create duplicate trackers
    ($3/mo each). Now POST fails fast on 5xx instead of retrying.

    NOTE (v1.1.3 mutation-testing find): this test previously used the
    max_retries=0 fixture, which disables ALL retries, so it passed
    even with POST added to the idempotent-retry set (vacuous). It must
    run with retries ENABLED to prove POST specifically is excluded."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=2)
    # Single 502: pre-fix this would have been retried, potentially
    # creating multiple trackers if CallRail processed each retry.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"error": "internal"},
        status=502,
    )
    out = json.loads(
        server_mod.create_tracker(
            name="Test", company_id="COM1", destination_number="+14125551234",
            confirm_billing=True, area_code="412",
        )
    )
    assert out["error"] is True
    assert out["status"] == 502
    # Verify only ONE POST was sent (no retries).
    post_calls = [c for c in responses.calls if c.request.method == "POST"]
    assert len(post_calls) == 1


@responses.activate
def test_v042_get_still_retries_on_5xx(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.2 sanity: GET retries should still work (idempotent)."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=2)
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"error": "transient"},
        status=503,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Should succeed after retry.
    aid = server_mod.client.resolve_account_id()
    assert aid == "ACC1"


# ============================================================
# v0.4.3: Meta-audit fixes
# ============================================================

def test_v043_is_toll_free_skips_non_NANP() -> None:
    """v0.4.3 fix (Finding 9.2): non-NANP numbers (shortcodes, intl) must NOT
    be classified as local. They were being counted toward the local-number
    bundle, billing wrong."""
    from callrail_mcp.server import _is_toll_free
    # NANP toll-free still detected.
    assert _is_toll_free("+18005551234") is True
    assert _is_toll_free("18005551234") is True
    # Shortcodes (5 digits): not NANP, return False.
    assert _is_toll_free("55555") is False
    assert _is_toll_free("12345") is False
    # International numbers (UK, +44...): not NANP, return False.
    assert _is_toll_free("+44123456789012") is False
    # NANP local: still False (as before).
    assert _is_toll_free("+14125551234") is False


def test_v043_err_truncates_long_body() -> None:
    """v0.4.3 fix (Finding 2.1): long error bodies could leak echoed PII.
    Now truncated to ~500 chars in the envelope."""
    from callrail_mcp.client import CallRailError
    long_body = "X" * 2000
    e = CallRailError("test error", status=400, body=long_body)
    out = json.loads(server_mod._err(e))
    assert len(out["body"]) < 600
    assert "truncated" in out["body"]
    assert "1500 more chars" in out["body"]


def test_v043_err_passes_short_body_unchanged() -> None:
    from callrail_mcp.client import CallRailError
    e = CallRailError("oops", status=400, body="not too long")
    out = json.loads(server_mod._err(e))
    assert out["body"] == "not too long"


def test_v043_validate_window_coerces_string_days() -> None:
    """v0.4.3 fix (Finding 6.2): MCP clients may send loose JSON (string
    where int expected). Now coerced gracefully instead of raising."""
    ok, _ = _validate_window("7", None, None)
    assert ok
    ok, msg = _validate_window("not-a-number", None, None)
    assert not ok
    assert "integer" in msg


@responses.activate
def test_v043_cost_shares_sum_to_agency_total(server_with_mock_client) -> None:
    """v0.4.3 fix (Finding 4.1): largest-remainder rounding ensures
    sum(per-company shares) == agency_total exactly. Pre-fix could be off
    by ±$0.01-0.05 due to float rounding in proportional split."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # 3 companies that each contribute 1/3 of minutes, no numbers.
    # Without rounding fix: 1/3 of $50 base × 3 = $49.99 or $50.01 → !=
    # agency_total $50.00.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_A", "name": "A", "status": "active"},
            {"id": "COM_B", "name": "B", "status": "active"},
            {"id": "COM_C", "name": "C", "status": "active"},
        ], "total_pages": 1},
        status=200,
    )
    # Each company: 0 trackers, 1 minute (60s call).
    for _ in range(3):
        responses.add(
            responses.GET,
            "https://api.callrail.com/v3/a/ACC1/trackers.json",
            json={"trackers": [], "total_pages": 1},
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.callrail.com/v3/a/ACC1/calls.json",
            json={"calls": [{"duration": 60}], "total_pages": 1},
            status=200,
        )
    out = json.loads(server_mod.usage_summary(days=30))
    sum_shares = round(sum(c["estimated_cost_share"] for c in out["by_company"]), 2)
    assert sum_shares == out["agency"]["estimated_cycle_total"]


# ============================================================
# v0.4.3: Happy-path tests for previously-uncovered tools
# (Finding 10.1: 11+ tools had ZERO test coverage)
# ============================================================

@responses.activate
def test_list_companies_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [{"id": "COM1", "name": "Foo"}]},
        status=200,
    )
    out = json.loads(server_mod.list_companies())
    assert out["companies"][0]["id"] == "COM1"


@responses.activate
def test_list_users_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/users.json",
        json={"users": [{"id": "USR1", "email": "s@pghdma.com"}]},
        status=200,
    )
    out = json.loads(server_mod.list_users())
    assert out["users"][0]["email"] == "s@pghdma.com"


@responses.activate
def test_list_form_submissions_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/form_submissions.json",
        json={"form_submissions": [{"id": "FOR1", "form_data": {"name": "Kevin"}}]},
        status=200,
    )
    out = json.loads(server_mod.list_form_submissions())
    assert out["form_submissions"][0]["id"] == "FOR1"


@responses.activate
def test_list_text_messages_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/text-messages.json",
        json={"conversations": []},
        status=200,
    )
    out = json.loads(server_mod.list_text_messages())
    assert "conversations" in out


@responses.activate
def test_list_tags_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/tags.json",
        json={"tags": [{"id": "1", "name": "lead"}]},
        status=200,
    )
    out = json.loads(server_mod.list_tags())
    assert out["tags"][0]["name"] == "lead"


@responses.activate
def test_get_call_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1", "duration": 60},
        status=200,
    )
    out = json.loads(server_mod.get_call(call_id="CAL1"))
    assert out["id"] == "CAL1"


@responses.activate
def test_get_call_recording_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1/recording.json",
        json={"url": "https://example.com/rec.mp3"},
        status=200,
    )
    out = json.loads(server_mod.get_call_recording(call_id="CAL1"))
    assert "url" in out


@responses.activate
def test_get_call_transcript_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1", "transcription": "Hello", "conversational_transcript": None},
        status=200,
    )
    out = json.loads(server_mod.get_call_transcript(call_id="CAL1"))
    assert out["transcription"] == "Hello"


@responses.activate
def test_update_call_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1", "note": "Hot lead"},
        status=200,
    )
    out = json.loads(server_mod.update_call(call_id="CAL1", note="Hot lead"))
    assert out["note"] == "Hot lead"
    body = json.loads(responses.calls[1].request.body)
    assert body == {"note": "Hot lead"}


@responses.activate
def test_update_form_submission_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/form_submissions/FOR1.json",
        json={"id": "FOR1", "value": 500.0},
        status=200,
    )
    out = json.loads(
        server_mod.update_form_submission(submission_id="FOR1", value=500.0)
    )
    assert out["value"] == 500.0


@responses.activate
def test_create_tag_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/tags.json",
        json={"id": "100", "name": "vip"},
        status=201,
    )
    out = json.loads(
        server_mod.create_tag(name="vip", company_id="COM1", color="green1")
    )
    assert out["id"] == "100"


@responses.activate
def test_update_tag_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/tags/100.json",
        json={"id": "100", "name": "renamed"},
        status=200,
    )
    out = json.loads(server_mod.update_tag(tag_id="100", name="renamed"))
    assert out["name"] == "renamed"


@responses.activate
def test_delete_tag_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/tags/100.json",
        status=204,
    )
    out = json.loads(server_mod.delete_tag(tag_id="100"))
    assert out["error"] is False if "error" in out else True
    # delete_tag returns the result dict (could be bare {} on 204 with no body).


@responses.activate
def test_add_call_tags_happy_path(server_with_mock_client) -> None:
    """Verifies the GET-then-PUT additive tag flow works end-to-end."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # GET existing tags.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"tags": [{"name": "existing"}]},
        status=200,
    )
    # PUT merged.
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1"},
        status=200,
    )
    json.loads(server_mod.add_call_tags(call_id="CAL1", tags=["new"]))
    body = json.loads(responses.calls[2].request.body)
    # Existing + new, deduped, in order.
    assert body == {"tags": ["existing", "new"]}


@responses.activate
def test_remove_call_tags_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"tags": [{"name": "keep"}, {"name": "remove"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1"},
        status=200,
    )
    json.loads(server_mod.remove_call_tags(call_id="CAL1", tags=["remove"]))
    body = json.loads(responses.calls[2].request.body)
    assert body == {"tags": ["keep"]}


@responses.activate
def test_search_calls_caps_match_count(server_with_mock_client) -> None:
    """v0.4.3 fix (Finding 6.1): popular numbers shouldn't return MB-sized
    JSON. Cap at 500 + flag truncation."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Return a single page with 600 matching calls.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={
            "calls": [
                {"customer_phone_number": "+14125551234", "id": f"CAL_{i}"}
                for i in range(600)
            ],
            "total_pages": 1,
        },
        status=200,
    )
    out = json.loads(server_mod.search_calls_by_number(phone_number="4125551234", days=30))
    assert out["truncated"] is True
    assert out["match_count"] == 500
    assert out["match_cap"] == 500


# ============================================================
# v0.4.4: Audit pass 10 fixes (Unicode, is_google, extension parsing,
#          length caps, tag_id format, float days)
# ============================================================

@pytest.mark.parametrize("evil_id", [
    "TRK\u202eABC",     # RTL override
    "TRK\u200bABC",     # Zero-width space
    "TRK\u200dABC",     # Zero-width joiner
    "TRK\u00adABC",     # Soft hyphen (Cf)
    "TRKa\u0301bc",     # Combining acute accent (Mn)
])
def test_v044_id_shape_rejects_unicode_invisible_chars(
    evil_id: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bidi controls / zero-width / combining marks pass _safe_path's
    control-char filter (only ord<0x20|0x7f) but cause display ambiguity
    in logs. Now rejected at the validator level."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.get_tracker(tracker_id=evil_id))
    assert out["error"] is True
    assert "Unicode" in out["message"] or "disallowed" in out["message"]


def test_v044_area_code_rejects_devanagari_digits(monkeypatch: pytest.MonkeyPatch) -> None:
    """ASCII-only regex (`[0-9]`) replaces `\\d` to block Unicode digits."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_tracker(
        name="x", company_id="COM1", destination_number="+14125551234",
        confirm_billing=True, area_code="\u096a\u0967\u0968",  # Devanagari "412"
    ))
    assert out["error"] is True
    assert "area_code" in out["message"]


def test_v044_phone_rejects_devanagari_digits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_tracker(
        name="x", company_id="COM1",
        destination_number="\u096a\u0967\u0968\u096b\u096b\u096b\u0967\u0968\u0969\u096a",
        confirm_billing=True, area_code="412",
    ))
    assert out["error"] is True


def test_v044_is_toll_free_handles_extension() -> None:
    """v0.4.4 fix: NANP toll-free with `+1...x77` extension was
    mis-classified as not-toll-free."""
    from callrail_mcp.server import _is_toll_free
    assert _is_toll_free("+18005551234x77") is True
    assert _is_toll_free("+18005551234,77") is True
    assert _is_toll_free("+18005551234;ext=77") is True
    # Local with extension still local.
    assert _is_toll_free("+14125551234x123") is False


def test_v044_validate_window_rejects_non_integer_float() -> None:
    """v0.4.4 fix: days=1.5 was silently truncated to 1 by int()."""
    ok, msg = _validate_window(1.5, None, None)
    assert not ok
    assert "whole number" in msg
    # Whole-number float still ok.
    ok, _ = _validate_window(7.0, None, None)
    assert ok


def test_v044_update_call_rejects_oversize_note(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.4 fix: prevent multi-MB note bodies from passing through."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_call(call_id="CAL_x", note="A" * 4001))
    assert out["error"] is True
    assert "note" in out["message"].lower()


def test_v044_update_call_rejects_oversize_tags_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_call(call_id="CAL_x", tags=["x"] * 101))
    assert out["error"] is True
    assert "tags" in out["message"].lower()


def test_v044_update_form_submission_rejects_oversize_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_form_submission(
        submission_id="FOR_x", note="A" * 4001,
    ))
    assert out["error"] is True


def test_v044_tag_id_must_be_numeric(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.4 fix: CallRail tag IDs are numeric. Reject 'hello' etc."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_tag(tag_id="hello", name="x"))
    assert out["error"] is True
    assert "numeric" in out["message"]
    out = json.loads(server_mod.delete_tag(tag_id="abc123"))
    assert out["error"] is True


def test_v044_call_eligibility_uses_source_slug(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.4.4 fix: `is_google` now uses CallRail's internal `source` slug
    (e.g. 'google_paid'), not the user-editable `source_name`. Previously
    a Bing tracker named 'Bing Ads (Google legacy import)' would have
    been classified as Google by source_name substring match."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    responses_lib = pytest.importorskip("responses")
    with responses_lib.RequestsMock() as rsps:
        rsps.add(
            responses_lib.GET,
            "https://api.callrail.com/v3/a.json",
            json={"accounts": [{"id": "ACC1"}]},
            status=200,
        )
        rsps.add(
            responses_lib.GET,
            "https://api.callrail.com/v3/a/ACC1/calls/CAL_BING.json",
            json={
                "gclid": None,
                "utm_source": None,
                "duration": 90,
                "answered": True,
                "source": "bing_paid",
                "source_name": "Bing Ads (Google legacy import)",
            },
            status=200,
        )
        out = json.loads(server_mod.call_eligibility_check(call_id="CAL_BING"))
        assert out["checks"]["is_google_source"] is False
        assert out["call_facts"]["source"] == "bing_paid"
        # F8 fix (audit pass 11): make sure `source` is actually in the
        # fields= URL query; if a refactor drops it, this test would
        # silently pass on the mock alone otherwise.
        assert "source" in rsps.calls[1].request.url


@responses.activate
def test_v044_call_eligibility_google_paid_detected(server_with_mock_client) -> None:
    """v0.4.4 sanity: source='google_paid' (no gclid) still detected."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_GP.json",
        json={
            "gclid": None,
            "duration": 90,
            "answered": True,
            "source": "google_paid",
        },
        status=200,
    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_GP"))
    assert out["checks"]["is_google_source"] is True


def test_v044_err_handles_bytes_body() -> None:
    """v0.4.4 defensive: if body is ever bytes (not str), decode."""
    from callrail_mcp.client import CallRailError
    e = CallRailError("oops", status=500, body=b"binary stuff \xff")
    out = json.loads(server_mod._err(e))
    # Should not raise; body should be decoded with replacement chars.
    assert isinstance(out["body"], str)


# ============================================================
# v0.4.5: Audit pass 11 fixes
# ============================================================

@responses.activate
def test_v045_paginate_caps_runaway_total_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.4.5 defensive: a misbehaving server returning total_pages=999999
    shouldn't pin the iterator past max_pages."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    # Each page returns 1 call but claims total_pages=999999.
    for _ in range(3):
        responses.add(
            responses.GET,
            "https://api.callrail.com/v3/a/ACC1/calls.json",
            json={"calls": [{"id": "CAL_x"}], "total_pages": 999999},
            status=200,
        )
    items = list(
        server_mod.client.paginate(
            "a/ACC1/calls.json", {"per_page": 1}, items_key="calls", max_pages=3
        )
    )
    # Should stop at max_pages=3, not chase 999999.
    assert len(items) == 3


@responses.activate
def test_v045_call_eligibility_bare_google_source(server_with_mock_client) -> None:
    """v0.4.5 fix (F2): source='google' (no underscore) should be
    detected as Google. Pre-fix only `startswith('google_')` matched."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_G.json",
        json={
            "gclid": None,
            "duration": 90,
            "answered": True,
            "source": "google",  # bare, no underscore
        },
        status=200,
    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL_G"))
    assert out["checks"]["is_google_source"] is True


# ============================================================
# v0.4.6: Audit pass 12 fixes
# ============================================================

@responses.activate
def test_v046_partial_failure_surfaces_accumulated_data(
    server_with_mock_client,
) -> None:
    """v0.4.6 fix (F1, HIGH): when a company's call pagination fails
    mid-flight, the partial accumulator was silently dropped: agency
    total under-reported with no way for the user to know how much was
    lost. Now reported in partial_failures."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [{"id": "COM_X", "name": "Company X", "status": "active"}], "total_pages": 1},
        status=200,
    )
    # Trackers succeed.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": [{"tracking_numbers": ["+14125551001"]}], "total_pages": 1},
        status=200,
    )
    # Calls page 1 succeeds with 5 calls × 60s = 5 minutes.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60} for _ in range(5)], "page": 1, "total_pages": 3},
        status=200,
    )
    # Calls page 2 fails with 503.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"error": "service unavailable"},
        status=503,
    )
    out = json.loads(server_mod.usage_summary(days=30))
    assert len(out["partial_failures"]) == 1
    pf = out["partial_failures"][0]
    # Accumulated data is now visible. Pre-fix this was 0.
    assert pf["partial_calls_before_failure"] == 5
    assert pf["partial_minutes_before_failure"] == 5.0
    assert pf["partial_local_numbers"] == 1


def test_v046_is_toll_free_handles_comma_format() -> None:
    """v0.4.6 fix (F2): '+1,800,555,1234' (comma-separated) was being
    split at first comma, leaving '+1', losing the 800-prefix detection.
    Now we extract digits ignoring all separators."""
    from callrail_mcp.server import _is_toll_free
    assert _is_toll_free("+1,800,555,1234") is True
    assert _is_toll_free("1-800-555-1234") is True
    assert _is_toll_free("1.800.555.1234") is True
    # (800)... without country code (10 digits) is NANP-format-incomplete;
    # we require the leading 1 to match. CallRail normalizes to E.164
    # internally so this matters mostly for human-formatted inputs.
    assert _is_toll_free("(800) 555-1234") is False


def test_v046_validate_window_rejects_bool() -> None:
    """v0.4.6 fix (F4): isinstance(True, int) is True in Python, so
    days=True silently became days=1. Now explicitly rejected."""
    ok, msg = _validate_window(True, None, None)
    assert not ok
    assert "bool" in msg
    ok, msg = _validate_window(False, None, None)
    assert not ok


# ============================================================
# v0.5.0: compare_periods, bulk_update_calls, spam_detector
# ============================================================

def test_v050_compare_periods_rejects_invalid_days(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    assert json.loads(server_mod.compare_periods(days=0))["error"] is True
    assert json.loads(server_mod.compare_periods(days=-1))["error"] is True
    assert json.loads(server_mod.compare_periods(days=400))["error"] is True


@responses.activate
def test_v050_compare_periods_happy_path(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_A", "name": "A", "status": "active", "time_zone": "America/New_York"},
        ], "total_pages": 1},
        status=200,
    )
    # Current window: 2 calls × 60s = 2 min
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60}, {"duration": 60}], "total_pages": 1},
        status=200,
    )
    # Previous window: 1 call × 60s = 1 min
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60}], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.compare_periods(days=30))
    assert out["timezone"] == "America/New_York"
    assert out["current"]["total_minutes"] == 2.0
    assert out["previous"]["total_minutes"] == 1.0
    assert out["agency_deltas"]["minutes_delta"] == 1.0
    assert out["agency_deltas"]["minutes_pct_change"] == 100.0
    # v0.5.1: biggest_mover now includes direction.
    assert out["biggest_mover"]["name"] == "A"
    assert out["biggest_mover"]["direction"] == "up"
    assert out["biggest_mover"]["minutes_delta"] == 1.0


def test_v050_bulk_update_requires_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.bulk_update_calls(days=0, set_note="x"))
    assert out["error"] is True
    assert "filter" in out["message"]


def test_v050_bulk_update_requires_set_field(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.bulk_update_calls(company_id="COM1", days=7))
    assert out["error"] is True
    assert "set_" in out["message"]


@responses.activate
def test_v050_bulk_update_dry_run(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": "CAL1", "source": "bing_paid", "duration": 15, "tags": []},
            {"id": "CAL2", "source": "bing_paid", "duration": 20, "tags": [{"name": "existing"}]},
        ], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.bulk_update_calls(
        source="bing_paid", days=7, set_tags_add=["low_priority"], dry_run=True,
    ))
    assert out["dry_run"] is True
    assert out["matched"] == 2
    assert len(out["would_update_calls"]) == 2
    assert out["set_fields"]["tags_add"] == ["low_priority"]
    # Should NOT have called PUT. Verify by counting requests.
    put_calls = [c for c in responses.calls if c.request.method == "PUT"]
    assert len(put_calls) == 0


@responses.activate
def test_v050_bulk_update_commit(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": "CAL1", "source": "bing_paid", "tags": []},
        ], "total_pages": 1},
        status=200,
    )
    # v0.5.1 race-fix: bulk_update_calls now re-GETs tags per call.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"tags": []},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1"},
        status=200,
    )
    out = json.loads(server_mod.bulk_update_calls(
        source="bing_paid", days=7, set_tags_add=["low_priority"], dry_run=False,
    ))
    assert out["updated"] == 1
    assert out["failed_count"] == 0
    put_calls = [c for c in responses.calls if c.request.method == "PUT"]
    assert len(put_calls) == 1
    body = json.loads(put_calls[0].request.body)
    assert body == {"tags": ["low_priority"]}


@responses.activate
def test_v050_spam_detector_scores_correctly(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Mix of clean + spammy calls
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            # Clearly spam: 5s unanswered (score: 2+1=3)
            {"id": "CAL_S1", "duration": 5, "answered": False,
             "customer_phone_number": "+15551234567", "first_call": True},
            # Clean: 180s answered (score: 0)
            {"id": "CAL_OK", "duration": 180, "answered": True,
             "customer_phone_number": "+14125551001", "first_call": True},
            # Frequent caller spam (5 calls from same number, each short)
            *[
                {"id": f"CAL_F{i}", "duration": 8, "answered": False,
                 "customer_phone_number": "+15559999999", "first_call": i == 0}
                for i in range(5)
            ],
        ], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.spam_detector(days=30, auto_tag=False))
    assert out["scanned_calls"] == 7
    # CAL_S1 alone (score 3) + 5× CAL_F (score 4 each) = 6 likely spam
    assert out["likely_spam_count"] == 6
    # +15559999999 should appear in frequent callers (5 calls).
    assert any(fc["phone"] == "+15559999999" and fc["calls"] == 5 for fc in out["frequent_callers"])


@responses.activate
def test_v050_spam_detector_auto_tags(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": "CAL_S1", "duration": 5, "answered": False,
             "customer_phone_number": "+15551234567", "first_call": True},
        ], "total_pages": 1},
        status=200,
    )
    # GET existing tags (empty)
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_S1.json",
        json={"tags": []},
        status=200,
    )
    # PUT merged tags
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_S1.json",
        json={"id": "CAL_S1"},
        status=200,
    )
    # v0.5.0 safety: auto_tag=True requires company_id to scope the op.
    out = json.loads(server_mod.spam_detector(company_id="COM1", days=30, auto_tag=True))
    assert out["tagged_count"] == 1
    # Verify the tag name was added.
    put_calls = [c for c in responses.calls if c.request.method == "PUT"]
    assert len(put_calls) == 1
    body = json.loads(put_calls[0].request.body)
    assert body == {"tags": ["auto_detected_spam"]}


def test_v050_bulk_update_rejects_invalid_answered(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.5.0 audit fix: answered must be 'true'/'false'/None."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.bulk_update_calls(
        company_id="COM1", days=7, answered="no", set_note="x",
    ))
    assert out["error"] is True
    assert "answered" in out["message"]


def test_v050_spam_detector_requires_company_for_auto_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.5.0 audit fix: auto_tag without company_id would tag across whole agency."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.spam_detector(days=30, auto_tag=True))
    assert out["error"] is True
    assert "company_id" in out["message"]


@responses.activate
def test_v050_bulk_update_surfaces_truncation(server_with_mock_client) -> None:
    """v0.5.0 audit fix: silent truncation at 500-cap is no longer silent."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Return 501 calls across 2 pages. Bulk cap is 500, so the 501st
    # triggers truncated_at_cap=True.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": f"CAL_{i}"} for i in range(250)], "page": 1, "total_pages": 3},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": f"CAL_{i}"} for i in range(250, 500)], "page": 2, "total_pages": 3},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": f"CAL_{i}"} for i in range(500, 600)], "page": 3, "total_pages": 3},
        status=200,
    )
    out = json.loads(server_mod.bulk_update_calls(
        company_id="COM1", days=7, set_note="x", dry_run=True,
    ))
    assert out["matched"] == 500
    assert out["truncated_at_cap"] is True
    assert out["hint"] is not None


def test_v052_tag_names_from_rejects_non_list(caplog: pytest.LogCaptureFixture) -> None:
    """v0.5.2 HIGH fix (round 3 F1): pre-fix, _tag_names_from('hot,lead')
    iterated chars → ['h','o','t',',','l','e','a','d'], corrupting tags.
    Now rejects non-list inputs."""
    import logging

    from callrail_mcp.server import _tag_names_from
    with caplog.at_level(logging.WARNING):
        assert _tag_names_from("hot,lead") == []
        assert _tag_names_from({"id": 1, "name": "x"}) == []
        assert _tag_names_from(42) == []
    # All three should have logged warnings.
    assert caplog.text.count("non-list") >= 3


def test_v052_spam_detector_caps_days_at_90(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.5.2 MED fix (round 3 F7): days=365 could materialize ~100MB
    of call dicts for scoring. Capped at 90."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.spam_detector(days=91))
    assert out["error"] is True
    assert "90" in out["message"]
    # Boundary: 90 is allowed (would proceed to API call which fails
    # with no mock; we're only checking validation here).
    out = json.loads(server_mod.spam_detector(days=90))
    # Should NOT be a validation error (would be a CallRail API error
    # because no mock; but `error` could be True with status=500 etc.).
    # The point is the message shouldn't say "exceeds spam_detector cap".
    assert "exceeds spam_detector cap" not in str(out)


def test_v053_spam_detector_string_days_cap_enforced(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.5.3 MED fix (round 4 F1): pre-fix, spam_detector(days='365')
    bypassed the 90-day cap because `isinstance(str, int)` is False.
    Now coerces before the cap check."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.spam_detector(days="365"))  # type: ignore[arg-type]
    assert out["error"] is True
    assert "90" in out["message"]


def test_v052_pick_account_tz_dedupes_warnings(caplog: pytest.LogCaptureFixture) -> None:
    """v0.5.2 LOW fix (round 3 F3): legacy-TZ + multi-TZ warnings now
    deduped per process to avoid log spam on repeated tool calls."""
    import logging

    from callrail_mcp.server import _pick_account_tz, _warned_multi_tz_signature, _warned_tzs
    # Clear dedupe caches before this test to make assertions deterministic.
    _warned_tzs.clear()
    _warned_multi_tz_signature.clear()
    with caplog.at_level(logging.WARNING):
        # First call with legacy TZ → warns once.
        _pick_account_tz([{"time_zone": "EST"}])
        first_count = caplog.text.count("legacy TZ")
        # Second call with same legacy TZ → no additional warning.
        _pick_account_tz([{"time_zone": "EST"}])
        second_count = caplog.text.count("legacy TZ")
    assert first_count == 1
    assert second_count == 1  # no additional warning


def test_v051_tag_names_from_filters_malformed() -> None:
    """v0.5.1 B1 fix: malformed tag dicts (no 'name' key) and non-string
    entries are filtered, not silently passed through as None."""
    from callrail_mcp.server import _tag_names_from
    assert _tag_names_from(None) == []
    assert _tag_names_from([]) == []
    # Mix of dict-with-name, dict-without-name, string, int, None.
    assert _tag_names_from([
        {"id": 1, "name": "lead"},
        {"id": 2},  # no name, so drop
        "hot",
        42,         # non-string, so drop
        None,
        {"name": ""},  # empty name, so drop
        {"name": "vip"},
    ]) == ["lead", "hot", "vip"]


@responses.activate
def test_v051_spam_detector_handles_malformed_tags(server_with_mock_client) -> None:
    """v0.5.1 B1 fix: malformed existing tags don't break auto_tag."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": "CAL_S1", "duration": 5, "answered": False,
             "customer_phone_number": "+15551234567", "first_call": True},
        ], "total_pages": 1},
        status=200,
    )
    # Existing tags include a malformed dict with no 'name' field.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_S1.json",
        json={"tags": [{"id": 7}, {"name": "real"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_S1.json",
        json={"id": "CAL_S1"},
        status=200,
    )
    out = json.loads(server_mod.spam_detector(
        company_id="COM1", days=30, auto_tag=True,
    ))
    assert out["tagged_count"] == 1
    # The PUT body should NOT contain None, only the real string tags
    # plus the new auto_detected_spam tag.
    put_body = json.loads(
        next(c for c in responses.calls if c.request.method == "PUT").request.body
    )
    assert None not in put_body["tags"]
    assert put_body["tags"] == ["real", "auto_detected_spam"]


@responses.activate
def test_v051_compare_periods_partial_failures(server_with_mock_client) -> None:
    """v0.5.1 B3 fix: per-company API failures now surface in
    `partial_failures` instead of silently zeroing the company."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_OK", "name": "Working", "status": "active",
             "time_zone": "America/New_York"},
            {"id": "COM_FAIL", "name": "Broken", "status": "active",
             "time_zone": "America/New_York"},
        ], "total_pages": 1},
        status=200,
    )
    # Order matters: responses serves mocks in registration order
    # (URL match first, then FIFO). Iteration is:
    # current[COM_OK], current[COM_FAIL], previous[COM_OK], previous[COM_FAIL].
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60}], "total_pages": 1},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"error": "service unavailable"},
        status=503,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60}], "total_pages": 1},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"error": "service unavailable"},
        status=503,
    )
    out = json.loads(server_mod.compare_periods(days=30))
    # Two failures expected (one per window per failing company).
    assert len(out["partial_failures"]) == 2
    assert all(f["company_id"] == "COM_FAIL" for f in out["partial_failures"])
    assert {f["window"] for f in out["partial_failures"]} == {"current", "previous"}


@responses.activate
def test_v051_spam_detector_caps_likely_spam(server_with_mock_client) -> None:
    """v0.5.1 B8 fix: likely_spam list capped at 500 (was unbounded;
    could blow MCP frame size on a popular spam-targeted number)."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # 600 spam-scoring calls (5s, unanswered, first_call → score 4 each)
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": f"CAL_{i}", "duration": 5, "answered": False,
             "customer_phone_number": f"+1555000{i:04d}", "first_call": True}
            for i in range(600)
        ], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.spam_detector(days=30, auto_tag=False))
    assert out["likely_spam_count"] == 600
    assert out["likely_spam_returned"] == 500
    assert out["likely_spam_truncated"] is True
    assert len(out["likely_spam"]) == 500


def test_v050_compare_periods_no_overlap() -> None:
    """v0.5.0 audit fix: prev_end was the same day as cur_start, double-counting.

    v1.1.3 rewrite (mutation-testing find): the original test
    re-implemented the window arithmetic locally and asserted on its own
    copy; it never called compare_periods, so a regression in the real
    code could never fail it. Now asserts on the ACTUAL window
    boundaries the tool returns.
    """
    from datetime import date, timedelta
    from unittest.mock import MagicMock

    m = MagicMock()
    m.resolve_account_id.return_value = "ACC1"
    m.paginate.side_effect = lambda path, *a, **k: iter(
        [{"id": "COM1", "name": "Co", "status": "active",
          "time_zone": "UTC"}] if "companies" in path else []
    )
    server_mod._client = m
    out = json.loads(server_mod.compare_periods(days=30))
    assert "error" not in out, out
    cur_start = date.fromisoformat(out["current"]["start_date"])
    cur_end = date.fromisoformat(out["current"]["end_date"])
    prev_start = date.fromisoformat(out["previous"]["start_date"])
    prev_end = date.fromisoformat(out["previous"]["end_date"])
    # Windows must be disjoint: previous ends the day BEFORE current starts.
    assert prev_end == cur_start - timedelta(days=1), (
        f"windows overlap: prev_end={prev_end}, cur_start={cur_start}"
    )
    # Both windows equally long (inclusive-boundary semantics).
    assert (cur_end - cur_start) == (prev_end - prev_start)


def test_v050_date_window_uses_timezone() -> None:
    """v0.5.0: _date_window now accepts tz= param and uses it for 'today'."""
    # Just verify no crash + correct fallback for bad tz.
    out = _date_window(7, None, None, tz="America/New_York")
    assert "start_date" in out and "end_date" in out
    out = _date_window(7, None, None, tz="Invalid/Zone")
    assert "start_date" in out  # falls back to UTC silently


# ============================================================
# v0.6.0: Companies CRUD, Users CRUD, get_form_submission,
#          get_text_message, list_webhooks, get_webhook
# ============================================================

# ---- Companies CRUD ----

@responses.activate
def test_v060_get_company_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies/COM_X.json",
        json={"id": "COM_X", "name": "Test Co"},
        status=200,
    )
    out = json.loads(server_mod.get_company(company_id="COM_X"))
    assert out["id"] == "COM_X"


def test_v060_get_company_rejects_bad_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.get_company(company_id="TRK_wrong"))
    assert out["error"] is True
    assert "COM" in out["message"]


@responses.activate
def test_v060_create_company_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"id": "COM_NEW", "name": "Acme"},
        status=201,
    )
    out = json.loads(server_mod.create_company(name="Acme"))
    assert out["id"] == "COM_NEW"
    body = json.loads(responses.calls[1].request.body)
    assert body["name"] == "Acme"
    assert body["time_zone"] == "America/New_York"
    # v0.6.1 audit fix: optional bools are no longer sent unless caller
    # explicitly specified: sending them would otherwise disable paid
    # features that are enabled at the account level.
    assert "callscore_enabled" not in body
    assert "lead_scoring_enabled" not in body
    assert "callscribe_enabled" not in body


def test_v060_create_company_rejects_empty_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_company(name=""))
    assert out["error"] is True


def test_v060_create_company_rejects_oversize_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_company(name="A" * 256))
    assert out["error"] is True


@responses.activate
def test_v060_update_company_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/companies/COM_X.json",
        json={"id": "COM_X", "name": "Renamed"},
        status=200,
    )
    out = json.loads(server_mod.update_company(company_id="COM_X", name="Renamed"))
    assert out["name"] == "Renamed"


def test_v060_update_company_no_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_company(company_id="COM_X"))
    assert out["error"] is True
    assert "No fields supplied" in out["message"]


@responses.activate
def test_v060_delete_company_returns_response(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/companies/COM_X.json",
        json={"id": "COM_X", "status": "disabled", "disabled_at": "2026-04-24T12:00:00Z"},
        status=200,
    )
    out = json.loads(server_mod.delete_company(company_id="COM_X"))
    assert out["deleted"] is True
    assert out["company_id"] == "COM_X"
    assert out["response"]["status"] == "disabled"


# ---- Users CRUD ----

@responses.activate
def test_v060_get_user_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/users/USR_X.json",
        json={"id": "USR_X", "email": "x@y.com"},
        status=200,
    )
    out = json.loads(server_mod.get_user(user_id="USR_X"))
    assert out["email"] == "x@y.com"


def test_v060_get_user_rejects_bad_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.get_user(user_id="COM_wrong"))
    assert out["error"] is True
    assert "USR" in out["message"]


def test_v060_create_user_rejects_bad_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_user(
        email="not-an-email", first_name="A", last_name="B",
    ))
    assert out["error"] is True
    assert "email" in out["message"]


def test_v060_create_user_rejects_empty_first_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_user(
        email="ok@x.com", first_name="", last_name="B",
    ))
    assert out["error"] is True


def test_v060_create_user_validates_company_ids(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_user(
        email="ok@x.com", first_name="A", last_name="B",
        company_ids=["COM_ok", "BAD_PREFIX"],
    ))
    assert out["error"] is True
    assert "COM" in out["message"]


@responses.activate
def test_v060_create_user_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/users.json",
        json={"id": "USR_NEW", "email": "ok@x.com"},
        status=201,
    )
    out = json.loads(server_mod.create_user(
        email="ok@x.com", first_name="A", last_name="B", role="reporting",
        company_ids=["COM_X"],
    ))
    assert out["id"] == "USR_NEW"
    body = json.loads(responses.calls[1].request.body)
    # CallRail's documented field is `companies`, not `company_ids`.
    assert body == {
        "email": "ok@x.com", "first_name": "A", "last_name": "B",
        "role": "reporting", "companies": ["COM_X"],
    }


def test_v061_create_user_rejects_empty_role(monkeypatch: pytest.MonkeyPatch) -> None:
    """v0.6.1 HIGH fix: pre-fix, create_user(role='') logged 'unknown role'
    warning + posted empty role to CallRail."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_user(
        email="ok@x.com", first_name="A", last_name="B", role="",
    ))
    assert out["error"] is True
    assert "role" in out["message"]


def test_v061_create_user_rejects_oversize_first_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_user(
        email="ok@x.com", first_name="A" * 101, last_name="B",
    ))
    assert out["error"] is True
    assert "first_name" in out["message"]


def test_v061_create_user_rejects_company_ids_not_a_list(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.6.1 LOW fix: company_ids='COM_X' (string instead of list) used to
    iterate chars and produce confusing per-char errors."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_user(
        email="ok@x.com", first_name="A", last_name="B",
        company_ids="COM_X",  # type: ignore[arg-type]
    ))
    assert out["error"] is True
    assert "list" in out["message"]


def test_v061_update_user_empty_email_says_required(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.6.1 MED fix: pre-fix, update_user(email='   ') returned
    'doesn't look like a valid email' instead of 'required'."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_user(user_id="USR_X", email="   "))
    assert out["error"] is True
    # v1.3.0: email changes need the user's current password (CallRail
    # docs), which this server never handles, so every email value is
    # rejected with that explanation before any format check.
    assert "password" in out["message"]


# ============================================================
# v0.7.0: Final API parity (the safe, account-perm-allowed subset)
# ============================================================

@responses.activate
def test_v070_get_tag_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/tags/12345.json",
        json={"id": 12345, "name": "lead"},
        status=200,
    )
    out = json.loads(server_mod.get_tag(tag_id="12345"))
    assert out["id"] == 12345


def test_v070_get_tag_rejects_non_numeric(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.get_tag(tag_id="abc"))
    assert out["error"] is True
    assert "numeric" in out["message"]


@responses.activate
def test_v070_list_integrations_requires_company_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.list_integrations(company_id=""))
    assert out["error"] is True


@responses.activate
def test_v070_list_integrations_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/integrations.json",
        json={"integrations": [{"id": 1, "type": "GoogleMyBusiness"}]},
        status=200,
    )
    out = json.loads(server_mod.list_integrations(company_id="COM_X"))
    assert out["integrations"][0]["type"] == "GoogleMyBusiness"
    assert "company_id=COM_X" in responses.calls[1].request.url


@responses.activate
def test_v070_get_integration(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/integrations/123.json",
        json={"id": 123, "type": "Webhook"},
        status=200,
    )
    out = json.loads(server_mod.get_integration(integration_id="123"))
    assert out["id"] == 123


def test_v070_create_form_submission_requires_three_url_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All three of referrer/referring_url/landing_page_url required by CallRail."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_form_submission(
        company_id="COM_X", form_url="https://x/form", form_data={"phone": "4125551234"},
        referrer="", referring_url="x", landing_page_url="y",
    ))
    assert out["error"] is True
    assert "referrer" in out["message"]


@responses.activate
def test_v070_create_form_submission_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/form_submissions.json",
        json={"id": "FOR_NEW"},
        status=201,
    )
    out = json.loads(server_mod.create_form_submission(
        company_id="COM_X",
        form_url="https://offline/walk-in",
        form_data={"name": "Walk-In Lead", "phone": "412-555-1234"},
        referrer="(direct)",
        referring_url="https://offline",
        landing_page_url="https://offline",
    ))
    assert out["id"] == "FOR_NEW"
    body = json.loads(responses.calls[1].request.body)
    assert body == {
        "company_id": "COM_X",
        "form_url": "https://offline/walk-in",
        "form_data": {"name": "Walk-In Lead", "phone": "412-555-1234"},
        "referrer": "(direct)",
        "referring_url": "https://offline",
        "landing_page_url": "https://offline",
    }
    assert len(responses.calls) == 2  # no lead fields, so no follow-up PUT


def test_v070_create_outbound_call_requires_confirmation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Mirror create_tracker's confirm_billing pattern: outbound calls
    are dangerous (real dialing + minute cost + legal implications)."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_outbound_call(
        caller_id="+14129548337",
        business_phone_number="+14125559999",
        customer_phone_number="+14125551234",
    ))
    assert out["error"] is True
    assert "confirm_dialing" in out["message"]


def test_v070_create_outbound_call_rejects_bad_phone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_outbound_call(
        caller_id="not-a-phone",
        business_phone_number="+14125559999",
        customer_phone_number="+14125551234",
        confirm_dialing=True,
    ))
    assert out["error"] is True


def test_v070_create_notification_requires_alert_type(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.create_notification(
        name="Test", user_id="USR_X", alert_type="",
    ))
    assert out["error"] is True


@responses.activate
def test_v070_create_notification_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.POST,
        "https://api.callrail.com/v3/a/ACC1/notifications.json",
        json={"id": 9999, "name": "All calls"},
        status=201,
    )
    out = json.loads(server_mod.create_notification(
        name="All calls", user_id="USR_X", alert_type="all_calls",
    ))
    assert out["id"] == 9999


def test_v070_update_notification_no_fields(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_notification(notification_id="1234"))
    assert out["error"] is True
    assert "No updatable fields supplied" in out["message"]


@responses.activate
def test_v070_delete_notification(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/notifications/1234.json",
        status=204,
    )
    out = json.loads(server_mod.delete_notification(notification_id="1234"))
    assert out["deleted"] is True


def test_v060_create_user_warns_on_unknown_role(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    """Unknown roles aren't rejected (CallRail may have plan-specific
    roles), but log a warning so the user knows."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    import logging
    with caplog.at_level(logging.WARNING):
        # Will fail at network call (no key). We just want to verify the
        # warning fires before the network attempt.
        json.loads(server_mod.create_user(
            email="ok@x.com", first_name="A", last_name="B", role="archmage",
        ))
    assert "archmage" in caplog.text


@responses.activate
def test_v060_update_user_happy(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/users/USR_X.json",
        json={"id": "USR_X", "companies": [{"id": "COM1", "name": "A"}]},
        status=200,
    )
    out = json.loads(server_mod.update_user(user_id="USR_X", company_ids=["COM1"]))
    assert out["companies"][0]["id"] == "COM1"
    assert json.loads(responses.calls[1].request.body) == {"companies": ["COM1"]}


@responses.activate
def test_v060_delete_user(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/users/USR_X.json",
        status=204,
    )
    out = json.loads(server_mod.delete_user(user_id="USR_X"))
    assert out["deleted"] is True


# ---- Singletons + Webhooks ----

@responses.activate
def test_v060_get_form_submission(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/form_submissions/FOR_X.json",
        json={"id": "FOR_X", "form_data": {"name": "Kevin"}},
        status=200,
    )
    out = json.loads(server_mod.get_form_submission(submission_id="FOR_X"))
    assert out["id"] == "FOR_X"


@responses.activate
def test_v060_get_text_message(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Real CallRail conv IDs are short alphanumeric like "8hw3p".
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/text-messages/8hw3p.json",
        json={"id": "8hw3p", "customer_phone_number": "+15551234567"},
        status=200,
    )
    out = json.loads(server_mod.get_text_message(conversation_id="8hw3p"))
    assert out["id"] == "8hw3p"


def test_v060_get_text_message_rejects_empty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.get_text_message(conversation_id=""))
    assert out["error"] is True






# ---- Validate_email helper ----

@pytest.mark.parametrize("email,ok", [
    ("ok@example.com", True),
    ("a.b+tag@sub.domain.com", True),
    ("plainstring", False),
    ("@nodomain.com", False),
    ("nodot@nodomain", False),
    ("space in@email.com", False),
    ("", False),
])
def test_v060_validate_email(email: str, ok: bool) -> None:
    from callrail_mcp.server import _validate_email
    got_ok, _ = _validate_email(email)
    assert got_ok is ok


def test_v047_validate_window_caps_huge_days() -> None:
    """v0.4.7 fix (round 16): days=10**18 was passing _validate_window
    (only floors at 0) and crashing _date_window with OverflowError from
    timedelta(days=10**18)."""
    ok, msg = _validate_window(10**18, None, None)
    assert not ok
    assert "36500" in msg or "lookback" in msg
    # Boundary: 36500 itself is allowed.
    ok, _ = _validate_window(36500, None, None)
    assert ok


def test_v047_date_window_coerces_string_days() -> None:
    """v0.4.7 fix (round 14 HIGH): `_validate_window` coerced `days` to int
    locally but only returned (ok, msg); `_date_window` still got the raw
    string, crashing with `TypeError: '>' not supported between str and int`.
    This exercises the end-to-end string-`days` path that v0.4.3's validator
    test missed."""
    out = _date_window("7", None, None)
    assert "start_date" in out and "end_date" in out
    # Silent coercion on garbage → treat as no window rather than crash.
    out = _date_window("not-a-number", None, None)
    assert out == {}


def test_v047_list_calls_accepts_string_days(monkeypatch: pytest.MonkeyPatch) -> None:
    """End-to-end check: an MCP client sending `days="7"` shouldn't crash."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    # Use a real `responses` mock to exercise the full call path.
    with responses.RequestsMock() as rsps:
        rsps.add(
            responses.GET,
            "https://api.callrail.com/v3/a.json",
            json={"accounts": [{"id": "ACC1"}]},
            status=200,
        )
        rsps.add(
            responses.GET,
            "https://api.callrail.com/v3/a/ACC1/calls.json",
            json={"calls": [], "total_pages": 1},
            status=200,
        )
        # Passing days as a string: pre-v0.4.7 this was an uncaught TypeError.
        # Note: live MCP clients almost always get per_page/days coerced by
        # FastMCP before dispatch, but in-process callers can send strings.
        out = json.loads(server_mod.list_calls(days="7"))  # type: ignore[arg-type]
        assert "calls" in out or out.get("error") is False


def test_v046_clean_tag_list_logs_dropped_non_strings(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """v0.4.6 fix (F5): non-string entries silently dropped. Now logged."""
    import logging
    with caplog.at_level(logging.WARNING):
        result = _clean_tag_list(["hot", 42, "lead", None, "vip"])
    assert result == ["hot", "lead", "vip"]
    assert "dropped 2 non-string" in caplog.text


@responses.activate
def test_v045_usage_summary_paginates_companies(server_with_mock_client) -> None:
    """v0.4.5 fix (F11): companies list now paginated. Pre-fix would
    silently truncate at 250 companies (single-page request)."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    # Page 1: 2 companies
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_A", "name": "A", "status": "active"},
            {"id": "COM_B", "name": "B", "status": "active"},
        ], "total_pages": 2},
        status=200,
    )
    # Page 2: 1 more
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_C", "name": "C", "status": "active"},
        ], "total_pages": 2},
        status=200,
    )
    # Each company gets a trackers + calls call.
    for _ in range(3):
        responses.add(
            responses.GET,
            "https://api.callrail.com/v3/a/ACC1/trackers.json",
            json={"trackers": [], "total_pages": 1},
            status=200,
        )
        responses.add(
            responses.GET,
            "https://api.callrail.com/v3/a/ACC1/calls.json",
            json={"calls": [], "total_pages": 1},
            status=200,
        )
    out = json.loads(server_mod.usage_summary(days=30))
    # All 3 companies counted, not just first 2.
    assert len(out["by_company"]) == 3


@responses.activate
def test_v043_paginate_handles_missing_total_pages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.4.2 fix: previously hardcoded `total_pages` default to 1, silently
    truncating to page 1 whenever the field was missing. Now falls back to
    'stop on empty page'."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    # Page 1: 100 items, NO total_pages.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": f"CAL_{i}"} for i in range(100)]},
        status=200,
    )
    # Page 2: 50 items, NO total_pages.
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": f"CAL_{i}"} for i in range(100, 150)]},
        status=200,
    )
    # Page 3: empty (terminator).
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": []},
        status=200,
    )
    items = list(
        server_mod.client.paginate(
            "a/ACC1/calls.json", {"per_page": 100}, items_key="calls"
        )
    )
    # Pre-fix: 100. Post-fix: 150 (all data preserved).
    assert len(items) == 150


@responses.activate
def test_call_eligibility_check_custom_threshold(server_with_mock_client) -> None:
    """A 30s call passes if user lowered Google's threshold to 15s."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL_SHORT.json",
        json={
            "gclid": "CjwK_x",
            "duration": 30,
            "answered": True,
            "source_name": "google",
        },
        status=200,

    )
    out = json.loads(
        server_mod.call_eligibility_check(call_id="CAL_SHORT", google_ads_min_duration_seconds=15)
    )
    assert out["google_ads_eligible"] is True
    assert out["threshold_used"] == 15


# ============================================================
# v1.0.5 fresh-eyes audit regression tests
# ============================================================


def test_v105_date_window_honors_explicit_end_date() -> None:
    """F48: explicit end_date must anchor the days-lookback, not be
    silently overwritten with today ("explicit dates always win")."""
    from callrail_mcp.server import _date_window

    out = _date_window(7, None, "2026-06-01")
    assert out["end_date"] == "2026-06-01"
    assert out["start_date"] == "2026-05-25"  # 2026-06-01 minus 7 days


def test_v105_date_window_no_dates_unchanged() -> None:
    """Regression guard: the no-explicit-dates path still ends today."""
    from datetime import datetime, timezone

    from callrail_mcp.server import _date_window

    out = _date_window(7, None, None)
    assert out["end_date"] == datetime.now(timezone.utc).date().isoformat()


def test_v105_bulk_update_string_days_does_not_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F5: days="7" (loose-JSON MCP client) previously raised an uncaught
    TypeError in the filter check (str < int) before validation ran."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    # No URL stubs registered → any network attempt raises ConnectionError,
    # but the pre-network filter/validation must NOT raise TypeError.
    out = json.loads(server_mod.bulk_update_calls(days="0", set_note="x"))  # type: ignore[arg-type]
    assert out["error"] is True
    assert "filter" in out["message"]


@responses.activate
def test_v105_compare_periods_accepts_string_days(
    server_with_mock_client,
) -> None:
    """F18: days="30" was spuriously rejected with a misleading
    'exceeds cap of 365' message. After coercion it must proceed."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.compare_periods(days="30"))  # type: ignore[arg-type]
    assert "error" not in out
    assert out["window_days"] == 30


def test_v105_compare_periods_string_days_over_cap_still_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 365 cap must hold for string input too (no coercion bypass)."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.compare_periods(days="400"))  # type: ignore[arg-type]
    assert out["error"] is True
    assert "365" in out["message"]


@responses.activate
def test_v105_paginate_coerces_string_total_pages(
    server_with_mock_client,
) -> None:
    """F1: a malformed string total_pages ("1") must not raise TypeError
    through the generator; coerce or fall back to stop-on-empty-page."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": "CAL1"}], "total_pages": "1"},
        status=200,
    )
    client = server_mod.get_client()
    items = list(client.paginate("a/ACC1/calls.json", {}, items_key="calls"))
    assert len(items) == 1


@responses.activate
def test_v105_paginate_garbage_total_pages_falls_back(
    server_with_mock_client,
) -> None:
    """Uncoercible total_pages is treated as missing (stop on empty page)."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"id": "CAL1"}], "total_pages": "garbage"},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [], "total_pages": "garbage"},
        status=200,
    )
    client = server_mod.get_client()
    items = list(client.paginate("a/ACC1/calls.json", {}, items_key="calls"))
    assert len(items) == 1


def test_v105_create_tag_rejects_empty_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """F12: create_tag was the only write tool with zero input validation;
    empty name/company_id burned an API call before failing server-side."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.create_tag(name="", company_id="COM1"))
    assert out["error"] is True and "name" in out["message"]
    out = json.loads(server_mod.create_tag(name="vip", company_id=""))
    assert out["error"] is True and "company_id" in out["message"]
    out = json.loads(server_mod.create_tag(name="vip", company_id="not-com-prefixed"))
    assert out["error"] is True and "COM" in out["message"]
    out = json.loads(server_mod.create_tag(name="x" * 300, company_id="COM1"))
    assert out["error"] is True and "length" in out["message"]


@responses.activate
def test_v105_list_companies_page_param(server_with_mock_client) -> None:
    """F28: agencies with >per_page companies previously had no way to
    fetch page 2 through this tool."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [{"id": "COM_page2"}], "page": 2},
        status=200,
    )
    out = json.loads(server_mod.list_companies(page=2))
    assert out["companies"][0]["id"] == "COM_page2"
    # Assert the page param actually reached the wire.
    assert "page=2" in responses.calls[-1].request.url


# ============================================================
# v1.1.0: new tools (leads, SMS threads, server-side stats,
# page views) + enum expansion + transcript-gating hint
# ============================================================


def _stub_account() -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )


@responses.activate
def test_v110_list_leads(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/leads.json",
        json={"leads": [{"id": "PER1", "name": "Kevin"}], "total_records": 1},
        status=200,
    )
    out = json.loads(server_mod.list_leads(company_id="COM1"))
    assert out["leads"][0]["id"] == "PER1"
    assert "company_id=COM1" in responses.calls[-1].request.url


@responses.activate
def test_v110_get_lead_timeline(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/leads/PER1/timeline.json",
        json={"lead": {"id": "PER1"}, "timeline": [{"type": "call"}]},
        status=200,
    )
    out = json.loads(server_mod.get_lead_timeline(lead_id="PER1"))
    assert out["timeline"][0]["type"] == "call"


def test_v110_get_lead_timeline_rejects_empty_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.get_lead_timeline(lead_id=""))
    assert out["error"] is True and "lead_id" in out["message"]


@responses.activate
def test_v110_list_and_get_sms_threads(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/sms-threads.json",
        json={"sms_threads": [{"id": "THR1", "lead_qualification": None}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/sms-threads/THR1.json",
        json={"id": "THR1", "notes": None, "tags": []},
        status=200,
    )
    out = json.loads(server_mod.list_sms_threads())
    assert out["sms_threads"][0]["id"] == "THR1"
    out = json.loads(server_mod.get_sms_thread(thread_id="THR1"))
    assert out["id"] == "THR1"


@responses.activate
def test_v110_update_sms_thread_body(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.PUT,
        "https://api.callrail.com/v3/a/ACC1/sms-threads/THR1.json",
        json={"id": "THR1", "tags": [{"name": "hot"}]},
        status=200,
    )
    out = json.loads(server_mod.update_sms_thread(
        thread_id="THR1", tags=["hot"], notes="called back",
        lead_qualification="good_lead",
    ))
    assert out["id"] == "THR1"
    body = json.loads(responses.calls[-1].request.body)
    assert body == {
        "notes": "called back",
        "tags": ["hot"],
        "append_tags": True,
        "lead_qualification": "good_lead",
    }


def test_v110_update_sms_thread_requires_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.update_sms_thread(thread_id="THR1"))
    assert out["error"] is True and "No fields" in out["message"]
    out = json.loads(server_mod.update_sms_thread(thread_id="THR1", notes="x" * 4001))
    assert out["error"] is True and "length" in out["message"]


@responses.activate
def test_v110_call_stats(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/summary.json",
        json={
            "total_results": {"total_calls": 232},
            "grouped_by": "source",
            "grouped_results": [{"key": "Direct", "total_calls": 11}],
        },
        status=200,
    )
    out = json.loads(server_mod.call_stats(group_by="source", days=7))
    assert out["total_results"]["total_calls"] == 232
    assert "group_by=source" in responses.calls[-1].request.url


def test_v110_call_stats_rejects_bad_group_by(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.call_stats(group_by="astrology"))
    assert out["error"] is True and "group_by" in out["message"]
    # require_window holds: days=0 with no dates rejected.
    out = json.loads(server_mod.call_stats(group_by="source", days=0))
    assert out["error"] is True


@responses.activate
def test_v110_call_timeseries_and_form_stats(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/timeseries.json",
        json={"total_results": {"total_calls": 5}, "data": [{"date": "2026-07-01", "total_calls": 5}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/forms/summary.json",
        json={"total_results": {"total_forms": 3}},
        status=200,
    )
    out = json.loads(server_mod.call_timeseries(days=7))
    assert out["data"][0]["total_calls"] == 5
    out = json.loads(server_mod.form_stats(days=7))
    assert out["total_results"]["total_forms"] == 3


@responses.activate
def test_v110_get_call_page_views(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL9/page_views.json",
        json={"page_views": [{"url": "/pricing"}]},
        status=200,
    )
    out = json.loads(server_mod.get_call_page_views(call_id="CAL9"))
    assert out["page_views"][0]["url"] == "/pricing"


def test_v110_page_views_requires_cal_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.get_call_page_views(call_id="XYZ9"))
    assert out["error"] is True and "CAL" in out["message"]


def test_v110_tag_colors_expanded() -> None:
    """The 24 documented colors (cyan1 live-verified 2026-07-03) must
    pass client-side validation; garbage must still fail."""
    from callrail_mcp.client import VALID_TAG_COLORS

    assert len(VALID_TAG_COLORS) == 24
    for c in ("cyan1", "green4", "pink3", "orange4", "blue2", "yellow2"):
        assert c in VALID_TAG_COLORS
    assert "mauve1" not in VALID_TAG_COLORS


def test_v110_source_types_expanded() -> None:
    """Documented values added; empirically-proven ones kept."""
    from callrail_mcp.server import VALID_SOURCE_TYPES

    for s in ("landing_url", "landing_params", "web_referrer", "search",
              "mobile_ad_extension"):
        assert s in VALID_SOURCE_TYPES
    # Production-proven values the docs still omit must remain.
    assert "facebook_all" in VALID_SOURCE_TYPES
    assert "bing_all" in VALID_SOURCE_TYPES


@responses.activate
def test_v110_transcript_404_carries_premium_ci_hint(
    server_with_mock_client,
) -> None:
    """Since CallRail's 2026-05-21 change, transcript 404s are ambiguous
    (no transcript vs no Premium CI subscription); the envelope must
    say so instead of returning a bare 404."""
    _stub_account()
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL404.json",
        json={"id": "CAL404", "transcription": None, "conversational_transcript": None},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL404/transcription.json",
        json={"error": "not found"},
        status=404,
    )
    out = json.loads(server_mod.get_call_transcript(call_id="CAL404"))
    assert out["error"] is True
    assert out["status"] == 404
    assert "Premium Conversation Intelligence" in out["hint"]


# ============================================================
# v1.1.1 deep-audit targeted regressions (response-shape holes +
# NaN wire-safety + docstring-promised coercions)
# ============================================================


@responses.activate
def test_v111_paginate_string_items_stops_cleanly(server_with_mock_client) -> None:
    """A string where the items array belongs must NOT be yielded as
    single characters (consumers crash on 'str'.get())."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": "oops-not-a-list", "total_pages": 5},
        status=200,
    )
    client = server_mod.get_client()
    items = list(client.paginate("a/ACC1/calls.json", {}, items_key="calls"))
    assert items == []


@responses.activate
def test_v111_resolve_account_id_rejects_dict_accounts(
    server_with_mock_client,
) -> None:
    """accounts as a dict previously raised raw KeyError(0). It must be a
    CallRailError so tool bodies catch it."""
    from callrail_mcp.client import CallRailError

    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": {"id": "ACC1"}},
        status=200,
    )
    client = server_mod.get_client()
    with pytest.raises(CallRailError, match="expected list"):
        client.resolve_account_id()


def test_v111_nan_value_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    """NaN/Infinity serialize as invalid JSON tokens (json.dumps
    allow_nan default), so they must be rejected pre-network on all three
    tools with a float `value` param."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    for bad in (float("nan"), float("inf"), float("-inf")):
        out = json.loads(server_mod.update_form_submission(
            submission_id="FOR1", value=bad))
        assert out["error"] is True and "finite" in out["message"]
        out = json.loads(server_mod.update_sms_thread(thread_id="THR1", value=bad))
        assert out["error"] is True and "finite" in out["message"]
        out = json.loads(server_mod.create_form_submission(
            company_id="COM1", form_url="https://x/f", form_data={"phone": "4125551234"},
            referrer="(direct)", referring_url="https://x", landing_page_url="https://y",
            value=bad))
        assert out["error"] is True and "finite" in out["message"]


@responses.activate
def test_v111_tag_id_accepts_numeric_form(server_with_mock_client) -> None:
    """delete_tag's docstring has always promised 'accepts string or
    numeric forms', but an int tag_id previously crashed with TypeError."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.DELETE,
        "https://api.callrail.com/v3/a/ACC1/tags/812.json",
        status=204,
    )
    out = json.loads(server_mod.delete_tag(tag_id=812))  # type: ignore[arg-type]
    assert out["deleted"] is True and out["tag_id"] == "812"


@responses.activate
def test_v111_search_accepts_json_number_phone(server_with_mock_client) -> None:
    """A phone number arriving as a JSON number (int) is coerced, not
    crashed on (previously raw TypeError from _digits_only)."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.search_calls_by_number(phone_number=4125551234))  # type: ignore[arg-type]
    assert out["match_count"] == 0


def test_v111_clamp_helpers_coerce_garbage() -> None:
    from callrail_mcp.server import _clamp_page, _clamp_per_page

    assert _clamp_per_page("250") == 250  # type: ignore[arg-type]
    assert _clamp_per_page("") == 1  # type: ignore[arg-type]
    assert _clamp_per_page(None) == 1  # type: ignore[arg-type]
    assert _clamp_per_page(9999) == 250
    assert _clamp_page("3") == 3  # type: ignore[arg-type]
    assert _clamp_page("") == 1  # type: ignore[arg-type]
    assert _clamp_page(-5) == 1


# ============================================================
# v1.1.2 round-3 deep audit: response-shape holes + hypothesis finds
# ============================================================


def test_v112_ancient_end_date_does_not_crash(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hypothesis find: valid-format ancient end_date minus a large
    days lookback lands before year 1 → OverflowError crashed the tool
    (reachable in production despite the 36500-day cap)."""
    from unittest.mock import MagicMock

    m = MagicMock()
    m.resolve_account_id.return_value = "ACC1"
    m.get.return_value = {"calls": []}
    server_mod._client = m
    out = json.loads(server_mod.list_calls(days=36500, end_date="0001-01-01"))
    assert "error" not in out  # clamped, not crashed


@responses.activate
def test_v112_paginate_skips_non_dict_items(server_with_mock_client) -> None:
    """Non-dict items in a collection must be skipped (consumers call
    item.get() and crashed with raw AttributeError)."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": ["garbage", 42, None, {"id": "CAL1"}], "total_pages": 1},
        status=200,
    )
    client = server_mod.get_client()
    items = list(client.paginate("a/ACC1/calls.json", {}, items_key="calls"))
    assert items == [{"id": "CAL1"}]


@responses.activate
def test_v112_eligibility_check_survives_wrong_typed_fields(
    server_with_mock_client,
) -> None:
    """Wrong-typed source/utm fields crashed .lower() with raw
    AttributeError."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls/CAL7.json",
        json={"gclid": [], "utm_source": 9, "source": {}, "source_name": 4,
              "duration": "x", "answered": "maybe"},
        status=200,
    )
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL7"))
    assert out["google_ads_eligible"] is False  # graceful, not a crash


@responses.activate
def test_v112_search_survives_non_string_phone_field(
    server_with_mock_client,
) -> None:
    """A non-string customer_phone_number in a call record crashed
    _digits_only with raw TypeError."""
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"customer_phone_number": 55},
            {"customer_phone_number": "+14125551234"},
        ], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.search_calls_by_number(phone_number="4125551234"))
    assert out["match_count"] == 1


def test_v113_days_cap_boundary(monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation-testing find: the 36500-day cap had no boundary test;
    a mutant raising the cap 1000x survived (existing test used 10**18,
    which passes any large cap)."""
    from unittest.mock import MagicMock

    m = MagicMock()
    m.resolve_account_id.return_value = "ACC1"
    m.get.return_value = {"calls": []}
    server_mod._client = m
    out = json.loads(server_mod.list_calls(days=36501))
    assert out["error"] is True and "36500" in out["message"]
    out = json.loads(server_mod.list_calls(days=36500))
    assert "error" not in out


# ============================================================
# v1.2.0: CallRail API contract corrections (2026-09 audit)
# ============================================================


def test_v120_answer_status_replaces_bogus_answered_param(
    server_with_mock_client,
) -> None:
    """CallRail has no `answered` query param; live-verified 2026-09-07 that
    passing it returns EVERY call. The real filter is `answer_status`."""

    @responses.activate
    def run(**kw):
        responses.add(
            responses.GET, "https://api.callrail.com/v3/a.json",
            json={"accounts": [{"id": "ACC1"}]}, status=200)
        responses.add(
            responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
            json={"calls": [], "total_pages": 1}, status=200)
        out = json.loads(server_mod.list_calls(**kw))
        return out, responses.calls[-1].request.url

    # Deprecated alias must translate, never be forwarded verbatim.
    _, url = run(answered="true")
    assert "answer_status=answered" in url and "answered=" not in url.replace("answer_status=", "")
    _, url = run(answered="false")
    assert "answer_status=missed" in url
    _, url = run(answer_status="voicemail")
    assert "answer_status=voicemail" in url
    # Invalid values rejected instead of silently ignored by the API.
    out = json.loads(server_mod.list_calls(answer_status="bogus"))
    assert out["error"] is True and "answer_status" in out["message"]
    out = json.loads(server_mod.list_calls(answered="yes"))
    assert out["error"] is True
    out = json.loads(server_mod.list_calls(answered="true", answer_status="missed"))
    assert out["error"] is True and "not both" in out["message"]


@responses.activate
def test_v120_list_calls_source_filtered_client_side(
    server_with_mock_client,
) -> None:
    """`source` is not a server-side filter. It must not reach the wire, and
    the page must actually be filtered rather than returned unfiltered."""
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": "CAL1", "source": "Google Ads"},
            {"id": "CAL2", "source": "Bing Ads"},
            {"id": "CAL3", "source": "google ads"},
        ], "total_records": 3, "total_pages": 1}, status=200)
    out = json.loads(server_mod.list_calls(source="Google Ads"))
    assert "source=" not in responses.calls[-1].request.url
    assert [c["id"] for c in out["calls"]] == ["CAL1", "CAL3"]  # case-insensitive
    assert out["source_filter"]["applied"] == "client_side_current_page"
    assert out["source_filter"]["matched_on_page"] == 2


@responses.activate
def test_v120_bulk_update_source_filter_is_honored(
    server_with_mock_client,
) -> None:
    """THE destructive bug: source= was forwarded and ignored, so a commit
    run updated every call in the window. It must now match client-side."""
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [
            {"id": "CAL1", "source": "Bing Ads"},
            {"id": "CAL2", "source": "Google Ads"},
            {"id": "CAL3", "source": "Bing Ads"},
        ], "total_pages": 1}, status=200)
    out = json.loads(server_mod.bulk_update_calls(
        source="Bing Ads", days=7, set_note="x", dry_run=True))
    assert out["matched"] == 2
    assert {c["id"] for c in out["would_update_calls"]} == {"CAL1", "CAL3"}
    assert "source=" not in responses.calls[-1].request.url


def test_v120_bulk_update_rejects_spam_false(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CallRail cannot un-mark spam via API; advertising it was a lie."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.bulk_update_calls(
        company_id="COM1", set_spam=False, dry_run=False))
    assert out["error"] is True and "un-mark" in out["message"]


def test_v120_webhook_tools_removed() -> None:
    """/webhooks.json does not exist in CallRail v3 (live: 404). The two
    tools that called it could only ever return an error envelope."""
    names = {t.name for t in server_mod.mcp._tool_manager.list_tools()}
    assert "list_webhooks" not in names
    assert "get_webhook" not in names
    assert "list_integrations" in names  # the documented replacement


def test_v120_call_stats_accepts_full_group_by_enum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """company_id and last_requested_page are valid per the API's own 400
    message but were rejected client-side."""
    from callrail_mcp.server import VALID_CALL_STATS_GROUP_BY

    assert set(VALID_CALL_STATS_GROUP_BY) == {
        "company", "company_id", "source", "keywords",
        "campaign", "referrer", "landing_page", "last_requested_page", "tracker",
    }
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.call_stats(group_by="tags"))
    assert out["error"] is True and "group_by" in out["message"]


def test_v120_timeseries_point_cap_and_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """CallRail 400s past 200 data points; we must catch it pre-network and
    accept `interval` as the documented remedy."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = CallRailClient(max_retries=0)
    out = json.loads(server_mod.call_timeseries(days=365))
    assert out["error"] is True and "200" in out["message"]
    out = json.loads(server_mod.call_timeseries(days=365, interval="bogus"))
    assert out["error"] is True and "interval" in out["message"]


@responses.activate
def test_v120_timeseries_interval_reaches_wire(server_with_mock_client) -> None:
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/timeseries.json",
        json={"total_results": {"total_calls": 1}, "data": []}, status=200)
    out = json.loads(server_mod.call_timeseries(days=365, interval="month"))
    assert "error" not in out
    assert "interval=month" in responses.calls[-1].request.url


@responses.activate
def test_v120_eligibility_matches_display_name_sources(
    server_with_mock_client,
) -> None:
    """`source` is a display name ("Google Ads"), not a slug. Pre-fix, a
    Google Ads call without a gclid was reported as not-Google."""
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CALG.json",
        json={"source": "Google Ads", "duration": 120, "answered": True,
              "gclid": None}, status=200)
    out = json.loads(server_mod.call_eligibility_check(call_id="CALG"))
    assert out["checks"]["is_google_source"] is True


@responses.activate
def test_v120_eligibility_still_excludes_bing(server_with_mock_client) -> None:
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CALB.json",
        json={"source": "Bing Ads", "duration": 120, "answered": True,
              "gclid": None}, status=200)
    out = json.loads(server_mod.call_eligibility_check(call_id="CALB"))
    assert out["checks"]["is_google_source"] is False


@responses.activate
def test_v120_outbound_call_uses_documented_body(server_with_mock_client) -> None:
    """Pre-fix the body was {"from","to"}, fields CallRail does not accept."""
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"id": "CAL_NEW"}, status=201)
    json.loads(server_mod.create_outbound_call(
        caller_id="+14129548337",
        business_phone_number="+14125559999",
        customer_phone_number="+14125551234",
        confirm_dialing=True,
    ))
    body = json.loads(responses.calls[-1].request.body)
    assert body == {
        "caller_id": "+14129548337",
        "business_phone_number": "+14125559999",
        "customer_phone_number": "+14125551234",
    }


@responses.activate
def test_v120_update_company_sends_external_form_capture(
    server_with_mock_client,
) -> None:
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/companies/COM1.json",
        json={"id": "COM1"}, status=200)
    json.loads(server_mod.update_company(company_id="COM1", form_capture=True))
    body = json.loads(responses.calls[-1].request.body)
    assert body == {"external_form_capture": True}
    assert "form_capture" not in set(body) - {"external_form_capture"}


@responses.activate
def test_v120_call_summary_surfaces_scan_truncation(
    server_with_mock_client,
) -> None:
    """usage_summary/call_summary previously claimed '(no truncation)' while
    silently capping at 50 pages x 250 = 12,500 calls."""
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    # total_pages far above the 50-page cap => truncation.
    for _ in range(51):
        responses.add(
            responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
            json={"calls": [{"duration": 60, "answered": True}],
                  "total_pages": 999, "total_records": 249750}, status=200)
    out = json.loads(server_mod.call_summary(days=7))
    assert out["scan_truncated"] is True
    assert "UNDERSTATE" in out["scan_note"]


def test_v120_paginate_stats_reports_truncation(server_with_mock_client) -> None:
    @responses.activate
    def run():
        for _ in range(4):
            responses.add(
                responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
                json={"calls": [{"id": "C"}], "total_pages": 99,
                      "total_records": 500}, status=200)
        stats = {}
        items = list(server_mod.get_client().paginate(
            "a/ACC1/calls.json", {}, items_key="calls", max_pages=3, stats=stats))
        return items, stats

    items, stats = run()
    assert len(items) == 3
    assert stats["truncated"] is True
    assert stats["pages_fetched"] == 3
    assert stats["items_yielded"] == 3
    assert stats["total_records"] == 500


@responses.activate
def test_v120_compare_periods_excludes_failed_company_from_totals(
    server_with_mock_client,
) -> None:
    """A company whose pagination failed mid-window must not contribute its
    partial minutes to totals (usage_summary already excludes it)."""
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [{"id": "COM1", "name": "Co", "status": "active",
                             "time_zone": "UTC"}], "total_pages": 1}, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"error": "boom"}, status=503)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"error": "boom"}, status=503)
    out = json.loads(server_mod.compare_periods(days=7))
    assert out["partial_failures"]
    assert out["current"]["total_minutes"] == 0
    assert out["by_company"] == []


# ---------------------------------------------------------------------------
# v1.3.0: voicemail counts as missed (CallRail's own definition), form 403
# hint, account-id resolution, MCP tool annotations (2026-10 sweep)
# ---------------------------------------------------------------------------

_ACCOUNTS = {"accounts": [{"id": "ACC1"}]}
_A = "https://api.callrail.com/v3/a.json"
_CALLS = "https://api.callrail.com/v3/a/ACC1/calls.json"


def _voicemail_mix() -> dict:
    return {"calls": [
        {"id": "CAL1", "answered": True, "voicemail": False, "duration": 120,
         "first_call": True, "customer_phone_number": "+14125550001", "source": "Google Ads"},
        {"id": "CAL2", "answered": True, "voicemail": True, "duration": 5,
         "first_call": True, "customer_phone_number": "+14125550002", "source": "Google Ads"},
        {"id": "CAL3", "answered": False, "voicemail": False, "duration": 0,
         "first_call": False, "customer_phone_number": "+14125550003", "source": "Direct"},
    ], "total_pages": 1}


@responses.activate
def test_v130_call_summary_counts_voicemail_as_missed(server_with_mock_client) -> None:
    """Live-verified 2026-10-05: CallRail's answer_status=missed includes
    voicemail calls even though they carry answered=true. A summary that
    read the raw field undercounted missed by 30% on a real account."""
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    responses.add(responses.GET, _CALLS, json=_voicemail_mix(), status=200)
    out = json.loads(server_mod.call_summary(company_id="COM1", days=7))
    assert (out["total_calls"], out["answered"], out["missed"], out["voicemail"]) == (3, 1, 2, 1)


@responses.activate
def test_v130_spam_detector_treats_voicemail_as_unanswered(server_with_mock_client) -> None:
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    responses.add(responses.GET, _CALLS, json=_voicemail_mix(), status=200)
    out = server_mod.spam_detector(company_id="COM1", days=30)
    assert "went to voicemail" in out
    assert '"voicemail": true' in out


@responses.activate
def test_v130_eligibility_voicemail_is_not_answered(server_with_mock_client) -> None:
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL2.json",
        json={"id": "CAL2", "answered": True, "voicemail": True, "duration": 90,
              "gclid": "abc123", "source": "Google Ads", "utm_source": "google"},
        status=200)
    out = server_mod.call_eligibility_check("CAL2")
    assert "voicemail" in out.lower()
    assert '"answered": false' in out
    assert '"google_ads_eligible": false' in out


@responses.activate
def test_v130_bulk_update_preview_shows_voicemail(server_with_mock_client) -> None:
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    responses.add(responses.GET, _CALLS, json=_voicemail_mix(), status=200)
    out = json.loads(server_mod.bulk_update_calls(
        company_id="COM1", days=7, set_note="x", dry_run=True))
    rows = {r["id"]: r for r in out["would_update_calls"]}
    assert rows["CAL2"]["voicemail"] is True and rows["CAL1"]["voicemail"] is False


@responses.activate
def test_v130_list_calls_docstring_explains_voicemail() -> None:
    assert "includes calls that reached voicemail" in (server_mod.list_calls.__doc__ or "")


@pytest.mark.parametrize("tool,url", [
    ("list_form_submissions", "https://api.callrail.com/v3/a/ACC1/form_submissions.json"),
    ("form_stats", "https://api.callrail.com/v3/a/ACC1/forms/summary.json"),
])
@responses.activate
def test_v130_form_tools_hint_on_403(server_with_mock_client, tool, url) -> None:
    """GET form_submissions.json returns 403 when no company has form
    tracking enabled (every company reports form_capture=false), which a
    bare error makes look like a broken key."""
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    responses.add(responses.GET, url,
                  json={"error": "You do not have permission to perform the requested action"},
                  status=403)
    out = json.loads(getattr(server_mod, tool)(days=7))
    assert out["error"] is True and out["status"] == 403
    assert "form tracking" in out["hint"].lower()


@responses.activate
def test_v130_form_tools_404_has_no_hint(server_with_mock_client) -> None:
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    responses.add(responses.GET, "https://api.callrail.com/v3/a/ACC1/form_submissions.json",
                  json={"error": "not found"}, status=404)
    out = json.loads(server_mod.list_form_submissions(days=7))
    assert out["status"] == 404 and "hint" not in out


@responses.activate
def test_v130_account_id_env_override_skips_lookup(server_with_mock_client, monkeypatch) -> None:
    monkeypatch.setenv("CALLRAIL_ACCOUNT_ID", "  ACCENV  ")
    client = CallRailClient(max_retries=0)
    assert client.resolve_account_id() == "ACCENV"
    assert len(responses.calls) == 0


@responses.activate
def test_v130_explicit_account_id_beats_env(server_with_mock_client, monkeypatch) -> None:
    monkeypatch.setenv("CALLRAIL_ACCOUNT_ID", "ACCENV")
    assert CallRailClient(max_retries=0).resolve_account_id("ACCX") == "ACCX"


@responses.activate
def test_v130_empty_env_falls_through_to_lookup(server_with_mock_client, monkeypatch) -> None:
    monkeypatch.setenv("CALLRAIL_ACCOUNT_ID", "   ")
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    assert CallRailClient(max_retries=0).resolve_account_id() == "ACC1"


@responses.activate
def test_v130_account_lookup_is_cached_per_client(server_with_mock_client) -> None:
    """Every tool call used to pay for GET /a.json; now once per client."""
    responses.add(responses.GET, _A, json=_ACCOUNTS, status=200)
    client = CallRailClient(max_retries=0)
    assert client.resolve_account_id() == "ACC1"
    assert client.resolve_account_id() == "ACC1"
    assert len(responses.calls) == 1
    assert CallRailClient(max_retries=0).resolve_account_id() == "ACC1"
    assert len(responses.calls) == 2


_WRITE_TOOLS = {
    "create_tracker", "update_tracker", "delete_tracker", "update_call", "add_call_tags",
    "remove_call_tags", "update_form_submission", "create_tag", "update_tag", "delete_tag",
    "bulk_update_calls", "create_company", "update_company", "delete_company", "create_user",
    "update_user", "delete_user", "create_form_submission", "create_outbound_call",
    "create_notification", "update_notification", "delete_notification", "update_sms_thread",
    "spam_detector",  # auto_tag=True writes tags
}


def _ann(name: str) -> dict:
    tool = {t.name: t for t in server_mod.mcp._tool_manager.list_tools()}[name]
    assert tool.annotations is not None, name
    return tool.annotations.model_dump(by_alias=True)


@responses.activate
def test_v130_every_tool_is_annotated_and_read_only_set_is_exact() -> None:
    tools = server_mod.mcp._tool_manager.list_tools()
    assert len(tools) == 57
    non_read_only = {t.name for t in tools if not _ann(t.name)["readOnlyHint"]}
    assert non_read_only == _WRITE_TOOLS


@pytest.mark.parametrize("name,expect", [
    ("list_calls", {"readOnlyHint": True, "destructiveHint": False}),
    ("delete_company", {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}),
    ("bulk_update_calls", {"destructiveHint": True, "idempotentHint": False}),
    ("create_outbound_call", {"openWorldHint": True, "destructiveHint": False}),
    ("update_call", {"destructiveHint": False, "idempotentHint": True}),
    ("create_tracker", {"destructiveHint": False, "idempotentHint": False}),
])
@responses.activate
def test_v130_annotation_classes(name, expect) -> None:
    got = _ann(name)
    assert {k: got[k] for k in expect} == expect


# ---------------------------------------------------------------------------
# v1.3.0: server-side filters, time zones and optional `fields` on read tools
# ---------------------------------------------------------------------------

def _qs(url: str) -> dict[str, list[str]]:
    from urllib.parse import parse_qs, urlparse

    return parse_qs(urlparse(url).query)


def _v130_stub(path: str, payload: dict[str, object] | None = None) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        f"https://api.callrail.com/v3/a/ACC1/{path}",
        json=payload if payload is not None else {},
        status=200,
    )


@responses.activate
def test_v130_list_calls_forwards_server_side_filters(server_with_mock_client) -> None:
    _v130_stub("calls.json", {"calls": [], "page": 1, "total_pages": 1})
    out = json.loads(server_mod.list_calls(
        days=7, search="412", direction="inbound", device="mobile", call_type="first_call",
        lead_status="good_lead", tracker_id="TRK123", tags=["a", "b"], sort="duration",
        order="desc", time_zone="America/New_York",
    ))
    assert out.get("error") is not True
    qs = _qs(responses.calls[-1].request.url)
    assert qs["search"] == ["412"]
    assert qs["direction"] == ["inbound"]
    assert qs["device"] == ["mobile"]
    assert qs["call_type"] == ["first_call"]
    assert qs["lead_status"] == ["good_lead"]
    assert qs["tracker_id"] == ["TRK123"]
    assert qs["tags[]"] == ["a", "b"]
    assert qs["sort"] == ["duration"]
    assert qs["order"] == ["desc"]
    assert qs["time_zone"] == ["America/New_York"]
    assert "start_date" in qs and "end_date" in qs


@pytest.mark.parametrize("kwargs", [
    {"direction": "sideways"},
    {"device": "tablet"},
    {"call_type": "nope"},
    {"lead_status": "maybe"},
    {"order": "up"},
    {"time_zone": "Mars/Olympus"},
    {"time_zone": ""},
    {"tracker_id": "COM123"},
    {"tags": []},
    {"tags": ["ok", ""]},
])
@responses.activate
def test_v130_list_calls_rejects_bad_filters_before_network(server_with_mock_client, kwargs) -> None:
    out = json.loads(server_mod.list_calls(days=7, **kwargs))
    assert out["error"] is True
    assert len(responses.calls) == 0


@responses.activate
def test_v130_list_calls_omits_filters_when_not_given(server_with_mock_client) -> None:
    _v130_stub("calls.json", {"calls": [], "page": 1, "total_pages": 1})
    server_mod.list_calls(days=7)
    qs = _qs(responses.calls[-1].request.url)
    for key in ("search", "direction", "device", "call_type", "lead_status", "tracker_id",
                "tags[]", "sort", "order", "time_zone"):
        assert key not in qs


@pytest.mark.parametrize("tool,path", [
    ("call_stats", "calls/summary.json"),
    ("call_timeseries", "calls/timeseries.json"),
])
@responses.activate
def test_v130_stats_tools_forward_filters(server_with_mock_client, tool: str, path: str) -> None:
    _v130_stub(path, {"total_results": {"total_calls": 1}})
    getattr(server_mod, tool)(
        days=7, answer_status="missed", direction="inbound", device="desktop",
        lead_status="not_scored", first_time_callers=True, min_duration=30, max_duration=600,
        tags=["x"], tracker_ids=["TRK123"], search="555", time_zone="America/Chicago",
        fields="total_calls,leads",
    )
    qs = _qs(responses.calls[-1].request.url)
    assert qs["answer_status"] == ["missed"]
    assert qs["direction"] == ["inbound"]
    assert qs["device"] == ["desktop"]
    assert qs["lead_status"] == ["not_scored"]
    assert qs["first_time_callers"] == ["true"]
    assert qs["min_duration"] == ["30"]
    assert qs["max_duration"] == ["600"]
    assert qs["tags[]"] == ["x"]
    assert qs["tracker_ids[]"] == ["TRK123"]
    assert qs["search"] == ["555"]
    assert qs["time_zone"] == ["America/Chicago"]
    assert qs["fields"] == ["total_calls,leads"]


@pytest.mark.parametrize("tool", ["call_stats", "call_timeseries"])
@pytest.mark.parametrize("kwargs", [
    {"min_duration": -1},
    {"max_duration": True},
    {"fields": "bogus_field"},
    {"fields": "total_calls,bogus_field"},
    {"tracker_ids": ["COM1"]},
    {"first_time_callers": "yes"},
    {"answer_status": "ringing"},
    {"time_zone": "Nowhere/Land"},
])
@responses.activate
def test_v130_stats_tools_reject_bad_filters(server_with_mock_client, tool: str, kwargs) -> None:
    out = json.loads(getattr(server_mod, tool)(days=7, **kwargs))
    assert out["error"] is True
    assert len(responses.calls) == 0


@responses.activate
def test_v130_form_stats_group_by_and_filters(server_with_mock_client) -> None:
    _v130_stub("forms/summary.json", {"total_results": {"total_forms": 3}, "grouped_results": []})
    out = json.loads(server_mod.form_stats(
        days=7, group_by="form_name", fields="total_forms,leads", lead_status="good_lead",
        tags=["t"], time_zone="America/Denver",
    ))
    assert out.get("error") is not True
    qs = _qs(responses.calls[-1].request.url)
    assert qs["group_by"] == ["form_name"]
    assert qs["fields"] == ["total_forms,leads"]
    assert qs["lead_status"] == ["good_lead"]
    assert qs["tags[]"] == ["t"]
    assert qs["time_zone"] == ["America/Denver"]
    assert json.loads(server_mod.form_stats(days=7, group_by="colour"))["error"] is True


@responses.activate
def test_v130_list_form_submissions_filters(server_with_mock_client) -> None:
    _v130_stub("form_submissions.json", {"form_submissions": [], "page": 1, "total_pages": 1})
    out = json.loads(server_mod.list_form_submissions(
        days=7, lead_status="not_a_lead", tags=["q"], sort="submitted_at", order="asc",
        time_zone="America/New_York",
    ))
    assert out.get("error") is not True
    qs = _qs(responses.calls[-1].request.url)
    assert qs["lead_status"] == ["not_a_lead"]
    assert qs["tags[]"] == ["q"]
    assert qs["sort"] == ["submitted_at"]
    assert qs["order"] == ["asc"]
    assert qs["time_zone"] == ["America/New_York"]
    assert json.loads(server_mod.list_form_submissions(days=7, order="sideways"))["error"] is True


@responses.activate
def test_v130_list_users_is_paginated_and_filterable(server_with_mock_client) -> None:
    _v130_stub("users.json", {"users": [], "page": 2, "total_pages": 2})
    out = json.loads(server_mod.list_users(
        company_id="COM123", search="steve", sort="email", order="asc", per_page=50, page=2,
    ))
    assert out.get("error") is not True
    qs = _qs(responses.calls[-1].request.url)
    assert qs["company_id"] == ["COM123"]
    assert qs["search"] == ["steve"]
    assert qs["sort"] == ["email"]
    assert qs["order"] == ["asc"]
    assert qs["per_page"] == ["50"]
    assert qs["page"] == ["2"]
    assert json.loads(server_mod.list_users(company_id="TRK1"))["error"] is True
    assert json.loads(server_mod.list_users(order="down"))["error"] is True


@responses.activate
def test_v130_list_tags_status_and_level(server_with_mock_client) -> None:
    _v130_stub("tags.json", {"tags": [], "page": 1, "total_pages": 1})
    server_mod.list_tags(status="disabled", tag_level="account")
    qs = _qs(responses.calls[-1].request.url)
    assert qs["status"] == ["disabled"]
    assert qs["tag_level"] == ["account"]
    assert json.loads(server_mod.list_tags(status="archived"))["error"] is True
    assert json.loads(server_mod.list_tags(tag_level="global"))["error"] is True


@responses.activate
def test_v130_list_sms_threads_window_and_search(server_with_mock_client) -> None:
    import datetime as _dt

    _v130_stub("sms-threads.json", {"sms_threads": [], "page": 1, "total_pages": 1})
    server_mod.list_sms_threads(days=7, search="412")
    qs = _qs(responses.calls[-1].request.url)
    assert "start_date" in qs and "end_date" in qs
    assert qs["search"] == ["412"]
    # A lone start_date is paired with today so CallRail gets both bounds.
    server_mod.list_sms_threads(start_date="2026-09-01")
    qs = _qs(responses.calls[-1].request.url)
    assert qs["start_date"] == ["2026-09-01"]
    assert qs["end_date"] == [_dt.datetime.now(_dt.timezone.utc).date().isoformat()]
    # No window at all keeps the old behaviour: no date params.
    server_mod.list_sms_threads()
    qs = _qs(responses.calls[-1].request.url)
    assert "start_date" not in qs and "end_date" not in qs
    assert json.loads(server_mod.list_sms_threads(days=-3))["error"] is True


@responses.activate
def test_v130_list_leads_sort_and_order(server_with_mock_client) -> None:
    _v130_stub("leads.json", {"leads": [], "page": 1, "total_pages": 1})
    server_mod.list_leads(sort="name", order="desc")
    qs = _qs(responses.calls[-1].request.url)
    assert qs["sort"] == ["name"]
    assert qs["order"] == ["desc"]
    assert json.loads(server_mod.list_leads(sort="phone"))["error"] is True
    assert len(responses.calls) == 2  # a.json + leads.json; the rejection never hit the network


@responses.activate
def test_v130_optional_fields_params_are_forwarded(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1", "numeric_id": 42}]},
        status=200,
    )
    server_mod.list_accounts(fields="numeric_id")
    assert _qs(responses.calls[-1].request.url)["fields"] == ["numeric_id"]

    for path in ("companies.json", "companies/COM123.json", "trackers.json",
                 "integrations.json", "integrations/42.json", "calls/CAL123/page_views.json"):
        responses.add(responses.GET, f"https://api.callrail.com/v3/a/ACC1/{path}", json={}, status=200)

    server_mod.list_companies(search="Acme", fields="verified_caller_ids")
    qs = _qs(responses.calls[-1].request.url)
    assert qs["search"] == ["Acme"] and qs["fields"] == ["verified_caller_ids"]

    server_mod.get_company("COM123", fields="verified_caller_ids")
    assert _qs(responses.calls[-1].request.url)["fields"] == ["verified_caller_ids"]

    server_mod.list_trackers(type="session", search="main", fields="campaign_name,swap_targets")
    qs = _qs(responses.calls[-1].request.url)
    assert qs["type"] == ["session"] and qs["search"] == ["main"]
    assert qs["fields"] == ["campaign_name,swap_targets"]
    assert json.loads(server_mod.list_trackers(type="pool"))["error"] is True

    server_mod.list_integrations("COM123", fields="signing_key")
    assert _qs(responses.calls[-1].request.url)["fields"] == ["signing_key"]
    server_mod.get_integration("42", fields="signing_key")
    assert _qs(responses.calls[-1].request.url)["fields"] == ["signing_key"]

    server_mod.get_call_page_views("CAL123", time_zone="America/Denver")
    assert _qs(responses.calls[-1].request.url)["time_zone"] == ["America/Denver"]
    assert json.loads(server_mod.get_call_page_views("CAL123", time_zone="Bad/Zone"))["error"] is True


@responses.activate
def test_v130_search_calls_by_number_narrows_server_side(server_with_mock_client) -> None:
    _v130_stub("calls.json", {"calls": [], "page": 1, "total_pages": 1})
    server_mod.search_calls_by_number("(412) 555-1234", days=7)
    qs = _qs(responses.calls[-1].request.url)
    assert "search" in qs
    assert "4125551234".endswith(qs["search"][0])
    assert qs["search"][0].isdigit()


@responses.activate
def test_v130_usage_summary_and_compare_periods_send_account_time_zone(server_with_mock_client) -> None:
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a.json",
        json={"accounts": [{"id": "ACC1"}]},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"companies": [
            {"id": "COM_A", "name": "A", "status": "active", "time_zone": "America/Los_Angeles"},
        ], "total_pages": 1},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"trackers": [{"tracking_numbers": ["+14125551001"]}], "total_pages": 1},
        status=200,
    )
    responses.add(
        responses.GET,
        "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"calls": [{"duration": 60}], "total_pages": 1},
        status=200,
    )
    out = json.loads(server_mod.usage_summary(days=30))
    assert out.get("error") is not True
    call_requests = [c for c in responses.calls if "/calls.json" in c.request.url]
    assert call_requests
    assert all(_qs(c.request.url)["time_zone"] == ["America/Los_Angeles"] for c in call_requests)

    responses.calls.reset()
    out = json.loads(server_mod.compare_periods(days=30))
    assert out.get("error") is not True
    call_requests = [c for c in responses.calls if "/calls.json" in c.request.url]
    assert len(call_requests) == 2
    assert all(_qs(c.request.url)["time_zone"] == ["America/Los_Angeles"] for c in call_requests)


# ---------------------------------------------------------------------------
# v1.3.0: write-tool contracts aligned with the documented request bodies
# ---------------------------------------------------------------------------

@responses.activate
def test_v130_create_company_applies_toggles_with_follow_up_put(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"id": "COM_NEW", "name": "Acme"}, status=201,
    )
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/companies/COM_NEW.json",
        json={"id": "COM_NEW", "name": "Acme", "callscore_enabled": True, "form_capture": True},
        status=200,
    )
    out = json.loads(server_mod.create_company(
        name="Acme", callscore_enabled=True, form_capture=True, swap_exclude_jquery=False,
    ))
    assert json.loads(responses.calls[1].request.body) == {"name": "Acme", "time_zone": "America/New_York"}
    assert json.loads(responses.calls[2].request.body) == {"callscore_enabled": True, "external_form_capture": True}
    assert out["settings_applied"] == {"callscore_enabled": True, "external_form_capture": True}
    assert any("swap_exclude_jquery" in w for w in out["api_warnings"])
    out = json.loads(server_mod.create_company(name="Acme", lead_scoring_enabled=True))
    assert out["error"] is True and "lead_scoring_enabled" in out["message"]
    assert len(responses.calls) == 3


@responses.activate
def test_v130_create_company_reports_failed_toggle_put(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/companies.json",
        json={"id": "COM_NEW", "name": "Acme"}, status=201,
    )
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/companies/COM_NEW.json",
        json={"error": "nope"}, status=400,
    )
    out = json.loads(server_mod.create_company(name="Acme", callscribe_enabled=True))
    assert out["id"] == "COM_NEW"
    assert out["settings_not_applied"] == {"callscribe_enabled": True}
    assert "update_company" in out["api_warnings"][0]


@responses.activate
def test_v130_update_company_documented_put_fields(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/companies/COM1.json",
        json={"id": "COM1"}, status=200,
    )
    out = json.loads(server_mod.update_company(
        company_id="COM1", swap_ppc_override=True, swap_landing_override="",
        swap_cookie_duration=3, swap_cookie_duration_unit="months", keyword_spotting_enabled=True,
    ))
    assert json.loads(responses.calls[-1].request.body) == {
        "swap_ppc_override": True,
        "swap_landing_override": None,
        "swap_cookie_duration": 3,
        "swap_cookie_duration_unit": "months",
    }
    assert any("keyword_spotting_enabled" in w for w in out["api_warnings"])
    assert json.loads(server_mod.update_company(company_id="COM1", lead_scoring_enabled=False))["error"] is True
    assert json.loads(server_mod.update_company(
        company_id="COM1", swap_cookie_duration=7, swap_cookie_duration_unit="months"))["error"] is True
    assert json.loads(server_mod.update_company(company_id="COM1", swap_cookie_duration_unit="years"))["error"] is True
    out = json.loads(server_mod.update_company(company_id="COM1", swap_exclude_jquery=True))
    assert out["error"] is True and "no effect" in out["message"]
    assert len(responses.calls) == 2


def test_v130_update_user_rejects_role_and_email(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_user(user_id="USR_X", role="admin"))
    assert out["error"] is True and "role" in out["message"]
    out = json.loads(server_mod.update_user(user_id="USR_X", email="new@x.com"))
    assert out["error"] is True and "password" in out["message"]


@responses.activate
def test_v130_update_form_submission_contract(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/form_submissions/FOR1.json",
        json={"id": "FOR1"}, status=200,
    )
    server_mod.update_form_submission(
        submission_id="FOR1", value=12.5, tags=["a"], append_tags=True, lead_status="good_lead",
    )
    assert json.loads(responses.calls[-1].request.body) == {
        "tags": ["a"], "append_tags": True, "value": "12.50", "lead_status": "good_lead",
    }
    server_mod.update_form_submission(submission_id="FOR1", tags=["b"])
    assert json.loads(responses.calls[-1].request.body) == {"tags": ["b"]}
    out = json.loads(server_mod.update_form_submission(submission_id="FOR1", spam=True))
    assert out["error"] is True and "spam" in out["message"]
    assert json.loads(server_mod.update_form_submission(submission_id="FOR1", lead_status="unknown"))["error"] is True


@responses.activate
def test_v130_create_form_submission_session_id_and_lead_follow_up(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/form_submissions.json",
        json={"id": "FOR_NEW"}, status=201,
    )
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/form_submissions/FOR_NEW.json",
        json={"id": "FOR_NEW", "note": "n"}, status=200,
    )
    out = json.loads(server_mod.create_form_submission(
        company_id="COM1", form_url="https://x/contact",
        form_data={"phone": "4125551234", "name": "Kevin"}, session_id="SES123",
        note="n", value=7, lead_status="not_a_lead",
    ))
    assert json.loads(responses.calls[1].request.body) == {
        "company_id": "COM1",
        "form_url": "https://x/contact",
        "form_data": {"phone": "4125551234", "name": "Kevin"},
        "session_id": "SES123",
    }
    put_body = json.loads(responses.calls[2].request.body)
    assert put_body == {"note": "n", "value": "7.00", "lead_status": "not_a_lead"}
    assert out["lead_fields_applied"] == put_body
    out = json.loads(server_mod.create_form_submission(
        company_id="COM1", form_url="https://x", form_data={"a": 1}, referrer="(direct)",
    ))
    assert out["error"] is True
    assert "referring_url" in out["message"] and "landing_page_url" in out["message"]
    assert json.loads(server_mod.create_form_submission(
        company_id="COM1", form_url="https://x", form_data={}, session_id="SES1"))["error"] is True
    assert json.loads(server_mod.create_form_submission(
        company_id="COM1", form_url="https://x", form_data={"a": 1}, session_id="COM1"))["error"] is True
    assert len(responses.calls) == 3


@responses.activate
def test_v130_update_sms_thread_value_string_and_lead_enum(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/sms-threads/THR1.json",
        json={"id": "THR1"}, status=200,
    )
    server_mod.update_sms_thread(thread_id="THR1", value=5, lead_qualification="good_lead")
    assert json.loads(responses.calls[-1].request.body) == {"value": "5.00", "lead_qualification": "good_lead"}
    assert json.loads(server_mod.update_sms_thread(thread_id="THR1", lead_qualification="hot"))["error"] is True


def test_v130_update_call_lead_status_enum(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    server_mod._client = None
    out = json.loads(server_mod.update_call(call_id="CAL1", lead_status="unknown"))
    assert out["error"] is True and "lead_status" in out["message"]


@responses.activate
def test_v130_outbound_call_agent_id(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/calls.json",
        json={"id": "CAL_NEW"}, status=201,
    )
    server_mod.create_outbound_call(
        caller_id="+14129548337", business_phone_number="+14125559999",
        customer_phone_number="+14125551234", confirm_dialing=True, agent_id="USR123",
    )
    assert json.loads(responses.calls[-1].request.body)["agent_id"] == "USR123"
    out = json.loads(server_mod.create_outbound_call(
        caller_id="+14129548337", business_phone_number="+14125559999",
        customer_phone_number="+14125551234", confirm_dialing=True, agent_id="COM1",
    ))
    assert out["error"] is True
    assert len(responses.calls) == 2


@responses.activate
def test_v130_tag_levels_and_disable(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/tags.json",
        json={"id": "1", "tag_level": "account"}, status=201,
    )
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/tags/77.json",
        json={"id": "77", "status": "disabled"}, status=200,
    )
    server_mod.create_tag(name="VIP", tag_level="account")
    assert json.loads(responses.calls[-1].request.body) == {"name": "VIP", "tag_level": "account"}
    assert json.loads(server_mod.create_tag(name="VIP", tag_level="account", company_id="COM1"))["error"] is True
    out = json.loads(server_mod.create_tag(name="VIP"))
    assert out["error"] is True and "company_id" in out["message"]
    assert json.loads(server_mod.create_tag(name="VIP", tag_level="global", company_id="COM1"))["error"] is True
    server_mod.update_tag(tag_id="77", disabled=True)
    assert json.loads(responses.calls[-1].request.body) == {"disabled": "true"}
    out = json.loads(server_mod.list_tags(tag_level="account", company_id="COM1"))
    assert out["error"] is True
    assert len(responses.calls) == 3


@responses.activate
def test_v130_list_form_submissions_person_lead_and_sort_enum(server_with_mock_client) -> None:
    _v130_stub("form_submissions.json", {"form_submissions": []})
    server_mod.list_form_submissions(days=7, person_lead=True, sort="form_url")
    qs = _qs(responses.calls[-1].request.url)
    assert qs["person_lead"] == ["true"] and qs["sort"] == ["form_url"]
    assert json.loads(server_mod.list_form_submissions(days=7, sort="phone"))["error"] is True


@responses.activate
def test_v130_get_call_transcript_uses_field_selection(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={
            "id": "CAL1", "transcription": "Hello there",
            "conversational_transcript": [{"speaker": "agent", "phrase": "Hello there", "start": 0.5}],
            "sentiment": "positive", "call_summary": None,
        },
        status=200,
    )
    out = json.loads(server_mod.get_call_transcript(call_id="CAL1"))
    assert out["transcription"] == "Hello there"
    assert out["sentiment"] == "positive"
    assert out["conversational_transcript"][0]["phrase"] == "Hello there"
    fields = _qs(responses.calls[-1].request.url)["fields"][0].split(",")
    assert {"transcription", "conversational_transcript", "sentiment", "keywords_spotted"} <= set(fields)
    assert len(responses.calls) == 2  # no legacy fallback when the fields are populated


@responses.activate
def test_v130_get_call_transcript_falls_back_to_legacy_endpoint(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL2.json",
        json={"id": "CAL2", "transcription": None, "conversational_transcript": None}, status=200,
    )
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL2/transcription.json",
        json={"transcription": [{"speaker": "agent", "text": "Hi"}]}, status=200,
    )
    out = json.loads(server_mod.get_call_transcript(call_id="CAL2"))
    assert out["transcription"][0]["text"] == "Hi"


@responses.activate
def test_v130_update_tracker_refuses_to_clobber_advanced_call_flow(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "call_flow": {"type": "advanced", "uuid": "abc"}}, status=200,
    )
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", destination_number="+14129548337"))
    assert out["error"] is True and "advanced" in out["message"]
    assert len(responses.calls) == 2  # a.json + GET, no PUT


@responses.activate
def test_v130_update_tracker_recording_greeting_and_top_level_fields(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "call_flow": {
            "type": "basic", "recording_enabled": False,
            "destination_number": "+14129548337", "greeting_text": "Old",
            "greeting_recording_url": None,
        }},
        status=200,
    )
    responses.add(
        responses.PUT, "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1"}, status=200,
    )
    server_mod.update_tracker(
        tracker_id="TRK1", recording_enabled=True,
        greeting_recording_url="https://cdn.example.com/greet.mp3",
        swap_targets=["412-555-1234"], campaign_name="Spring",
    )
    body = json.loads(responses.calls[-1].request.body)
    assert body["call_flow"] == {
        "type": "basic", "recording_enabled": True,
        "destination_number": "+14129548337",
        "greeting_text": None, "greeting_recording_url": "https://cdn.example.com/greet.mp3",
    }
    assert body["swap_targets"] == ["412-555-1234"]
    assert body["campaign_name"] == "Spring"
    assert "destination_number" not in body  # lives inside call_flow only
    # Top-level-only changes do not need the GET.
    responses.calls.reset()
    server_mod.update_tracker(tracker_id="TRK1", swap_targets=["4125551234"])
    assert [c.request.method for c in responses.calls] == ["PUT"]
    assert json.loads(server_mod.update_tracker(
        tracker_id="TRK1", greeting_text="a", greeting_recording_url="https://x/y.mp3"))["error"] is True
    assert json.loads(server_mod.update_tracker(
        tracker_id="TRK1", greeting_recording_url="ftp://x/y.mp3"))["error"] is True
    assert json.loads(server_mod.update_tracker(tracker_id="TRK1", swap_targets=["abc"]))["error"] is True


@responses.activate
def test_v130_update_tracker_needs_destination_when_flow_unreadable(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1"}, status=200,
    )
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", greeting_text="Hi"))
    assert out["error"] is True and "destination_number" in out["message"]


@responses.activate
def test_v130_create_tracker_source_object_extras(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.POST, "https://api.callrail.com/v3/a/ACC1/trackers.json",
        json={"id": "TRK_NEW"}, status=201,
    )
    common = dict(
        name="Google paid", company_id="COM1", destination_number="+14129548337",
        confirm_billing=True, area_code="412",
    )
    server_mod.create_tracker(
        source_type="search", search_engine="google", search_type="paid",
        swap_targets=["412-555-1234"], campaign_name="Spring", **common,
    )
    body = json.loads(responses.calls[-1].request.body)
    assert body["source"] == {"type": "search", "search_engine": "google", "search_type": "paid"}
    assert body["swap_targets"] == ["412-555-1234"]
    assert body["campaign_name"] == "Spring"
    server_mod.create_tracker(source_type="landing_params", landing="promo=1", **common)
    assert json.loads(responses.calls[-1].request.body)["source"] == {"type": "landing_params", "landing": "promo=1"}
    server_mod.create_tracker(source_type="web_referrer", referrer="facebook.com", **common)
    assert json.loads(responses.calls[-1].request.body)["source"] == {"type": "web_referrer", "referrer": "facebook.com"}
    server_mod.create_tracker(**common)
    body = json.loads(responses.calls[-1].request.body)
    assert body["source"] == {"type": "all"} and "swap_targets" not in body and "campaign_name" not in body
    n = len(responses.calls)
    for bad in (
        dict(source_type="search", search_engine="google"),
        dict(source_type="search", search_engine="duckduckgo", search_type="all"),
        dict(source_type="search", search_engine="google", search_type="display"),
        dict(source_type="all", landing="x"),
        dict(source_type="landing_url"),
        dict(source_type="web_referrer", referrer=" "),
        dict(swap_targets=["abc"]),
        dict(campaign_name=""),
    ):
        out = json.loads(server_mod.create_tracker(**common, **bad))
        assert out["error"] is True, bad
    out = json.loads(server_mod.create_tracker(
        type="session", pool_size=4, campaign_name="x", name="Pool", company_id="COM1",
        destination_number="+14129548337", confirm_billing=True,
    ))
    assert out["error"] is True and "source trackers" in out["message"]
    out = json.loads(server_mod.create_tracker(
        type="session", pool_size=4, search_engine="google", name="Pool", company_id="COM1",
        destination_number="+14129548337", confirm_billing=True,
    ))
    assert out["error"] is True
    assert len(responses.calls) == n


@responses.activate
def test_v131_get_call_transcript_surfaces_plan_notice(server_with_mock_client) -> None:
    _stub_account()
    msg = "The Premium Conversation Intelligence plan is required to access call transcripts via the API; the requested transcript was omitted."
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL9.json",
        json={"id": "CAL9", "transcription": None, "notice": msg}, status=200,
    )
    out = json.loads(server_mod.get_call_transcript(call_id="CAL9"))
    assert out["error"] is True and out["notice"] == msg and out["status"] == 403
    assert len(responses.calls) == 2  # no legacy fallback once CallRail explains itself


# ---------------------------------------------------------------------------
# v1.3.2: call_disposition and the call_type values CallRail added
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("call,expected", [
    ({"call_disposition": "answered", "answered": True, "voicemail": False}, True),
    ({"call_disposition": "voicemail", "answered": True, "voicemail": True}, False),
    ({"call_disposition": "voicemail_abandoned", "answered": True, "voicemail": False}, False),
    ({"call_disposition": "voice_assist", "answered": True, "voicemail": False}, False),
    ({"call_disposition": "abandoned", "answered": False}, False),
    ({"call_disposition": "missed", "answered": False}, False),
    ({"call_disposition": "outbound", "answered": True, "voicemail": False}, True),
    ({"call_disposition": None, "answered": True, "voicemail": False}, True),
    ({"answered": True, "voicemail": True}, False),
])
def test_v132_human_answered_prefers_call_disposition(call, expected) -> None:
    assert server_mod._human_answered(call) is expected


@responses.activate
def test_v132_call_summary_reports_dispositions(server_with_mock_client) -> None:
    _v130_stub("calls.json", {"total_pages": 1, "calls": [
        {"call_disposition": "answered", "answered": True, "voicemail": False, "duration": 60},
        {"call_disposition": "voice_assist", "answered": True, "voicemail": False, "duration": 30},
        {"call_disposition": "abandoned", "answered": False, "voicemail": False, "duration": 3},
        {"call_disposition": "voicemail", "answered": True, "voicemail": True, "duration": 20},
        {"answered": True, "voicemail": False, "duration": 10},
    ]})
    out = json.loads(server_mod.call_summary(days=7))
    assert "call_disposition" in _qs(responses.calls[-1].request.url)["fields"][0]
    assert out["answered"] == 2 and out["missed"] == 3 and out["voicemail"] == 1
    assert out["by_disposition"] == {
        "answered": 1, "voice_assist": 1, "abandoned": 1, "voicemail": 1, "(none)": 1,
    }


@pytest.mark.parametrize("value", ["abandoned", "voice_assist", "all"])
@responses.activate
def test_v132_list_calls_accepts_new_call_types(server_with_mock_client, value: str) -> None:
    _v130_stub("calls.json", {"calls": [], "total_pages": 1})
    out = json.loads(server_mod.list_calls(days=7, call_type=value, answer_status="all"))
    assert out.get("error") is not True
    qs = _qs(responses.calls[-1].request.url)
    assert qs["call_type"] == [value] and qs["answer_status"] == ["all"]


# ---------------------------------------------------------------------------
# v1.3.2: regressions from the November review
# ---------------------------------------------------------------------------

def test_v132_numeric_ids_pass_the_mcp_schema(monkeypatch: pytest.MonkeyPatch) -> None:
    """Clients send numeric ids as JSON numbers; the tool schema must allow it."""
    monkeypatch.setenv("CALLRAIL_API_KEY", "test-key")
    tools = {t.name: t for t in server_mod.mcp._tool_manager.list_tools()}
    for name, param in (
        ("get_tag", "tag_id"), ("update_tag", "tag_id"), ("delete_tag", "tag_id"),
        ("get_integration", "integration_id"), ("update_notification", "notification_id"),
        ("delete_notification", "notification_id"), ("search_calls_by_number", "phone_number"),
    ):
        schema = json.dumps(tools[name].parameters["properties"][param])
        assert "integer" in schema and "string" in schema, (name, schema)


@responses.activate
def test_v132_numeric_ids_reach_callrail(server_with_mock_client) -> None:
    _stub_account()
    responses.add(responses.GET, "https://api.callrail.com/v3/a/ACC1/tags/123.json", json={"id": 123}, status=200)
    responses.add(responses.GET, "https://api.callrail.com/v3/a/ACC1/integrations/42.json", json={"id": 42}, status=200)
    responses.add(responses.PUT, "https://api.callrail.com/v3/a/ACC1/notifications/7.json", json={"id": 7}, status=200)
    assert json.loads(server_mod.get_tag(123))["id"] == 123
    assert json.loads(server_mod.get_integration(42))["id"] == 42
    out = json.loads(server_mod.update_notification(7, send_email=False, name="x", email="a@b.co"))
    assert json.loads(responses.calls[-1].request.body) == {"send_email": False}
    assert "name, email" in out["api_warnings"][0]
    assert json.loads(server_mod.get_tag(True))["error"] is True


@responses.activate
def test_v132_transcript_keeps_summary_when_text_is_missing(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL1.json",
        json={"id": "CAL1", "transcription": None, "call_summary": "Asked for a roof quote.", "sentiment": "positive"},
        status=200,
    )
    responses.add(responses.GET, "https://api.callrail.com/v3/a/ACC1/calls/CAL1/transcription.json", json={"error": "x"}, status=500)
    out = json.loads(server_mod.get_call_transcript("CAL1"))
    assert out["status"] == 404  # the legacy endpoint's 500 does not mask the documented result
    assert out["available"] == {"call_summary": "Asked for a roof quote.", "sentiment": "positive"}


def test_v132_account_tz_falls_back_when_not_iana() -> None:
    assert server_mod._pick_account_tz([{"time_zone": "Eastern Time (US & Canada)"}]) == "UTC"
    assert server_mod._pick_account_tz([{"time_zone": "AEST"}]) == "UTC"
    assert server_mod._pick_account_tz([{"time_zone": "America/Detroit"}]) == "America/Detroit"
    assert server_mod._pick_account_tz([{"time_zone": "EST"}]) == "America/New_York"


@pytest.mark.parametrize("tz,ok", [
    ("America/New_York", True), ("UTC", True), ("Etc/GMT+5", True),
    ("EST", False), ("Factory", False), ("america/new_york", False), ("Not/AZone", False),
])
def test_v132_time_zone_validator_wants_canonical_iana(tz: str, ok: bool) -> None:
    assert server_mod._validate_time_zone(tz)[0] is ok


@responses.activate
def test_v132_small_guards(server_with_mock_client) -> None:
    assert json.loads(server_mod.list_sms_threads(end_date="2026-10-01"))["error"] is True
    assert json.loads(server_mod.list_sms_threads(start_date="2999-01-01"))["error"] is True
    assert json.loads(server_mod.create_company(name="A", time_zone="Not/AZone"))["error"] is True
    assert json.loads(server_mod.update_company(company_id="COM1", time_zone="EST"))["error"] is True
    assert json.loads(server_mod.list_calls(days=7, source=123))["error"] is True  # type: ignore[arg-type]
    out = json.loads(server_mod.create_tracker(
        name="T", company_id="COM1", destination_number="+14129548337", area_code="412",
        confirm_billing="false",  # type: ignore[arg-type]
    ))
    assert out["error"] is True and "confirm_billing" in out["message"]
    out = json.loads(server_mod.create_outbound_call(
        caller_id="+14129548337", business_phone_number="+14125559999",
        customer_phone_number="+14125551234", confirm_dialing="yes",  # type: ignore[arg-type]
    ))
    assert out["error"] is True and "confirm_dialing" in out["message"]
    out = json.loads(server_mod.create_form_submission(
        company_id="COM1", form_url="https://x", form_data={"a": 1}, session_id="SES1", referrer="(direct)",
    ))
    assert out["error"] is True and "not both" in out["message"]
    assert len(responses.calls) == 0


@responses.activate
def test_v132_follow_up_put_with_empty_body_keeps_the_new_id(server_with_mock_client) -> None:
    _stub_account()
    responses.add(responses.POST, "https://api.callrail.com/v3/a/ACC1/companies.json", json={"id": "COM9", "name": "A"}, status=201)
    responses.add(responses.PUT, "https://api.callrail.com/v3/a/ACC1/companies/COM9.json", status=204)
    out = json.loads(server_mod.create_company(name="A", callscribe_enabled=True))
    assert out["id"] == "COM9" and out["settings_applied"] == {"callscribe_enabled": True}


@responses.activate
def test_v132_untyped_advanced_call_flow_is_not_flattened(server_with_mock_client) -> None:
    _stub_account()
    responses.add(
        responses.GET, "https://api.callrail.com/v3/a/ACC1/trackers/TRK1.json",
        json={"id": "TRK1", "call_flow": {"uuid": "u-1", "name": "Main IVR"}}, status=200,
    )
    out = json.loads(server_mod.update_tracker(tracker_id="TRK1", destination_number="+14129548337"))
    assert out["error"] is True
    assert [c.request.method for c in responses.calls] == ["GET", "GET"]


# ---- v1.4.0 ----

CALLS = "https://api.callrail.com/v3/a/ACC1/calls.json"


def _v140_calls(calls: list[dict[str, object]], **extra: object) -> None:
    _v130_stub("calls.json", {"calls": calls, "total_pages": 1, "total_records": len(calls), **extra})


def _v140_put(cid: str, status: int = 200, body: dict[str, object] | None = None) -> None:
    url = f"https://api.callrail.com/v3/a/ACC1/calls/{cid}.json"
    responses.add(responses.GET, url, json={"id": cid, "tags": []}, status=200)
    responses.add(responses.PUT, url, json=body or {"id": cid}, status=status)


def _puts() -> list[str]:
    return [str(c.request.url).split("/calls/")[1][:-5] for c in responses.calls if c.request.method == "PUT"]


@responses.activate
def test_v140_unknown_tool_arguments_are_rejected(server_with_mock_client) -> None:
    """A dropped filter on a bulk write used to widen it to every call."""
    import asyncio

    for name, args in (
        ("bulk_update_calls", {"days": 7, "landing_page": "/x", "set_spam": True, "dry_run": False}),
        ("list_calls", {"not_a_filter": 1}),
    ):
        try:
            result = asyncio.run(server_mod.mcp.call_tool(name, args))
        except Exception as e:  # both SDK majors raise their own ToolError
            assert next(k for k in args if k in ("landing_page", "not_a_filter")) in str(e)
        else:
            assert getattr(result, "isError", False) or getattr(result, "is_error", False)
    assert len(responses.calls) == 0
    for tool in server_mod.mcp._tool_manager.list_tools():
        assert tool.parameters["additionalProperties"] is False, tool.name


@responses.activate
def test_v140_bulk_rejects_bad_filters_before_any_request(server_with_mock_client) -> None:
    bad: list[dict[str, object]] = [
        {"source": ""}, {"source": "  "}, {"company_id": ""}, {"company_id": "  "}, {"company_id": "123"},
        {"tracker_id": "x"}, {"direction": "sideways"}, {"call_type": "nope"}, {"set_lead_status": "hot"},
        {"min_duration": -1}, {"max_duration": True}, {"time_zone": "EST"},
        {"company_id": "COM1", "days": 0},
    ]
    for kw in bad:
        out = json.loads(server_mod.bulk_update_calls(**{"set_spam": True, "dry_run": False, **kw}))  # type: ignore[arg-type]
        assert out["error"] is True, kw
    assert len(responses.calls) == 0


@responses.activate
def test_v140_bulk_duration_and_server_filters(server_with_mock_client) -> None:
    _v140_calls([
        {"id": "CAL1", "duration": 5}, {"id": "CAL2", "duration": 900},
        {"id": "CAL3", "duration": None}, {"id": "CAL4", "duration": 10},
    ])
    for cid in ("CAL1", "CAL2", "CAL3", "CAL4"):
        _v140_put(cid)
    out = json.loads(server_mod.bulk_update_calls(
        start_date="2026-01-01", end_date="2026-01-31", direction="inbound", call_type="abandoned",
        tracker_id="TRK1", max_duration=10, set_note="n", dry_run=False,
    ))
    assert out["updated"] == 2 and _puts() == ["CAL1", "CAL4"]
    q = _qs(str(responses.calls[1].request.url))
    assert (q["start_date"], q["end_date"]) == (["2026-01-01"], ["2026-01-31"])
    assert (q["direction"], q["call_type"], q["tracker_id"]) == (["inbound"], ["abandoned"], ["TRK1"])


@responses.activate
def test_v140_bulk_rerun_moves_past_already_tagged(server_with_mock_client, monkeypatch) -> None:
    monkeypatch.setattr(server_mod, "_BULK_UPDATE_CAP", 1)
    _v140_calls([{"id": "CAL1", "tags": ["vip"]}, {"id": "CAL2", "tags": []}])
    _v140_put("CAL1")
    _v140_put("CAL2")
    out = json.loads(server_mod.bulk_update_calls(days=7, set_tags_add=["vip"], dry_run=False))
    assert _puts() == ["CAL2"]
    assert out["already_tagged_skipped"] == 1 and out["truncated_at_cap"] is False


@responses.activate
def test_v140_bulk_failure_carries_the_reason_and_preview_is_honest(server_with_mock_client) -> None:
    _v140_calls([{"id": "CAL1", "answered": True, "call_disposition": "voice_assist"}])
    _v140_put("CAL1", 400, {"error": "because reasons"})
    row = json.loads(server_mod.bulk_update_calls(days=7, set_note="n"))["would_update_calls"][0]
    assert row["answered"] is False and row["call_disposition"] == "voice_assist"
    out = json.loads(server_mod.bulk_update_calls(days=7, set_note="n", dry_run=False))
    assert "because reasons" in out["failures"][0]["body"]


@responses.activate
def test_v140_eligibility_uses_the_disposition(server_with_mock_client) -> None:
    _v130_stub("calls/CAL1.json", {"gclid": "g", "duration": 120, "answered": True, "call_disposition": "voice_assist"})
    out = json.loads(server_mod.call_eligibility_check(call_id="CAL1"))
    assert out["google_ads_eligible"] is False and out["checks"]["answered"] is False
    assert any("Voice Assist" in r for r in out["rejection_reasons"])
    assert "call_disposition" in _qs(str(responses.calls[1].request.url))["fields"][0]


@responses.activate
def test_v140_spam_scans_inbound_and_skips_missing_durations(server_with_mock_client, monkeypatch) -> None:
    monkeypatch.setattr(server_mod, "_SPAM_AUTO_TAG_CAP", 1)
    spam: dict[str, object] = {"duration": 3, "answered": False, "first_call": True}
    _v140_calls([
        {**spam, "id": "CAL1", "tags": ["junk"]}, {**spam, "id": "CAL2", "tags": []},
        {**spam, "id": "CAL3", "duration": None, "tags": []},
    ])
    _v140_put("CAL2")
    out = json.loads(server_mod.spam_detector(company_id="COM1", auto_tag=True, tag_name=" junk "))
    assert _qs(str(responses.calls[1].request.url))["direction"] == ["inbound"]
    assert {s["call_id"] for s in out["likely_spam"]} == {"CAL1", "CAL2"}
    assert _puts() == ["CAL2"] and out["tagged_count"] == 1 and out["already_tagged_count"] == 1
    assert out["tag_name_used"] == "junk" and out["tag_truncated_at_cap"] is False
    before = len(responses.calls)
    assert json.loads(server_mod.spam_detector(company_id="COM1", auto_tag=True, tag_name=" "))["error"] is True
    assert json.loads(server_mod.spam_detector(company_id="123", auto_tag=True))["error"] is True
    assert len(responses.calls) == before


@pytest.mark.parametrize(("typed", "stored"), [
    ("412-555-1234 x77", "+14125551234"), ("(412) 555-1234 ext. 9", "+14125551234"),
    ("0412345678", "+61412345678"), ("0044 20 7946 0958", "+442079460958"), ("+14125551234", "+14125551234"),
])
@responses.activate
def test_v140_number_search_drops_extensions_and_zeros(server_with_mock_client, typed: str, stored: str) -> None:
    _v140_calls([{"id": "CAL1", "customer_phone_number": stored}])
    assert json.loads(server_mod.search_calls_by_number(phone_number=typed))["match_count"] == 1


@responses.activate
def test_v140_usage_summary_warns_when_window_is_not_a_cycle(server_with_mock_client) -> None:
    _v130_stub("companies.json", {"companies": [{"id": "COM1", "name": "Old", "status": "disabled"}], "total_pages": 1})
    long = json.loads(server_mod.usage_summary(days=90))
    assert "91 days" in long["cost_warning"] and long["excluded_inactive_companies"] == 1
    for days in (28, 30, 31):
        assert json.loads(server_mod.usage_summary(days=days))["cost_warning"] is None


@responses.activate
def test_v140_text_messages_filters(server_with_mock_client) -> None:
    _v130_stub("text-messages.json", {"conversations": []})
    server_mod.list_text_messages(state="spam", search="412", fields="source", time_zone="America/New_York")
    q = _qs(str(responses.calls[1].request.url))
    assert (q["state"], q["search"], q["fields"], q["time_zone"]) == (["spam"], ["412"], ["source"], ["America/New_York"])
    before = len(responses.calls)
    assert json.loads(server_mod.list_text_messages(state="zzz"))["error"] is True
    assert len(responses.calls) == before


@responses.activate
def test_v140_tag_writes_are_cleaned_and_capped(server_with_mock_client) -> None:
    _stub_account()
    _v140_put("CAL1")
    assert json.loads(server_mod.add_call_tags("CAL1", [f"t{i}" for i in range(101)]))["error"] is True
    assert json.loads(server_mod.update_call("CAL1", tags=["  ", None]))["error"] is True  # type: ignore[list-item]
    assert len(responses.calls) == 0
    server_mod.update_call("CAL1", tags=[" a ", "a", ""])
    assert json.loads(responses.calls[-1].request.body or "{}") == {"tags": ["a"]}
    server_mod.update_call("CAL1", tags=[])
    assert json.loads(responses.calls[-1].request.body or "{}") == {"tags": []}


def test_v140_timeseries_guard_covers_weeks_and_local_today(server_with_mock_client) -> None:
    out = json.loads(server_mod.call_timeseries(interval="week", days=1825))
    assert out["error"] is True and "200" in out["message"]
    assert json.loads(server_mod.call_timeseries(start_date="2026-01-01", time_zone="EST"))["error"] is True


def test_v140_account_tz_skips_an_invalid_first_company() -> None:
    assert server_mod._pick_account_tz([{"time_zone": "Mars/Base"}, {"time_zone": "America/Denver"}]) == "America/Denver"
