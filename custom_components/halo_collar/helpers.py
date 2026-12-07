from __future__ import annotations

import math
import re
from datetime import UTC, datetime, timedelta
from typing import Any, TypedDict

REDACTED = "**REDACTED**"

REDACT_KEYS = frozenset(
    {
        "accesstoken",
        "refreshtoken",
        "idtoken",
        "ssosubject",
        "codeverifier",
        "callbackurl",
        "authorizationcode",
        "clientsecret",
        "password",
        "email",
        "id",
        "token",
        "serialnumber",
        "uuid",
        "latitude",
        "longitude",
        "location",
        "lastlocation",
        "locationpoints",
        "geofencestodisplay",
        "zones",
        "geojson",
        "coordinates",
        "address",
        "phone",
        "phonenumber",
        "name",
        "firstname",
        "lastname",
        "userid",
        "accountid",
        "deviceid",
        "petid",
        "collarid",
        "reportingcollarid",
        "currentgeofenceid",
        "iconurl",
        "thumbnailurl",
        "url",
        "imei",
        "iccid",
        "ssid",
        "macaddress",
        "wifiname",
    }
)

# A key is also sensitive when any of its words is one of these.
_SENSITIVE_WORDS = frozenset(
    {
        # Credentials
        "token",
        "tokens",
        "secret",
        "secrets",
        "password",
        "passwd",
        "passphrase",
        "credential",
        "credentials",
        "authorization",
        "cookie",
        "cookies",
        "jwt",
        "apikey",
        # Hardware identifiers
        "serial",
        "imei",
        "iccid",
        "uuid",
        "guid",
        # Locations and network identifiers
        "latitude",
        "longitude",
        "lat",
        "lng",
        "lon",
        "location",
        "locations",
        "coordinate",
        "coordinates",
        "zone",
        "zones",
        "geojson",
        "address",
        "addresses",
        "street",
        "city",
        "postal",
        "zip",
        "zipcode",
        "ssid",
        "bssid",
        "mac",
        # Contact details
        "email",
        "emails",
        "phone",
        "phones",
    }
)
# A key is also sensitive when its last word is one of these: "petId" matches, "idType" does not.
_SENSITIVE_LAST_WORDS = frozenset(
    {
        "id",
        "ids",
        "identifier",
        "identifiers",
        "key",
        "keys",
        "name",
        "names",
        "url",
        "urls",
        "uri",
        "uris",
    }
)
# An uppercase run with an optional plural "s" ("IDs"), a capitalized or lowercase word, a number.
_KEY_WORD = re.compile(r"[A-Z]+s?(?![a-z])|[A-Z]?[a-z]+|\d+")

STALE_AFTER_SECONDS = 900
MAX_FUTURE_TELEMETRY_SKEW_SECONDS = 300
# FirmwareFeaturesDto.CorrectionMethodsWithIdAndExpiration (25): numbered, expiring commands.
_RECALL_COMMAND_FEATURE = "correctionmethodswithidandexpiration"
_RECALL_COMMAND_FEATURE_CODE = 25

# Covers every member of the Halo app's status enums; Halo sends them lowercased.
_STATUS_LABELS = {
    "notcharged": "Not charging",
    "charging": "Charging",
    "charged": "Charged",
    "chargingdone": "Charged",
    "chargingfailed": "Charging failed",
    "fullycharged": "Fully charged",
    "wifi": "Wi-Fi",
    "cellular": "Cellular",
    "bluetooth": "Bluetooth",
    "ble": "Bluetooth",
    "initial": "Starting",
    "unconnected": "Not connected",
    "ipconfigdone": "Connecting",
    "socketconnected": "Connected",
    "connected": "Connected",
    "connectednosignal": "Connected, no signal",
    "disconnected": "Disconnected",
    "indoors": "Indoors",
    "outdoors": "Outdoors",
    "weakgps": "Weak GPS",
    "uptodate": "Up to date",
    "outdated": "Outdated",
    "incomplete": "Incomplete",
    "safe": "Safe",
    "unsafe": "Unsafe",
    "fencesoff": "Fences off",
    "warning": "Warning",
    "leavingfence": "Leaving fence",
    "allapplied": "All applied",
    "notapplied": "Not applied",
    "pending": "Pending",
    "completed": "Completed",
    "skipped": "Skipped",
    "unknown": "Unknown",
    "noissue": "No issue",
}

