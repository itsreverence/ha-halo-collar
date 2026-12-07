"""Executable guardrails for Halo Collar's safety, privacy, and repo invariants.

These tests enforce mechanically checkable rules that must hold across the
integration without relying on prose reminders:
- Default installation stays telemetry-only.
- Only approved write surfaces exist, with redirects disabled and no unapproved
  write endpoints, correction types, services, or BLE imports.
- Recall registration is called only from the options flow.
- Translation files, release versions, brand icons, and control mutant tiers stay
  consistent and non-stale.
- Runtime sources contain no leaked tokens, private keys, or personal paths.
"""

from __future__ import annotations

import ast
import dataclasses
import inspect
import json
import re
import struct
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from custom_components.halo_collar.api import (
    _RECALL_CORRECTION_TYPE,
    HaloApiClient,
    HaloRecallCommand,
    HaloState,
)
from custom_components.halo_collar.const import CONF_ENABLE_RECALL_WHISTLE
from custom_components.halo_collar.control_status import (
    ControlAction,
    ControlReason,
    control_status_reason,
    enabled_control_actions,
)
from custom_components.halo_collar.helpers import REDACT_KEYS, REDACTED, redact
from custom_components.halo_collar.recall import RecallReason, classify_recall
from scripts import check_control_mutants
from tests import test_control_interleavings

REPO_ROOT = Path(__file__).resolve().parents[1]
INTEGRATION_ROOT = REPO_ROOT / "custom_components" / "halo_collar"

APPROVED_API_WRITE_METHODS = frozenset(
    {
        "async_set_fences_enabled",
        "async_find_collar",
        "async_send_recall_whistle",
        "async_register_recall_device",
    }
)
APPROVED_WRITE_DISPATCHERS = frozenset({"_async_write_json", "_async_put_no_content"})
HTTP_METHODS = frozenset({"get", "post", "put", "patch", "delete", "request"})
HTTP_TARGETS = frozenset({"_session", "session", "_write_transport"})
FORBIDDEN_BLE_MODULES = frozenset(
    {
        "bleak",
        "bluetooth",
        "bluetooth_adapters",
        "homeassistant.components.bluetooth",
    }
)
MAX_MUTANTS_PER_TIER = 18
BRAND_IMAGE_DIMENSIONS = {
    "brand/icon.png": (256, 256),
    "brand/icon@2x.png": (512, 512),
}
SECRET_PATTERNS = (
    ("JWT token", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{5,}\b")),
    ("PEM private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("local home path", re.compile(r"(?:/home/|/Users/|[A-Za-z]:\\Users\\)")),
    ("personal marker", re.compile(r"(?:PRIVATE_|Cowboy)")),
)


def _iter_integration_asts() -> list[tuple[Path, ast.Module]]:
    return [
        (path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path)))
        for path in sorted(INTEGRATION_ROOT.glob("*.py"))
    ]


def _calls_with_enclosing_function(
    tree: ast.Module,
) -> list[tuple[str | None, ast.Call]]:
    results: list[tuple[str | None, ast.Call]] = []

    class Visitor(ast.NodeVisitor):
        def __init__(self) -> None:
            self.fn_stack: list[str] = []

        def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
            self.fn_stack.append(node.name)
            self.generic_visit(node)
            self.fn_stack.pop()

        def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
            self.fn_stack.append(node.name)
            self.generic_visit(node)
            self.fn_stack.pop()

        def visit_Call(self, node: ast.Call) -> None:
            enclosing = self.fn_stack[-1] if self.fn_stack else None
            results.append((enclosing, node))
            self.generic_visit(node)

    Visitor().visit(tree)
    return results


def _has_allow_redirects_false(call: ast.Call) -> bool:
    for kw in call.keywords:
        if (
            kw.arg == "allow_redirects"
            and isinstance(kw.value, ast.Constant)
            and kw.value.value is False
        ):
            return True
    return False


