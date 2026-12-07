# AGENTS.md

Telemetry-first Home Assistant custom integration for Halo Collar's unofficial cloud API.

## Policy boundaries

- Default installation stays telemetry-only. Never add new write surfaces, correction types other than `returnwhistle`, fence edits, bind/unbind, account mutations, or BLE walk-start without explicit maintainer review. Do not weaken `tests/test_guardrails.py` to satisfy a write-feature request.
- Halo's API is unofficial/private; keep docs and strings honest and never imply vendor support.
- Keep the integration generic and publishable; never hardcode household data, real tokens, dog names, serials, or locations.

## Guarded write-path model fidelity

- When editing `controls.py`, `recall.py`, `transport.py`, `api.py` writes, or `switch.py`/`button.py` control callers, update `tests/test_control_interleavings.py` (World fields, `ENV_ACTIONS`, dispatch-boundary checks) and `scripts/check_control_mutants.py` for any new gate or await point, then run `uv run python scripts/check_control_mutants.py`.

## Verification

- `uv run pytest -q`
- `uv run ruff check .`
- `uv run ruff format --check .`
- `python -m compileall -q custom_components tests scripts`