_WALK_START_TRIGGER_LABELS = {
    "button": "Button",
}

_PET_ACTIVITY_OPTIONS_BY_CODE = {
    1: "walking",
    2: "resting",
    3: "driving",
    4: "running",
    5: "eating_drinking",
    6: "sniffing",
    7: "lying",
    8: "human_carry",
    9: "on_shelf",
}

_COLLAR_ISSUE_FIELDS = (
    (("battery", "chargingIssue2IssueStatus"), "Charging"),
    (("battery", "degradationIssueStatus"), "Battery degradation"),
    (("battery", "gaugeChipFailureIssueStatus"), "Battery gauge"),
    (("gps", "chipFailure1IssueStatus"), "GPS chip 1"),
    (("gps", "chipFailure4IssueStatus"), "GPS chip 4"),
    (("gps", "outdatedChipFailureIssueStatus"), "Outdated GPS chip"),
    (("lte", "moduleFailureIssueStatus"), "LTE module"),
    (("lte", "simCardScrappedIssueStatus"), "SIM card"),
    (("lte", "simCardSlotFailureIssueStatus"), "SIM card slot"),
    (("wifi", "moduleFailureIssueStatus"), "Wi-Fi module"),
    (("other", "audioChipFailureIssueStatus"), "Audio chip"),
    (("other", "bleChipFailureIssueStatus"), "Bluetooth chip"),
    (("other", "processorCorruption1IssueStatus"), "Processor corruption 1"),
    (("other", "processorCorruption2IssueStatus"), "Processor corruption 2"),
    (("other", "processorCorruption3IssueStatus"), "Processor corruption 3"),
    (("sensors", "compassCalibrationFailureIssueStatus"), "Compass calibration"),
    (("sensors", "memsChipFailureIssueStatus"), "Motion sensor chip"),
)
_COLLAR_ISSUE_LEVELS = {
    "noissue": None,
    "noncatastrophic": "non_critical_issues",
    "catastrophic": "critical_issues",
}


class WalkSummary(TypedDict):
    ended_at: datetime
    started_at: datetime | None
    duration: int | None
    distance: float | None
    start_trigger: str | None


def _key_words(key: str) -> tuple[str, ...]:
    """Split a key into lowercase words, so ``userID`` becomes ``("user", "id")``."""
    return tuple(word.lower() for word in _KEY_WORD.findall(key))


def _is_sensitive_key(key: Any, keys: frozenset[str]) -> bool:
    if not isinstance(key, str):
        return False
    if key.lower().replace("_", "").replace("-", "") in keys:
        return True
    words = _key_words(key)
    return bool(words) and (
        words[-1] in _SENSITIVE_LAST_WORDS or not _SENSITIVE_WORDS.isdisjoint(words)
    )