def _attr_root_name(node: ast.AST) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def test_write_surface_allowlist_and_redirects_disabled() -> None:
    """Block unapproved HTTP write paths and ensure redirects stay disabled.

    POLICY GUARDRAIL: Adding a new write endpoint, HTTP write method, or direct
    session write requires explicit maintainer review before relaxing this test.
    """
    for path, tree in _iter_integration_asts():
        filename = path.name
        for enclosing, call in _calls_with_enclosing_function(tree):
            if not isinstance(call.func, ast.Attribute):
                continue
            method = call.func.attr
            target = _attr_root_name(call.func.value)

            if method == "ClientSession":
                assert filename == "transport.py", (
                    f"{filename}:{call.lineno} constructs ClientSession outside transport.py"
                )

            if method in APPROVED_WRITE_DISPATCHERS:
                assert filename == "api.py", (
                    f"{filename}:{call.lineno} calls {method} outside api.py"
                )
                assert enclosing in APPROVED_API_WRITE_METHODS, (
                    f"api.py:{call.lineno} calls {method} from unapproved method {enclosing!r}; "
                    "new write surfaces require explicit maintainer review"
                )

            if target not in HTTP_TARGETS or method not in HTTP_METHODS:
                continue

            if filename == "transport.py":
                assert target == "session" and method == "request", (
                    f"transport.py:{call.lineno} unexpected HTTP call {target}.{method}"
                )
                continue

            assert filename == "api.py", (
                f"{filename}:{call.lineno} issues HTTP call {target}.{method} outside "
                "api.py/transport.py"
            )

            if target == "_write_transport":
                assert method == "request", (
                    f"api.py:{call.lineno} unexpected write transport call {method}"
                )
                assert enclosing in APPROVED_WRITE_DISPATCHERS, (
                    f"api.py:{call.lineno} calls _write_transport.request from {enclosing!r}; "
                    "new write surfaces require explicit maintainer review"
                )
            elif target == "_session":
                assert _has_allow_redirects_false(call), (
                    f"api.py:{call.lineno} calls _session.{method} without allow_redirects=False"
                )
                if method == "post":
                    assert enclosing == "_async_token_request", (
                        f"api.py:{call.lineno} calls _session.post outside _async_token_request "
                        f"({enclosing!r}); writes must use _write_transport and explicit review"
                    )
                else:
                    assert method == "get", (
                        f"api.py:{call.lineno} calls _session.{method}; "
                        "writes must use _write_transport"
                    )

    transport_src = (INTEGRATION_ROOT / "transport.py").read_text(encoding="utf-8")
    assert '"allow_redirects": False' in transport_src or (
        "allow_redirects=False" in transport_src
    ), "transport.py must unconditionally disable HTTP redirects"


def test_recall_correction_type_is_structurally_locked() -> None:
    """Keep Recall whistle pinned to returnwhistle with no caller-supplied type."""
    assert _RECALL_CORRECTION_TYPE == "returnwhistle"
    assert tuple(f.name for f in dataclasses.fields(HaloRecallCommand)) == (
        "mobile_id",
        "command_number",
        "expires_at",
    )
    params = set(inspect.signature(HaloApiClient.async_send_recall_whistle).parameters)
    assert not any("type" in name or "correction" in name for name in params)


def test_recall_registration_only_from_options_flow() -> None:
    """Ensure a button press or runtime path can never register a Halo mobile device."""
    for path, tree in _iter_integration_asts():
        for _enclosing, call in _calls_with_enclosing_function(tree):
            if not isinstance(call.func, ast.Attribute):
                continue
            if call.func.attr == "async_register":
                target = _attr_root_name(call.func.value)
                assert path.name == "config_flow.py" and target != "services", (
                    f"{path.name}:{call.lineno} calls {target}.async_register outside options flow"
                )
            elif call.func.attr == "async_register_recall_device":
                assert path.name == "recall.py", (
                    f"{path.name}:{call.lineno} calls async_register_recall_device outside "
                    "recall.py"
                )


def test_no_unapproved_services_or_ble_imports() -> None:
    """Block unreviewed Home Assistant service registrations and BLE walk-start imports."""
    for path, tree in _iter_integration_asts():
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert alias.name.split(".")[0] not in FORBIDDEN_BLE_MODULES and (
                        alias.name not in FORBIDDEN_BLE_MODULES
                    ), f"{path.name}:{node.lineno} imports unapproved BLE module {alias.name!r}"
            elif isinstance(node, ast.ImportFrom) and node.module:
                assert node.module.split(".")[0] not in FORBIDDEN_BLE_MODULES and (
                    node.module not in FORBIDDEN_BLE_MODULES
                ), f"{path.name}:{node.lineno} imports unapproved BLE module {node.module!r}"


