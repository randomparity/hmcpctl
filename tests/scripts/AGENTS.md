# Testing standalone hardware scenarios

For the standalone checks under #2630, follow the
[capability test guidance](../system/AGENTS.md). Run both offline labs without
hardware access. Check that uncertainty stops later writes, a lost reply never
triggers a replay and cleanup reflects the independently observed state.