def redact(data: Any, keys: frozenset[str] = REDACT_KEYS) -> Any:
    """Recursively replace values of sensitive keys with '**REDACTED**'.

    A key is sensitive when it is in ``keys``, ignoring case, ``_`` and ``-``,
    or when its words match the word rules above. The word rules always apply,
    so a custom ``keys`` can add exact names but never removes a rule. A
    sensitive key is redacted wholesale even when its value is a container
    (e.g. ``location: {...}``), so unknown nested key names cannot leak.
    """
    if isinstance(data, dict):
        return {
            key: (REDACTED if _is_sensitive_key(key, keys) else redact(value, keys))
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [redact(item, keys) for item in data]
    return data


def telemetry(collar: dict[str, Any], key: str) -> Any:
    return nested(collar, "telemetry", key)


def nested(collar: dict[str, Any], *keys: str) -> Any:
    value: Any = collar
    for key in keys:
        if not isinstance(value, dict):
            return None
        value = value.get(key)
    return value


def pet_for_collar(
    pets: list[dict[str, Any]],
    collar: dict[str, Any],
    collars: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Match one pet to one collar, failing closed on snapshot-wide conflicts."""
    pet_id = nested(collar, "petInfo", "id")
    collar_id = collar.get("id")

    if collars is not None:
        if not collar_id or sum(item.get("id") == collar_id for item in collars) != 1:
            return None
        if pet_id:
            claimants = [item for item in collars if nested(item, "petInfo", "id") == pet_id]
            if len(claimants) != 1 or claimants[0].get("id") != collar_id:
                return None

    if pet_id:
        pet_matches = [pet for pet in pets if pet.get("id") == pet_id]
        if len(pet_matches) != 1:
            return None
        pet_match = pet_matches[0]
        linked_collar_id = nested(pet_match, "collarInfo", "id")
        if linked_collar_id and collar_id and linked_collar_id != collar_id:
            return None
        conflicting = any(
            pet.get("id") != pet_id and collar_id and nested(pet, "collarInfo", "id") == collar_id
            for pet in pets
        )
        return None if conflicting else pet_match

    if not collar_id:
        return None
    collar_matches = [pet for pet in pets if nested(pet, "collarInfo", "id") == collar_id]
    if len(collar_matches) != 1:
        return None
    pet_match = collar_matches[0]
    if collars is not None and pet_match.get("id"):
        claimants = [
            item for item in collars if nested(item, "petInfo", "id") == pet_match.get("id")
        ]
        if claimants and (len(claimants) != 1 or claimants[0].get("id") != collar_id):
            return None
    return pet_match


def subscription_feature_enabled(subscription: Any, feature_id: str) -> bool:
    """Fail closed unless exactly one subscription feature is explicitly enabled."""
    if not isinstance(subscription, dict) or not isinstance(feature_id, str):
        return False
    features = subscription.get("features")
    if not isinstance(features, list):
        return False

    def _feature_identifiers(feature: Any) -> tuple[set[str], bool]:
        """Return normalized identifiers and whether their envelope conflicts."""
        if not isinstance(feature, dict):
            return set(), False
        identifiers: list[str] = []
        malformed = False
        if "id" in feature:
            if isinstance(feature["id"], str):
                identifiers.append(feature["id"])
            else:
                malformed = True
        if "featureType" in feature:
            feature_type = feature["featureType"]
            if isinstance(feature_type, dict) and isinstance(feature_type.get("id"), str):
                identifiers.append(feature_type["id"])
            else:
                malformed = True
        normalized_ids = {identifier.casefold() for identifier in identifiers}
        return normalized_ids, malformed or len(normalized_ids) > 1

    normalized = feature_id.casefold()
    matches = []
    for feature in features:
        identifiers, conflicting = _feature_identifiers(feature)
        if normalized not in identifiers:
            continue
        if conflicting:
            return False
        matches.append(feature)
    return len(matches) == 1 and matches[0].get("isEnabled") is True


def pet_fences_enabled(pet: dict[str, Any] | None) -> bool | None:
    """Return only the collar-reported fence mode, never desired state."""
    reported = nested(pet or {}, "telemetry", "mode", "fencesOn")
    return reported if isinstance(reported, bool) else None


def collar_model(value: Any) -> str | None:
    """Turn Halo's collar type, such as "version5", into a product name."""
    if not isinstance(value, str) or not value.strip():
        return None
    match = re.fullmatch(r"version(\d+)", value.strip(), re.IGNORECASE)
    return f"Halo Collar {match.group(1)}" if match else value.strip()


def pet_safety_status(pet: dict[str, Any] | None) -> Any:
    """Return current pet safety status from the live pet telemetry payload."""
    return pretty_status(nested(pet or {}, "telemetry", "safetyStatus"))


def pet_reported_activity(pet: dict[str, Any] | None) -> str | None:
    raw = nested(pet or {}, "telemetry", "activityType")
    return _PET_ACTIVITY_OPTIONS_BY_CODE.get(raw) if type(raw) is int else None


def reported_activity_options() -> list[str]:
    return list(_PET_ACTIVITY_OPTIONS_BY_CODE.values())


def active_walk_state(pet: dict[str, Any] | None, collar: dict[str, Any] | None) -> bool | None:
    """Return the two authoritative collar walk snapshots as a tri-state value."""
    payloads = (
        nested(pet or {}, "collarInfo", "telemetry"),
        nested(collar or {}, "telemetry"),
    )
    walks = [
        payload.get("walk")
        for payload in payloads
        if isinstance(payload, dict) and "walk" in payload
    ]
    if any(isinstance(walk, dict) for walk in walks):
        return True
    if any(walk is not None for walk in walks):
        return None
    if len(walks) == len(payloads):
        return False
    return None


def recall_command_support(collar: dict[str, Any]) -> bool | None:
    """Whether firmware reports numbered, expiring commands; None when the list is unusable."""
    features = nested(collar, "firmware", "features")
    if not isinstance(features, list) or any(type(item) not in (str, int) for item in features):
        return None
    return any(
        item.casefold() == _RECALL_COMMAND_FEATURE
        if isinstance(item, str)
        else item == _RECALL_COMMAND_FEATURE_CODE
        for item in features
    )


def has_active_walk(pet: dict[str, Any] | None, collar: dict[str, Any] | None) -> bool:
    """Fail closed unless both provider payloads explicitly report no active walk."""
    return active_walk_state(pet, collar) is not False


def _active_walk_payload(
    pet: dict[str, Any] | None, collar: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Return the direct collar walk snapshot, falling back to the pet response copy."""
    for payload in (
        nested(collar or {}, "telemetry", "walk"),
        nested(pet or {}, "collarInfo", "telemetry", "walk"),
    ):
        if isinstance(payload, dict):
            return payload
    return None


def parse_timestamp(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def latest_completed_walk(walks: list[dict[str, Any]], pet_id: Any) -> WalkSummary | None:
    """Return the newest privacy-safe completed-walk summary for one pet."""
    if not isinstance(pet_id, str) or not pet_id or not isinstance(walks, list):
        return None

    newest: WalkSummary | None = None
    for walk in walks:
        if not isinstance(walk, dict):
            continue
        ended_at = parse_timestamp(walk.get("endedAt"))
        pets = walk.get("pets")
        if ended_at is None or not isinstance(pets, list):
            continue
        matches = [item for item in pets if isinstance(item, dict) and item.get("id") == pet_id]
        if len(matches) != 1:
            continue
        pet = matches[0]

        started_at = parse_timestamp(walk.get("startedAt"))
        if started_at is not None and started_at > ended_at:
            started_at = None

        duration = non_negative_integer(pet.get("walkedDurationInSeconds"))

        distance = non_negative_number(pet.get("walkedDistanceInMeters"))

        raw_trigger = walk.get("startTrigger")
        trigger = (
            _WALK_START_TRIGGER_LABELS.get(raw_trigger) if isinstance(raw_trigger, str) else None
        )

        summary: WalkSummary = {
            "ended_at": ended_at,
            "started_at": started_at,
            "duration": duration,
            "distance": distance,
            "start_trigger": trigger,
        }
        if newest is None or ended_at > newest["ended_at"]:
            newest = summary
    return newest


def last_telemetry(collar: dict[str, Any]) -> datetime | None:
    """Return when the collar last reported telemetry to the Halo cloud."""
    return parse_timestamp(nested(collar, "telemetry", "manifest", "timestamp"))


def is_online(
    collar: dict[str, Any],
    *,
    now: datetime | None = None,
    stale_after: float = STALE_AFTER_SECONDS,
) -> bool:
    timestamp = last_telemetry(collar)
    if timestamp is None:
        return False
    age = ((now or datetime.now(UTC)) - timestamp).total_seconds()
    return -MAX_FUTURE_TELEMETRY_SKEW_SECONDS <= age <= stale_after


def fence_disable_block_reason(
    pet: dict[str, Any] | None,
    collar: dict[str, Any] | None,
    *,
    stale_after: float,
) -> str | None:
    """Fail-closed preflight for the containment-disabling command."""
    if pet is None or collar is None:
        return "Halo pet/collar mapping is unavailable"
    if not is_online(collar, stale_after=stale_after):
        return "Halo collar telemetry is stale"
    if pet.get("isFencesSynchronized") is not True:
        return "Halo has not confirmed synchronized fence state"
    if pet_fences_enabled(pet) is None:
        return "Halo has not reported current fence mode"
    if has_active_walk(pet, collar):
        return "Halo fences cannot be disabled during an active walk"
    return None


def indoors_on_wifi(collar: dict[str, Any]) -> bool:
    """Return True when the collar reports it is indoors on its configured Wi-Fi.

    GPS is unreliable indoors, so this is used by the device tracker to pin the
    pet to Home instead of drifting on a jittery fix.
    """
    status = nested(collar, "petInfo", "telemetry", "gpsAccuracyStatus")
    adapter = telemetry(collar, "currentAdapter")
    return (
        isinstance(status, str)
        and status.strip().lower() == "indoors"
        and isinstance(adapter, str)
        and adapter.strip().lower() == "wifi"
    )


def pretty_status(value: Any) -> Any:
    """Return human-readable labels for compact Halo API status strings."""
    if not isinstance(value, str):
        return value
    compact = value.strip()
    if not compact:
        return None
    return _STATUS_LABELS.get(compact.lower(), compact.replace("_", " ").title())


def seconds_to_hours(value: Any) -> float | None:
    if value is None:
        return None
    try:
        return round(float(value) / 3600, 1)
    except (TypeError, ValueError):
        return None


def finite_number(value: Any) -> float | None:
    """Return a finite numeric value, rejecting booleans and malformed input."""
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def tracker_coordinates(
    collar: dict[str, Any], pet: dict[str, Any] | None
) -> tuple[float, float] | None:
    """Return one valid latitude/longitude pair, never mixing two provider sources.

    Older payloads report the fix under the collar's ``petInfo``; Halo Collar 5 reports
    it only in the pet's ``telemetry``.
    """
    for source in (
        nested(collar, "petInfo", "location"),
        nested(collar, "petInfo", "lastLocation"),
        nested(pet or {}, "telemetry"),
    ):
        if not isinstance(source, dict):
            continue
        latitude = finite_number(source.get("latitude"))
        longitude = finite_number(source.get("longitude"))
        if (
            latitude is not None
            and longitude is not None
            and -90 <= latitude <= 90
            and -180 <= longitude <= 180
        ):
            return latitude, longitude
    return None


def non_negative_number(value: Any) -> float | None:
    """Return a finite non-negative numeric value."""
    number = finite_number(value)
    return number if number is not None and number >= 0 else None


def non_negative_integer(value: Any) -> int | None:
    """Return a non-negative count, rejecting booleans and ambiguous numeric values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float):
        return int(value) if math.isfinite(value) and value >= 0 and value.is_integer() else None
    if isinstance(value, str):
        normalized = value.strip()
        if normalized.isdecimal():
            try:
                return int(normalized)
            except ValueError:
                return None
    return None


def active_walk_duration(pet: dict[str, Any] | None, collar: dict[str, Any] | None) -> float | None:
    """Return cloud-reported elapsed seconds for the active walk."""
    payload = _active_walk_payload(pet, collar)
    return non_negative_number(payload.get("durationFromStartInSeconds")) if payload else None


def active_walk_distance(pet: dict[str, Any] | None, collar: dict[str, Any] | None) -> float | None:
    """Return the per-pet distance shown by Halo for the active walk."""
    payload = _active_walk_payload(pet, collar)
    return non_negative_number(payload.get("walkedDistance")) if payload else None


def active_walk_paused(pet: dict[str, Any] | None, collar: dict[str, Any] | None) -> bool | None:
    """Return pause state while active, off at confirmed idle, and unknown otherwise."""
    state = active_walk_state(pet, collar)
    if state is False:
        return False
    if state is not True:
        return None
    payload = _active_walk_payload(pet, collar)
    paused = payload.get("isPaused") if payload else None
    return paused if isinstance(paused, bool) else None


def activity_value(pet: dict[str, Any] | None, key: str) -> float | None:
    """Extract a non-negative current-period activity metric from a pet payload."""
    return non_negative_number(nested(pet or {}, "metrics", key))


def count_value(pet: dict[str, Any] | None, key: str) -> int | None:
    """Extract a non-negative integral current-period count from a pet payload."""
    return non_negative_integer(nested(pet or {}, "metrics", key))


def goal_progress_attributes(
    pet: dict[str, Any] | None, value_key: str, goal_key: str
) -> dict[str, float]:
    """Return safe goal and bounded progress attributes for an activity metric."""
    goal = activity_value(pet, goal_key)
    if goal is None:
        return {}
    attributes: dict[str, float] = {"goal": goal}
    value = activity_value(pet, value_key)
    if value is not None and goal > 0:
        attributes["progress_percent"] = round(min(100, value / goal * 100), 1)
    return attributes


def count_goal_progress_attributes(
    pet: dict[str, Any] | None, value_key: str, goal_key: str
) -> dict[str, int | float]:
    """Return safe integral count goals and bounded progress for a count metric."""
    goal = count_value(pet, goal_key)
    if goal is None:
        return {}
    attributes: dict[str, int | float] = {"goal": goal}
    value = count_value(pet, value_key)
    if value is not None and goal > 0:
        attributes["progress_percent"] = round(min(100, value / goal * 100), 1)
    return attributes


def current_fence_name(pet: dict[str, Any] | None) -> str | None:
    """Return the current fence name only; never expose its provider identifier."""
    value = nested(pet or {}, "telemetry", "geoFence", "name")
    return value.strip() if isinstance(value, str) and value.strip() else None


def fence_configuration_status(pet: dict[str, Any] | None) -> str | None:
    """Return the human-readable reported fence configuration status."""
    value = pretty_status(nested(pet or {}, "fencesState"))
    return value if isinstance(value, str) else None


def average_connectivity(collar: dict[str, Any]) -> float | None:
    """Return the reported average connectivity percentage when valid."""
    value = non_negative_number(nested(collar, "diagnostics", "averageConnectivityPercent"))
    return min(100, round(value, 1)) if value is not None else None


def next_expected_telemetry(collar: dict[str, Any]) -> datetime | None:
    """Calculate the next expected report from the last report and provider interval."""
    timestamp = last_telemetry(collar)
    seconds = non_negative_number(nested(collar, "telemetry", "secondsToNextTelemetry"))
    if timestamp is None or seconds is None:
        return None
    try:
        return timestamp + timedelta(seconds=seconds)
    except OverflowError:
        return None


def authoritative_bool(value: Any) -> bool | None:
    """Return a provider flag only when it is explicitly boolean."""
    return value if isinstance(value, bool) else None


def reporting_issue(collar: dict[str, Any]) -> bool | None:
    return authoritative_bool(nested(collar, "issues", "hasReportingIssue"))


def collar_issue_details(collar: dict[str, Any]) -> dict[str, list[str]] | None:
    """Return bounded hardware issue labels only from a complete trustworthy scan."""
    if reporting_issue(collar) is not False:
        return None
    issues = collar.get("issues")
    if not isinstance(issues, dict):
        return None
    details = {"critical_issues": [], "non_critical_issues": []}
    for path, label in _COLLAR_ISSUE_FIELDS:
        status = nested(issues, *path)
        if not isinstance(status, str) or status.casefold() not in _COLLAR_ISSUE_LEVELS:
            return None
        level = _COLLAR_ISSUE_LEVELS[status.casefold()]
        if level is not None:
            details[level].append(label)
    return {key: values for key, values in details.items() if values}


def collar_hardware_issue(collar: dict[str, Any]) -> bool | None:
    """Return whether a complete trustworthy diagnostics scan reports an issue."""
    details = collar_issue_details(collar)
    return None if details is None else bool(details)


def firmware_update_available(collar: dict[str, Any]) -> bool | None:
    return authoritative_bool(nested(collar, "hasFirmwareUpdatesAvailable"))
