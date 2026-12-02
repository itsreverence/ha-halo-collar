from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from custom_components.halo_collar.helpers import (
    REDACTED,
    active_walk_distance,
    active_walk_duration,
    active_walk_paused,
    active_walk_state,
    activity_value,
    average_connectivity,
    collar_hardware_issue,
    collar_issue_details,
    collar_model,
    count_goal_progress_attributes,
    count_value,
    current_fence_name,
    fence_configuration_status,
    fence_disable_block_reason,
    firmware_update_available,
    goal_progress_attributes,
    has_active_walk,
    indoors_on_wifi,
    is_online,
    last_telemetry,
    latest_completed_walk,
    next_expected_telemetry,
    pet_fences_enabled,
    pet_for_collar,
    pet_reported_activity,
    pet_safety_status,
    pretty_status,
    redact,
    reported_activity_options,
    reporting_issue,
)


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (1, "walking"),
        (2, "resting"),
        (3, "driving"),
        (4, "running"),
        (5, "eating_drinking"),
        (6, "sniffing"),
        (7, "lying"),
        (8, "human_carry"),
        (9, "on_shelf"),
    ],
)
def test_reported_activity_known_pet_codes(code, expected):
    assert pet_reported_activity({"telemetry": {"activityType": code}}) == expected


@pytest.mark.parametrize(
    "raw", [None, True, False, 0, -1, 10, 999, 1.0, 2.0, "1", "walking", [], {}]
)
def test_reported_activity_rejects_unknown_and_non_integer_codes(raw):
    assert pet_reported_activity({"telemetry": {"activityType": raw}}) is None


@pytest.mark.parametrize("pet", [None, {}, {"telemetry": None}, {"telemetry": []}])
def test_reported_activity_missing_or_malformed_pet_is_unknown(pet):
    assert pet_reported_activity(pet) is None


def test_reported_activity_ignores_collar_copies_and_returns_fresh_options():
    assert pet_reported_activity({"collarInfo": {"telemetry": {"activityType": 1}}}) is None
    options = reported_activity_options()
    assert len(options) == len(set(options)) == 9
    options.clear()
    assert len(reported_activity_options()) == 9


def test_reported_activity_translation_state_keys_match_options():
    integration = Path(__file__).resolve().parents[1] / "custom_components" / "halo_collar"
    strings = json.loads((integration / "strings.json").read_text())["entity"]["sensor"]
    english = json.loads((integration / "translations" / "en.json").read_text())["entity"]["sensor"]
    assert strings["last_reported_activity"] == english["last_reported_activity"]
    assert set(strings["last_reported_activity"]["state"]) == set(reported_activity_options())


def test_oversized_walk_duration_string_stays_unknown():
    summary = latest_completed_walk(
        [
            {
                "endedAt": "2026-07-06T11:00:00Z",
                "pets": [{"id": "pet-1", "walkedDurationInSeconds": "9" * 5000}],
            }
        ],
        "pet-1",
    )
    assert summary is not None
    assert summary["duration"] is None


def _complete_issues(status: str = "noIssue") -> dict:
    return {
        "hasReportingIssue": False,
        "battery": {
            "chargingIssue2IssueStatus": status,
            "degradationIssueStatus": status,
            "gaugeChipFailureIssueStatus": status,
        },
        "gps": {
            "chipFailure1IssueStatus": status,
            "chipFailure4IssueStatus": status,
            "outdatedChipFailureIssueStatus": status,
        },
        "lte": {
            "moduleFailureIssueStatus": status,
            "simCardScrappedIssueStatus": status,
            "simCardSlotFailureIssueStatus": status,
        },
        "wifi": {"moduleFailureIssueStatus": status},
        "other": {
            "audioChipFailureIssueStatus": status,
            "bleChipFailureIssueStatus": status,
            "processorCorruption1IssueStatus": status,
            "processorCorruption2IssueStatus": status,
            "processorCorruption3IssueStatus": status,
        },
        "sensors": {
            "compassCalibrationFailureIssueStatus": status,
            "memsChipFailureIssueStatus": status,
        },
    }


