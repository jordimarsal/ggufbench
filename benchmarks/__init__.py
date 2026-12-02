# Benchmarks for ggufbench scoring/rendering core.
# These are NOT collected by default suite discovery (tests/ dir only).
# Guard module so nothing breaks when pytest-benchmark is absent.

import pytest

pytest.importorskip("pytest_benchmark")
