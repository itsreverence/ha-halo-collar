---
name: verify-control-transactions
description: Keep the control interleaving explorer and mutant suite faithful to controls.py, recall.py, transport.py, and api.py write paths.
---

CI runs `tests/test_control_interleavings.py` and `scripts/check_control_mutants.py`, but CI cannot detect a new gate or await point that was never modeled.

When changing a guarded write transaction:
- **New gate or option:** add a `World` field and `_build_state` encoding, an `ENV_ACTIONS` event, a P1 dispatch check in `on_dispatch`, an encoding check in `_check_encoding`, and a mutant in `scripts/check_control_mutants.py`.
- **New await before dispatch:** park its fake on a gate so the explorer interleaves events there.
- **Real bug vs modeling error:** never weaken a property or drop an environment event to silence a `Violation`.
- **Tier cap:** keep each mutant tier <= 18 mutants (add a new tier + CI matrix entry in `.github/workflows/lint.yml` instead of raising the cap).