def test_latest_completed_walk_selects_newest_matching_safe_summary():
    walks = [
        {
            "startedAt": "2026-07-06T09:00:00Z",
            "endedAt": "2026-07-06T09:10:00Z",
            "startTrigger": "scheduled_walk",
            "pets": [{"id": "pet-other", "walkedDurationInSeconds": 600}],
        },
        {
            "startedAt": "2026-07-06T11:00:00Z",
            "endedAt": "2026-07-06T11:07:00Z",
            "startTrigger": "button",
            "pets": [
                {
                    "id": "pet-1",
                    "walkedDurationInSeconds": 420,
                    "walkedDistanceInMeters": 125.5,
                }
            ],
        },
        {
            "endedAt": "2026-07-06T10:30:00Z",
            "pets": [{"id": "pet-1", "walkedDurationInSeconds": 120, "walkedDistanceInMeters": 40}],
        },
    ]

    assert latest_completed_walk(walks, "pet-1") == {
        "ended_at": datetime(2026, 7, 6, 11, 7, tzinfo=UTC),
        "started_at": datetime(2026, 7, 6, 11, 0, tzinfo=UTC),
        "duration": 420,
        "distance": 125.5,
        "start_trigger": "Button",
    }


def test_latest_completed_walk_omits_unknown_start_trigger() -> None:
    summary = latest_completed_walk(
        [
            {
                "endedAt": "2026-07-06T11:07:00Z",
                "startTrigger": "PRIVATE_LOCATION_SENTINEL",
                "pets": [{"id": "pet-1"}],
            }
        ],
        "pet-1",
    )

    assert summary is not None
    assert summary["start_trigger"] is None


def test_latest_completed_walk_rejects_ambiguous_or_malformed_entries_without_raising():
    invalid_walks = [
        {
            "endedAt": "2026-07-06T11:00:00Z",
            "pets": [{"id": "pet-1"}, {"id": "pet-1"}],
        },
        {"endedAt": "not-a-time", "pets": [{"id": "pet-1"}]},
        {"endedAt": "2026-07-06T11:00:00Z", "pets": "invalid"},
    ]

    assert latest_completed_walk(invalid_walks, "pet-1") is None


def test_latest_completed_walk_keeps_newest_structural_record_when_optional_fields_are_invalid():
    summary = latest_completed_walk(
        [
            {
                "startedAt": "2026-07-06T11:30:00Z",
                "endedAt": "2026-07-06T11:00:00Z",
                "startTrigger": "PRIVATE_LOCATION_SENTINEL",
                "pets": [
                    {
                        "id": "pet-1",
                        "walkedDurationInSeconds": True,
                        "walkedDistanceInMeters": float("inf"),
                    }
                ],
            },
            {
                "startedAt": "2026-07-06T10:00:00Z",
                "endedAt": "2026-07-06T10:15:00Z",
                "startTrigger": "button",
                "pets": [
                    {
                        "id": "pet-1",
                        "walkedDurationInSeconds": 900,
                        "walkedDistanceInMeters": 150,
                    }
                ],
            },
        ],
        "pet-1",
    )

    assert summary == {
        "ended_at": datetime(2026, 7, 6, 11, 0, tzinfo=UTC),
        "started_at": None,
        "duration": None,
        "distance": None,
        "start_trigger": None,
    }


def test_pet_mapping_and_control_state_use_live_payload_relationships():
    pets = [
        {
            "id": "pet-1",
            "collarInfo": {"id": "collar-1"},
            "telemetry": {
                "mode": {"fencesOn": True},
                "safetyStatus": "safe",
            },
            "desiredMode": {"fencesOn": True},
            "isFencesSynchronized": True,
        }
    ]
    collar = {"id": "collar-1", "petInfo": {"id": "pet-1"}}

    pet = pet_for_collar(pets, collar)

    assert pet is pets[0]
    assert pet_fences_enabled(pet) is True
    assert pet_safety_status(pet) == "Safe"


def test_pet_mapping_and_control_state_fail_closed_when_unknown():
    assert pet_for_collar([], {"id": "collar-1"}) is None
    assert pet_fences_enabled(None) is None
    assert pet_fences_enabled({"desiredMode": {"fencesOn": True}}) is None
    assert pet_safety_status(None) is None