def test_default_installation_is_telemetry_only() -> None:
    """Empty config-entry options must disable every control tier."""
    assert enabled_control_actions({}) == ()
    now = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    empty_state = HaloState(pets=[], collars=[], subscription={})
    actions: tuple[ControlAction, ...] = ("enable_fences", "disable_fences", "find_collar")
    for action in actions:
        assert (
            control_status_reason(
                empty_state,
                action=action,
                collar_id="collar-1",
                options={},
                cloud_success=True,
                stale_after=900,
                cooldown_remaining=0.0,
                now=now,
            )
            is ControlReason.DISABLED
        )
    assert (
        classify_recall(
            empty_state,
            "pet-1",
            enabled=bool({}.get(CONF_ENABLE_RECALL_WHISTLE, False)),
            registration=None,
            cloud_success=True,
            stale_after=900,
            now=now,
            cooldown_remaining=lambda _serial: 0.0,
        )
        is RecallReason.DISABLED
    )


def test_translations_match_strings_json() -> None:
    """Keep strings.json and translations/en.json valid JSON and byte-identical."""
    strings_bytes = (INTEGRATION_ROOT / "strings.json").read_bytes()
    en_bytes = (INTEGRATION_ROOT / "translations" / "en.json").read_bytes()
    json.loads(strings_bytes)
    assert strings_bytes == en_bytes, "strings.json and translations/en.json have drifted"


def test_version_and_brand_asset_parity() -> None:
    """Keep manifest, pyproject, uv.lock versions and brand PNG dimensions aligned."""
    manifest_version = json.loads((INTEGRATION_ROOT / "manifest.json").read_text(encoding="utf-8"))[
        "version"
    ]
    pyproject_version = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    lock = tomllib.loads((REPO_ROOT / "uv.lock").read_text(encoding="utf-8"))
    lock_versions = [
        pkg["version"] for pkg in lock.get("package", []) if pkg.get("name") == "ha-halo-collar"
    ]
    assert lock_versions == [pyproject_version]
    assert manifest_version == pyproject_version

    for relative, expected_dimensions in BRAND_IMAGE_DIMENSIONS.items():
        data = (INTEGRATION_ROOT / relative).read_bytes()
        assert len(data) >= 24 and data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR"
        assert struct.unpack(">II", data[16:24]) == expected_dimensions


