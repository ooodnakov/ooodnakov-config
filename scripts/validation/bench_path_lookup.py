#!/usr/bin/env python3
"""Benchmark the one-pass PATH index used by oooconf diagnostics.

Verifies that every dependency binary resolves exactly like shutil.which,
then compares the full per-binary shutil.which loop with a single _PathIndex
scan followed by memoized lookups.
"""

from __future__ import annotations

import shutil
import sys
import time
from collections.abc import Callable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO_ROOT))

from scripts.cli.lifecycle_tool import _PathIndex  # noqa: E402
from scripts.cli.read_optional_deps import normalized_deps  # noqa: E402
from scripts.link_manager import get_platform  # noqa: E402

MISSING_BINARY = "definitely-missing-oooconf-bench-binary"
ROUNDS = 5


def binary_names() -> list[str]:
    """Dependency binaries for the current platform, in catalog order."""
    names: list[str] = []
    for dependency in normalized_deps(get_platform()):
        name = dependency.get("bin") or dependency.get("key")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    return names


def verify(names: list[str]) -> int:
    """Compare _PathIndex.which with shutil.which, returning mismatch count."""
    index = _PathIndex()
    failures = 0
    for name in names:
        expected = shutil.which(name)
        actual = index.which(name)
        if actual != expected:
            failures += 1
            print(f"FAIL {name}: index={actual!r} shutil={expected!r}")
        else:
            print(f"PASS {name}: {actual}")
    return failures


def best_milliseconds(action: Callable[[], None]) -> float:
    best = float("inf")
    for _ in range(ROUNDS):
        start = time.perf_counter()
        action()
        best = min(best, time.perf_counter() - start)
    return best * 1000


def main() -> int:
    names = [*binary_names(), MISSING_BINARY]
    failures = verify(names)

    def shutil_loop() -> None:
        for name in names:
            shutil.which(name)

    def index_loop() -> None:
        index = _PathIndex()
        for name in names:
            index.which(name)

    shutil_ms = best_milliseconds(shutil_loop)
    index_ms = best_milliseconds(index_loop)
    speedup = shutil_ms / index_ms if index_ms else float("inf")

    print(f"\n{len(names)} binaries, best of {ROUNDS} rounds")
    print(f"shutil.which loop: {shutil_ms:.1f} ms")
    print(f"_PathIndex loop:   {index_ms:.1f} ms")
    print(f"speedup: {speedup:.1f}x")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