def test_pet_mapping_fails_closed_on_conflicting_relationships():
    pets = [
        {"id": "wrong-pet", "collarInfo": {"id": "collar-1"}},
        {"id": "pet-1", "collarInfo": {"id": "collar-1"}},
    ]
    collar = {"id": "collar-1", "petInfo": {"id": "pet-1"}}

    assert pet_for_collar(pets, collar) is None


def test_pet_mapping_fails_closed_on_duplicate_pet_ids():
    pets = [
        {"id": "pet-1", "collarInfo": {"id": "collar-1"}},
        {"id": "pet-1", "collarInfo": {"id": "collar-2"}},
    ]
    collar = {"id": "collar-1", "petInfo": {"id": "pet-1"}}

    assert pet_for_collar(pets, collar) is None


def test_pet_mapping_fails_closed_when_two_collars_claim_one_pet():
    pets = [{"id": "pet-1", "telemetry": {"mode": {"fencesOn": True}}}]
    collars = [
        {"id": "collar-1", "petInfo": {"id": "pet-1"}},
        {"id": "collar-2", "petInfo": {"id": "pet-1"}},
    ]

    assert pet_for_collar(pets, collars[0], collars) is None
    assert pet_for_collar(pets, collars[1], collars) is None


def test_active_walk_state_distinguishes_present_null_from_unknown_walk_telemetry():
    pet = {"collarInfo": {"telemetry": {"walk": {"synthetic": True}}}}
    assert active_walk_state(pet, {}) is True
    assert active_walk_state({}, {"telemetry": {"walk": "invalid"}}) is None
    idle_pet = {"collarInfo": {"telemetry": {"walk": None}}}
    assert active_walk_state(idle_pet, {"telemetry": {"walk": None}}) is False
    assert active_walk_state({}, {"telemetry": {"walk": None}}) is None
    assert (
        active_walk_state({"collarInfo": {"telemetry": []}}, {"telemetry": {"walk": None}}) is None
    )


def test_active_walk_state_fails_safe_on_conflicting_or_malformed_snapshots():
    active_pet = {"collarInfo": {"telemetry": {"walk": {"synthetic": True}}}}
    idle_collar = {"telemetry": {"walk": None}}
    assert active_walk_state(active_pet, idle_collar) is True

    malformed_pet = {"collarInfo": {"telemetry": {"walk": "invalid"}}}
    assert active_walk_state(malformed_pet, idle_collar) is None


def test_has_active_walk_fails_closed_when_walk_telemetry_is_unknown():
    active_pet = {"collarInfo": {"telemetry": {"walk": {"synthetic": True}}}}
    idle_pet = {"collarInfo": {"telemetry": {"walk": None}}}
    assert has_active_walk(active_pet, {}) is True
    assert has_active_walk(idle_pet, {"telemetry": {"walk": None}}) is False
    assert has_active_walk({}, {"telemetry": {"walk": None}}) is True
    assert has_active_walk({"collarInfo": {"telemetry": []}}, {"telemetry": {"walk": None}}) is True


def test_active_walk_detail_extractors_prefer_direct_collar_snapshot_and_fail_soft():
    pet_walk = {
        "durationFromStartInSeconds": 50,
        "walkedDistance": 100,
        "isPaused": False,
        "id": "PRIVATE_WALK_ID",
    }
    collar_walk = {
        "durationFromStartInSeconds": 60,
        "walkedDistance": 125.5,
        "isPaused": True,
        "location": "PRIVATE_LOCATION_SENTINEL",
    }
    pet = {"collarInfo": {"telemetry": {"walk": pet_walk}}}
    collar = {"telemetry": {"walk": collar_walk}}

    assert active_walk_duration(pet, collar) == 60
    assert active_walk_distance(pet, collar) == 125.5
    assert active_walk_paused(pet, collar) is True

    idle_pet = {"collarInfo": {"telemetry": {"walk": None}}}
    idle_collar = {"telemetry": {"walk": None}}
    assert active_walk_duration(idle_pet, idle_collar) is None
    assert active_walk_distance(idle_pet, idle_collar) is None
    assert active_walk_paused(idle_pet, idle_collar) is False

    fallback_collar = {"telemetry": {"walk": None}}
    assert active_walk_duration(pet, fallback_collar) == 50
    assert active_walk_distance(pet, fallback_collar) == 100
    assert active_walk_paused(pet, fallback_collar) is False

    assert active_walk_duration({}, {}) is None
    assert active_walk_distance({}, {}) is None
    assert active_walk_paused({}, {}) is None