def test_no_secrets_or_personal_data_in_runtime_sources() -> None:
    """Ensure runtime integration files contain no tokens, private keys, or personal markers."""
    for path in sorted(INTEGRATION_ROOT.rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".png":
            continue
        text = path.read_text(encoding="utf-8")
        for label, pattern in SECRET_PATTERNS:
            assert not pattern.search(text), (
                f"{path.relative_to(REPO_ROOT)} contains forbidden {label}"
            )


def test_control_mutant_tiers_within_cap_and_match_ci_and_not_stale() -> None:
    """Enforce the 18-mutant CI tier cap, CI matrix sync, and live snippet validity."""
    tiers = check_control_mutants.TIERS
    for tier_name, (_selector, mutants) in tiers.items():
        assert len(mutants) <= MAX_MUTANTS_PER_TIER, (
            f"Mutant tier {tier_name!r} has {len(mutants)} mutants (cap is "
            f"{MAX_MUTANTS_PER_TIER}); add a new tier and CI matrix entry instead of raising cap"
        )
        for mutant in mutants:
            assert mutant.old != mutant.new, f"No-op mutant {mutant.name!r} in {tier_name!r}"
            target_text = (REPO_ROOT / mutant.path).read_text(encoding="utf-8")
            assert mutant.old in target_text, (
                f"Stale mutant {mutant.name!r} in {tier_name!r}: snippet not found in {mutant.path}"
            )

    lint_yml = (REPO_ROOT / ".github" / "workflows" / "lint.yml").read_text(encoding="utf-8")
    match = re.search(r"^\s*tier:\s*\[([^\]]+)\]", lint_yml, re.MULTILINE)
    assert match is not None, "Could not find control-mutants tier matrix in lint.yml"
    ci_tiers = {item.strip().strip("'\"") for item in match.group(1).split(",") if item.strip()}
    assert ci_tiers == set(tiers), (
        f"CI control-mutants tiers {ci_tiers!r} do not match scripts/check_control_mutants.py "
        f"TIERS {set(tiers)!r}"
    )


def test_control_reasons_tracked_by_interleaving_model() -> None:
    """Force any new ControlReason blocker to be modeled in test_control_interleavings.py."""
    modeled_reasons: dict[ControlReason, str] = {
        ControlReason.MAPPING_UNAVAILABLE: "collar_rebound",
        ControlReason.REPORT_STALE: "telemetry_stale",
        ControlReason.FENCE_SYNC_UNKNOWN: "fences_unsynced",
        ControlReason.FENCES_NOT_SYNCHRONIZED: "fences_unsynced",
        ControlReason.WALK_UNKNOWN: "walk_unknown",
        ControlReason.WALK_ACTIVE: "walk_active",
        ControlReason.ENTITLEMENT_UNCONFIRMED: "entitlement_lost",
        ControlReason.COOLDOWN: "cooldown_elapsed",
    }
    exempt_reasons = frozenset(
        {
            ControlReason.READY,
            ControlReason.DISABLED,
            ControlReason.CLOUD_UNAVAILABLE,
            ControlReason.REPORT_UNKNOWN,
            ControlReason.FENCE_MODE_UNKNOWN,
        }
    )
    all_reasons = set(ControlReason)
    accounted = set(modeled_reasons) | exempt_reasons
    unaccounted = all_reasons - accounted
    assert not unaccounted, (
        f"New ControlReason(s) {[r.value for r in unaccounted]} are not modeled in "
        "tests/test_control_interleavings.py; add an ENV_ACTIONS event, P1 dispatch check, "
        "and mutant in scripts/check_control_mutants.py"
    )
    for reason, env_action in modeled_reasons.items():
        assert env_action in test_control_interleavings.ENV_ACTIONS, (
            f"ControlReason.{reason.name} references missing ENV_ACTIONS entry {env_action!r}"
        )


def test_single_word_redact_keys_also_redacted_in_compound_keys() -> None:
    """Prevent compound-key leaks when a sensitive key is added only to REDACT_KEYS."""
    # Single-word identifiers in REDACT_KEYS must also trigger word-boundary redaction.
    compound_checked = (
        "token",
        "password",
        "email",
        "uuid",
        "latitude",
        "longitude",
        "location",
        "address",
        "phone",
        "imei",
        "iccid",
        "ssid",
    )
    # Also dynamically check any single-word key in REDACT_KEYS (excluding compound words).
    single_word_keys = {
        key
        for key in REDACT_KEYS
        if key.isalpha()
        and key
        not in {
            "accesstoken",
            "refreshtoken",
            "idtoken",
            "ssosubject",
            "codeverifier",
            "callbackurl",
            "authorizationcode",
            "clientsecret",
            "serialnumber",
            "lastlocation",
            "locationpoints",
            "geofencestodisplay",
            "phonenumber",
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
            "macaddress",
            "wifiname",
        }
    }
    for key in sorted(set(compound_checked) | single_word_keys):
        camel = f"collar{key.capitalize()}"
        snake = f"user_{key}"
        result = redact({camel: "sensitive", snake: "sensitive"})
        assert result[camel] == REDACTED, (
            f"REDACT_KEYS entry {key!r} is not redacted in compound key {camel!r}; "
            "add it to _SENSITIVE_WORDS or _SENSITIVE_LAST_WORDS in helpers.py"
        )
        assert result[snake] == REDACTED, (
            f"REDACT_KEYS entry {key!r} is not redacted in compound key {snake!r}; "
            "add it to _SENSITIVE_WORDS or _SENSITIVE_LAST_WORDS in helpers.py"
        )


def test_no_broken_local_markdown_links() -> None:
    """Keep all relative links across tracked markdown files pointing to existing paths."""
    link_re = re.compile(r"\[[^\]]+\]\(([^)]+)\)")
    md_files = [
        path
        for path in sorted(REPO_ROOT.rglob("*.md"))
        if not any(
            part in {".git", ".venv", ".audit", ".pytest_cache", "node_modules"}
            for part in path.parts
        )
    ]
    broken: list[str] = []
    for md in md_files:
        text = md.read_text(encoding="utf-8")
        for target in link_re.findall(text):
            target = target.strip()
            if (
                not target
                or target.startswith(("http://", "https://", "mailto:", "#", "{"))
                or "://" in target
            ):
                continue
            path_part = target.split("#", 1)[0]
            if not path_part:
                continue
            resolved = (md.parent / path_part).resolve()
            if not resolved.exists():
                broken.append(f"{md.relative_to(REPO_ROOT)} -> {target}")
    assert not broken, f"Broken local markdown links: {broken}"
