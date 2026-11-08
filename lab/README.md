# Local experiment lab

This directory is deliberately outside `scripts/`. It contains model benchmarks,
image/comic tooling, and one-off schema experiments. None of it is imported by the
SDK, the wheel, or the CI test jobs, and none of it is a supported release interface.

`scripts/` contains only SDK utilities used by the project itself (for example the
installed-wheel smoke test).