def test_active_walk_detail_extractors_reject_malformed_provider_values():
    idle_pet = {"collarInfo": {"telemetry": {"walk": None}}}
    for malformed in (True, "bad", -1, float("nan"), float("inf")):
        collar = {
            "telemetry": {
                "walk": {
                    "durationFromStartInSeconds": malformed,
                    "walkedDistance": malformed,
                    "isPaused": False,
                }
            }
        }
        assert active_walk_duration(idle_pet, collar) is None
        assert active_walk_distance(idle_pet, collar) is None

    for malformed in (0, 1, "false", None, [], {}):
        collar = {"telemetry": {"walk": {"isPaused": malformed}}}
        assert active_walk_paused(idle_pet, collar) is None


def test_activity_and_goal_extractors_are_fail_soft_and_bounded():
    pet = {
        "metrics": {
            "activityDurationInSec": 900,
            "activityDurationGoalInSec": 600,
            "outdoorTimeInSec": 120,
            "outdoorTimeGoalInSec": 0,
            "traveledDistance": 1234.5,
            "traveledDistanceGoal": 2000,
            "walksCount": 2,
            "walksCountGoal": 4,
        }
    }

    assert activity_value(pet, "activityDurationInSec") == 900
    assert goal_progress_attributes(pet, "activityDurationInSec", "activityDurationGoalInSec") == {
        "goal": 600,
        "progress_percent": 100,
    }
    assert goal_progress_attributes(pet, "outdoorTimeInSec", "outdoorTimeGoalInSec") == {"goal": 0}
    assert goal_progress_attributes(pet, "traveledDistance", "traveledDistanceGoal") == {
        "goal": 2000,
        "progress_percent": 61.7,
    }
    assert goal_progress_attributes(pet, "walksCount", "walksCountGoal") == {
        "goal": 4,
        "progress_percent": 50,
    }
    assert count_value(pet, "walksCount") == 2
    assert count_goal_progress_attributes(pet, "walksCount", "walksCountGoal") == {
        "goal": 4,
        "progress_percent": 50,
    }

    for malformed in (True, "bad", float("nan"), float("inf"), -1):
        assert activity_value({"metrics": {"value": malformed}}, "value") is None
        assert (
            goal_progress_attributes({"metrics": {"value": 1, "goal": malformed}}, "value", "goal")
            == {}
        )

    for malformed in (True, -1, -1.0, 1.5, float("nan"), float("inf"), "bad", "1.5"):
        assert count_value({"metrics": {"value": malformed}}, "value") is None
    assert count_value({"metrics": {"value": "2"}}, "value") == 2


def test_insight_extractors_expose_only_allowlisted_values_and_fail_soft():
    collar = {
        "diagnostics": {"averageConnectivityPercent": 99.94},
        "issues": {"hasReportingIssue": True},
        "hasFirmwareUpdatesAvailable": False,
        "telemetry": {
            "manifest": {"timestamp": "2026-07-06T12:00:00Z"},
            "secondsToNextTelemetry": 300,
        },
    }
    pet = {
        "fencesState": "upToDate",
        "telemetry": {"geoFence": {"name": "Synthetic Fence", "id": "do-not-expose"}},
    }

    assert current_fence_name(pet) == "Synthetic Fence"
    assert fence_configuration_status(pet) == "Up to date"
    assert fence_configuration_status({"fencesState": "allApplied"}) == "All applied"
    assert average_connectivity(collar) == 99.9
    assert next_expected_telemetry(collar) == datetime(2026, 7, 6, 12, 5, tzinfo=UTC)
    assert reporting_issue(collar) is True
    assert firmware_update_available(collar) is False

    malformed = {"telemetry": {"secondsToNextTelemetry": -1}}
    assert current_fence_name({"telemetry": {"geoFence": {"name": 3}}}) is None
    assert fence_configuration_status({"fencesState": {}}) is None
    assert average_connectivity({"diagnostics": {"averageConnectivityPercent": True}}) is None
    assert next_expected_telemetry(malformed) is None
    assert reporting_issue({"issues": {"hasReportingIssue": "true"}}) is None
    assert firmware_update_available({"hasFirmwareUpdatesAvailable": 1}) is None


