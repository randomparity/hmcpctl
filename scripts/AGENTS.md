# Script instructions

- Every top-level `scripts/<name>.py` entry point needs
  `tests/scripts/test_<name>.py`; `just test-layout` enforces this.
- The existing exception is `check_env_vars.py` → `tests/test_env_var_guard.py`.
  Do not copy the exception for new scripts.
- Read [test instructions](../tests/AGENTS.md) before changing tests.
- Live operations must follow [live testing](../docs/live-testing.md), including
  operator approval and private handling of captures.
  Never add HMC access to CI or `just` recipes, or publish raw result JSON.
- Keep guardrail recipes and prek hooks paired; read
  [CI instructions](../.github/AGENTS.md) when changing their execution graph.