def test_collar_hardware_issue_requires_complete_trustworthy_allowlisted_scan():
    clean = {"issues": _complete_issues()}
    assert collar_hardware_issue(clean) is False
    assert collar_issue_details(clean) == {}

    active = _complete_issues()
    active["battery"]["degradationIssueStatus"] = "nonCatastrophic"
    active["other"]["audioChipFailureIssueStatus"] = "catastrophic"
    assert collar_hardware_issue({"issues": active}) is True
    assert collar_issue_details({"issues": active}) == {
        "critical_issues": ["Audio chip"],
        "non_critical_issues": ["Battery degradation"],
    }

    unreliable = _complete_issues()
    unreliable["hasReportingIssue"] = True
    assert collar_hardware_issue({"issues": unreliable}) is None
    assert collar_issue_details({"issues": unreliable}) is None

    malformed = _complete_issues()
    malformed["wifi"]["moduleFailureIssueStatus"] = "unexpected-provider-value"
    assert collar_hardware_issue({"issues": malformed}) is None
    assert collar_issue_details({"issues": malformed}) is None

    missing = _complete_issues()
    del missing["gps"]["chipFailure1IssueStatus"]
    assert collar_hardware_issue({"issues": missing}) is None
    assert collar_issue_details({"issues": missing}) is None


def test_next_expected_telemetry_returns_none_for_finite_overflowing_intervals():
    assert (
        next_expected_telemetry(
            {
                "telemetry": {
                    "manifest": {"timestamp": "2026-07-06T12:00:00Z"},
                    "secondsToNextTelemetry": 1e300,
                }
            }
        )
        is None
    )
    assert (
        next_expected_telemetry(
            {
                "telemetry": {
                    "manifest": {"timestamp": "9999-12-31T23:59:59+00:00"},
                    "secondsToNextTelemetry": 1,
                }
            }
        )
        is None
    )


def test_fence_disable_preflight_requires_fresh_synchronized_reported_state():
    collar = {"telemetry": {"manifest": {"timestamp": datetime.now(UTC).isoformat()}, "walk": None}}
    pet = {
        "collarInfo": {"telemetry": {"walk": None}},
        "isFencesSynchronized": True,
        "telemetry": {"mode": {"fencesOn": True}},
    }

    assert fence_disable_block_reason(pet, collar, stale_after=900) is None
    assert (
        fence_disable_block_reason({**pet, "isFencesSynchronized": False}, collar, stale_after=900)
        == "Halo has not confirmed synchronized fence state"
    )
    assert (
        fence_disable_block_reason({**pet, "telemetry": {}}, collar, stale_after=900)
        == "Halo has not reported current fence mode"
    )
    assert (
        fence_disable_block_reason(
            {
                **pet,
                "collarInfo": {"telemetry": {"walk": {"id": "walk-1"}}},
            },
            collar,
            stale_after=900,
        )
        == "Halo fences cannot be disabled during an active walk"
    )
    stale_collar = {"telemetry": {"manifest": {"timestamp": "2026-01-01T00:00:00+00:00"}}}
    assert (
        fence_disable_block_reason(pet, stale_collar, stale_after=900)
        == "Halo collar telemetry is stale"
    )


def test_fence_disable_preflight_rejects_malformed_non_null_walk_telemetry():
    collar = {"telemetry": {"manifest": {"timestamp": datetime.now(UTC).isoformat()}, "walk": None}}
    pet = {
        "collarInfo": {"telemetry": {"walk": None}},
        "isFencesSynchronized": True,
        "telemetry": {"mode": {"fencesOn": True}},
    }

    for pet_walk, collar_walk in (("malformed", None), (None, [])):
        blocked_pet = {**pet, "collarInfo": {"telemetry": {"walk": pet_walk}}}
        blocked_collar = {**collar, "telemetry": {**collar["telemetry"], "walk": collar_walk}}
        assert (
            fence_disable_block_reason(blocked_pet, blocked_collar, stale_after=900)
            == "Halo fences cannot be disabled during an active walk"
        )


def test_fence_disable_preflight_blocks_when_walk_telemetry_is_missing_or_malformed():
    collar = {"telemetry": {"manifest": {"timestamp": datetime.now(UTC).isoformat()}}}
    pet = {
        "isFencesSynchronized": True,
        "telemetry": {"mode": {"fencesOn": True}},
    }

    assert (
        fence_disable_block_reason(pet, collar, stale_after=900)
        == "Halo fences cannot be disabled during an active walk"
    )


def test_malformed_telemetry_timestamps_fail_closed_without_exceptions():
    for value in (12345, {}, [], "not-a-date", "2026-07-15T12:00:00"):
        collar = {"telemetry": {"manifest": {"timestamp": value}}}
        assert last_telemetry(collar) is None
        assert is_online(collar) is False
        assert (
            fence_disable_block_reason(
                {
                    "isFencesSynchronized": True,
                    "telemetry": {"mode": {"fencesOn": True}},
                },
                collar,
                stale_after=900,
            )
            == "Halo collar telemetry is stale"
        )


def test_online_uses_manifest_timestamp_freshness():
    collar = {"telemetry": {"manifest": {"timestamp": datetime.now(UTC).isoformat()}}}

    assert is_online(collar) is True


def test_online_honors_custom_stale_after_threshold():
    reported = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)
    now = datetime(2026, 7, 6, 12, 30, tzinfo=UTC)  # 1800 seconds later
    collar = {"telemetry": {"manifest": {"timestamp": reported.isoformat()}}}

    assert is_online(collar, now=now) is False  # default 900s threshold
    assert is_online(collar, now=now, stale_after=3600) is True


def test_online_allows_small_clock_skew_but_rejects_far_future_telemetry():
    now = datetime(2026, 7, 6, 12, 0, tzinfo=UTC)
    modest_future = {"telemetry": {"manifest": {"timestamp": "2026-07-06T12:04:00Z"}}}
    far_future = {"telemetry": {"manifest": {"timestamp": "2026-07-07T12:00:00Z"}}}

    assert is_online(modest_future, now=now) is True
    assert is_online(far_future, now=now) is False


def test_last_telemetry_parses_manifest_timestamp():
    collar = {"telemetry": {"manifest": {"timestamp": "2026-07-06T12:00:00Z"}}}

    assert last_telemetry(collar) == datetime(2026, 7, 6, 12, 0, tzinfo=UTC)
    assert last_telemetry({}) is None


def test_indoors_on_wifi_requires_both_signals():
    indoors_wifi = {
        "petInfo": {"telemetry": {"gpsAccuracyStatus": "indoors"}},
        "telemetry": {"currentAdapter": "wifi"},
    }
    indoors_cellular = {
        "petInfo": {"telemetry": {"gpsAccuracyStatus": "indoors"}},
        "telemetry": {"currentAdapter": "cellular"},
    }
    outdoors_wifi = {
        "petInfo": {"telemetry": {"gpsAccuracyStatus": "outdoors"}},
        "telemetry": {"currentAdapter": "wifi"},
    }

    assert indoors_on_wifi(indoors_wifi) is True
    assert indoors_on_wifi(indoors_cellular) is False
    assert indoors_on_wifi(outdoors_wifi) is False
    assert indoors_on_wifi({}) is False


def test_redact_masks_sensitive_collar_payload_without_mutating_input():
    collar = {
        "serialNumber": "FAKE-SERIAL-001",
        "uuId": "FAKE-HARDWARE-UUID",
        "deviceId": "fake-device-uuid",
        "currentGeoFenceId": "fake-fence-id",
        "petInfo": {
            "name": "FakePet",
            "location": {"latitude": 40.7128, "longitude": -74.0060},
            "lastLocation": {"latitude": 40.7130, "longitude": -74.0058},
        },
        "telemetry": {
            "batteryChargePercent": 72,
            "currentAdapter": "wifi",
            "wiFi": {"ssid": "FakeHomeWiFi", "wifiName": "FakeHomeWiFi", "signalStrength": -65},
        },
        "contacts": [
            {"firstName": "Fake", "lastName": "Owner", "phoneNumber": "555-0100"},
            {"email": "fake.owner@example.test", "address": "123 Fake St"},
        ],
    }
    original = {
        "serialNumber": collar["serialNumber"],
        "uuId": collar["uuId"],
        "deviceId": collar["deviceId"],
        "currentGeoFenceId": collar["currentGeoFenceId"],
        "petInfo": {
            "name": collar["petInfo"]["name"],
            "location": dict(collar["petInfo"]["location"]),
            "lastLocation": dict(collar["petInfo"]["lastLocation"]),
        },
        "telemetry": {
            "batteryChargePercent": collar["telemetry"]["batteryChargePercent"],
            "currentAdapter": collar["telemetry"]["currentAdapter"],
            "wiFi": dict(collar["telemetry"]["wiFi"]),
        },
        "contacts": [
            dict(collar["contacts"][0]),
            dict(collar["contacts"][1]),
        ],
    }

    result = redact(collar)

    assert result["serialNumber"] == REDACTED
    assert result["uuId"] == REDACTED
    assert result["deviceId"] == REDACTED
    assert result["currentGeoFenceId"] == REDACTED
    assert result["petInfo"]["name"] == REDACTED
    # Keys matching the redaction list are masked wholesale, containers included.
    assert result["petInfo"]["location"] == REDACTED
    assert result["petInfo"]["lastLocation"] == REDACTED
    assert result["contacts"][0]["firstName"] == REDACTED
    assert result["contacts"][0]["phoneNumber"] == REDACTED
    assert result["contacts"][1]["email"] == REDACTED
    assert result["contacts"][1]["address"] == REDACTED
    assert result["telemetry"]["batteryChargePercent"] == 72
    assert result["telemetry"]["currentAdapter"] == "wifi"
    assert result["telemetry"]["wiFi"]["signalStrength"] == -65
    assert result["telemetry"]["wiFi"]["ssid"] == REDACTED
    assert result["telemetry"]["wiFi"]["wifiName"] == REDACTED
    assert collar == original


def test_redact_masks_nested_reporting_collar_id_but_keeps_report_time():
    payload = {
        "telemetry": {
            "manifest": {
                "reportingCollarId": "fake-collar-id",
                "timestamp": "2026-07-06T11:00:00Z",
            }
        }
    }

    manifest = redact(payload)["telemetry"]["manifest"]

    assert manifest == {"reportingCollarId": REDACTED, "timestamp": "2026-07-06T11:00:00Z"}


def test_redact_masks_pet_and_collar_ids():
    payload = {"petId": "fake-pet-id", "collarId": "fake-collar-id", "status": "ok"}

    assert redact(payload) == {"petId": REDACTED, "collarId": REDACTED, "status": "ok"}


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("fencesoff", "Fences off"),
        ("leavingfence", "Leaving fence"),
        ("connectednosignal", "Connected, no signal"),
        ("unconnected", "Not connected"),
        ("ipconfigdone", "Connecting"),
        ("weakgps", "Weak GPS"),
        ("chargingdone", "Charged"),
        ("chargingfailed", "Charging failed"),
        ("outdated", "Outdated"),
        ("notapplied", "Not applied"),
        ("FencesOff", "Fences off"),
        ("some_new_value", "Some New Value"),
    ],
)
def test_pretty_status_labels_halo_status_values(raw, expected):
    assert pretty_status(raw) == expected


def test_redact_masks_signed_icon_and_report_urls_that_embed_pet_ids():
    pet = {
        "iconUrl": "https://storage.invalid/Pet/fake-pet-id/Icon/a.jpeg?sig=fake-signature",
        "reports": [
            {"type": "activity", "url": "https://api.invalid/reports/activity?PetId=fake-pet-id"}
        ],
        "colorHex": "#315197",
    }

    result = redact(pet)

    assert result["iconUrl"] == REDACTED
    assert result["reports"] == [{"type": "activity", "url": REDACTED}]
    assert result["colorHex"] == "#315197"
    assert "fake-pet-id" not in str(result)


def test_redact_is_case_insensitive_on_keys():
    payload = {
        "ACCESS_TOKEN": "fake-access-token",
        "Refresh_Token": "fake-refresh-token",
        "CLIENT_SECRET": "fake-client-secret",
        "scan_interval": 300,
    }

    result = redact(payload)

    assert result["ACCESS_TOKEN"] == REDACTED
    assert result["Refresh_Token"] == REDACTED
    assert result["CLIENT_SECRET"] == REDACTED
    assert result["scan_interval"] == 300


def test_redact_matches_camel_case_and_hyphenated_credential_keys():
    payload = {
        "accessToken": "fake-access-token",
        "refreshToken": "fake-refresh-token",
        "idToken": "fake-id-token",
        "clientSecret": "fake-client-secret",
        "refresh-token": "fake-refresh-token",
        "phoneNumber": "fake-phone",
        "scanInterval": 300,
        42: "non-string key",
    }

    result = redact(payload)

    for key in ("accessToken", "refreshToken", "idToken", "clientSecret", "refresh-token"):
        assert result[key] == REDACTED
    assert result["phoneNumber"] == REDACTED
    assert result["scanInterval"] == 300
    assert result[42] == "non-string key"


@pytest.mark.parametrize(
    "key",
    [
        # camelCase
        "nextFenceId",
        "backupAccessToken",
        "ownerEmail",
        "homeCoordinates",
        "collarPhotoUrl",
        "secondarySerialNumber",
        "dogName",
        "customSecret",
        "deviceUuid",
        "streetAddress",
        "wifiSsid",
        "bleMacAddress",
        "apiKey",
        "passphrase",
        "zipCode",
        # PascalCase
        "OwnerPhone",
        "HomeLatLng",
        # Acronyms
        "userID",
        "petIDs",
        "authURL",
        "refreshJWT",
        "OAuthToken",
        # snake_case and kebab-case
        "session_cookie",
        "signing_key",
        "home-city",
        "postal-code",
        "SECONDARY_IMEI",
    ],
)
def test_redact_masks_unlisted_sensitive_keys_by_their_words(key):
    assert redact({key: "fake-private-value"}) == {key: REDACTED}


def test_redact_masks_sensitive_containers_without_reading_their_keys():
    payload = {
        "lastKnownLocation": {"accuracy": 5, "source": "gps"},
        "homeAddress": {"line1": "123 Fake St", "region": "XX"},
        "fenceCoordinates": [[42.0, -83.0], [42.1, -83.1]],
    }

    assert redact(payload) == dict.fromkeys(payload, REDACTED)


def test_redact_keeps_telemetry_whose_keys_only_contain_sensitive_letters():
    payload = {
        "valid": True,
        "idType": "pet",
        "isGpsCalibrationRequired": False,
        "isCompassCalibrationRequired": True,
        "firmware": {"version": "1.2.3", "features": ["correctionMethodsWithIdAndExpiration"]},
        "telemetry": {
            "manifest": {"timestamp": "2026-07-06T11:00:00Z"},
            "currentAdapter": "wifi",
            "chargingStatus": "charging",
            "safetyStatus": "safe",
            "activityType": 1,
            "secondsToNextTelemetry": 300,
        },
        "issues": {"wifi": {"moduleFailureIssueStatus": "noIssue"}},
        "accessLevel": "basic",
        "isEnabled": True,
        "isFencesSynchronized": True,
        "fencesOn": True,
    }

    assert redact(payload) == payload


def test_redact_applies_word_rules_alongside_custom_exact_keys():
    payload = {"region": "XX", "accessToken": "fake-access-token", "status": "ok"}

    result = redact(payload, keys=frozenset({"region"}))

    assert result == {"region": REDACTED, "accessToken": REDACTED, "status": "ok"}


def test_icon_translations_target_existing_entity_translation_keys():
    integration = Path(__file__).resolve().parents[1] / "custom_components" / "halo_collar"
    icons = json.loads((integration / "icons.json").read_text())["entity"]
    strings = json.loads((integration / "strings.json").read_text())["entity"]
    for platform, entries in icons.items():
        assert set(entries) <= set(strings[platform]), platform
        for entry in entries.values():
            for icon in [entry["default"], *entry.get("state", {}).values()]:
                assert icon.startswith("mdi:"), icon
    activity_states = set(icons["sensor"]["last_reported_activity"]["state"])
    assert activity_states == set(reported_activity_options())


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("version5", "Halo Collar 5"),
        ("Version4", "Halo Collar 4"),
        (" version3 ", "Halo Collar 3"),
        ("Halo 4", "Halo 4"),
        ("version", "version"),
        ("", None),
        (None, None),
        (5, None),
    ],
)
def test_collar_model_names_halo_collar_types(raw, expected):
    assert collar_model(raw) == expected
