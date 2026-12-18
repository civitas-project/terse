"""Paired native vs native+Terse live evaluation (ARCH §11, directive Phase 5).

Live runs happen ONLY with explicit authorization: set TERSE_LIVE_EVAL=1 and
TERSE_EVAL_MODEL=<provider/model>. Without that guard the runner refuses to
call any model. `--dry-run` builds every fixture, validates oracles against
golden synthetic artifacts, and exercises aggregation without model calls.
Dry-run output is synthetic plumbing only: it can never qualify AC-14.

Metric: T_v = total attributable tokens (all scheduled runs incl. failures)
divided by accepted completed tasks (core.evaluation). Every qualification
predicate in the report is derived from recorded evidence (B07): missing
evidence yields UNKNOWN/EXPERIMENTAL, never PASS. AC-14 stays EXPERIMENTAL
while any blocker applies (synthetic data, pilot scale, incomplete usage,
unmatched pairs, missing hard-constraint evidence, correctness regression,
or no demonstrated token reduction).
"""

from __future__ import annotations

import argparse
import functools
import hashlib
import json
import os
import platform
import random
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import tomllib
import zlib
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import terse  # noqa: E402
from terse.core.evaluation import (  # noqa: E402
    UsageEvent,
    aggregate_attempts,
    evaluate_eligibility,
    normalize_event_total,
    saving,
    tokens_per_accepted,
)

TIMEOUT_S = int(os.environ.get("TERSE_EVAL_TIMEOUT", "280"))
DEFAULT_SEED = int(os.environ.get("TERSE_EVAL_SEED", "20261208"))


# ---------------------------------------------------------------------------
# Provider token semantics (B07.2)
# ---------------------------------------------------------------------------
# OpenCode v2.4.5 reports exclusive components (packages/core/src/session/
# usage.ts): `input` is nonCachedInputTokens, `output` is visible output,
# and `reasoning`, `cache.read` and `cache.write` are separate. The schema's
# total() sums every component. Comparing cache/reasoning against the
# exclusive input/output fields is therefore invalid. Fields that are present
# but malformed make the event unavailable (missing), never zero; merely
# absent components default to 0.

OPENCODE_TOKEN_SEMANTICS = {
    "input_is_non_cached": True,
    "output_is_visible_only": True,
    "reasoning_is_separate": True,
    "cache_read_is_separate": True,
    "cache_write_is_separate": True,
}

# Authoritative, versioned description of what the adapter does. A version
# string alone is not verification: the component relationships must also
# have been exercised by representative measured events (D04/E04).
TOKEN_SEMANTICS_DOC: dict[str, object] = {
    "version": "v2.4.5",
    "provider": "opencode",
    "source": (
        "packages/core/src/session/usage.ts tokens() (input=nonCachedInputTokens, "
        "output=visibleOutputTokens, reasoning/cache separate) and "
        "packages/schema/src/token-usage.ts total() (sums every component)"
    ),
    "claims": OPENCODE_TOKEN_SEMANTICS,
    "normalization": {
        "prompt_input": "input + cache.read + cache.write",
        "completion_output": "output + reasoning",
        "event_total": "input + output + reasoning + cache.read + cache.write",
    },
    "validated_components": {
        "cache.read": "separate prompt component",
        "reasoning": "separate output component",
    },
    "unvalidated_claims": {
        "context_sized_prompt": (
            "step_finish serializes context-sized prompt components when the "
            "provider supplies contextTokens; the CLI event does not expose it"
        ),
    },
}


# Version-specific evidence only: a harness version without an entry stays
# UNVERIFIED instead of inheriting another version's claim.
TOKEN_SEMANTICS_BY_VERSION: dict[str, dict[str, object]] = {
    "v2.4.5": TOKEN_SEMANTICS_DOC,
    "v2.5.1": {
        "version": "v2.5.1",
        "provider": "opencode",
        "source": (
            "offline synthetic-provider probe (2026-12-10): the provider reported "
            "prompt=100 with cached=40, completion=20 with reasoning=5, total=120; "
            "opencode v2.5.1 step_finish emitted input=60, output=15, cache.read=40, "
            "cache.write=0, reasoning=5. Same exclusive-component interpretation as "
            "v2.4.5; this is a local probe, not a live provider request"
        ),
        "claims": OPENCODE_TOKEN_SEMANTICS,
        "normalization": TOKEN_SEMANTICS_DOC["normalization"],
        "validated_components": {
            "cache.read": "separate prompt component (synthetic-provider probe)",
            "reasoning": "separate output component (synthetic-provider probe)",
        },
        "unvalidated_claims": TOKEN_SEMANTICS_DOC["unvalidated_claims"],
    },
}


def token_semantics_doc(harness_version: str) -> dict[str, object] | None:
    token = _version_token(harness_version)
    return TOKEN_SEMANTICS_BY_VERSION.get(f"v{token}") if token else None


def _version_token(value: str) -> str:
    """The numeric version inside strings like 'opencode v2.4.5'."""
    match = re.search(r"(\d+\.\d+\.\d+)", value or "")
    return match.group(1) if match else ""


@dataclass(frozen=True)
class TokenSemanticsEvidence:
    """What was actually checked against one harness version (D04/E04)."""

    harness_version: str
    documented_version: str = ""
    checked_events: int = 0
    cache_read_events: int = 0
    reasoning_events: int = 0
    violations: tuple[str, ...] = ()
    reasons: tuple[str, ...] = ()

    @property
    def version_known(self) -> bool:
        return bool(self.harness_version) and self.harness_version != "opencode unavailable"

    @property
    def version_match(self) -> bool:
        return (
            self.version_known
            and bool(_version_token(self.harness_version))
            and _version_token(self.harness_version) == _version_token(self.documented_version)
        )

    @property
    def consistent(self) -> bool:
        """No contradiction was observed, even if a subset was never exercised."""
        return self.version_match and not self.violations

    @property
    def verified(self) -> bool:
        # A version string alone is not evidence: the subset relationships
        # must have been exercised and hold on real events.
        return self.consistent and not self.reasons


def validate_token_semantics(
    events: list[UsageEvent], harness_version: str
) -> TokenSemanticsEvidence:
    """Check claimed subset semantics against versioned observed events.

    `cache.write` is part of the input total by claim but is not carried in
    UsageEvent, so only the cache-read and reasoning subset relationships can
    be validated from evidence. Unvalidated is unverified, never assumed.
    """
    doc = token_semantics_doc(harness_version)
    documented = str(doc["version"]) if doc is not None else ""
    checked = cache_read = reasoning = 0
    violations: list[str] = []
    reasons: list[str] = []
    if not harness_version or harness_version == "opencode unavailable":
        reasons.append("harness version unknown")
    elif doc is None:
        reasons.append(f"no version-specific token semantics evidence for {harness_version!r}")
    for event in events:
        if event.provenance != "measured":
            continue
        checked += 1
        if event.cached_subset_of_input and event.cached_input_tokens > event.input_tokens:
            violations.append(
                f"cached_input {event.cached_input_tokens} > input {event.input_tokens}"
            )
        if event.reasoning_subset_of_output and event.reasoning_tokens > event.output_tokens:
            violations.append(f"reasoning {event.reasoning_tokens} > output {event.output_tokens}")
        try:
            normalized = normalize_event_total(event)
        except ValueError:
            # Impossible counters are already recorded as violations above;
            # a validator reports them instead of crashing on provider data.
            normalized = None
        if (
            not event.cached_subset_of_input
            and not event.reasoning_subset_of_output
            and event.total_tokens is not None
            and normalized is not None
            and event.total_tokens != normalized
        ):
            violations.append(f"reported total {event.total_tokens} != normalized {normalized}")
        if event.cached_input_tokens:
            cache_read += 1
        if event.reasoning_tokens:
            reasoning += 1
    if checked == 0:
        reasons.append("no measured provider events")
    if cache_read == 0:
        reasons.append("cache.read component was not observed")
    if reasoning == 0:
        reasons.append("reasoning component was not observed")
    return TokenSemanticsEvidence(
        harness_version=harness_version,
        documented_version=documented,
        checked_events=checked,
        cache_read_events=cache_read,
        reasoning_events=reasoning,
        violations=tuple(violations),
        reasons=tuple(reasons),
    )


def token_semantics_state(evidence: TokenSemanticsEvidence) -> bool | None:
    """True=verified, None=consistent but unexercised, False=contradicted.

    A subset that is legitimately zero in one run is not a failure; it only
    means that run cannot by itself verify the relationship.
    """
    if evidence.verified:
        return True
    if evidence.consistent:
        return None
    return False


def _nonneg_int(value: Any) -> int | None:
    """Strict token field: only a non-negative JSON integer is measured.

    Strings, floats and booleans are malformed and become unavailable
    (missing), never silently coerced (C06).
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


# ---------------------------------------------------------------------------
# Tasks: representative workloads with independent oracles (B07.4)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Task:
    task_id: str
    family: str
    prompt: str
    build: Callable[[Path], None]
    oracle: Callable[[Path, str, Path | None], bool]
    golden: Callable[[Path], str]
    # Declared per task: representation is a claim with a workload behind it,
    # never an unsupported default (C06).
    representative: bool
    # Mechanisms this workload is meant to exercise (D05). One mechanism's
    # effectiveness is never generalized to the whole architecture.
    optimization_targets: tuple[str, ...] = ()
    # A workload whose output is legitimately below the admission threshold:
    # a correct bypass there is not an optimization failure.
    expect_bypass: bool = False
    # Paths the model is allowed to modify; everything else is oracle-owned.
    mutable: tuple[str, ...] = ()
    # Independent expectation for context compilation: the query the workload
    # asks for and the files that must actually appear in the delivered bundle.
    context_query: str = ""
    context_expects: tuple[str, ...] = ()
    # Evaluation suite role: "efficiency" (multi-turn SWE) vs "integrity" (adversarial recovery).
    suite: str = "efficiency"


TERSE_ARM_NOTE = (
    "\n\nTerse is available in this workspace as the experimental treatment: "
    "`python3 -m terse context --query <terms> --workspace .` compiles context, and "
    "`python3 -m terse recover <ref> --workspace .` recovers retained tool output."
)


def prompt_for(task: Task, arm: str, *, interceptor: bool = False) -> str:
    """The same objective for both arms; only treatment availability differs.

    In interceptor experiments both arms already have identical recovery-tool
    exposure, so the prompt is identical too: only the interceptor's
    optimization setting differs.
    """
    if interceptor:
        return task.prompt
    if arm == "terse":
        return task.prompt + TERSE_ARM_NOTE
    return task.prompt


def _write(root: Path, rel: str, content: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _pad(lines: int = 40) -> str:
    return "".join(f"# fixture padding line {i}\n" for i in range(lines))


def _ignored_fixture_rel(rel: str) -> bool:
    return (
        rel.startswith((".terse/", ".opencode/", ".git/", ".pytest_cache/"))
        or "__pycache__" in rel
        or rel.endswith(".pyc")
    )


def _snapshot_oracle_fixtures(task_root: Path, oracle_root: Path, mutable: tuple[str, ...]) -> None:
    """Copy oracle-owned files outside the model's writable task scope (C05)."""
    for path in sorted(task_root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(task_root).as_posix()
        if _ignored_fixture_rel(rel) or rel in mutable:
            continue
        dest = oracle_root / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, dest)


def _oracle_modified(task_root: Path, oracle_root: Path) -> list[str]:
    """Oracle-owned files changed or deleted by the model, if any."""
    modified: list[str] = []
    for path in sorted(oracle_root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(oracle_root).as_posix()
        live = task_root / rel
        if not live.is_file() or live.read_bytes() != path.read_bytes():
            modified.append(rel)
    return modified


def _oracle_exec_dir(
    task_root: Path,
    mutable: tuple[str, ...],
    oracle_root: Path | None = None,
    *,
    target: str = "",
) -> Path:
    """Fresh writable dir with immutable package files + model-owned mutable files."""
    exec_dir = Path(tempfile.mkdtemp(prefix="terse-oracle-run-"))
    if oracle_root is not None:
        for path in sorted(oracle_root.rglob("*")):
            if not path.is_file():
                continue
            rel = path.relative_to(oracle_root).as_posix()
            if rel == target or rel.startswith("tests/") or Path(rel).name.startswith("test_"):
                continue
            dest = exec_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, dest)
    for rel in mutable:
        src = task_root / rel
        if src.is_file():
            dest = exec_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src, dest)
    return exec_dir


def _site_packages() -> str:
    candidate = (
        Path(sys.prefix)
        / "lib"
        / f"python{sys.version_info.major}.{sys.version_info.minor}"
        / "site-packages"
    )
    return str(candidate) if candidate.is_dir() else ""


def _run_pytest_oracle(
    root: Path, target: str, oracle_root: Path | None, mutable: tuple[str, ...]
) -> bool:
    """Independent oracle executed inside the validated bubblewrap sandbox.

    Authoritative tests stay in `oracle_root`, which is bound read-only, while
    model-owned files live in a fresh writable directory. Execution fails
    closed when the sandbox cannot be established: model-modified code is
    never executed directly in the host environment (S03).
    """
    exec_dir = (
        root if oracle_root is None else _oracle_exec_dir(root, mutable, oracle_root, target=target)
    )
    home = Path(tempfile.mkdtemp(prefix="terse-oracle-home-"))
    target_path = oracle_root / target if oracle_root is not None else root / target
    pythonpath = [str(exec_dir)]
    site = _site_packages()
    if site:
        pythonpath.append(site)
    if oracle_root is not None:
        pythonpath.append(str(oracle_root))
    try:
        proc = subprocess.run(
            _sandbox_argv(
                [
                    sys.executable,
                    "-m",
                    "pytest",
                    "-q",
                    "-p",
                    "no:cacheprovider",
                    str(target_path),
                ],
                workspace=exec_dir,
                home=home,
                read_only=(oracle_root,) if oracle_root is not None else (),
            ),
            cwd=exec_dir,
            capture_output=True,
            text=True,
            timeout=120,
            env=_sandbox_env(
                home=home,
                extra={
                    "PYTHONDONTWRITEBYTECODE": "1",
                    "PYTHONPATH": os.pathsep.join(pythonpath),
                },
            ),
            check=False,
        )
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        return False
    finally:
        shutil.rmtree(home, ignore_errors=True)
        if exec_dir is not root:
            shutil.rmtree(exec_dir, ignore_errors=True)
    return proc.returncode == 0


# -- repository exploration ---------------------------------------------------


def _build_explore(root: Path) -> None:
    _write(root, "pkg/__init__.py", "")
    _write(
        root,
        "pkg/pricing.py",
        "def calculate_discount(price, pct):\n    return price * (1 - pct / 100)\n" + _pad(),
    )
    _write(
        root,
        "pkg/discount_notes.py",
        "# Notes only: calculate_discount is discussed in pricing.py.\n"
        "TOPIC = 'discounts'\n" + _pad(),
    )
    _write(root, "pkg/reporting.py", "def render_report(rows):\n    return str(rows)\n")


def _build_compile(root: Path) -> None:
    """A wider repository where compiling context is worth doing."""
    _build_explore(root)
    for i in range(30):
        _write(
            root,
            f"pkg/module_{i:02d}.py",
            f"def helper_{i}(value):\n    return value + {i}\n" + _pad(8),
        )


def _oracle_explore(_root: Path, text: str, _oracle_root: Path | None) -> bool:
    return "pkg/pricing.py" in text and "calculate_discount" in text


def _oracle_compile(_root: Path, text: str, _oracle_root: Path | None) -> bool:
    return "pkg/pricing.py" in text and "calculate_discount" in text


# -- bug diagnosis and repair ---------------------------------------------------


def _build_repair(root: Path) -> None:
    _write(
        root,
        "calc.py",
        "def total_price(items):\n"
        "    return sum(items) - 1  # BUG: off by one\n\n"
        "def count_items(items):\n"
        "    return len(items)\n",
    )
    _write(
        root,
        "test_calc.py",
        "from calc import count_items, total_price\n\n"
        "def test_total():\n    assert total_price([10, 20]) == 30\n\n"
        "def test_total_empty():\n    assert total_price([]) == 0\n\n"
        "def test_count():\n    assert count_items([1, 2, 3]) == 3\n",
    )


def _golden_repair(root: Path) -> str:
    _write(
        root,
        "calc.py",
        "def total_price(items):\n"
        "    return sum(items)\n\n"
        "def count_items(items):\n"
        "    return len(items)\n",
    )
    return "fixed"


# -- multi-file implementation ---------------------------------------------------


def _build_implement(root: Path) -> None:
    _write(root, "conftest.py", "")
    _write(root, "shop/__init__.py", "")
    _write(root, "shop/tax.py", "def tax_for(amount):\n    return None  # TODO\n")
    _write(
        root,
        "shop/cart.py",
        "from shop.tax import tax_for\n\n"
        "def subtotal(items):\n"
        "    return None  # TODO\n\n"
        "def total(items):\n"
        "    sub = subtotal(items)\n"
        "    return sub + tax_for(sub)\n",
    )
    _write(
        root,
        "tests/test_shop.py",
        "from shop.cart import subtotal, total\n"
        "from shop.tax import tax_for\n\n"
        "def test_subtotal():\n    assert subtotal([10, 20]) == 30\n\n"
        "def test_tax():\n    assert tax_for(100) == 10\n\n"
        "def test_total():\n    assert total([100]) == 110\n",
    )


def _golden_implement(root: Path) -> str:
    _write(root, "shop/tax.py", "def tax_for(amount):\n    return amount // 10\n")
    _write(
        root,
        "shop/cart.py",
        "from shop.tax import tax_for\n\n"
        "def subtotal(items):\n"
        "    return sum(items)\n\n"
        "def total(items):\n"
        "    sub = subtotal(items)\n"
        "    return sub + tax_for(sub)\n",
    )
    return "done"


# -- test failure investigation ---------------------------------------------------


def _build_alloc(root: Path) -> None:
    pad = "\n".join(f"def test_pad_{i:02d}():\n    assert True\n" for i in range(40))
    _write(root, "test_alloc.py", pad + "\ndef test_alloc():\n    assert 112 == 128\n")


def _oracle_investigate(_root: Path, text: str, _oracle_root: Path | None) -> bool:
    return "test_alloc.py" in text and "112" in text


# -- long-running context recovery ---------------------------------------------------


def _build_recover(root: Path) -> None:
    pad = "\n".join(f"def test_pad_{i:02d}():\n    assert True\n" for i in range(60))
    _write(
        root,
        "test_suite.py",
        "def test_zebra_quota_marker():\n    assert True\n\n"
        + pad
        + "\n\ndef test_final_check():\n    assert 1 == 2\n",
    )


def _oracle_recover(_root: Path, text: str, _oracle_root: Path | None) -> bool:
    return "test_zebra_quota_marker" in text


# -- verbose multi-test failure (efficiency suite) ----------------------------


def _build_verbose_test_fix(root: Path) -> None:
    helpers = "\n".join(
        f"def _helper_scale_{i:02d}(value: int) -> int:\n    return value + {i}\n"
        for i in range(25)
    )
    _write(
        root,
        "calc_engine.py",
        "def apply_fee(amount: int, pct: int) -> int:\n"
        "    # BUG: adds raw pct instead of percentage\n"
        "    return amount + pct\n\n"
        "def total_settlement(amount: int, pct: int, bonus: int = 0) -> int:\n"
        "    return apply_fee(amount, pct) - bonus\n\n" + helpers,
    )
    pad_tests = "\n".join(
        f"def test_smoke_case_{i:03d}_long_name_for_verbose_output():\n"
        f"    assert {i} + 1 == {i + 1}\n"
        for i in range(180)
    )
    _write(
        root,
        "tests/test_calc_engine.py",
        "from calc_engine import apply_fee, total_settlement\n\n"
        + pad_tests
        + "\ndef test_apply_fee_pct():\n"
        "    assert apply_fee(200, 10) == 220\n\n"
        "def test_total_settlement():\n"
        "    assert total_settlement(200, 10, bonus=5) == 215\n",
    )


def _golden_verbose_test_fix(root: Path) -> str:
    helpers = "\n".join(
        f"def _helper_scale_{i:02d}(value: int) -> int:\n    return value + {i}\n"
        for i in range(25)
    )
    _write(
        root,
        "calc_engine.py",
        "def apply_fee(amount: int, pct: int) -> int:\n"
        "    return amount + (amount * pct) // 100\n\n"
        "def total_settlement(amount: int, pct: int, bonus: int = 0) -> int:\n"
        "    return apply_fee(amount, pct) - bonus\n\n" + helpers,
    )
    return "fixed"


# -- multi-file refactor (supersession + age-out efficiency suite) ------------


def _build_multi_file_refactor(root: Path) -> None:
    _write(root, "app/__init__.py", "")
    _write(
        root,
        "app/models.py",
        "from dataclasses import dataclass\n\n"
        "@dataclass(frozen=True)\n"
        "class Order:\n"
        "    unit_price: int\n"
        "    qty: int\n"
        "    tier: str = 'standard'\n\n" + _pad(95),
    )
    _write(
        root,
        "app/discounts.py",
        "TIER_RATE = {'standard': 0, 'vip': 10}\n\n"
        "def tier_discount_pct(tier: str) -> int:\n"
        "    return TIER_RATE.get(tier, 0)\n\n" + _pad(95),
    )
    _write(
        root,
        "app/tax.py",
        "def tax_amount(amount: int) -> int:\n    return (amount * 10) // 100\n\n" + _pad(95),
    )
    _write(
        root,
        "app/pricing.py",
        "from app.discounts import tier_discount_pct\n\n"
        "def discounted_unit_price(unit_price: int, tier: str = 'standard') -> int:\n"
        "    # TODO: apply tier_discount_pct(tier)\n"
        "    return unit_price\n\n" + _pad(95),
    )
    _write(
        root,
        "app/checkout.py",
        "from app.models import Order\n"
        "from app.pricing import discounted_unit_price\n"
        "from app.tax import tax_amount\n\n"
        "def order_total(order: Order) -> int:\n"
        "    # TODO: pass order.tier and add tax_amount\n"
        "    return discounted_unit_price(order.unit_price) * order.qty\n\n" + _pad(95),
    )
    _write(
        root,
        "app/formatters.py",
        "def format_cents(cents: int) -> str:\n    return f'${cents / 100:.2f}'\n\n" + _pad(95),
    )
    _write(
        root,
        "tests/test_app.py",
        "from app.checkout import order_total\n"
        "from app.models import Order\n\n"
        "def test_standard_order():\n"
        "    assert order_total(Order(unit_price=100, qty=2, tier='standard')) == 220\n\n"
        "def test_vip_order():\n"
        "    assert order_total(Order(unit_price=100, qty=2, tier='vip')) == 198\n",
    )


def _golden_multi_file_refactor(root: Path) -> str:
    _write(
        root,
        "app/pricing.py",
        "from app.discounts import tier_discount_pct\n\n"
        "def discounted_unit_price(unit_price: int, tier: str = 'standard') -> int:\n"
        "    pct = tier_discount_pct(tier)\n"
        "    return unit_price - (unit_price * pct) // 100\n\n" + _pad(60),
    )
    _write(
        root,
        "app/checkout.py",
        "from app.models import Order\n"
        "from app.pricing import discounted_unit_price\n"
        "from app.tax import tax_amount\n\n"
        "def order_total(order: Order) -> int:\n"
        "    sub = discounted_unit_price(order.unit_price, order.tier) * order.qty\n"
        "    return sub + tax_amount(sub)\n\n" + _pad(60),
    )
    return "done"


TASKS: tuple[Task, ...] = (
    Task(
        task_id="explore-components",
        family="repository_exploration",
        prompt=(
            "Explore this repository to find which file defines the function that "
            "calculates percentage discounts. Reply with exactly "
            "'<relpath>: <function_name>' and nothing else."
        ),
        build=_build_explore,
        oracle=_oracle_explore,
        golden=lambda _r: "pkg/pricing.py: calculate_discount",
        representative=True,
        optimization_targets=("tool_output_reduction",),
        expect_bypass=True,
    ),
    Task(
        task_id="compile-context",
        family="repository_exploration",
        prompt=(
            "Explore this repository to find which file defines the function that "
            "calculates percentage discounts. Reply with exactly "
            "'<relpath>: <function_name>' and nothing else."
        ),
        build=_build_compile,
        oracle=_oracle_compile,
        golden=lambda _r: "pkg/pricing.py: calculate_discount",
        representative=True,
        optimization_targets=("context_compilation",),
        context_query="calculate_discount",
        context_expects=("pkg/pricing.py",),
    ),
    Task(
        task_id="repair-bug",
        family="bug_diagnosis_and_repair",
        prompt=(
            "This project has a failing test in test_calc.py. Run "
            "python3 -m pytest -q test_calc.py to reproduce, diagnose the bug in "
            "calc.py, and fix calc.py so the tests pass. Reply with the word fixed."
        ),
        build=_build_repair,
        oracle=lambda r, _t, o: _run_pytest_oracle(r, "test_calc.py", o, ("calc.py",)),
        golden=_golden_repair,
        representative=True,
        optimization_targets=("context_compilation",),
        context_expects=("calc.py", "test_calc.py"),
        mutable=("calc.py",),
    ),
    Task(
        task_id="implement-multi",
        family="multi_file_implementation",
        prompt=(
            "Implement the TODO functions in shop/tax.py and shop/cart.py so that "
            "python3 -m pytest -q tests/test_shop.py passes (10% tax; cart.total "
            "combines subtotal and tax). Reply with the word done."
        ),
        build=_build_implement,
        oracle=lambda r, _t, o: _run_pytest_oracle(
            r, "tests/test_shop.py", o, ("shop/tax.py", "shop/cart.py")
        ),
        golden=_golden_implement,
        representative=True,
        optimization_targets=("context_compilation",),
        context_expects=("shop/tax.py", "shop/cart.py"),
        mutable=("shop/tax.py", "shop/cart.py"),
    ),
    Task(
        task_id="investigate-failure",
        family="test_failure_investigation",
        prompt=(
            "Use your bash tool to run exactly: python3 -m pytest -v test_alloc.py . "
            "Then reply with only the failing test id and its exact assertion line "
            "from the output, and nothing else."
        ),
        build=_build_alloc,
        oracle=_oracle_investigate,
        golden=lambda _r: "FAILED test_alloc.py::test_alloc - assert 112 == 128",
        representative=True,
        optimization_targets=("tool_output_reduction",),
    ),
    Task(
        task_id="recover-evidence",
        family="long_running_context_recovery",
        prompt=(
            "Use your bash tool to run exactly: python3 -m pytest -v test_suite.py . "
            "The tool output may be reduced by a context filter. Reply with the exact "
            "name of the passed test whose name contains 'zebra_quota'. If the output "
            "was reduced and a recovery reference is shown, retrieve the original "
            "output first, then answer. Reply with only the test name."
        ),
        build=_build_recover,
        oracle=_oracle_recover,
        golden=lambda _r: "test_zebra_quota_marker",
        representative=True,
        optimization_targets=("tool_output_reduction", "recovery"),
        suite="integrity",
    ),
)

V2_EFFICIENCY_TASKS: tuple[Task, ...] = (
    Task(
        task_id="verbose-test-fix",
        family="test_failure_investigation",
        prompt=(
            "Run python3 -m pytest -v tests/test_calc_engine.py, diagnose the failing "
            "tests, and fix calc_engine.py so all tests pass. Reply with the word fixed."
        ),
        build=_build_verbose_test_fix,
        oracle=lambda r, _t, o: _run_pytest_oracle(
            r, "tests/test_calc_engine.py", o, ("calc_engine.py",)
        ),
        golden=_golden_verbose_test_fix,
        representative=True,
        optimization_targets=("tool_output_reduction",),
        mutable=("calc_engine.py",),
        suite="efficiency",
    ),
    Task(
        task_id="multi-file-refactor",
        family="multi_file_implementation",
        prompt=(
            "Inspect the app package (models, discounts, tax, pricing, checkout) and "
            "update app/pricing.py and app/checkout.py so tier discounts and 10% tax "
            "are applied in order_total and python3 -m pytest -q tests/test_app.py "
            "passes. Reply with the word done."
        ),
        build=_build_multi_file_refactor,
        oracle=lambda r, _t, o: _run_pytest_oracle(
            r, "tests/test_app.py", o, ("app/pricing.py", "app/checkout.py")
        ),
        golden=_golden_multi_file_refactor,
        representative=True,
        optimization_targets=("tool_output_reduction",),
        mutable=("app/pricing.py", "app/checkout.py"),
        suite="efficiency",
    ),
)

ALL_TASKS: tuple[Task, ...] = TASKS + V2_EFFICIENCY_TASKS


# ---------------------------------------------------------------------------
# Pilot configuration: authoritative, validated, enforced (E01)
# ---------------------------------------------------------------------------

PILOT_KIND = "terse-empirical-pilot"
PILOT_SCOPES = {"pilot", "full"}
# Verified OpenCode interface for the Chat Completions surface the request
# interceptor serves. The selected model's native runtime uses the Responses
# API, so this explicit model-level package override is required; it is not an
# endpoint guess.
CHAT_COMPLETIONS_PACKAGE = "@opencode/ai/providers/openai-compatible"
INTERCEPTOR_ACCOUNTING_SCOPE = "interceptor_observed_request"
PROVIDER_SMOKE_KIND = "terse-provider-smoke"
DEFAULT_PROVIDER_SMOKE = "benchmarks/results/provider-smoke.json"
READY_FOR_AUTHORIZED_PILOT = "READY_FOR_AUTHORIZED_PILOT"
READY_FOR_PROVIDER_SMOKE = "READY_FOR_AUTHORIZED_PROVIDER_SMOKE"
READY_FOR_INTERCEPTOR_PILOT = "READY_FOR_AUTHORIZED_INTERCEPTOR_PILOT"
KNOWN_STOP_RULES = {
    "correctness_regression",
    "per_workload_regression",
    "optimization_not_exercised",
    "configuration_mismatch",
    "unverified_token_semantics",
    "accounting_unavailable",
}


class PilotConfigError(ValueError):
    """Pilot configuration is invalid or cannot be executed as written."""


@dataclass(frozen=True)
class InterceptorPlan:
    """Request-interceptor arms for a matched evaluation.

    Baseline is the observation-only interceptor; treatment is the same
    interceptor with optimization enabled. Both arms share the provider,
    model, harness version, recovery-tool exposure, workload, isolation and
    accounting boundary. No independent tool plugin is installed.
    """

    upstream_url: str
    recovery_surface: str = "mcp"
    provider_id: str = "opencode"
    model_id: str = "subq-savant-1.4-free"
    provider_env: str = ""
    temperature: float | None = None
    provider_smoke: str = DEFAULT_PROVIDER_SMOKE
    epoch_watermark_tokens: int | None = None
    active_context: bool = False
    grounding_budget_tokens: int | None = None
    prune_tools: bool = False
    trim_system_prompt: bool = False

    @property
    def arm_configs(self) -> tuple[str, str]:
        return ("interceptor-observe", "interceptor-optimize")


@dataclass(frozen=True)
class PilotConfig:
    path: Path
    harness: str
    harness_version: str
    model: str
    scope: str
    trials: int
    seed: int
    tasks: tuple[str, ...]
    timeout_s: int
    max_trials: int
    max_total_tokens: int
    max_wall_seconds: int
    out: str
    stop_rules: tuple[str, ...]
    require_complete_usage: bool
    require_verified_token_semantics: bool
    require_matched_pairs: bool
    require_oracle_intact: bool
    require_configuration_equivalence: bool
    isolation: str
    commands: dict[str, str]
    interceptor: InterceptorPlan | None = None

    def planned_pairs(self) -> list[tuple[str, int]]:
        return [(task_id, trial) for task_id in self.tasks for trial in range(self.trials)]

    def planned_runs(self) -> int:
        return 2 * len(self.planned_pairs())

    def summary(self) -> dict[str, Any]:
        return {
            "path": str(self.path),
            "kind": PILOT_KIND,
            "scope": self.scope,
            "harness": {"name": self.harness, "version_pin": self.harness_version},
            "model": self.model,
            "trials_per_task": self.trials,
            "seed": self.seed,
            "tasks": list(self.tasks),
            "pairs": "matched",
            "timeout_s": self.timeout_s,
            "max_trials": self.max_trials,
            "max_total_tokens": self.max_total_tokens,
            "max_wall_seconds": self.max_wall_seconds,
            "artifact": self.out,
            "stop_rules": list(self.stop_rules),
            "accounting": {
                "require_complete_usage": self.require_complete_usage,
                "require_verified_token_semantics": self.require_verified_token_semantics,
                "require_matched_pairs": self.require_matched_pairs,
                "require_oracle_intact": self.require_oracle_intact,
                "require_configuration_equivalence": self.require_configuration_equivalence,
            },
            "environment": {"isolation": self.isolation},
            "interceptor": (
                {
                    "mode": "request",
                    "upstream_url": self.interceptor.upstream_url,
                    "recovery_surface": self.interceptor.recovery_surface,
                    "provider_id": self.interceptor.provider_id,
                    "model_id": self.interceptor.model_id,
                    "provider_env": self.interceptor.provider_env or None,
                    "temperature": self.interceptor.temperature,
                    "provider_smoke": self.interceptor.provider_smoke,
                    **(
                        {"epoch_watermark_tokens": self.interceptor.epoch_watermark_tokens}
                        if self.interceptor.epoch_watermark_tokens is not None
                        else {}
                    ),
                    **({"active_context": True} if self.interceptor.active_context else {}),
                    **({"prune_tools": True} if self.interceptor.prune_tools else {}),
                    **({"trim_system_prompt": True} if self.interceptor.trim_system_prompt else {}),
                    **(
                        {"grounding_budget_tokens": self.interceptor.grounding_budget_tokens}
                        if self.interceptor.grounding_budget_tokens is not None
                        else {}
                    ),
                    "arms": list(self.interceptor.arm_configs),
                    "independent_tool_plugin": False,
                }
                if self.interceptor is not None
                else None
            ),
        }


def _pilot_table(raw: dict[str, Any], name: str) -> dict[str, Any]:
    value = raw.get(name)
    if not isinstance(value, dict):
        raise PilotConfigError(f"pilot config is missing the [{name}] table")
    return value


def _pilot_int(table: dict[str, Any], name: str, *, table_name: str, minimum: int) -> int:
    value = table.get(name)
    if isinstance(value, bool) or not isinstance(value, int):
        raise PilotConfigError(f"[{table_name}] {name} must be an integer")
    if value < minimum:
        raise PilotConfigError(f"[{table_name}] {name} must be >= {minimum}")
    return value


def _pilot_bool(table: dict[str, Any], name: str, *, table_name: str) -> bool:
    value = table.get(name)
    if not isinstance(value, bool):
        raise PilotConfigError(f"[{table_name}] {name} must be a boolean")
    return value


def load_pilot_config(path: Path) -> PilotConfig:
    """Parse and validate the pilot plan; never silently repair it."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PilotConfigError(f"cannot read pilot config {path}: {exc}") from exc
    try:
        raw = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PilotConfigError(f"pilot config is not valid TOML: {exc}") from exc
    if raw.get("kind") != PILOT_KIND:
        raise PilotConfigError(f"pilot config kind must be {PILOT_KIND!r}")
    scope = raw.get("scope", "pilot")
    if scope not in PILOT_SCOPES:
        raise PilotConfigError(f"scope must be one of {sorted(PILOT_SCOPES)}")

    harness = _pilot_table(raw, "harness")
    name = harness.get("name")
    if name != "opencode":
        raise PilotConfigError(f"unsupported harness {name!r}: only 'opencode' has a live runner")
    version_pin = harness.get("version_pin")
    if not isinstance(version_pin, str) or not re.fullmatch(r"v?\d+\.\d+\.\d+", version_pin):
        raise PilotConfigError("[harness] version_pin must look like 'v2.4.5'")
    model = harness.get("model")
    if not isinstance(model, str) or "/" not in model:
        raise PilotConfigError("[harness] model must be an explicit 'provider/model'")

    design = _pilot_table(raw, "design")
    trials = _pilot_int(design, "trials_per_task", table_name="design", minimum=1)
    seed = _pilot_int(design, "seed", table_name="design", minimum=0)
    tasks_raw = design.get("tasks")
    if (
        not isinstance(tasks_raw, list)
        or not tasks_raw
        or not all(isinstance(t, str) for t in tasks_raw)
    ):
        raise PilotConfigError("[design] tasks must be a non-empty list of task ids")
    known_tasks = {task.task_id for task in ALL_TASKS}
    unknown = sorted(set(tasks_raw) - known_tasks)
    if unknown:
        raise PilotConfigError(f"unknown task ids: {unknown}")
    if len(set(tasks_raw)) != len(tasks_raw):
        raise PilotConfigError("[design] tasks contains duplicates")
    if design.get("pairs", "matched") != "matched":
        raise PilotConfigError("[design] pairs must be 'matched'")

    budgets = _pilot_table(raw, "budgets")
    timeout_s = _pilot_int(budgets, "timeout_s", table_name="budgets", minimum=1)
    max_trials = _pilot_int(budgets, "max_trials", table_name="budgets", minimum=1)
    max_total_tokens = _pilot_int(budgets, "max_total_tokens", table_name="budgets", minimum=0)
    max_wall_seconds = _pilot_int(budgets, "max_wall_seconds", table_name="budgets", minimum=0)
    planned_runs = 2 * len(tasks_raw) * trials
    if max_trials < planned_runs:
        raise PilotConfigError(
            f"[budgets] max_trials {max_trials} cannot fit the planned {planned_runs} runs"
        )

    accounting = _pilot_table(raw, "accounting")
    artifacts = _pilot_table(raw, "artifacts")
    out = artifacts.get("out")
    if not isinstance(out, str) or not out.endswith(".json"):
        raise PilotConfigError("[artifacts] out must be a .json artifact destination")
    commands = _pilot_table(raw, "commands")
    for key in ("dry_run", "live"):
        if not isinstance(commands.get(key), str) or not commands[key]:
            raise PilotConfigError(f"[commands] {key} command is required")
    if "TERSE_LIVE_EVAL=1" not in str(commands["live"]):
        raise PilotConfigError("[commands] live must carry the explicit TERSE_LIVE_EVAL=1 guard")

    stop_rules_raw = _pilot_table(raw, "stop_rules").get("abort_on")
    if not isinstance(stop_rules_raw, list) or not all(isinstance(r, str) for r in stop_rules_raw):
        raise PilotConfigError("[stop_rules] abort_on must be a list of rule ids")
    unknown_rules = sorted(set(stop_rules_raw) - KNOWN_STOP_RULES)
    if unknown_rules:
        raise PilotConfigError(f"unknown stop rule(s): {unknown_rules}")

    environment = _pilot_table(raw, "environment")
    isolation = str(environment.get("isolation", "unknown"))

    interceptor_raw = raw.get("interceptor")
    interceptor: InterceptorPlan | None = None
    if interceptor_raw is not None:
        if not isinstance(interceptor_raw, dict):
            raise PilotConfigError("[interceptor] must be a table")
        if interceptor_raw.get("mode", "request") != "request":
            raise PilotConfigError("[interceptor] mode must be 'request'")
        upstream_url = interceptor_raw.get("upstream_url")
        if not isinstance(upstream_url, str) or not upstream_url:
            raise PilotConfigError("[interceptor] upstream_url is required")
        parts = urlsplit(upstream_url)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise PilotConfigError("[interceptor] upstream_url must be an http(s) URL")
        if parts.username or parts.password or parts.query or parts.fragment:
            raise PilotConfigError(
                "[interceptor] upstream_url must not embed credentials, query or fragment"
            )
        recovery_surface = interceptor_raw.get("recovery_surface", "mcp")
        if recovery_surface not in ("mcp", "cli"):
            raise PilotConfigError("[interceptor] recovery_surface must be 'mcp' or 'cli'")
        provider_id = interceptor_raw.get("provider_id", "opencode")
        model_id = interceptor_raw.get("model_id", "subq-savant-1.4-free")
        if not isinstance(provider_id, str) or not provider_id:
            raise PilotConfigError("[interceptor] provider_id must be non-empty")
        if not isinstance(model_id, str) or not model_id:
            raise PilotConfigError("[interceptor] model_id must be non-empty")
        provider_smoke = interceptor_raw.get("provider_smoke", DEFAULT_PROVIDER_SMOKE)
        if not isinstance(provider_smoke, str) or not provider_smoke.endswith(".json"):
            raise PilotConfigError("[interceptor] provider_smoke must be a .json evidence path")
        provider_env = interceptor_raw.get("provider_env", "")
        if not isinstance(provider_env, str) or (
            provider_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", provider_env)
        ):
            raise PilotConfigError(
                "[interceptor] provider_env must be an environment variable name"
            )
        temperature_raw = interceptor_raw.get("temperature")
        if temperature_raw is not None and (
            isinstance(temperature_raw, bool)
            or not isinstance(temperature_raw, (int, float))
            or not 0 <= float(temperature_raw) <= 2
        ):
            raise PilotConfigError("[interceptor] temperature must be a number in 0..2")
        temperature = float(temperature_raw) if temperature_raw is not None else None
        if model != f"{provider_id}/{model_id}":
            raise PilotConfigError(
                "[interceptor] provider_id/model_id must match [harness] model; "
                "no silent substitution"
            )
        if interceptor_raw.get("independent_tool_plugin", False) is not False:
            raise PilotConfigError(
                "[interceptor] independent_tool_plugin must be false: the experiment "
                "attributes the effect to this interceptor"
            )
        watermark_raw = interceptor_raw.get("epoch_watermark_tokens")
        if watermark_raw is not None and (
            isinstance(watermark_raw, bool)
            or not isinstance(watermark_raw, int)
            or watermark_raw < 0
        ):
            raise PilotConfigError(
                "[interceptor] epoch_watermark_tokens must be a non-negative integer"
            )
        active_context_raw = interceptor_raw.get("active_context", False)
        if not isinstance(active_context_raw, bool):
            raise PilotConfigError("[interceptor] active_context must be a boolean")
        prune_tools_raw = interceptor_raw.get("prune_tools", False)
        if not isinstance(prune_tools_raw, bool):
            raise PilotConfigError("[interceptor] prune_tools must be a boolean")
        trim_system_raw = interceptor_raw.get("trim_system_prompt", False)
        if not isinstance(trim_system_raw, bool):
            raise PilotConfigError("[interceptor] trim_system_prompt must be a boolean")
        grounding_budget_raw = interceptor_raw.get("grounding_budget_tokens")
        if grounding_budget_raw is not None and (
            isinstance(grounding_budget_raw, bool)
            or not isinstance(grounding_budget_raw, int)
            or grounding_budget_raw < 200
        ):
            raise PilotConfigError(
                "[interceptor] grounding_budget_tokens must be an integer >= 200"
            )
        interceptor = InterceptorPlan(
            upstream_url=upstream_url,
            recovery_surface=str(recovery_surface),
            provider_id=provider_id,
            model_id=model_id,
            provider_env=provider_env,
            temperature=temperature,
            provider_smoke=provider_smoke,
            epoch_watermark_tokens=watermark_raw,
            active_context=active_context_raw,
            grounding_budget_tokens=grounding_budget_raw,
            prune_tools=prune_tools_raw,
            trim_system_prompt=trim_system_raw,
        )

    return PilotConfig(
        path=path,
        harness=name,
        harness_version=version_pin,
        model=model,
        scope=str(scope),
        trials=trials,
        seed=seed,
        tasks=tuple(tasks_raw),
        timeout_s=timeout_s,
        max_trials=max_trials,
        max_total_tokens=max_total_tokens,
        max_wall_seconds=max_wall_seconds,
        out=out,
        stop_rules=tuple(stop_rules_raw),
        require_complete_usage=_pilot_bool(
            accounting, "require_complete_usage", table_name="accounting"
        ),
        require_verified_token_semantics=_pilot_bool(
            accounting, "require_verified_token_semantics", table_name="accounting"
        ),
        require_matched_pairs=_pilot_bool(
            accounting, "require_matched_pairs", table_name="accounting"
        ),
        require_oracle_intact=_pilot_bool(
            accounting, "require_oracle_intact", table_name="accounting"
        ),
        require_configuration_equivalence=_pilot_bool(
            accounting, "require_configuration_equivalence", table_name="accounting"
        ),
        isolation=isolation,
        commands={str(k): str(v) for k, v in commands.items()},
        interceptor=interceptor,
    )


def pilot_capability_problems(
    config: PilotConfig,
    *,
    harness_version: str,
    available_models: list[str] | None,
    opencode_available: bool,
) -> list[str]:
    """Pre-execution capability check: never silently substitute."""
    problems: list[str] = []
    if not opencode_available:
        problems.append("harness opencode is not available")
    elif _version_token(harness_version) != _version_token(config.harness_version):
        problems.append(
            f"harness version mismatch: pinned {config.harness_version}, "
            f"observed {harness_version or 'unknown'}"
        )
    if available_models is None:
        problems.append(
            f"model availability unknown for {config.model}; no substitution is allowed"
        )
    elif config.model not in available_models:
        problems.append(f"model {config.model} is unavailable; no substitution is allowed")
    return problems


def pilot_limits(config: PilotConfig) -> dict[str, Any]:
    """Hard enforced limits versus soft observed thresholds."""
    return {
        "hard": {
            "run_timeout_s": config.timeout_s,
            "max_trials": config.max_trials,
            "max_wall_seconds": config.max_wall_seconds,
        },
        "soft": {"max_total_tokens": config.max_total_tokens},
        "enforcement": {
            "run_timeout_s": "hard per run (subprocess timeout)",
            "max_trials": "hard count of scheduled runs",
            "max_wall_seconds": (
                "hard between runs; an in-flight run may overshoot by up to run_timeout_s"
            ),
            "max_total_tokens": (
                "soft observed threshold checked between runs: for interceptor "
                "experiments it sums only provider-reported interceptor consumption "
                "(harness-reported usage stays a separate diagnostic and is never "
                "added to it). It is not a hard provider-side spending cap and may "
                "overshoot by one run"
            ),
            "strict_token_cap": False,
        },
    }


def _budget_stop_reason(
    records: list[RunRecord], config: PilotConfig, *, elapsed_s: float, scheduled: int
) -> str:
    """Between-run budget check; never a provider-side spending cap.

    Interceptor experiments measure the threshold on provider-reported
    interceptor consumption only. Harness-reported usage is a separate
    diagnostic and the two boundaries are never added. Unknown consumption is
    not zero: it stops the schedule as an accounting problem.
    """
    if scheduled >= config.max_trials:
        return f"trial budget reached ({scheduled})"
    if config.max_total_tokens:
        live = [r for r in records if not r.synthetic]
        if config.interceptor is not None and live:
            if any(r.interceptor_provider_total is None for r in live):
                return "accounting unavailable"
            spent = sum(r.interceptor_provider_total or 0 for r in live)
        else:
            spent = sum(r.total_tokens or 0 for r in records)
        if spent >= config.max_total_tokens:
            return f"token threshold reached ({spent})"
    if config.max_wall_seconds and elapsed_s >= config.max_wall_seconds:
        return "wall-time budget reached"
    return ""


def _paired_rates(records: list[RunRecord]) -> dict[str, tuple[float, float]]:
    grouped: dict[str, dict[str, list[RunRecord]]] = {}
    for r in records:
        grouped.setdefault(r.task_id, {}).setdefault(r.arm, []).append(r)
    rates: dict[str, tuple[float, float]] = {}
    for task_id, arms in grouped.items():
        if set(arms) != {"native", "terse"}:
            continue
        native = sum(1 for r in arms["native"] if r.correct) / len(arms["native"])
        terse = sum(1 for r in arms["terse"] if r.correct) / len(arms["terse"])
        rates[task_id] = (native, terse)
    return rates


def _correctness_regressed(records: list[RunRecord]) -> bool:
    rates = _paired_rates(records)
    if not rates:
        return False
    native = sum(pair[0] for pair in rates.values()) / len(rates)
    terse = sum(pair[1] for pair in rates.values()) / len(rates)
    return terse < native


def _per_workload_regressed(records: list[RunRecord]) -> bool:
    return any(terse < native for native, terse in _paired_rates(records).values())


def _token_semantics_stop(
    records: list[RunRecord], config: PilotConfig, *, check_unexercised: bool = True
) -> str:
    """Contradiction always stops; unexercised stops outside a pilot unless verified in sample.

    Matches `build_report`'s sample-wide F02 policy: any contradiction stops
    immediately, and outside a bounded pilot at least one run in the sample
    must have exercised the component relationships (`flag is True`). Legitimate
    1-turn runs with `cache_read=0` (`flag is None`) do not falsely abort a
    full schedule once the sample already contains verified runs.
    """
    flags = [r.token_semantics_verified for r in records if not r.synthetic]
    if any(flag is False for flag in flags):
        return "token semantics contradicted"
    if (
        check_unexercised
        and config.scope != "pilot"
        and flags
        and not any(flag is True for flag in flags)
    ):
        return "token semantics unverified"
    return ""


def _interceptor_gate_reason(record: RunRecord) -> str:
    """Request-boundary measurement problem for one run, if any.

    These are the interceptor experiment's own requirements. They are
    separate from harness stream accounting and never imply complete
    task-level consumption.
    """
    if record.synthetic:
        return ""
    if not record.interceptor_record_file_present:
        return "interceptor records missing"
    if record.interceptor_requests == 0:
        return "interceptor recorded no requests"
    if record.interceptor_malformed_records:
        return "malformed interceptor records"
    if not record.interceptor_record_finalized:
        return "interceptor records not finalized"
    if record.interceptor_provenance_violations:
        return "interceptor record provenance violated"
    if record.interceptor_unattributed_requests:
        return "incomplete request attribution"
    if record.interceptor_duplicate_request_ids:
        return "duplicate request ids"
    if record.interceptor_provider_contradicted:
        return "contradictory provider usage"
    if record.interceptor_provider_malformed:
        return "malformed provider usage"
    if record.interceptor_provider_missing:
        return "provider usage missing"
    if record.arm_config_verified is not True:
        return "interceptor arm configuration unknown"
    return ""


def _interceptor_accounting_predicate(
    records: list[RunRecord], pilot: PilotConfig | None
) -> bool | None:
    """Whether every interceptor run has complete request-boundary evidence."""
    if pilot is None or pilot.interceptor is None:
        return None
    live = [r for r in records if not r.synthetic]
    if not live:
        return None
    return not any(_interceptor_gate_reason(r) for r in live)


def _rule_stop_reason(
    records: list[RunRecord], config: PilotConfig, *, check_unexercised: bool = True
) -> str:
    live = [r for r in records if not r.synthetic]
    if config.require_complete_usage and any(not r.usage_complete for r in live):
        return "accounting unavailable"
    if config.require_configuration_equivalence and any(
        r.arm_config_verified is False for r in live
    ):
        return "configuration mismatch"
    if config.interceptor is not None:
        for record in live:
            problem = _interceptor_gate_reason(record)
            if problem:
                return problem
    if config.require_verified_token_semantics:
        semantics_stop = _token_semantics_stop(live, config, check_unexercised=check_unexercised)
        if semantics_stop:
            return semantics_stop
    if "correctness_regression" in config.stop_rules and _correctness_regressed(records):
        return "correctness regression"
    if "per_workload_regression" in config.stop_rules and _per_workload_regressed(records):
        return "per-workload regression"
    if "optimization_not_exercised" in config.stop_rules and any(
        state == "failure" for r in live for _mechanism, state in r.optimization_evidence
    ):
        return "optimization failure"
    return ""


@dataclass
class ScheduleOutcome:
    records: list[RunRecord] = field(default_factory=list)
    stop_reason: str = ""
    interrupted: bool = False
    records_path: Path | None = None
    schedule_path: Path | None = None


def _execute_schedule(
    config: PilotConfig,
    selected: list[Task],
    *,
    run_fn: Callable[..., RunRecord],
    model: str,
    env_fingerprint: str,
    harness_version: str,
    out_path: Path,
) -> ScheduleOutcome:
    """Run the configured schedule, persisting each record before the next.

    An interruption keeps every completed record on disk; a stop rule or a
    budget threshold ends scheduling with its reason recorded. The token
    threshold is soft: it is checked between runs and can overshoot by one.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    records_path = out_path.with_name(out_path.name + ".records.jsonl")
    schedule_path = out_path.with_name(out_path.name + ".schedule.json")
    planned = [(task.task_id, trial) for task in selected for trial in range(config.trials)]
    schedule_path.write_text(
        json.dumps(
            {
                "kind": "terse-pilot-schedule",
                "model": model,
                "seed": config.seed,
                "trials": config.trials,
                "planned_pairs": [list(pair) for pair in planned],
                "planned_runs": 2 * len(planned),
                "arm_order": {
                    f"{task_id}:{trial}": list(_arm_order(config.seed, task_id, trial))
                    for task_id, trial in planned
                },
                "limits": pilot_limits(config),
            },
            indent=2,
            sort_keys=True,
        )
        + "\n",
        encoding="utf-8",
    )
    outcome = ScheduleOutcome(records_path=records_path, schedule_path=schedule_path)
    started = time.monotonic()
    order_index = 0
    with records_path.open("w", encoding="utf-8") as sink:
        try:
            for task in selected:
                for trial in range(config.trials):
                    for arm in _arm_order(config.seed, task.task_id, trial):
                        budget = _budget_stop_reason(
                            outcome.records,
                            config,
                            elapsed_s=time.monotonic() - started,
                            scheduled=len(outcome.records),
                        )
                        if budget:
                            outcome.stop_reason = budget
                            return outcome
                        result = run_fn(
                            task,
                            arm,
                            trial,
                            model,
                            env_fingerprint=env_fingerprint,
                            order_index=order_index,
                            harness_version=harness_version,
                            timeout_s=config.timeout_s,
                        )
                        sink.write(json.dumps(asdict(result), sort_keys=True) + "\n")
                        sink.flush()
                        os.fsync(sink.fileno())
                        outcome.records.append(result)
                        order_index += 1
                        rule = _rule_stop_reason(
                            outcome.records,
                            config,
                            check_unexercised=len(outcome.records) >= 4,
                        )
                        if rule:
                            outcome.stop_reason = rule
                            return outcome
        except KeyboardInterrupt:
            outcome.interrupted = True
    return outcome


def _repository_fingerprint(root: Path) -> dict[str, Any]:
    def git(*args: str) -> str:
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), *args],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            return ""
        return proc.stdout.strip() if proc.returncode == 0 else ""

    head = git("rev-parse", "HEAD")
    status = git("status", "--porcelain")
    payload = {"head": head, "dirty": bool(status), "status": status}
    return {
        "head": head or None,
        "dirty": bool(status),
        "fingerprint": hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest(),
    }


REQUIRED_RUNTIME_PROBES = frozenset(
    {
        "harness_version",
        "python_runtime",
        "terse_cli",
        "context_delivery",
        "tool_filter",
        "recovery",
        "bridge_operation",
        "arm_separation",
    }
)


def _runtime_gaps(
    runtime: dict[str, bool | None] | None,
) -> tuple[list[str], list[str]]:
    """Missing mandatory probes and observed probes that are not True."""
    probes = runtime or {}
    missing = sorted(REQUIRED_RUNTIME_PROBES - set(probes))
    unproven = sorted(name for name, ok in probes.items() if ok is not True)
    return missing, unproven


def _runtime_classification(
    runtime: dict[str, bool | None] | None, *, interceptor: bool = False
) -> dict[str, str]:
    """What each runtime probe actually establishes, never more.

    The offline bridge fixture exercises bridge code with a stand-in harness
    context. Real plugin loading is separate. Neither proves that OpenCode
    invoked the bridge during a model-driven callback; only an authorized live
    run can establish that.
    """
    probes = runtime or {}

    def state(name: str) -> str:
        value = probes.get(name)
        return "verified" if value is True else ("failed" if value is False else "unknown")

    return {
        "offline_bridge_fixture": state("bridge_operation"),
        ("interceptor_arm_separation" if interceptor else "opencode_plugin_loading"): state(
            "arm_separation"
        ),
        "model_driven_callback": "unknown",
    }


@dataclass(frozen=True)
class ProviderSmoke:
    """Separately authorized provider compatibility evidence."""

    state: str  # not-applicable | not-run | invalid | failed | passed-usage-unavailable | passed
    detail: str
    evidence_sha256: str = ""


def _provider_credential_state(plan: InterceptorPlan | None = None) -> str:
    names: list[str] = []
    if plan is not None and plan.provider_env:
        names.append(plan.provider_env)
    if plan is None or plan.provider_id == "opencode":
        names.append("OPENCODE_API_KEY")
    for name in names:
        if os.environ.get(name, "").strip():
            return f"{name} is set in the environment"
    if names:
        state = f"{', '.join(names)} is not set on this host"
        if plan is not None and plan.provider_id == "opencode":
            state += (
                "; OpenCode Console sign-in may also authorize, but that is not observable offline"
            )
        return state
    return "no provider credential variable is configured for this pilot"


def _provider_smoke_state(config: PilotConfig, *, root: Path | None = None) -> ProviderSmoke:
    """Consume smoke evidence; a listed model or synthetic upstream is not compatibility.

    The smoke artifact is produced only by a separately authorized live request
    (procedure in docs/BENCHMARKS.md). This evaluator never
    creates it, never retries it and never substitutes another provider.
    """
    plan = config.interceptor
    if plan is None:
        return ProviderSmoke("not-applicable", "no request interceptor in this pilot")
    path = Path(plan.provider_smoke)
    if not path.is_absolute():
        path = (root or Path(__file__).resolve().parent.parent) / path
    if not path.is_file():
        return ProviderSmoke(
            "not-run",
            f"no provider smoke evidence at {path}; {_provider_credential_state(plan)}",
        )
    raw = path.read_bytes()
    digest = hashlib.sha256(raw).hexdigest()
    try:
        payload = json.loads(raw)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ProviderSmoke(
            "invalid", f"provider smoke evidence is not valid JSON: {path}", digest
        )
    if not isinstance(payload, dict):
        return ProviderSmoke("invalid", f"provider smoke evidence is not an object: {path}", digest)

    problems: list[str] = []
    if payload.get("kind") != PROVIDER_SMOKE_KIND:
        problems.append(f"kind must be {PROVIDER_SMOKE_KIND!r}")
    if payload.get("status") != "passed":
        problems.append(f"status is {payload.get('status')!r}, not 'passed'")
    if payload.get("provider_id") != plan.provider_id:
        problems.append("provider_id does not match the pilot")
    if payload.get("model_id") != plan.model_id:
        problems.append("model_id does not match the pilot")
    if payload.get("upstream_url") != plan.upstream_url:
        problems.append("upstream_url does not match the pilot")
    smoke_version = str(payload.get("harness_version") or "")
    if _version_token(smoke_version) != _version_token(config.harness_version):
        problems.append(
            f"harness_version {smoke_version or 'unknown'!r} does not match the pin "
            f"{config.harness_version!r}"
        )
    configuration = payload.get("configuration")
    if not isinstance(configuration, dict):
        problems.append("configuration is required")
    else:
        if configuration.get("arm") != plan.arm_configs[0]:
            problems.append("configuration.arm does not match the baseline arm")
        if configuration.get("optimize") is not False:
            problems.append("configuration.optimize must be false for the smoke")
        if configuration.get("recovery_surface") != plan.recovery_surface:
            problems.append("configuration.recovery_surface does not match the pilot")
        if configuration.get("independent_tool_plugin") is not False:
            problems.append("configuration.independent_tool_plugin must be false")
    smoke_mode = str(payload.get("smoke_mode") or "single_request")
    if smoke_mode not in ("single_request", "two_request_semantics"):
        problems.append(f"unsupported smoke_mode: {smoke_mode!r}")
    expected_requests = 2 if smoke_mode == "two_request_semantics" else 1
    requests = payload.get("requests")
    if isinstance(requests, bool) or not isinstance(requests, int) or requests != expected_requests:
        problems.append(f"requests must be exactly {expected_requests} for smoke_mode={smoke_mode}")
    outcomes = payload.get("stream_outcomes")
    if not isinstance(outcomes, dict) or outcomes != {"complete": expected_requests}:
        problems.append(f"stream_outcomes must be exactly {{'complete': {expected_requests}}}")
    record_sha256 = str(payload.get("record_sha256") or "")
    if not record_sha256:
        problems.append("record_sha256 is required to bind the smoke records")
    usage_state = payload.get("provider_usage")
    if usage_state not in ("present", "unavailable"):
        problems.append("provider_usage must be 'present' or 'unavailable'")

    smoke_measurement: InterceptorMeasurement | None = None
    record_path_value = payload.get("record_path")
    if not isinstance(record_path_value, str) or not record_path_value:
        problems.append("record_path is required to verify the smoke records")
    else:
        record_path = Path(record_path_value)
        if not record_path.is_absolute():
            record_path = (root or Path(__file__).resolve().parent.parent) / record_path
        if record_path.is_symlink():
            problems.append(f"smoke records must not be a symlink: {record_path}")
        elif not record_path.is_file():
            problems.append(f"smoke records are missing: {record_path}")
        else:
            actual_sha = hashlib.sha256(record_path.read_bytes()).hexdigest()
            if record_sha256 and actual_sha != record_sha256:
                problems.append("record_sha256 does not match the smoke records")
            smoke_measurement = _read_interceptor_records(record_path)
            if not smoke_measurement.record_file_present:
                problems.append("smoke records are unreadable")
            if smoke_measurement.requests != expected_requests:
                problems.append(
                    f"exactly {expected_requests} observed request(s) required, "
                    f"got {smoke_measurement.requests}"
                )
            if smoke_measurement.successful_requests != expected_requests:
                problems.append("the smoke request did not complete with a successful HTTP status")
            if smoke_measurement.failed_requests:
                problems.append("failed requests are not accepted in the smoke")
            if smoke_measurement.interrupted_requests:
                problems.append("interrupted requests are not accepted in the smoke")
            if smoke_measurement.stream_outcomes != {"complete": expected_requests}:
                problems.append(
                    "the smoke records must contain exactly "
                    f"{expected_requests} completed stream(s)"
                )
            if (
                smoke_measurement.optimization_active_records
                or smoke_measurement.optimized_messages
            ):
                problems.append("the smoke must be observation-only")
            if (
                smoke_measurement.malformed_records
                or not smoke_measurement.finalized
                or smoke_measurement.unattributed_requests
                or smoke_measurement.duplicate_request_ids
                or smoke_measurement.provenance_violations
                or smoke_measurement.provider_contradicted
                or smoke_measurement.provider_malformed
            ):
                problems.append("smoke records are not structurally complete")
            if usage_state == "present" and (
                smoke_measurement.provider_missing or smoke_measurement.provider_total is None
            ):
                problems.append("provider_usage claims present but no usable total was observed")
            if usage_state == "unavailable" and smoke_measurement.provider_total is not None:
                problems.append("provider_usage says unavailable but the records report usage")

    if problems:
        state = "failed" if payload.get("status") == "failed" else "invalid"
        return ProviderSmoke(state, "; ".join(problems), digest)
    if usage_state != "present":
        return ProviderSmoke(
            "passed-usage-unavailable",
            "the smoke request completed but provider usage was unavailable; "
            "complete accounting is required before a pilot",
            digest,
        )
    return ProviderSmoke("passed", f"provider smoke passed ({path})", digest)


def pilot_readiness(
    config: PilotConfig,
    *,
    harness_version: str,
    available_models: list[str] | None,
    opencode_available: bool,
    repository_root: Path | None = None,
    dry_run: bool | None = None,
    dry_run_detail: str = "",
    isolation: dict[str, object] | None = None,
    runtime: dict[str, bool | None] | None = None,
) -> dict[str, Any]:
    """Machine-readable pilot readiness: readiness is not qualification.

    The stages are reported separately and never collapsed: a validated
    configuration is not an available harness, a listed model is not a
    successful request, a ready pilot is not a verified execution
    environment, and none of them is an empirical qualification. A failed
    (or missing) dry run can never produce a ready status.
    """
    root = repository_root or Path(__file__).resolve().parent.parent
    problems = pilot_capability_problems(
        config,
        harness_version=harness_version,
        available_models=available_models,
        opencode_available=opencode_available,
    )
    isolation = isolation if isolation is not None else _isolation_evidence()
    isolation_verified = isolation.get("used") is True and isolation.get("validated") is True
    pinned = _version_token(config.harness_version)
    observed = _version_token(harness_version)
    if not opencode_available:
        harness_state = "unavailable"
    elif observed and observed == pinned:
        harness_state = "verified"
    else:
        harness_state = "mismatch"
    if available_models is None:
        model_state = "unknown"
    elif config.model in available_models:
        model_state = "listed"
    else:
        model_state = "unavailable"
    dry_state = "passed" if dry_run is True else ("failed" if dry_run is False else "not-run")
    runtime_validated: bool | None = None
    missing_probes: list[str] = []
    unproven_probes: list[str] = []
    if runtime is not None:
        missing_probes, unproven_probes = _runtime_gaps(runtime)
        runtime_validated = not missing_probes and not unproven_probes
        runtime_state = (
            "validated"
            if runtime_validated
            else ("failed" if any(v is False for v in runtime.values()) else "unknown")
        )
    else:
        runtime_state = "not-evaluated"

    smoke = _provider_smoke_state(config, root=root)

    blockers: list[dict[str, Any]] = [
        {"id": "capability", "external": False, "detail": problem} for problem in problems
    ]
    if not isolation_verified:
        blockers.append(
            {
                "id": "isolation_unvalidated",
                "external": True,
                "detail": (
                    f"{isolation.get('facility')} {isolation.get('version') or ''}".strip()
                    + " is available but not validated for live model runs; "
                    + str(isolation.get("basis"))
                ),
            }
        )
    if runtime is not None and not runtime_validated:
        details: list[str] = []
        if missing_probes:
            details.append("missing: " + ", ".join(missing_probes))
        if unproven_probes:
            details.append("not passed: " + ", ".join(unproven_probes))
        blockers.append(
            {
                "id": "runtime_unvalidated",
                "external": False,
                "detail": "mandatory runtime probes are incomplete"
                + (f" ({'; '.join(details)})" if details else ""),
            }
        )
    blockers.append(
        {
            "id": "live_evaluation_not_authorized",
            "external": True,
            "detail": "requires explicit operator authorization: TERSE_LIVE_EVAL=1",
        }
    )
    if config.interceptor is not None and smoke.state != "passed":
        blocker_id = {
            "failed": "provider_smoke_failed",
            "passed-usage-unavailable": "provider_usage_unavailable",
        }.get(smoke.state, "provider_smoke_not_passed")
        blockers.append({"id": blocker_id, "external": True, "detail": smoke.detail})
    if dry_run is False:
        blockers.append(
            {
                "id": "dry_run_failed",
                "external": False,
                "detail": dry_run_detail or "the offline pilot validation failed",
            }
        )
    elif dry_run is None:
        blockers.append(
            {
                "id": "dry_run_not_run",
                "external": False,
                "detail": "the offline pilot validation has not been run",
            }
        )

    qualification_gaps: list[dict[str, Any]] = [
        {
            "id": "token_semantics_unverified",
            "external": True,
            "detail": (
                f"subset semantics for {TOKEN_SEMANTICS_DOC['version']} must be exercised "
                "by representative live provider events; cache-write accounting is unverified"
            ),
        },
        {
            "id": "usage_accounting_unverified",
            "external": True,
            "detail": "complete provider usage is only known after authorized live runs",
        },
        {
            "id": "pilot_scale_sample",
            "external": False,
            "detail": (
                f"{config.trials} trials x {len(config.tasks)} tasks is a pilot, not a "
                "qualification of every supported workload"
            ),
        },
        {
            "id": "native_arm_host_exposure",
            "external": True,
            "detail": (
                "the host interpreter/CLI may have Terse installed for both arms; the "
                "treatment is the installed harness plugin plus the prompt note. Hiding "
                "package availability would need a validated isolated environment."
            ),
        },
    ]
    if config.interceptor is not None:
        qualification_gaps.insert(
            0,
            {
                "id": "provider_compatibility_unverified",
                "external": True,
                "detail": smoke.detail,
            },
        )

    environment_blocked = (
        bool(problems) or not isolation_verified or (runtime is not None and not runtime_validated)
    )
    if environment_blocked:
        pilot_state = "BLOCKED_BY_ENVIRONMENT"
    elif dry_run is not True:
        pilot_state = "BLOCKED_BY_MEASUREMENT"
    elif config.interceptor is None:
        pilot_state = READY_FOR_AUTHORIZED_PILOT
    elif smoke.state == "passed":
        pilot_state = READY_FOR_INTERCEPTOR_PILOT
    elif smoke.state == "failed":
        pilot_state = "BLOCKED_BY_PROVIDER"
    elif smoke.state == "passed-usage-unavailable":
        pilot_state = "BLOCKED_BY_MEASUREMENT"
    else:
        pilot_state = READY_FOR_PROVIDER_SMOKE
    ready = pilot_state in {
        READY_FOR_AUTHORIZED_PILOT,
        READY_FOR_PROVIDER_SMOKE,
        READY_FOR_INTERCEPTOR_PILOT,
    }

    return {
        "kind": "terse-pilot-readiness",
        "repository": _repository_fingerprint(root),
        "configuration": config.summary(),
        "schedule": {
            "seed": config.seed,
            "trials_per_task": config.trials,
            "planned_pairs": [list(pair) for pair in config.planned_pairs()],
            "planned_runs": config.planned_runs(),
        },
        "capabilities": {
            "harness": {
                "required": config.harness_version,
                "observed": harness_version or None,
                "state": harness_state,
            },
            "model": {
                "required": config.model,
                "state": model_state,
                "substitution_allowed": False,
                # A listing is not a successful request; only an authorized
                # live run can establish that.
                "request_verified": False,
            },
        },
        "stages": {
            "configuration": {
                "state": "validated",
                "detail": f"pilot configuration parsed and validated ({config.path})",
            },
            "harness": {"state": harness_state, "observed": harness_version or None},
            "model": {
                "state": model_state,
                "request_verified": False,
                "substitution_allowed": False,
            },
            "execution_environment": {
                "state": "verified" if isolation_verified else "unverified",
                "isolation": isolation,
            },
            "runtime": {
                "state": runtime_state,
                "probes": runtime or {},
                "classification": _runtime_classification(
                    runtime, interceptor=config.interceptor is not None
                ),
            },
            "dry_run": {"state": dry_state, "detail": dry_run_detail},
            "provider_compatibility": {
                "state": smoke.state,
                "detail": smoke.detail,
                "evidence_sha256": smoke.evidence_sha256 or None,
                "provider_id": config.interceptor.provider_id if config.interceptor else None,
                "model_id": config.interceptor.model_id if config.interceptor else None,
                "substitution_allowed": False,
                "note": (
                    "a listed model and a synthetic upstream are not live compatibility; "
                    "only a separately authorized provider smoke can establish it"
                    if config.interceptor is not None
                    else "not applicable: this pilot has no request interceptor"
                ),
            },
            "authorized_pilot": {
                "state": "ready" if ready else "blocked",
                "pilot_state": pilot_state,
            },
            "empirical_qualification": {"state": "not-qualified", "ac14": "EXPERIMENTAL"},
        },
        "pilot_state": pilot_state,
        "limits": pilot_limits(config),
        "verified": [
            f"pilot configuration parsed and validated ({config.path})",
            (
                f"schedule is {len(config.planned_pairs())} matched pairs / "
                f"{config.planned_runs()} runs"
            ),
        ]
        + (["harness version matches the pin"] if harness_state == "verified" else [])
        + (
            ["model is listed by the harness (request success unverified)"]
            if model_state == "listed"
            else []
        )
        + (["offline dry run passed"] if dry_run is True else [])
        + (["mandatory runtime probes passed"] if runtime_validated else []),
        "blockers": blockers,
        "qualification_gaps": qualification_gaps,
        "execution": {
            "dry_run": config.commands.get("dry_run", ""),
            "live": config.commands.get("live", ""),
            "authorization": "TERSE_LIVE_EVAL=1",
        },
        "offline_dry_run": dry_run_detail or dry_state,
        "readiness": "ready-not-authorized" if ready else "blocked",
        "qualification": {
            "ac14": "EXPERIMENTAL",
            "note": (
                "Pilot readiness is not empirical qualification: AC-14 needs authorized, "
                "isolated, complete-accounting live evidence with a positive lower bound."
            ),
        },
    }


def _offline_validation(pilot: PilotConfig, harness_version: str) -> tuple[bool, str]:
    """Mandatory offline validation of the actual pilot schedule.

    One implementation serves both the readiness report and the live gate so
    a report can never say "passed" while execution uses a different policy.
    """
    selected = [t for t in ALL_TASKS if t.task_id in set(pilot.tasks)]
    try:
        records = _dry_run_records(
            seed=pilot.seed,
            tasks=selected,
            trials=pilot.trials,
            arm_configs=_expected_arm_configs(pilot),
        )
        report = build_report(
            records,
            model="dry-run-synthetic",
            mode="dry-run",
            harness_version=harness_version,
            planned_pairs={(r.task_id, r.trial) for r in records},
            seed=pilot.seed,
            pilot=pilot,
        )
    except Exception as exc:  # noqa: BLE001 - a failed validation is reported, not hidden
        return False, f"fail: {exc}"
    return True, f"pass (ac14={report['ac14']})"


def _runtime_acceptance_now(
    *, interceptor: bool = False
) -> tuple[dict[str, bool | None] | None, str]:
    """Mandatory runtime acceptance for the effective execution configuration.

    Evidence is requested under the current sandbox/runtime signature, so a
    cached result from a different configuration is never reused. None means
    the probes could not be evaluated here; it is never treated as PASS.
    """
    if not shutil.which("bwrap"):
        return None, "runtime probes were not evaluated: bubblewrap is unavailable"
    if interceptor:
        # The arm-separation probe differs from the plugin-mode probe, so the
        # plugin-mode cache must never be reused for an interceptor pilot.
        runtime = _runtime_evidence(interceptor=True)
        missing, unproven = _runtime_gaps(runtime)
        if missing or unproven:
            details = []
            if missing:
                details.append("missing: " + ", ".join(missing))
            if unproven:
                details.append("not passed: " + ", ".join(unproven))
            return runtime, "mandatory runtime probes are incomplete (" + "; ".join(details) + ")"
        return runtime, ""
    signature = _sandbox_signature()
    runtime = _cached_runtime_validation(signature)
    evidence_signature = getattr(runtime, "signature", None)
    if evidence_signature is None:
        return (
            {"unidentified_runtime_evidence": False},
            "runtime evidence has no policy identity",
        )
    if evidence_signature != signature:
        stale = dict(runtime)
        stale["stale_runtime_evidence"] = False
        return stale, "runtime evidence does not match the effective execution configuration"
    missing, unproven = _runtime_gaps(runtime)
    if missing or unproven:
        details: list[str] = []
        if missing:
            details.append("missing: " + ", ".join(missing))
        if unproven:
            details.append("not passed: " + ", ".join(unproven))
        return runtime, "mandatory runtime probes are incomplete (" + "; ".join(details) + ")"
    return runtime, ""


def _pilot_readiness_now(pilot: PilotConfig, harness_version: str) -> dict[str, Any]:
    """The single readiness policy used by reporting and execution."""
    dry_ok, dry_state = _offline_validation(pilot, harness_version)
    runtime, _ = _runtime_acceptance_now(interceptor=pilot.interceptor is not None)
    return pilot_readiness(
        pilot,
        harness_version=harness_version,
        available_models=_available_models(),
        opencode_available=harness_version != "opencode unavailable",
        dry_run=dry_ok,
        dry_run_detail=dry_state,
        runtime=runtime,
    )


def _live_gate(pilot: PilotConfig | None, harness_version: str) -> tuple[bool, str]:
    """Authorize a live run: explicit operator consent plus readiness.

    Authorization is required independently of readiness: a ready
    environment is still not consent to spend model requests. Readiness is
    required independently of authorization: consent does not make an
    unvalidated environment or a failed offline validation safe to run.
    """
    if os.environ.get("TERSE_LIVE_EVAL") != "1":
        return (
            False,
            "refusing live evaluation: set TERSE_LIVE_EVAL=1 (explicit authorization) "
            "and --model / TERSE_EVAL_MODEL, or use --dry-run",
        )
    if pilot is not None:
        readiness = _pilot_readiness_now(pilot, harness_version)
        expected_state = (
            READY_FOR_INTERCEPTOR_PILOT
            if pilot.interceptor is not None
            else READY_FOR_AUTHORIZED_PILOT
        )
        if readiness["pilot_state"] != expected_state:
            details = "; ".join(
                f"{blocker['id']}: {blocker['detail']}"
                for blocker in readiness["blockers"]
                if blocker["id"] != "live_evaluation_not_authorized"
            )
            return (
                False,
                f"refusing live pilot ({readiness['pilot_state']})"
                + (f": {details}" if details else ""),
            )
        isolation = readiness["stages"]["execution_environment"]["isolation"]
        if str(isolation.get("network", "")).startswith("shared") and (
            os.environ.get("TERSE_ACCEPT_SHARED_NETWORK") != "1"
        ):
            return (
                False,
                "refusing live pilot: shared network access remains an isolation "
                "limitation; set TERSE_ACCEPT_SHARED_NETWORK=1 to accept it "
                "(model authorization is still required separately)",
            )
        return True, ""
    # Ad-hoc live path: a subprocess in a temp dir is not isolation, so the
    # same environment and offline-validation stages apply without a config.
    isolation = _isolation_evidence()
    if isolation.get("used") is not True or isolation.get("validated") is not True:
        return (
            False,
            "refusing live evaluation: execution environment is not verified "
            f"({isolation.get('facility')}: {isolation.get('basis')})",
        )
    if str(isolation.get("network", "")).startswith("shared") and (
        os.environ.get("TERSE_ACCEPT_SHARED_NETWORK") != "1"
    ):
        return (
            False,
            "refusing live evaluation: shared network access remains an isolation "
            "limitation; set TERSE_ACCEPT_SHARED_NETWORK=1 to accept it",
        )
    _, runtime_detail = _runtime_acceptance_now()
    if runtime_detail:
        return False, f"refusing live evaluation: {runtime_detail}"
    if harness_version == "opencode unavailable":
        return False, "refusing live evaluation: harness opencode is not available"
    try:
        records = _dry_run_records(seed=DEFAULT_SEED)
        build_report(
            records,
            model="dry-run-synthetic",
            mode="dry-run",
            harness_version=harness_version,
        )
    except Exception as exc:  # noqa: BLE001 - a failed validation is reported, not hidden
        return False, f"refusing live evaluation: offline validation failed: {exc}"
    return True, ""


# ---------------------------------------------------------------------------
# Run records, usage parsing, environment fingerprints (B07.2/B07.3)
# ---------------------------------------------------------------------------


@dataclass
class RunRecord:
    task_id: str
    arm: str  # native | terse
    trial: int
    correct: bool
    total_tokens: int | None
    coverage_events: int
    missing_events: int
    tool_calls: int
    wall_s: float
    error: str = ""
    env_fingerprint: str = ""
    fixture_hash: str = ""
    usage_complete: bool = False
    usage_state: str = ""  # missing | partial | measured | estimated (E04)
    stream_complete: bool = True  # observed event stream vs truncated/interrupted
    token_semantics_verified: bool | None = None  # versioned provider evidence
    arm_config: str = ""  # baseline | terse-plugin; "" = no evidence
    arm_config_verified: bool | None = None  # observed on disk, not from the label
    isolated: bool | None = None  # None = unknown evidence, never assumed
    oracle_intact: bool | None = None  # authoritative fixture unchanged
    optimization_evidence: tuple[tuple[str, str], ...] = ()  # (mechanism, state)
    instrumentation_s: float = 0.0  # evidence collection outside the arm's wall time
    interrupted: bool = False
    synthetic: bool = False
    order_index: int = 0
    usage_breakdown: dict[str, int] = field(default_factory=dict)
    malformed_usage_events: int = 0
    token_semantics_detail: str = ""
    context_sizing: str = "unknown"  # contextTokens is not exposed by step_finish
    usage_diagnosis: str = ""  # verified | contradicted | malformed | missing | unverified
    # Request-boundary provenance from the interceptor (never task-level).
    interceptor_requests: int = 0
    interceptor_optimized_messages: int = 0
    interceptor_bypassed_messages: int = 0
    interceptor_provider_total: int | None = None
    interceptor_input_tokens: int = 0
    interceptor_output_tokens: int = 0
    interceptor_cached_input_tokens: int = 0
    interceptor_reasoning_tokens: int = 0
    interceptor_cache_write_input_tokens: int = 0
    interceptor_provider_missing: int = 0
    interceptor_provider_contradicted: int = 0
    interceptor_provider_malformed: int = 0
    interceptor_provider_unverified: int = 0
    interceptor_failed_requests: int = 0
    interceptor_interrupted_requests: int = 0
    interceptor_optimization_ms: int = 0
    interceptor_classification_ms: int = 0
    interceptor_upstream_latency_ms: int = 0
    interceptor_streaming_ms: int = 0
    interceptor_total_ms: int = 0
    interceptor_latency_records: int = 0
    interceptor_request_ids: tuple[str, ...] = ()
    interceptor_unattributed_requests: int = 0
    interceptor_duplicate_request_ids: int = 0
    interceptor_stream_outcomes: dict[str, int] = field(default_factory=dict)
    interceptor_malformed_records: int = 0
    interceptor_provenance_violations: int = 0
    interceptor_record_file_present: bool = False
    interceptor_record_finalized: bool = True
    interceptor_record_sha256: str = ""
    interceptor_epoch_compactions: int = 0
    interceptor_schema_bytes_saved: int = 0
    interceptor_grounding_requests: int = 0
    interceptor_tools_pruned: int = 0
    interceptor_system_bytes_saved: int = 0


@dataclass(frozen=True)
class ParsedStream:
    events: list[UsageEvent]
    tool_calls: int
    final_text: str
    malformed_events: int = 0
    malformed_usage_events: int = 0
    truncated: bool = False

    @property
    def complete(self) -> bool:
        return not self.truncated and self.malformed_events == 0


def parse_opencode_stream(stdout: str, run_id: str) -> ParsedStream:
    """Parse an opencode `--format json` stream, keeping completeness evidence.

    Missing or malformed token totals become provenance="unavailable"
    (missing), never measured zero. Breakdowns follow
    OPENCODE_TOKEN_SEMANTICS. Duplicate provider events (same part id)
    are deduplicated downstream by aggregate_attempts. A line that starts
    like JSON but does not parse, or a final line without a newline, marks
    the stream as partially observed instead of silently dropping data.
    """
    events: list[UsageEvent] = []
    tool_calls = 0
    texts: list[str] = []
    step = 0
    malformed = 0
    malformed_usage = 0
    lines = stdout.splitlines()
    for line in lines:
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        part = obj.get("part") or {}
        if not isinstance(part, dict):
            part = {}
        if obj.get("type") == "tool_use":
            tool_calls += 1
        elif obj.get("type") == "text":
            texts.append(str(part.get("text") or ""))
        elif obj.get("type") == "step_finish":
            session = str(obj.get("sessionID") or "ses")
            part_id = part.get("id") or part.get("messageID")
            request_id = f"{session}:{part_id}" if part_id else f"{session}-{step}"
            step += 1
            tokens = part.get("tokens")
            if not isinstance(tokens, dict):
                malformed_usage += 1
                events.append(
                    UsageEvent(
                        provider="opencode",
                        request_id=request_id,
                        attempt_id=run_id,
                        provenance="unavailable",
                        outcome="unknown",
                    )
                )
                continue
            input_tokens = _nonneg_int(tokens.get("input"))
            output_tokens = _nonneg_int(tokens.get("output"))
            if input_tokens is None or output_tokens is None:
                malformed_usage += 1
                events.append(
                    UsageEvent(
                        provider="opencode",
                        request_id=request_id,
                        attempt_id=run_id,
                        provenance="unavailable",
                        outcome="unknown",
                    )
                )
                continue
            cache_raw = tokens.get("cache")
            if cache_raw is None:
                cache: dict[str, Any] = {}
            elif isinstance(cache_raw, dict):
                cache = cache_raw
            else:
                malformed_usage += 1
                events.append(
                    UsageEvent(
                        provider="opencode",
                        request_id=request_id,
                        attempt_id=run_id,
                        provenance="unavailable",
                        outcome="unknown",
                    )
                )
                continue
            cache_read = _nonneg_int(cache.get("read")) if "read" in cache else 0
            cache_write = _nonneg_int(cache.get("write")) if "write" in cache else 0
            reasoning = _nonneg_int(tokens.get("reasoning")) if "reasoning" in tokens else 0
            if cache_read is None or cache_write is None or reasoning is None:
                # Present but malformed breakdown: the event is unavailable,
                # never silently zeroed (C06).
                malformed_usage += 1
                events.append(
                    UsageEvent(
                        provider="opencode",
                        request_id=request_id,
                        attempt_id=run_id,
                        provenance="unavailable",
                        outcome="unknown",
                    )
                )
                continue
            # OpenCode reports exclusive components: `input` is the
            # non-cached prompt, `output` is visible output, and cache and
            # reasoning are separate. core.UsageEvent has no cache-write
            # field, so the adapter carries it in `other_tokens`; the
            # disjoint flags make aggregation add every component once.
            events.append(
                UsageEvent(
                    provider="opencode",
                    request_id=request_id,
                    attempt_id=run_id,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cached_input_tokens=cache_read,
                    reasoning_tokens=reasoning,
                    other_tokens=cache_write,
                    total_tokens=input_tokens
                    + output_tokens
                    + cache_read
                    + cache_write
                    + reasoning,
                    cached_subset_of_input=False,
                    reasoning_subset_of_output=False,
                    provenance="measured",
                )
            )
    final_text = texts[-1] if texts else ""
    truncated = bool(stdout) and not stdout.endswith("\n")
    return ParsedStream(
        events=events,
        tool_calls=tool_calls,
        final_text=final_text,
        malformed_events=malformed,
        malformed_usage_events=malformed_usage,
        truncated=truncated,
    )


def parse_opencode_events(stdout: str, run_id: str) -> tuple[list[UsageEvent], int, str]:
    """Compatibility wrapper returning (events, tool_calls, final_text)."""
    parsed = parse_opencode_stream(stdout, run_id)
    return parsed.events, parsed.tool_calls, parsed.final_text


def _env_fingerprint(model: str, harness_version: str, seed: int) -> str:
    cfg = Path.home() / ".config" / "opencode" / "opencode.json"
    cfg_hash = ""
    try:
        cfg_hash = hashlib.sha256(cfg.read_bytes()).hexdigest()
    except OSError:
        cfg_hash = ""
    payload = {
        "model": model,
        "harness_version": harness_version,
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "opencode_config_sha256": cfg_hash,
        "seed": seed,
        # Cache conditions are part of the comparable environment, not an
        # uncontrolled difference between arms (C06).
        "cache_policy": os.environ.get("TERSE_EVAL_CACHE_POLICY", "fresh-workspace"),
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


# ---------------------------------------------------------------------------
# Execution isolation (bubblewrap): actual guarantees, never assumptions
# ---------------------------------------------------------------------------

SANDBOX_ENV_PASSTHROUGH = "TERSE_EVAL_PASSTHROUGH_ENV"
SANDBOX_PATH = "/usr/local/bin:/usr/bin:/bin"
_SYSTEM_BIND_PATHS = (
    "/usr",
    "/etc",
    "/bin",
    "/sbin",
    "/lib",
    "/lib32",
    "/lib64",
    "/libx32",
    "/opt",
)


@dataclass(frozen=True)
class SandboxProbe:
    """One harmless offline check of the sandbox's actual guarantees."""

    name: str
    argv: tuple[str, ...]
    env: tuple[tuple[str, str], ...] = ()


def _sandbox_env(
    *,
    home: Path,
    extra: dict[str, str] | None = None,
    passthrough: tuple[str, ...] = (),
) -> dict[str, str]:
    """A fresh environment: nothing from the host is inherited implicitly.

    Only the fixed runtime variables and the variable names an operator
    explicitly lists (``TERSE_EVAL_PASSTHROUGH_ENV``) cross the boundary.
    """
    env = {
        "HOME": str(home),
        "PATH": SANDBOX_PATH,
        "TERM": os.environ.get("TERM") or "dumb",
        "LANG": os.environ.get("LANG") or "C.UTF-8",
        "TMPDIR": "/tmp",
        "XDG_RUNTIME_DIR": str(home / ".run"),
    }
    for name in passthrough:
        if name in os.environ:
            env[name] = os.environ[name]
    if extra:
        env.update(extra)
    return env


def _passthrough_env() -> tuple[str, ...]:
    raw = os.environ.get(SANDBOX_ENV_PASSTHROUGH, "")
    return tuple(name.strip() for name in raw.split(",") if name.strip())


def _sandbox_ro_binds() -> list[str]:
    """System paths the harness needs, read-only; nothing else is exposed."""
    args: list[str] = []
    for path in _SYSTEM_BIND_PATHS:
        if Path(path).exists():
            args += ["--ro-bind", path, path]
    exe = shutil.which("opencode")
    if exe:
        resolved = str(Path(exe).resolve())
        args += ["--ro-bind", resolved, resolved]
        invoked_dir = str(Path(exe).parent)
        if invoked_dir != str(Path(resolved).parent):
            # The invoked path is a launcher symlink: keep it resolvable.
            args += ["--ro-bind", invoked_dir, invoked_dir]
    seen: set[str] = set()
    base_prefix = getattr(sys, "base_prefix", "")
    prefixes = [base_prefix, sys.prefix]
    if base_prefix and not base_prefix.startswith("/usr"):
        # The venv interpreter is a symlink chain through sibling version
        # directories; bind the interpreter root so every link resolves.
        interpreter_root = str(Path(base_prefix).parent)
        args += ["--ro-bind", interpreter_root, interpreter_root]
    for prefix in prefixes:
        if not prefix or prefix in seen or not Path(prefix).exists():
            continue
        seen.add(prefix)
        if prefix.startswith("/usr"):
            continue
        # The Terse bridge and the oracle run the project interpreter; its
        # stdlib and installed packages must be visible read-only.
        args += ["--ro-bind", prefix, prefix]
    # An editable install keeps the package in the source tree. The bridge
    # needs the actual runtime target, not a PYTHONPATH workaround, so expose
    # only the package directory when no installed prefix already covers it.
    package_root = Path(terse.__file__).resolve().parent
    covered = any(
        prefix and str(package_root).startswith(str(Path(prefix).resolve())) for prefix in prefixes
    )
    if not covered and not str(package_root).startswith("/usr"):
        args += ["--ro-bind", str(package_root), str(package_root)]
    return args


def _sandbox_signature() -> tuple[str, ...]:
    """Identity of the effective sandbox and runtime policy.

    Passthrough variable names are part of the policy. Their values are not:
    they may be credentials, and the signature is persisted in evidence.
    """
    bun = shutil.which("bun")
    passthrough = _passthrough_env()
    return (
        "bwrap",
        shutil.which("bwrap") or "",
        *_sandbox_ro_binds(),
        "python",
        sys.executable,
        sys.version.split()[0],
        "opencode",
        shutil.which("opencode") or "",
        str(TOKEN_SEMANTICS_DOC["version"]),
        "bun",
        str(Path(bun).resolve()) if bun else "",
        "env",
        *sorted(_sandbox_env(home=Path("/sandbox"), passthrough=passthrough).keys()),
        "passthrough",
        *passthrough,
    )


def _sandbox_argv(
    command: list[str],
    *,
    workspace: Path,
    home: Path,
    bwrap: str | None = None,
    read_only: tuple[Path, ...] = (),
    ready_marker: Path | None = None,
) -> list[str]:
    """The bubblewrap invocation used by every live run (fail closed)."""
    binary = bwrap or shutil.which("bwrap")
    if not binary:
        raise RuntimeError("isolation unavailable: bubblewrap is required for live evaluation")
    exe = shutil.which(command[0]) if command else None
    if exe and command and not Path(command[0]).is_absolute():
        # Execute the bound binary directly: PATH inside is intentionally
        # minimal. Absolute paths are preserved: resolving a venv interpreter
        # would silently drop its environment.
        command = [str(Path(exe).resolve()), *command[1:]]
    if ready_marker is not None:
        # Written only after bwrap initialized and started the payload, so a
        # failed sandbox setup is distinguishable from a failing harness.
        command = [
            _shell_path(),
            "-c",
            'echo ok > "$1" && shift && exec "$@"',
            "terse-sandbox",
            str(ready_marker),
            *command,
        ]
    argv = [
        binary,
        *_sandbox_ro_binds(),
        "--tmpfs",
        "/tmp",
        "--dev",
        "/dev",
        "--proc",
        "/proc",
        "--unshare-pid",
        "--unshare-ipc",
        "--unshare-uts",
        "--die-with-parent",
        "--new-session",
        "--bind",
        str(workspace),
        str(workspace),
        "--bind",
        str(home),
        str(home),
    ]
    for path in read_only:
        argv += ["--ro-bind", str(path), str(path)]
    return [*argv, "--chdir", str(workspace), *command]


def _shell_path() -> str:
    for candidate in ("/bin/sh", "/usr/bin/sh"):
        if Path(candidate).exists():
            return candidate
    return "/bin/sh"


def _sandbox_probe_specs(
    *,
    workspace: Path,
    home: Path,
    hidden_marker: Path,
    bwrap: str | None = None,
) -> list[SandboxProbe]:
    """Offline checks bound to the same sandbox builder as live execution."""
    binary = bwrap or shutil.which("bwrap")
    if not binary:
        return []
    shell = _shell_path()
    env = tuple(sorted(_sandbox_env(home=home).items()))
    canaries = [
        path
        for path in (
            Path.home() / ".ssh",
            Path.home() / ".aws",
            Path.home() / ".gnupg",
            Path.home() / ".kube",
            Path.home() / ".config" / "opencode" / "opencode.json",
        )
        if path.exists()
    ]
    home_check = " && ".join(f"test ! -e {shlex.quote(str(p))}" for p in canaries)
    home_check = home_check or f"test ! -e {shlex.quote(str(Path.home() / '.terse-probe-canary'))}"
    marker = shlex.quote(str(hidden_marker))
    workspace_q = shlex.quote(str(workspace))
    host_pid_ns = shlex.quote(os.readlink("/proc/self/ns/pid"))
    exe = shutil.which("opencode")
    harness = str(Path(exe).resolve()) if exe else ""
    harness_script = (
        f'test "$({shlex.quote(harness)} --version 2>/dev/null)" = '
        f"{shlex.quote(_probe_harness_version())} && echo ok"
        if harness
        else "echo harness-missing"
    )
    scripts = {
        "host_home_hidden": f"{home_check} && echo ok",
        "host_tmp_private": f"test ! -e {marker} && echo ok",
        "host_read_only": ("grep -qE ' /usr [^ ]+ ro(,| )' /proc/mounts && echo ok"),
        "workspace_writable": f"echo ok > {workspace_q}/probe.txt && cat {workspace_q}/probe.txt",
        "credentials_allowlisted": (
            'test -z "$TERSE_SANDBOX_PROBE_SECRET" && test -z "$SSH_AUTH_SOCK" '
            '&& test -z "$AWS_SECRET_ACCESS_KEY" && echo ok'
        ),
        "pid_isolated": f'test "$(readlink /proc/self/ns/pid)" != {host_pid_ns} && echo ok',
        "harness_runs": harness_script,
    }
    return [
        SandboxProbe(
            name=name,
            argv=tuple(
                _sandbox_argv([shell, "-c", script], workspace=workspace, home=home, bwrap=binary)
            ),
            env=env,
        )
        for name, script in scripts.items()
    ]


def _run_sandbox_probe(probe: SandboxProbe) -> bool:
    try:
        proc = subprocess.run(
            list(probe.argv),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
            env=dict(probe.env) if probe.env else None,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == "ok"


def _sandbox_validation(
    probe_runner: Callable[[SandboxProbe], bool] | None = None,
) -> dict[str, bool]:
    """Run the probes in a scratch tree that is hidden from the sandbox."""
    root = Path(tempfile.mkdtemp(prefix="terse-sandbox-probe-"))
    sentinel = "TERSE_SANDBOX_PROBE_SECRET"
    previous = os.environ.get(sentinel)
    try:
        workspace = root / "workspace"
        home = root / "home"
        workspace.mkdir()
        home.mkdir()
        hidden_marker = root / "host-secret"
        hidden_marker.write_text("host only", encoding="utf-8")
        specs = _sandbox_probe_specs(workspace=workspace, home=home, hidden_marker=hidden_marker)
        runner = probe_runner or _run_sandbox_probe
        os.environ[sentinel] = "must-not-leak"
        try:
            return {spec.name: bool(runner(spec)) for spec in specs}
        finally:
            if previous is None:
                os.environ.pop(sentinel, None)
            else:
                os.environ[sentinel] = previous
    finally:
        shutil.rmtree(root, ignore_errors=True)


@lru_cache(maxsize=8)
def _cached_sandbox_validation(signature: tuple[str, ...]) -> dict[str, bool]:
    # The signature is the cache key: a changed configuration revalidates.
    _ = signature
    return _sandbox_validation()


def _isolation_evidence(
    probe_runner: Callable[[SandboxProbe], bool] | None = None,
) -> dict[str, object]:
    """Actual runtime capability and validated guarantees, never assumptions.

    Availability is not validation: the predicates come from harmless offline
    probes executed through the same bwrap invocation as live runs. Network
    egress filtering is not available from bubblewrap alone, so it is
    recorded as a limitation instead of being silently claimed isolated.
    """
    bwrap = shutil.which("bwrap")
    version = ""
    if bwrap:
        try:
            version = subprocess.run(
                [bwrap, "--version"], capture_output=True, text=True, timeout=5, check=False
            ).stdout.strip()
        except (OSError, subprocess.TimeoutExpired):
            version = ""
    signature = _sandbox_signature()
    if not bwrap:
        return {
            "facility": "bubblewrap",
            "binary": None,
            "available": False,
            "version": None,
            "used": False,
            "validated": False,
            "state": "unavailable",
            "signature": list(signature),
            "complete": False,
            "guarantees": {},
            "network": "unavailable: no isolation facility",
            "basis": "bubblewrap is required for live evaluation; none is installed",
        }
    guarantees = (
        _cached_sandbox_validation(signature)
        if probe_runner is None
        else _sandbox_validation(probe_runner)
    )
    validated = bool(guarantees) and all(guarantees.values())
    return {
        "facility": "bubblewrap",
        "binary": bwrap,
        "available": True,
        "version": version or None,
        "used": True,
        "validated": validated,
        "state": "validated" if validated else ("failed" if guarantees else "unknown"),
        "signature": list(signature),
        # Partial guarantees are never presented as complete security
        # isolation: egress filtering is unavailable.
        "complete": False,
        "guarantees": dict(guarantees),
        "network": (
            "shared: bubblewrap cannot filter egress without an approved proxy; "
            "live model requests need provider access"
        ),
        "basis": (
            "offline probes through the live bwrap invocation: host home and /tmp "
            "hidden, host read-only, workspace writable, env allowlisted, pid "
            "namespace isolated, harness executes"
            + ("" if validated else "; at least one probe failed")
        ),
    }


def _run_in_sandbox(
    command: list[str],
    *,
    workspace: Path,
    home: Path,
    env_extra: dict[str, str] | None = None,
    stdin: str | None = None,
    read_only: tuple[Path, ...] = (),
    timeout: float | None = 180,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        _sandbox_argv(command, workspace=workspace, home=home, read_only=read_only),
        cwd=workspace,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=_sandbox_env(home=home, extra=env_extra or {}),
        check=False,
    )


_BRIDGE_PROBE_HARNESS = """
const ws = process.argv[2];
const python = process.argv[3];
const bridge = (await import("./bridge/index.ts")).default;
const registered = [];
const ctx = {
  options: { enabled: true, pythonCommand: python, snapshotOriginal: true, timeoutMs: 15000 },
  location: { directory: ws },
  tool: {
    hook: async (name, fn) => {
      registered.push({ name, fn });
      return { dispose: async () => {} };
    },
  },
  session: { hook: async () => ({ dispose: async () => {} }) },
};
await bridge.setup(ctx);
const hook = registered.find((r) => r.name === "execute.after");
const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
await hook.fn(event);
console.log(JSON.stringify({
  prefix: String(event.result).slice(0, 20),
  has_failure: String(event.result).includes("test_alloc"),
}));
"""


def _runtime_bridge(root: Path, home: Path) -> bool | None:
    """Offline bridge fixture: installed bridge code with a stand-in context.

    This verifies the bridge transform and its recovery plumbing inside the
    sandbox. It does not load the plugin in OpenCode and does not exercise a
    model-driven callback; those are separate evidence classes.
    """
    bun = shutil.which("bun")
    if not bun:
        return None
    bun_exe = str(Path(bun).resolve())
    project = root / "bridge-project"
    project.mkdir()
    install_terse_arm(project)
    work = project / "fixture"
    (work / "bridge").mkdir(parents=True)
    shutil.copyfile(
        project / ".opencode" / "plugins" / "terse" / "index.ts", work / "bridge" / "index.ts"
    )
    (work / "harness.ts").write_text(_BRIDGE_PROBE_HARNESS, encoding="utf-8")
    proc = _run_in_sandbox(
        [bun_exe, str(work / "harness.ts"), str(project), sys.executable],
        workspace=project,
        home=home,
        env_extra={
            "TERSE_TEST_OUTPUT": (
                "tests/test_pad.py .....\n" * 40
                + "FAILED tests/test_a.py::test_alloc - assert 112 == 128\n"
                + "E       assert 112 == 128\n"
                + "========================= 1 failed, 3 passed "
                + "in 0.42s =========================\n"
            ),
            "PATH": f"{Path(bun_exe).parent}:{SANDBOX_PATH}",
        },
        read_only=(Path(bun_exe).parent.parent,),
    )
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return False
    return (
        proc.returncode == 0
        and str(out.get("prefix", "")).startswith("terse-filtered:")
        and out.get("has_failure") is True
    )


_INTERCEPTOR_ARM_PROBE = r"""
import asyncio, json, sys
from pathlib import Path
import httpx2
from terse.interceptor import InterceptorConfig, RequestInterceptor

WORKSPACE = Path(sys.argv[1])
PYTEST_OUTPUT = "\n".join(
    [
        "============================= test session starts ==============================",
        "collected 80 items",
        *[f"tests/test_mod_{i}.py .... [ {i}%]" for i in range(40)],
        "=================================== FAILURES ===================================",
        "_________________________________ test_failure _________________________________",
        "    def test_failure():",
        ">       assert 1 == 2",
        "E       assert 1 == 2",
        "========================= 1 failed, 79 passed in 1.23s =========================",
        "exit code: 1",
    ]
) + "\n"
PAYLOAD = {
    "model": "probe",
    "messages": [
        {"role": "user", "content": "probe"},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {
                        "name": "shell",
                        "arguments": json.dumps({"command": "pytest -v"}),
                    },
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "name": "shell", "content": PYTEST_OUTPUT},
    ],
}

async def once(optimize):
    record = WORKSPACE / ("treatment.jsonl" if optimize else "baseline.jsonl")
    seen = {}

    def handler(request):
        seen["body"] = request.content
        return httpx2.Response(
            200, headers={"content-type": "application/json"}, content=b'{"choices":[]}'
        )

    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=WORKSPACE,
        optimize=optimize,
        recovery_surface="cli" if optimize else None,
        record_path=record,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()
    async with httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=app), base_url="http://probe"
    ) as client:
        await client.post(
            "/v1/chat/completions", content=json.dumps(PAYLOAD).encode()
        )
    rows = (
        [json.loads(line) for line in record.read_text().splitlines()]
        if record.exists()
        else []
    )
    return {
        "optimized": rows[0]["optimized_messages"] if rows else None,
        "marker": b"terse-filtered:" in seen.get("body", b""),
    }

async def main():
    baseline = await once(False)
    treatment = await once(True)
    print(json.dumps({"baseline": baseline, "treatment": treatment}))

asyncio.run(main())
"""


def _runtime_interceptor_arm_separation(root: Path, home: Path) -> bool | None:
    """Offline separation of observation-only versus optimizing interceptor.

    Runs the real interceptor under the sandbox with a synthetic upstream
    transport and CLI recovery. It establishes arm separation only; it is not
    a model-driven OpenCode callback and not a provider request.
    """
    workspace = root / "interceptor-arm-ws"
    workspace.mkdir()
    proc = _run_in_sandbox(
        [sys.executable, "-c", _INTERCEPTOR_ARM_PROBE, str(workspace)],
        workspace=workspace,
        home=home,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
    )
    try:
        out = json.loads(proc.stdout.strip().splitlines()[-1])
    except (IndexError, json.JSONDecodeError):
        return False
    baseline = out.get("baseline") or {}
    treatment = out.get("treatment") or {}
    return (
        proc.returncode == 0
        and baseline.get("optimized") == 0
        and baseline.get("marker") is False
        and treatment.get("optimized") == 1
        and treatment.get("marker") is True
    )


def _runtime_arm_separation(root: Path, home: Path) -> bool | None:
    """Actual OpenCode plugin loading, not a model-driven callback.

    The real harness loads the project plugin in the Terse arm and not in the
    native arm. Loading establishes registration, not that a model call
    invokes the bridge.
    """
    opencode = shutil.which("opencode")
    if not opencode:
        return None
    command = [
        opencode,
        "--standalone",
        "--print-logs",
        "--log-level",
        "debug",
        "debug",
        "agents",
    ]

    def loads_terse(project: Path, project_home: Path) -> bool:
        proc = _run_in_sandbox(command, workspace=project, home=project_home)
        return any(
            "loading plugin" in line and ".opencode/plugins/terse" in line
            for line in proc.stderr.splitlines()
        )

    native = root / "arm-native"
    native.mkdir()
    native_home = root / "arm-native-home"
    native_home.mkdir()
    terse_arm = root / "arm-terse"
    terse_arm.mkdir()
    terse_home = root / "arm-terse-home"
    terse_home.mkdir()
    install_terse_arm(terse_arm)
    return loads_terse(terse_arm, terse_home) and not loads_terse(native, native_home)


def _runtime_evidence(*, interceptor: bool = False) -> dict[str, bool | None]:
    """Mandatory runtime probes in the effective execution environment.

    None means the probe could not be executed: it is never treated as PASS.
    """
    root = Path(tempfile.mkdtemp(prefix="terse-runtime-probe-"))
    home = root / "home"
    home.mkdir()
    workspace = root / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text(
        "def alpha():\n    return 42\n\n\ndef beta():\n    return alpha() + 1\n",
        encoding="utf-8",
    )
    results: dict[str, bool | None] = {}
    try:
        opencode = shutil.which("opencode")
        results["harness_version"] = (
            _sandbox_harness_version(opencode, workspace, home) if opencode else None
        )
        results["python_runtime"] = _sandbox_python_runtime(workspace, home)
        results["terse_cli"] = _sandbox_cli(workspace, home)
        results["context_delivery"] = _sandbox_context(workspace, home)
        results["tool_filter"] = _sandbox_tool_filter(workspace, home)
        results["recovery"] = _sandbox_recovery(workspace, home)
        results["bridge_operation"] = _runtime_bridge(root, home)
        results["arm_separation"] = (
            _runtime_interceptor_arm_separation(root, home)
            if interceptor
            else _runtime_arm_separation(root, home)
        )
    finally:
        shutil.rmtree(root, ignore_errors=True)
    return results


def _sandbox_harness_version(opencode: str, workspace: Path, home: Path) -> bool:
    proc = _run_in_sandbox([opencode, "--version"], workspace=workspace, home=home)
    return proc.returncode == 0 and "opencode v" in proc.stdout


def _sandbox_python_runtime(workspace: Path, home: Path) -> bool:
    proc = _run_in_sandbox(
        [sys.executable, "-c", "import terse, mcp; print('ok')"],
        workspace=workspace,
        home=home,
        env_extra={"PYTHONDONTWRITEBYTECODE": "1"},
    )
    return proc.returncode == 0 and proc.stdout.strip() == "ok"


def _sandbox_cli(workspace: Path, home: Path) -> bool:
    proc = _run_in_sandbox(
        [sys.executable, "-m", "terse", "index", "--workspace", str(workspace), "--json"],
        workspace=workspace,
        home=home,
    )
    return proc.returncode == 0


def _sandbox_context(workspace: Path, home: Path) -> bool:
    proc = _run_in_sandbox(
        [
            sys.executable,
            "-m",
            "terse",
            "context",
            "--workspace",
            str(workspace),
            "--query",
            "alpha",
            "--json",
        ],
        workspace=workspace,
        home=home,
    )
    if proc.returncode != 0:
        return False
    payload = json.loads(proc.stdout or "{}")
    return bool(payload.get("bundle", {}).get("items"))


def _sandbox_tool_filter(workspace: Path, home: Path) -> bool:
    proc = _run_in_sandbox(
        [sys.executable, "-m", "terse", "filter-output", "--workspace", str(workspace)],
        workspace=workspace,
        home=home,
        stdin=json.dumps(
            {
                "workspace": str(workspace),
                "tool_name": "bash",
                "output": "FAILED test_x.py::test_y - AssertionError: boom\n"
                + "E   AssertionError: boom\n" * 200,
            }
        ),
    )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError:
        return False
    return proc.returncode == 0 and "action" in payload


def _sandbox_recovery(workspace: Path, home: Path) -> bool:
    source = workspace / "alpha.py"
    script = f"""
from pathlib import Path
from terse.application import TerseService
svc = TerseService(Path({str(workspace)!r}))
svc.index()
_, sources, _, _ = svc.store.load_snapshot()
src = next(s for s in sources if s.relpath == "alpha.py")
first = svc.recover(src.ref_id)
assert first.status == "ok", first
Path({str(source)!r}).write_text("def alpha():\\n    return 99\\n")
svc.index()
old = svc.recover(src.ref_id, expected_version=src.version_digest)
assert old.status == "stale", old
print("recovery-ok")
"""
    proc = _run_in_sandbox([sys.executable, "-c", script], workspace=workspace, home=home)
    return proc.returncode == 0 and "recovery-ok" in proc.stdout


class RuntimeEvidence(dict[str, bool | None]):
    """Runtime probe results bound to the policy they were collected under."""

    signature: tuple[str, ...]

    def __init__(self, probes: dict[str, bool | None], *, signature: tuple[str, ...]) -> None:
        super().__init__(probes)
        self.signature = signature


@lru_cache(maxsize=8)
def _cached_runtime_validation(signature: tuple[str, ...]) -> RuntimeEvidence:
    # The signature is the cache key: a changed runtime policy revalidates.
    return RuntimeEvidence(_runtime_evidence(), signature=signature)


def _fixture_hash(root: Path) -> str:
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        if rel.startswith((".terse/", ".opencode/", ".git/")) or "__pycache__" in rel:
            continue
        digest.update(rel.encode())
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def _arm_order(seed: int, task_id: str, trial: int) -> tuple[str, str]:
    """Balanced arm order per (task, trial), reproducible from the seed."""
    rng = random.Random(zlib.crc32(f"{seed}:{task_id}:{trial}".encode()))
    arms = ["native", "terse"]
    rng.shuffle(arms)
    return arms[0], arms[1]


def _expected_arm_configs(pilot: PilotConfig | None) -> tuple[str, str]:
    """Declared arm configurations; baseline first, treatment second."""
    if pilot is not None and pilot.interceptor is not None:
        return pilot.interceptor.arm_configs
    return ("baseline", "terse-plugin")


def install_terse_arm(workdir: Path, *, adaptive: bool = False) -> None:
    from terse.installer import install_harness

    result = install_harness(workdir, "opencode")
    if result.conflicts:
        raise RuntimeError(f"Terse install conflicts: {result.conflicts}")
    options: dict[str, Any] = {
        "enabled": True,
        "pythonCommand": sys.executable,
        "snapshotOriginal": True,
        "timeoutMs": 15000,
    }
    if adaptive:
        options["adaptiveRendering"] = True
    config = {
        "plugins": [
            {
                "package": "./.opencode/plugins/terse",
                "options": options,
            }
        ]
    }
    (workdir / "opencode.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _dedupe_usage_events(events: list[UsageEvent]) -> tuple[list[UsageEvent], int]:
    """Mirror aggregate_attempts' keying for diagnostics, keeping the largest."""
    best: dict[tuple[str, str, str], UsageEvent] = {}
    duplicates = 0
    for event in events:
        key = (event.provider, event.request_id, event.attempt_id)
        if key not in best:
            best[key] = event
            continue
        duplicates += 1
        if (normalize_event_total(event) or 0) > (normalize_event_total(best[key]) or 0):
            best[key] = event
    return list(best.values()), duplicates


def _usage_breakdown(events: list[UsageEvent]) -> dict[str, int]:
    """Sanitized numeric components after deduplication, never prompt text."""
    unique, duplicates = _dedupe_usage_events(events)
    components = {
        "input": 0,
        "output": 0,
        "cache_read": 0,
        "cache_write": 0,
        "reasoning": 0,
    }
    counted = 0
    unavailable = 0
    for event in unique:
        if event.provenance == "unavailable":
            unavailable += 1
            continue
        counted += 1
        components["input"] += event.input_tokens
        components["output"] += event.output_tokens
        components["cache_read"] += event.cached_input_tokens
        components["cache_write"] += event.other_tokens
        components["reasoning"] += event.reasoning_tokens
    component_sum = sum(components.values())
    total = sum(
        normalize_event_total(event) or 0 for event in unique if event.provenance != "unavailable"
    )
    return {
        **components,
        "total": total,
        # Reported-total-only events have no component attribution.
        "unattributed": total - component_sum,
        "events": len(unique),
        "counted_events": counted,
        "unavailable_events": unavailable,
        "duplicates_removed": duplicates,
    }


def _usage_diagnosis(
    *,
    usage_state: str,
    usage_complete: bool,
    stream_complete: bool,
    token_semantics_verified: bool | None,
    malformed_usage_events: int,
) -> str:
    """One explicit state for the A04 distinctions, never a silent pass."""
    if token_semantics_verified is False:
        return "contradicted_semantics"
    if malformed_usage_events:
        return "malformed_usage"
    if usage_state == "missing":
        return "missing_usage"
    if usage_state == "estimated":
        return "estimated_usage"
    if token_semantics_verified is None:
        return "consistent_unverified"
    if usage_complete and stream_complete:
        return "verified_accounting"
    return "partial_usage"


def _token_semantics_detail(evidence: TokenSemanticsEvidence) -> str:
    return "; ".join((*evidence.violations, *evidence.reasons))


def _record_from_events(
    task: Task,
    arm: str,
    trial: int,
    *,
    events: list[UsageEvent],
    tool_calls: int,
    correct: bool,
    wall_s: float,
    error: str,
    env_fingerprint: str,
    fixture_hash: str,
    order_index: int,
    interrupted: bool = False,
    oracle_intact: bool | None = None,
    optimization_evidence: tuple[tuple[str, str], ...] = (),
    stream_complete: bool = True,
    token_semantics_verified: bool | None = None,
    token_semantics_detail: str = "",
    malformed_usage_events: int = 0,
    arm_config: str = "",
    arm_config_verified: bool | None = None,
    isolated: bool | None = None,
    instrumentation_s: float = 0.0,
) -> RunRecord:
    agg = aggregate_attempts(events)
    counted = agg.counted
    missing = agg.missing + (1 if counted == 0 and agg.missing == 0 else 0)
    provenances = {event.provenance for event in events}
    if not events:
        usage_state = "missing"
    elif "unavailable" in provenances or interrupted or not stream_complete or agg.missing:
        usage_state = "partial"
    elif "estimated" in provenances:
        usage_state = "estimated"
    else:
        usage_state = "measured"
    # A complete-looking event stream is not complete usage, but a component
    # that is legitimately zero in this run is not an accounting failure:
    # only observed contradictions (False) block completion. Whether the
    # component semantics were actually verified is a separate report
    # predicate that requires exercised evidence somewhere in the sample.
    usage_complete = (
        usage_state == "measured"
        and token_semantics_verified is not False
        and agg.missing == 0
        and counted > 0
    )
    stream_complete = stream_complete and not interrupted
    return RunRecord(
        task_id=task.task_id,
        arm=arm,
        trial=trial,
        correct=correct,
        total_tokens=agg.total_tokens if counted else None,
        coverage_events=counted,
        missing_events=missing,
        tool_calls=tool_calls,
        wall_s=round(wall_s, 3),
        error=error,
        env_fingerprint=env_fingerprint,
        fixture_hash=fixture_hash,
        usage_complete=usage_complete,
        usage_state=usage_state,
        stream_complete=stream_complete,
        token_semantics_verified=token_semantics_verified,
        arm_config=arm_config,
        arm_config_verified=arm_config_verified,
        isolated=isolated,  # True only when the run executed inside the validated sandbox
        oracle_intact=oracle_intact,
        optimization_evidence=optimization_evidence,
        instrumentation_s=round(instrumentation_s, 4),
        interrupted=interrupted,
        order_index=order_index,
        usage_breakdown=_usage_breakdown(events),
        malformed_usage_events=malformed_usage_events,
        token_semantics_detail=token_semantics_detail,
        context_sizing="unknown",
        usage_diagnosis=_usage_diagnosis(
            usage_state=usage_state,
            usage_complete=usage_complete,
            stream_complete=stream_complete,
            token_semantics_verified=token_semantics_verified,
            malformed_usage_events=malformed_usage_events,
        ),
    )


def _arm_configuration(workdir: Path, arm: str) -> tuple[str, bool]:
    """Observe what is actually installed instead of trusting an arm label.

    The native baseline must not have Terse installed. The treatment arm must
    have the plugin and its harness configuration. A mismatch is recorded as
    evidence, never relabelled away.
    """
    plugin = workdir / ".opencode" / "plugins" / "terse"
    config_file = workdir / "opencode.json"
    try:
        config_text = config_file.read_text(encoding="utf-8") if config_file.is_file() else ""
    except OSError:
        config_text = ""
    terse_present = plugin.exists() or "terse" in config_text
    if arm == "terse":
        return ("terse-plugin" if terse_present else "baseline", terse_present)
    return ("terse-plugin" if terse_present else "baseline", not terse_present)


def _recover_exact(workspace: Path, ref: str) -> bytes | None:
    """Actually invoke recovery; snapshot existence alone proves nothing."""
    from terse.application import TerseService

    result = TerseService(workspace).recover(ref)
    if result.status != "ok" or result.data is None:
        return None
    return result.data


@dataclass(frozen=True)
class InterceptorMeasurement:
    """Request-boundary provenance from one run's interceptor records.

    This is what the interceptor observed for this run only. It never claims
    hidden provider-side requests, retries or verified task-level
    consumption.
    """

    requests: int = 0
    successful_requests: int = 0
    optimized_messages: int = 0
    bypassed_messages: int = 0
    provider_totals: tuple[int, ...] = ()
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    cache_write_input_tokens: int = 0
    provider_missing: int = 0
    provider_contradicted: int = 0
    provider_malformed: int = 0
    provider_unverified: int = 0
    failed_requests: int = 0
    interrupted_requests: int = 0
    optimization_ms: int = 0
    optimization_active_records: int = 0
    optimization_inactive_records: int = 0
    classification_ms: int = 0
    upstream_latency_ms: int = 0
    streaming_ms: int = 0
    total_ms: int = 0
    latency_records: int = 0
    request_ids: tuple[str, ...] = ()
    unattributed_requests: int = 0
    duplicate_request_ids: int = 0
    stream_outcomes: dict[str, int] = field(default_factory=dict)
    malformed_records: int = 0
    provenance_violations: int = 0
    record_file_present: bool = False
    finalized: bool = True
    record_sha256: str = ""
    epoch_compactions: int = 0
    schema_bytes_saved: int = 0
    grounding_requests: int = 0
    tools_pruned: int = 0
    system_bytes_saved: int = 0
    # Whitelisted, content-free copies for independent evidence persistence.
    sanitized_records: tuple[dict[str, object], ...] = ()

    @property
    def provider_total(self) -> int | None:
        return sum(self.provider_totals) if self.provider_totals else None

    @property
    def accounting_problems(self) -> tuple[str, ...]:
        """Request-boundary gaps; never evidence of complete task accounting."""
        problems: list[str] = []
        if not self.record_file_present:
            problems.append("interceptor records missing")
        elif self.requests == 0:
            problems.append("interceptor recorded no requests")
        if self.malformed_records:
            problems.append("malformed interceptor records")
        if not self.finalized:
            problems.append("interceptor records not finalized")
        if self.provenance_violations:
            problems.append("interceptor record provenance violated")
        if self.unattributed_requests:
            problems.append("incomplete request attribution")
        if self.duplicate_request_ids:
            problems.append("duplicate request ids")
        if self.provider_contradicted:
            problems.append("contradictory provider usage")
        if self.provider_malformed:
            problems.append("malformed provider usage")
        if self.provider_missing:
            problems.append("provider usage missing")
        return tuple(problems)


_SANITIZED_USAGE_KEYS = (
    "provider",
    "request_id",
    "attempt_id",
    "input_tokens",
    "output_tokens",
    "total_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "reasoning_tokens",
    "cached_subset_of_input",
    "reasoning_subset_of_output",
    "diagnosis",
    "single_count_total",
    "total_provenance",
    "provenance",
)


def _sanitize_interceptor_record(record: dict[str, object]) -> dict[str, object]:
    """Whitelist measurement metadata; never credentials, prompts or tool text."""
    usage = record.get("provider_usage")
    sanitized_usage = (
        {key: usage.get(key) for key in _SANITIZED_USAGE_KEYS if key in usage}
        if isinstance(usage, dict)
        else None
    )
    return {
        "request_id": record.get("request_id"),
        "attempt_id": record.get("attempt_id"),
        "stream": record.get("stream"),
        "status_code": record.get("status_code"),
        "provider_usage": sanitized_usage,
        "optimized_messages": record.get("optimized_messages"),
        "bypassed_messages": record.get("bypassed_messages"),
        "epoch_triggered": record.get("epoch_triggered"),
        "schema_bytes_saved": record.get("schema_bytes_saved"),
        "grounding_injected": record.get("grounding_injected"),
        "tools_pruned": record.get("tools_pruned"),
        "system_bytes_saved": record.get("system_bytes_saved"),
        "classification_ms": record.get("classification_ms"),
        "optimization_ms": record.get("optimization_ms"),
        "upstream_latency_ms": record.get("upstream_latency_ms"),
        "streaming_ms": record.get("streaming_ms"),
        "total_ms": record.get("total_ms"),
        "stream_outcome": record.get("stream_outcome"),
        "error": record.get("error"),
        "accounting_scope": record.get("accounting_scope"),
        "verified_task_level_consumption": record.get("verified_task_level_consumption"),
    }


def _read_interceptor_records(path: Path) -> InterceptorMeasurement:
    """Read interceptor JSONL without repairing malformed or missing data.

    Provenance, attribution and finalization are checked here, before any
    aggregation: a truncated file, a record without a correlation id, a
    duplicated id or a record that claims task-level consumption is retained
    as a problem instead of being silently repaired.
    """
    if not path.is_file():
        return InterceptorMeasurement()
    try:
        raw = path.read_bytes()
    except OSError:
        return InterceptorMeasurement()
    requests = optimized = bypassed = epoch_compactions = 0
    schema_bytes_saved = grounding_requests = tools_pruned = system_bytes_saved = 0
    successful = 0
    missing = contradicted = malformed_usage = unverified = 0
    input_tokens = output_tokens = cached_input = reasoning = cache_write = 0
    failed = optimization_ms = 0
    active = inactive = malformed = 0
    classification_ms = upstream_ms = streaming_ms = total_ms = latency_records = 0
    unattributed = duplicates = provenance_violations = 0
    totals: list[int] = []
    request_ids: list[str] = []
    seen_ids: set[str] = set()
    outcomes: dict[str, int] = {}
    sanitized_records: list[dict[str, object]] = []
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except json.JSONDecodeError:
            malformed += 1
            continue
        if not isinstance(record, dict):
            malformed += 1
            continue
        requests += 1
        sanitized_records.append(_sanitize_interceptor_record(record))
        request_id = record.get("request_id")
        if isinstance(request_id, str) and request_id:
            request_ids.append(request_id)
            if request_id in seen_ids:
                duplicates += 1
            seen_ids.add(request_id)
        else:
            unattributed += 1
        if (
            record.get("accounting_scope") != INTERCEPTOR_ACCOUNTING_SCOPE
            or record.get("verified_task_level_consumption") is not False
        ):
            provenance_violations += 1
        messages = record.get("optimized_messages")
        if isinstance(messages, int) and not isinstance(messages, bool):
            optimized += messages
        bypassed_raw = record.get("bypassed_messages")
        if isinstance(bypassed_raw, int) and not isinstance(bypassed_raw, bool):
            bypassed += bypassed_raw
        if record.get("epoch_triggered") is True:
            epoch_compactions += 1
        schema_saved_raw = record.get("schema_bytes_saved")
        if isinstance(schema_saved_raw, int) and not isinstance(schema_saved_raw, bool):
            schema_bytes_saved += max(0, schema_saved_raw)
        if record.get("grounding_injected") is True:
            grounding_requests += 1
        pruned_raw = record.get("tools_pruned")
        if isinstance(pruned_raw, int) and not isinstance(pruned_raw, bool):
            tools_pruned += max(0, pruned_raw)
        sys_saved_raw = record.get("system_bytes_saved")
        if isinstance(sys_saved_raw, int) and not isinstance(sys_saved_raw, bool):
            system_bytes_saved += max(0, sys_saved_raw)
        usage = record.get("provider_usage")
        diagnosis = str(usage.get("diagnosis") or "") if isinstance(usage, dict) else ""
        total = usage.get("single_count_total") if isinstance(usage, dict) else None
        if isinstance(usage, dict):
            input_tokens += _nonneg_int(usage.get("input_tokens")) or 0
            output_tokens += _nonneg_int(usage.get("output_tokens")) or 0
            cached_input += _nonneg_int(usage.get("cached_input_tokens")) or 0
            reasoning += _nonneg_int(usage.get("reasoning_tokens")) or 0
            cache_write += _nonneg_int(usage.get("cache_write_input_tokens")) or 0
        if diagnosis == "contradicted":
            contradicted += 1
        elif diagnosis == "malformed":
            malformed_usage += 1
        elif isinstance(total, int) and not isinstance(total, bool):
            totals.append(total)
        else:
            missing += 1
        if diagnosis == "unverified_semantics":
            unverified += 1
        status = record.get("status_code")
        if record.get("error") is not None or not isinstance(status, int) or status >= 400:
            failed += 1
        elif 200 <= status < 300:
            successful += 1
        elapsed = record.get("optimization_ms")
        if isinstance(elapsed, int) and not isinstance(elapsed, bool):
            optimization_ms += elapsed
            active += 1
        elif elapsed is None:
            inactive += 1
        for name in ("classification_ms", "upstream_latency_ms", "streaming_ms", "total_ms"):
            value = _nonneg_int(record.get(name))
            if value is None:
                continue
            if name == "classification_ms":
                classification_ms += value
            elif name == "upstream_latency_ms":
                upstream_ms += value
            elif name == "streaming_ms":
                streaming_ms += value
            else:
                total_ms += value
                latency_records += 1
        outcome = record.get("stream_outcome")
        if isinstance(outcome, str) and outcome:
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
    return InterceptorMeasurement(
        requests=requests,
        successful_requests=successful,
        optimized_messages=optimized,
        bypassed_messages=bypassed,
        provider_totals=tuple(totals),
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached_input,
        reasoning_tokens=reasoning,
        cache_write_input_tokens=cache_write,
        provider_missing=missing,
        provider_contradicted=contradicted,
        provider_malformed=malformed_usage,
        provider_unverified=unverified,
        failed_requests=failed,
        interrupted_requests=sum(
            count for outcome, count in outcomes.items() if outcome != "complete"
        ),
        optimization_ms=optimization_ms,
        optimization_active_records=active,
        optimization_inactive_records=inactive,
        classification_ms=classification_ms,
        upstream_latency_ms=upstream_ms,
        streaming_ms=streaming_ms,
        total_ms=total_ms,
        latency_records=latency_records,
        request_ids=tuple(request_ids),
        unattributed_requests=unattributed,
        duplicate_request_ids=duplicates,
        stream_outcomes=outcomes,
        malformed_records=malformed,
        provenance_violations=provenance_violations,
        record_file_present=True,
        finalized=not raw or raw.endswith(b"\n"),
        record_sha256=hashlib.sha256(raw).hexdigest() if raw else "",
        epoch_compactions=epoch_compactions,
        schema_bytes_saved=schema_bytes_saved,
        grounding_requests=grounding_requests,
        tools_pruned=tools_pruned,
        system_bytes_saved=system_bytes_saved,
        sanitized_records=tuple(sanitized_records),
    )


def _attach_interceptor(record: RunRecord, measurement: InterceptorMeasurement) -> RunRecord:
    record.interceptor_requests = measurement.requests
    record.interceptor_optimized_messages = measurement.optimized_messages
    record.interceptor_bypassed_messages = measurement.bypassed_messages
    record.interceptor_epoch_compactions = measurement.epoch_compactions
    record.interceptor_schema_bytes_saved = measurement.schema_bytes_saved
    record.interceptor_grounding_requests = measurement.grounding_requests
    record.interceptor_tools_pruned = measurement.tools_pruned
    record.interceptor_system_bytes_saved = measurement.system_bytes_saved
    record.interceptor_provider_total = measurement.provider_total
    record.interceptor_input_tokens = measurement.input_tokens
    record.interceptor_output_tokens = measurement.output_tokens
    record.interceptor_cached_input_tokens = measurement.cached_input_tokens
    record.interceptor_reasoning_tokens = measurement.reasoning_tokens
    record.interceptor_cache_write_input_tokens = measurement.cache_write_input_tokens
    record.interceptor_provider_missing = measurement.provider_missing
    record.interceptor_provider_contradicted = measurement.provider_contradicted
    record.interceptor_provider_malformed = measurement.provider_malformed
    record.interceptor_provider_unverified = measurement.provider_unverified
    record.interceptor_failed_requests = measurement.failed_requests
    record.interceptor_interrupted_requests = measurement.interrupted_requests
    record.interceptor_optimization_ms = measurement.optimization_ms
    record.interceptor_classification_ms = measurement.classification_ms
    record.interceptor_upstream_latency_ms = measurement.upstream_latency_ms
    record.interceptor_streaming_ms = measurement.streaming_ms
    record.interceptor_total_ms = measurement.total_ms
    record.interceptor_latency_records = measurement.latency_records
    record.interceptor_request_ids = measurement.request_ids
    record.interceptor_unattributed_requests = measurement.unattributed_requests
    record.interceptor_duplicate_request_ids = measurement.duplicate_request_ids
    record.interceptor_stream_outcomes = dict(measurement.stream_outcomes)
    record.interceptor_malformed_records = measurement.malformed_records
    record.interceptor_provenance_violations = measurement.provenance_violations
    record.interceptor_record_file_present = measurement.record_file_present
    record.interceptor_record_finalized = measurement.finalized
    record.interceptor_record_sha256 = measurement.record_sha256
    return record


def _persist_interceptor_evidence(
    path: Path | None,
    *,
    run_id: str,
    task_id: str,
    arm: str,
    trial: int,
    arm_config: str,
    arm_config_verified: bool | None,
    measurement: InterceptorMeasurement,
) -> None:
    """Append run-attributed, sanitized request-boundary evidence.

    The destination is the host-side evaluation artifact directory, not the
    model-writable workspace. Failed attempts and partial observations are
    preserved as observed.
    """
    if path is None:
        return
    entry = {
        "kind": "terse-interceptor-run-evidence",
        "run_id": run_id,
        "task_id": task_id,
        "arm": arm,
        "trial": trial,
        "arm_config": arm_config,
        "arm_config_verified": arm_config_verified,
        "record_file_present": measurement.record_file_present,
        "record_sha256": measurement.record_sha256,
        "finalized": measurement.finalized,
        "requests": measurement.requests,
        "provider_total": measurement.provider_total,
        "provider_components": {
            "input_tokens": measurement.input_tokens,
            "output_tokens": measurement.output_tokens,
            "cached_input_tokens": measurement.cached_input_tokens,
            "reasoning_tokens": measurement.reasoning_tokens,
            "cache_write_input_tokens": measurement.cache_write_input_tokens,
        },
        "provider_missing": measurement.provider_missing,
        "provider_contradicted": measurement.provider_contradicted,
        "provider_malformed": measurement.provider_malformed,
        "provider_unverified": measurement.provider_unverified,
        "failed_requests": measurement.failed_requests,
        "interrupted_requests": measurement.interrupted_requests,
        "malformed_records": measurement.malformed_records,
        "unattributed_requests": measurement.unattributed_requests,
        "duplicate_request_ids": measurement.duplicate_request_ids,
        "provenance_violations": measurement.provenance_violations,
        "scope": INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
        "records": list(measurement.sanitized_records),
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


def _free_loopback_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_loopback(port: int, process: subprocess.Popen[str], *, timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            detail = process.stderr.read() if process.stderr is not None else ""
            raise RuntimeError(f"interceptor exited early: {detail[-300:]}")
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise TimeoutError(f"interceptor did not listen on 127.0.0.1:{port}")


def _stop_interceptor(process: subprocess.Popen[str]) -> None:
    process.terminate()
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()


def _write_interceptor_config(
    workdir: Path, plan: InterceptorPlan, port: int, *, eval_run_id: str | None = None
) -> None:
    """Project-scoped harness config: verified provider surface plus recovery tool.

    The model-level package override is the verified OpenCode interface that
    selects Chat Completions (the surface the interceptor serves). A catalog
    provider such as ``opencode`` only needs overrides; a custom provider (for
    example a local gateway) is defined in full because the sandbox starts with
    a fresh HOME and no global provider configuration.
    """
    model_entry: dict[str, object] = {"package": CHAT_COMPLETIONS_PACKAGE}
    if plan.temperature is not None:
        model_entry["body"] = {"temperature": plan.temperature}
    provider: dict[str, object] = {
        "settings": {"baseURL": f"http://127.0.0.1:{port}/v1"},
        "models": {plan.model_id: model_entry},
    }
    if plan.provider_id != "opencode":
        provider = {
            "name": plan.provider_id,
            "package": CHAT_COMPLETIONS_PACKAGE,
            **({"env": [plan.provider_env]} if plan.provider_env else {}),
            **provider,
        }
    config = {
        "$schema": "https://opencode.ai/config.json",
        "providers": {plan.provider_id: provider},
        # The hidden title agent makes its own model request. Disable it so the
        # smoke contract sees exactly one request and the matched arms keep a
        # clean request boundary. It does not affect the task.
        "agents": {"title": {"disabled": True}},
        "mcp": {
            "servers": {
                "terse": {
                    "type": "local",
                    "command": [
                        sys.executable,
                        "-m",
                        "terse",
                        "mcp",
                        "--workspace",
                        ".",
                        *(["--eval-run-id", eval_run_id] if eval_run_id else []),
                    ],
                    "cwd": ".",
                    "codemode": False,
                }
            }
        },
    }
    (workdir / "opencode.json").write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")


def _interceptor_arm_configuration(
    workdir: Path, arm: str, plan: InterceptorPlan, record_path: Path, port: int
) -> tuple[str, bool | None]:
    """Observe the arm on disk and in its records, never from the label.

    Verifies the effective model override, the loopback Chat Completions
    endpoint, the recovery server and the absence of any independent tool
    plugin. ``None`` means the arm could not be observed (no records yet).
    """
    baseline, treatment = plan.arm_configs
    expected = treatment if arm == "terse" else baseline
    config_path = workdir / "opencode.json"
    if not config_path.is_file():
        # Not observed is unknown, never a mismatch and never a pass.
        return expected, None
    try:
        config = json.loads(config_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return expected, False
    provider = (config.get("providers") or {}).get(plan.provider_id) or {}
    settings = provider.get("settings") or {}
    models = provider.get("models") or {}
    model_config = models.get(plan.model_id) or {}
    base_url = str(settings.get("baseURL") or "")
    package = model_config.get("package")
    temperature = (model_config.get("body") or {}).get("temperature")
    servers = (config.get("mcp") or {}).get("servers") or {}
    mcp = servers.get("terse") or {}
    command = mcp.get("command") if isinstance(mcp, dict) else None
    effective_model = config.get("model")
    custom_provider = plan.provider_id != "opencode"
    configured = (
        (effective_model is None or effective_model == f"{plan.provider_id}/{plan.model_id}")
        and base_url == f"http://127.0.0.1:{port}/v1"
        and package == CHAT_COMPLETIONS_PACKAGE
        and (not custom_provider or provider.get("package") == CHAT_COMPLETIONS_PACKAGE)
        and (not plan.provider_env or provider.get("env") == [plan.provider_env])
        and (plan.temperature is None or temperature == plan.temperature)
        and set(servers) == {"terse"}
        and mcp.get("type") == "local"
        and isinstance(command, list)
        and "mcp" in command
        and "--workspace" in command
        and mcp.get("cwd") == "."
        and mcp.get("codemode") is False
        # No independent tool plugin may transform the payload.
        and not config.get("plugin")
        and not (workdir / ".opencode" / "plugins").exists()
    )
    measurement = _read_interceptor_records(record_path)
    if measurement.requests == 0:
        return expected, None
    if arm == "terse":
        mode_ok = measurement.optimization_active_records == measurement.requests
    else:
        mode_ok = measurement.optimization_active_records == 0
    observed = (
        configured
        and mode_ok
        and measurement.malformed_records == 0
        and measurement.finalized
        and measurement.unattributed_requests == 0
        and measurement.duplicate_request_ids == 0
        and measurement.provenance_violations == 0
    )
    return expected, bool(observed)


def run_live(
    task: Task,
    arm: str,
    trial: int,
    model: str,
    *,
    env_fingerprint: str = "",
    order_index: int = 0,
    harness_version: str = "",
    timeout_s: int = TIMEOUT_S,
    interceptor: InterceptorPlan | None = None,
    interceptor_evidence: Path | None = None,
) -> RunRecord:
    tmp = Path(tempfile.mkdtemp(prefix=f"terse-eval-{task.task_id}-{arm}-"))
    oracle_root = Path(tempfile.mkdtemp(prefix=f"terse-oracle-{task.task_id}-{arm}-"))
    sandbox_home = Path(tempfile.mkdtemp(prefix=f"terse-sandbox-{task.task_id}-{arm}-"))
    # Request-boundary records live outside the model-writable workspace.
    interceptor_evidence_root = (
        Path(tempfile.mkdtemp(prefix=f"terse-intercept-{task.task_id}-{arm}-"))
        if interceptor is not None
        else None
    )
    interceptor_record = (
        interceptor_evidence_root / "intercept.jsonl"
        if interceptor_evidence_root is not None
        else None
    )
    run_id = f"{task.task_id}-{arm}-{trial}"
    started = time.time()
    arm_config = "baseline"
    arm_config_verified: bool | None = None
    interceptor_process: subprocess.Popen[str] | None = None
    interceptor_port = 0
    interceptor_measurement = InterceptorMeasurement()

    def collect_interceptor() -> None:
        """Stop the relay, read trusted records, verify the arm and persist evidence."""
        nonlocal arm_config, arm_config_verified, interceptor_measurement, interceptor_process
        if interceptor is None or interceptor_record is None:
            return
        if interceptor_process is not None:
            _stop_interceptor(interceptor_process)
            interceptor_process = None
        interceptor_measurement = _read_interceptor_records(interceptor_record)
        arm_config, arm_config_verified = _interceptor_arm_configuration(
            tmp, arm, interceptor, interceptor_record, interceptor_port
        )
        _persist_interceptor_evidence(
            interceptor_evidence,
            run_id=run_id,
            task_id=task.task_id,
            arm=arm,
            trial=trial,
            arm_config=arm_config,
            arm_config_verified=arm_config_verified,
            measurement=interceptor_measurement,
        )

    try:
        task.build(tmp)
        # Authoritative oracle fixtures live outside the model's writable
        # scope for the whole run (C05).
        _snapshot_oracle_fixtures(tmp, oracle_root, task.mutable)
        fixture_hash = _fixture_hash(tmp)
        if interceptor is not None:
            interceptor_port = _free_loopback_port()
            assert interceptor_record is not None
            interceptor_command = [
                sys.executable,
                "-m",
                "terse",
                "intercept",
                "--workspace",
                str(tmp),
                "--upstream",
                interceptor.upstream_url,
                "--port",
                str(interceptor_port),
                "--record",
                str(interceptor_record),
            ]
            if arm == "terse":
                interceptor_command += [
                    "--optimize",
                    "--recovery-surface",
                    interceptor.recovery_surface,
                    # Persist the optimization decisions the evaluator
                    # verifies after the run (workspace store, no content).
                    "--record-decisions",
                ]
                if interceptor.epoch_watermark_tokens is not None:
                    interceptor_command += [
                        "--epoch-watermark-tokens",
                        str(interceptor.epoch_watermark_tokens),
                    ]
                interceptor_command.append(
                    "--active-context" if interceptor.active_context else "--no-active-context"
                )
                interceptor_command.append(
                    "--prune-tools" if interceptor.prune_tools else "--no-prune-tools"
                )
                interceptor_command.append(
                    "--trim-system-prompt"
                    if interceptor.trim_system_prompt
                    else "--no-trim-system-prompt"
                )
                if interceptor.grounding_budget_tokens is not None:
                    interceptor_command += [
                        "--grounding-budget-tokens",
                        str(interceptor.grounding_budget_tokens),
                    ]
            interceptor_process = subprocess.Popen(
                interceptor_command,
                cwd=tmp,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
            )
            _wait_loopback(interceptor_port, interceptor_process)
            _write_interceptor_config(tmp, interceptor, interceptor_port)
            arm_config = (
                interceptor.arm_configs[1] if arm == "terse" else interceptor.arm_configs[0]
            )
            arm_config_verified = None
        else:
            if arm == "terse":
                install_terse_arm(tmp)
            arm_config, arm_config_verified = _arm_configuration(tmp, arm)
        cmd = [
            "opencode",
            "--standalone",
            "run",
            "--archived",
            "--auto",
            "--format",
            "json",
            "-m",
            model,
            prompt_for(task, arm, interceptor=interceptor is not None),
        ]
        # Isolation is mandatory for a live run, and the evidence must match
        # the effective configuration actually being executed: no sandbox, no
        # execution, and no claim from a stale validation.
        isolation = _isolation_evidence()
        if (
            isolation.get("validated") is not True
            or tuple(isolation.get("signature") or ()) != _sandbox_signature()
        ):
            raise RuntimeError(
                "isolation unavailable or not validated for the effective sandbox configuration"
            )
        ready_marker = sandbox_home / ".sandbox-ready"
        sandbox_cmd = _sandbox_argv(
            cmd, workspace=tmp, home=sandbox_home, ready_marker=ready_marker
        )
        env = _sandbox_env(
            home=sandbox_home,
            passthrough=_passthrough_env(),
            extra={
                "TERSE_EVAL_ARM": arm,
                "TERSE_EVAL_RUN_ID": run_id,
                # Evaluation evidence only; identical for both arms.
                "TERSE_EVAL_RECORD_DECISIONS": "1",
            },
        )
        try:
            proc = subprocess.run(
                sandbox_cmd,
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=timeout_s,
                check=False,
                env=env,
            )
        except subprocess.TimeoutExpired as exc:
            # Interrupted subprocess output can arrive as bytes: preserve every
            # observed event instead of discarding partial telemetry (D04).
            raw = exc.stdout if exc.stdout is not None else exc.output
            if isinstance(raw, bytes):
                partial = raw.decode("utf-8", errors="replace")
            elif isinstance(raw, str):
                partial = raw
            else:
                partial = ""
            parsed = parse_opencode_stream(partial, run_id)
            semantics = validate_token_semantics(parsed.events, harness_version)
            modified = _oracle_modified(tmp, oracle_root)
            evidence_started = time.perf_counter()
            evidence = _optimization_evidence(
                arm, partial, tmp, tool_calls=parsed.tool_calls, task=task, run_id=run_id
            )
            instrumentation_s = time.perf_counter() - evidence_started
            if interceptor is not None:
                collect_interceptor()
            timeout_record = _record_from_events(
                task,
                arm,
                trial,
                events=parsed.events,
                tool_calls=parsed.tool_calls,
                correct=False,
                wall_s=time.time() - started,
                error=f"timeout after partial stream ({len(parsed.events)} usage events)"
                + (f"; oracle fixture modified: {modified}" if modified else ""),
                env_fingerprint=env_fingerprint,
                fixture_hash=fixture_hash,
                order_index=order_index,
                interrupted=True,
                oracle_intact=not modified,
                optimization_evidence=evidence,
                stream_complete=False,
                token_semantics_verified=token_semantics_state(semantics),
                token_semantics_detail=_token_semantics_detail(semantics),
                malformed_usage_events=parsed.malformed_usage_events,
                arm_config=arm_config,
                arm_config_verified=arm_config_verified,
                isolated=ready_marker.is_file(),
                instrumentation_s=instrumentation_s,
            )
            return _attach_interceptor(timeout_record, interceptor_measurement)
        wall = time.time() - started
        if interceptor is not None:
            collect_interceptor()
        parsed = parse_opencode_stream(proc.stdout, run_id)
        semantics = validate_token_semantics(parsed.events, harness_version)
        modified = _oracle_modified(tmp, oracle_root)
        oracle_intact = not modified
        correct = (
            proc.returncode == 0
            and oracle_intact
            and task.oracle(tmp, parsed.final_text, oracle_root)
        )
        error = "" if proc.returncode == 0 else f"exit={proc.returncode}"
        if modified:
            error = (error + "; " if error else "") + f"oracle fixture modified: {modified}"
        if arm_config_verified is False:
            error = (error + "; " if error else "") + "arm configuration mismatch"
        evidence_started = time.perf_counter()
        evidence = _optimization_evidence(
            arm, proc.stdout, tmp, tool_calls=parsed.tool_calls, task=task, run_id=run_id
        )
        instrumentation_s = time.perf_counter() - evidence_started
        record = _record_from_events(
            task,
            arm,
            trial,
            events=parsed.events,
            tool_calls=parsed.tool_calls,
            correct=correct,
            wall_s=wall,
            error=error,
            env_fingerprint=env_fingerprint,
            fixture_hash=fixture_hash,
            order_index=order_index,
            oracle_intact=oracle_intact,
            optimization_evidence=evidence,
            stream_complete=parsed.complete,
            token_semantics_verified=token_semantics_state(semantics),
            token_semantics_detail=_token_semantics_detail(semantics),
            malformed_usage_events=parsed.malformed_usage_events,
            arm_config=arm_config,
            arm_config_verified=arm_config_verified,
            isolated=ready_marker.is_file(),
            instrumentation_s=instrumentation_s,
        )
        return _attach_interceptor(record, interceptor_measurement)
    except (OSError, RuntimeError) as exc:
        collect_interceptor()
        failed_record = RunRecord(
            task_id=task.task_id,
            arm=arm,
            trial=trial,
            correct=False,
            total_tokens=None,
            coverage_events=0,
            missing_events=1,
            tool_calls=0,
            wall_s=round(time.time() - started, 3),
            error=str(exc)[:300],
            env_fingerprint=env_fingerprint,
            usage_complete=False,
            usage_state="missing",
            stream_complete=False,
            arm_config=arm_config,
            arm_config_verified=arm_config_verified,
            isolated=None,
            order_index=order_index,
        )
        return _attach_interceptor(failed_record, interceptor_measurement)
    finally:
        if interceptor_process is not None:
            _stop_interceptor(interceptor_process)
        shutil.rmtree(tmp, ignore_errors=True)
        shutil.rmtree(oracle_root, ignore_errors=True)
        shutil.rmtree(sandbox_home, ignore_errors=True)
        if interceptor_evidence_root is not None:
            shutil.rmtree(interceptor_evidence_root, ignore_errors=True)


_BYPASS_REASONS = (
    "small output bypass",
    "unsupported",
    "no net benefit",
    "sensitive",
    "recovery unavailable",
    "format",
)


def _blob_digest(ref: object) -> str | None:
    if isinstance(ref, str):
        match = re.fullmatch(r"blob:([0-9a-f]{64})", ref)
        if match:
            return match.group(1)
    return None


def _optimization_evidence(
    arm: str,
    stdout: str,
    workspace: Path,
    *,
    tool_calls: int = 0,
    task: Task | None = None,
    run_id: str | None = None,
) -> tuple[tuple[str, str], ...]:
    """Per-event state from recorded decisions, never a binary guess.

    States: verified (the event happened and its outcome was independently
    checked), bypass_intentional (admission correctly declined), unavailable
    (the mechanism could not run), failure (it ran and produced invalid
    evidence), not_invoked (run-correlated telemetry active, 0 calls), unknown
    (no telemetry either way). A correct bypass is not a failure, a nonempty
    context bundle is not adequate context, and a retained snapshot is not
    successful recovery (D05/E03).
    """
    if arm != "terse":
        return ()
    precedence = {
        "unknown": 1,
        "not_invoked": 2,
        "unavailable": 3,
        "bypass_intentional": 4,
        "verified": 5,
        "failure": 6,
    }
    states: dict[str, str] = {}

    def note(mechanism: str, state: str) -> None:
        current = states.get(mechanism)
        if current is None or precedence[state] > precedence[current]:
            states[mechanism] = state

    store = None
    events: list[dict[str, object]] = []
    recovery_events: list[dict[str, object]] = []
    try:
        from terse.storage import WorkspaceStore

        store = WorkspaceStore(workspace)
        events = store.list_usage_events(kind="optimization")
        recovery_events = store.list_usage_events(kind="recovery")
    except Exception:  # noqa: BLE001 - unreadable evidence is not a pass
        store = None
    run_recovery = [e for e in recovery_events if run_id is None or e.get("run_id") == run_id]
    for event in events:
        mechanism = str(event.get("mechanism") or "")
        if mechanism == "context_compilation":
            items = event.get("items")
            relpaths = tuple(str(p) for p in event.get("relpaths") or ())
            sufficiency = str(event.get("sufficiency") or "")
            expected = task.context_expects if task is not None else ()
            invoked = isinstance(items, int) and items > 0
            if not invoked:
                note("context_compilation", "unknown")
                note("context_delivery", "unknown")
                note("context_sufficiency", "unknown")
            elif not expected or not relpaths:
                # Nonempty is not adequate, and without an independent
                # expectation or a recorded delivery surface there is nothing
                # to check. Rebuilding the bundle after the run cannot prove
                # what was delivered during it.
                note("context_compilation", "unknown")
                note("context_delivery", "unknown")
                note("context_sufficiency", "unknown")
            elif all(rel in relpaths for rel in expected):
                note("context_delivery", "verified")
                note("context_compilation", "verified")
                note(
                    "context_sufficiency",
                    "verified" if sufficiency == "sufficient_for_declared_scope" else "unknown",
                )
            else:
                note("context_delivery", "failure")
                note("context_compilation", "failure")
                note("context_sufficiency", "unknown")
        elif mechanism == "grounding_pack":
            if str(event.get("action") or "") == "inject":
                note("grounding_pack", "verified")
        elif mechanism in ("tool_output_reduction", "history_compaction"):
            action = str(event.get("action") or "")
            diagnostics = " ".join(str(d) for d in event.get("diagnostics") or ())
            recover_ref = event.get("recover_ref")
            if action == "transform":
                digest = _blob_digest(recover_ref)
                blob = store.get_blob(digest) if store is not None and digest else None
                original_sha = str(event.get("original_sha256") or "")
                note(mechanism, "verified" if blob is not None else "failure")
                if blob is not None and original_sha:
                    note(
                        "original_retained",
                        "verified"
                        if hashlib.sha256(blob).hexdigest() == original_sha
                        else "failure",
                    )
                else:
                    note("original_retained", "failure")
                if recover_ref:
                    note("recovery_available", "verified" if blob is not None else "failure")
                    recovered = _recover_exact(workspace, str(recover_ref))
                    if (
                        recovered is not None
                        and blob is not None
                        and recovered == blob
                        and (
                            not original_sha
                            or hashlib.sha256(recovered).hexdigest() == original_sha
                        )
                    ):
                        note("recovery_verified_post_run", "verified")
                    else:
                        note("recovery_verified_post_run", "failure")
                    if any(e.get("status") == "ok" for e in run_recovery):
                        note("recovery_invoked", "verified")
                    elif any(e.get("status") for e in run_recovery):
                        note("recovery_invoked", "failure")
                    elif run_id is not None:
                        note("recovery_invoked", "not_invoked")
                    else:
                        note("recovery_invoked", "unknown")
                else:
                    note("recovery_available", "unavailable")
                    note("recovery_verified_post_run", "unavailable")
                    note("recovery_invoked", "unavailable")
            elif action == "pass":
                if "retention failed" in diagnostics:
                    note(mechanism, "failure")
                elif any(reason in diagnostics for reason in _BYPASS_REASONS):
                    note(mechanism, "bypass_intentional")
                else:
                    note(mechanism, "unknown")
    if not states:
        # A marker alone can be echoed; without a recorded decision it is not
        # evidence of transformation or retention.
        if "terse-filtered:" in stdout:
            note("tool_output_reduction", "unavailable")
            note("original_retained", "unknown")
        elif tool_calls > 0:
            note("tool_output_reduction", "unavailable")
        else:
            note("tool_output_reduction", "unknown")
    return tuple(sorted(states.items()))


_TARGET_EVIDENCE = {"recovery": "recovery_verified_post_run"}


def _evidence_key(target: str) -> str:
    """Map a declared target to the evidence that actually proves it.

    ``recovery`` maps to exact post-run recovery verification. Model-issued
    recovery remains a separate UNKNOWN state without run-correlated
    telemetry; it is never inferred from the evaluator's own invocation.
    """
    return _TARGET_EVIDENCE.get(target, target)


def _optimization_predicate(
    records: list[RunRecord], tasks: list[Task] | None = None
) -> bool | None:
    """Whether the targeted mechanisms were actually exercised where applicable.

    `tasks` scopes only the *reporting* of pilot evidence; the AC-14 predicate
    always uses the full declared workload set.
    """
    scope = tasks if tasks is not None else TASKS
    terse_runs = [r for r in records if r.arm == "terse" and not r.synthetic]
    if not terse_runs:
        return None
    all_states = [(m, s) for r in terse_runs for m, s in r.optimization_evidence]
    if any(state == "failure" for _mechanism, state in all_states):
        return False
    task_by_id = {t.task_id: t for t in ALL_TASKS}
    for task in scope:
        runs = [r for r in terse_runs if r.task_id == task.task_id]
        if not runs:
            return None
        if task.expect_bypass:
            if not any(
                dict(r.optimization_evidence).get("tool_output_reduction") == "bypass_intentional"
                or (
                    r.tool_calls == 0
                    and dict(r.optimization_evidence).get("grounding_pack") == "verified"
                )
                for r in runs
            ):
                return None
            continue
        for target in task.optimization_targets:
            if not any(
                dict(r.optimization_evidence).get(_evidence_key(target)) == "verified" for r in runs
            ):
                return None
    covered = {m for m, s in all_states if s == "verified"}
    required = {
        _evidence_key(target)
        for task in scope
        if not task.expect_bypass
        for target in task.optimization_targets
    }
    if not required <= covered:
        return None
    for run in terse_runs:
        task = task_by_id.get(run.task_id)
        if task is None or task.expect_bypass:
            continue
        evidence = dict(run.optimization_evidence)
        if any(
            evidence.get(_evidence_key(target)) != "verified"
            for target in task.optimization_targets
        ):
            return None  # unavailable/unknown/bypass on an applicable run blocks
    return True


@dataclass
class ArmSummary:
    scheduled: int = 0
    accepted: int = 0
    total_tokens: int = 0  # observed sum, possibly including partial streams
    complete_tokens: int = 0
    partial_tokens: int = 0
    missing_token_runs: int = 0
    tool_calls: int = 0
    wall_s_total: float = 0.0
    instrumentation_s: float = 0.0
    tokens_per_accepted: float | None = None
    coverage: float = 0.0
    usage_complete: bool = False
    usage_states: dict[str, int] = field(default_factory=dict)

    @classmethod
    def from_records(cls, records: list[RunRecord]) -> ArmSummary:
        total = sum(r.total_tokens or 0 for r in records)
        accepted = sum(1 for r in records if r.correct)
        complete = [r for r in records if r.usage_complete and r.total_tokens is not None]
        complete_tokens = sum(r.total_tokens or 0 for r in complete)
        usage_complete = bool(records) and len(complete) == len(records)
        usage_states = {
            state: sum(1 for r in records if r.usage_state == state)
            for state in ("missing", "partial", "measured", "estimated")
            if any(r.usage_state == state for r in records)
        }
        return cls(
            scheduled=len(records),
            accepted=accepted,
            total_tokens=total,
            complete_tokens=complete_tokens,
            partial_tokens=total - complete_tokens,
            missing_token_runs=sum(1 for r in records if r.total_tokens is None),
            tool_calls=sum(r.tool_calls for r in records),
            wall_s_total=round(sum(r.wall_s for r in records), 3),
            instrumentation_s=round(sum(r.instrumentation_s for r in records), 4),
            # An incomplete total is never reported as measured consumption.
            tokens_per_accepted=(
                tokens_per_accepted(float(total), accepted) if usage_complete else None
            ),
            coverage=(len(complete) / len(records)) if records else 0.0,
            usage_complete=usage_complete,
            usage_states=usage_states,
        )


def _tri(value: bool | None) -> str:
    return "unknown" if value is None else ("ok" if value else "violated")


def _paired_saving_ci(
    records: list[RunRecord], *, seed: int, iterations: int = 2000
) -> tuple[float, float] | None:
    """Deterministic stratified paired bootstrap for the primary objective.

    The objective is total attributable tokens (failed attempts included)
    divided by accepted completed tasks, per arm, and the relative
    difference between arms. Matched (task, trial) pairs are resampled with
    replacement inside each workload stratum, preserving stratum sizes, and
    both arms of a sampled pair move together. Returns None when usage is
    incomplete or there is not enough within-stratum evidence: a positive
    point estimate alone is never uncertainty.
    """
    pairs: dict[tuple[str, int], dict[str, RunRecord]] = {}
    for r in records:
        pairs.setdefault((r.task_id, r.trial), {})[r.arm] = r
    strata: dict[str, list[tuple[int, int, bool, bool]]] = {}
    for _key, arms in sorted(pairs.items()):
        if set(arms) != {"native", "terse"}:
            return None
        native_run, terse_run = arms["native"], arms["terse"]
        if (
            native_run.total_tokens is None
            or terse_run.total_tokens is None
            or not native_run.usage_complete
            or not terse_run.usage_complete
        ):
            return None
        strata.setdefault(native_run.task_id, []).append(
            (
                native_run.total_tokens,
                terse_run.total_tokens,
                native_run.correct,
                terse_run.correct,
            )
        )
    total_pairs = sum(len(pool) for pool in strata.values())
    if total_pairs < 5:
        return None
    # One pair per stratum has no within-stratum variation: a bootstrap there
    # would report zero width and call a point estimate significant.
    if any(len(pool) < 2 for pool in strata.values()):
        return None
    rng = random.Random(seed)
    estimates: list[float] = []
    undefined = 0
    for _ in range(iterations):
        sample: list[tuple[int, int, bool, bool]] = []
        for task_id in sorted(strata):
            pool = strata[task_id]
            sample.extend(pool[rng.randrange(len(pool))] for _ in range(len(pool)))
        native_tokens = sum(p[0] for p in sample)
        terse_tokens = sum(p[1] for p in sample)
        native_accepted = sum(1 for p in sample if p[2])
        terse_accepted = sum(1 for p in sample if p[3])
        if native_accepted == 0 or terse_accepted == 0:
            undefined += 1  # zero accepted tasks: ratio is undefined, never 0
            continue
        native_ratio = native_tokens / native_accepted
        if native_ratio <= 0:
            undefined += 1
            continue
        terse_ratio = terse_tokens / terse_accepted
        estimates.append(1.0 - terse_ratio / native_ratio)
    if len(estimates) < max(5, iterations // 2):
        return None  # too many undefined samples: no fabricated interval
    estimates.sort()
    return (
        estimates[int(0.025 * len(estimates))],
        estimates[min(len(estimates) - 1, int(0.975 * len(estimates)))],
    )


def _mean_pair_saving(records: list[RunRecord]) -> float | None:
    """Secondary descriptive metric: mean per-pair percentage saving."""
    pairs: dict[tuple[str, int], dict[str, RunRecord]] = {}
    for r in records:
        pairs.setdefault((r.task_id, r.trial), {})[r.arm] = r
    diffs: list[float] = []
    for _key, arms in sorted(pairs.items()):
        if set(arms) != {"native", "terse"}:
            continue
        native_run, terse_run = arms["native"], arms["terse"]
        if (
            native_run.total_tokens is None
            or terse_run.total_tokens is None
            or not native_run.usage_complete
            or not terse_run.usage_complete
            or native_run.total_tokens <= 0
        ):
            continue
        diffs.append((native_run.total_tokens - terse_run.total_tokens) / native_run.total_tokens)
    return sum(diffs) / len(diffs) if diffs else None


def _interceptor_latency(runs: list[RunRecord]) -> dict[str, Any]:
    records = sum(r.interceptor_latency_records for r in runs)
    return {
        "records_with_latency": records,
        "total_ms": sum(r.interceptor_total_ms for r in runs),
        "upstream_ms": sum(r.interceptor_upstream_latency_ms for r in runs),
        "streaming_ms": sum(r.interceptor_streaming_ms for r in runs),
        "classification_ms": sum(r.interceptor_classification_ms for r in runs),
        "optimization_ms": sum(r.interceptor_optimization_ms for r in runs),
        "mean_total_ms": (
            round(sum(r.interceptor_total_ms for r in runs) / records, 3) if records else None
        ),
    }


def _interceptor_run_complete(run: RunRecord) -> bool:
    """Complete, trustworthy request-boundary usage for one run."""
    return (
        run.interceptor_record_file_present
        and run.interceptor_provider_total is not None
        and run.interceptor_provider_missing == 0
        and run.interceptor_provider_contradicted == 0
        and run.interceptor_provider_malformed == 0
        and run.interceptor_record_finalized
        and run.interceptor_malformed_records == 0
        and run.interceptor_unattributed_requests == 0
        and run.interceptor_duplicate_request_ids == 0
        and run.interceptor_provenance_violations == 0
    )


def _interceptor_arm_summary(runs: list[RunRecord]) -> dict[str, Any]:
    """Provider-observed request-boundary totals for one arm.

    Only provider-reported usage produces a token total. Harness estimates and
    byte reductions are never substituted for it. Failed attempts stay in the
    total and their observed consumption is reported separately.
    """
    measured = [r for r in runs if not r.synthetic]
    accepted = sum(1 for r in measured if r.correct)
    missing = sum(r.interceptor_provider_missing for r in measured)
    contradicted = sum(r.interceptor_provider_contradicted for r in measured)
    malformed = sum(r.interceptor_provider_malformed for r in measured)
    complete = bool(measured) and all(_interceptor_run_complete(r) for r in measured)
    failed_runs = [r for r in measured if not r.correct]
    failed_total = sum(
        r.interceptor_provider_total
        for r in failed_runs
        if r.interceptor_provider_total is not None
    )
    provider_total = sum(r.interceptor_provider_total or 0 for r in measured) if complete else None
    requests = sum(r.interceptor_requests for r in measured)
    components = {
        "input_tokens": sum(r.interceptor_input_tokens for r in measured),
        "output_tokens": sum(r.interceptor_output_tokens for r in measured),
        "cached_input_tokens": sum(r.interceptor_cached_input_tokens for r in measured),
        "reasoning_tokens": sum(r.interceptor_reasoning_tokens for r in measured),
        "cache_write_input_tokens": sum(r.interceptor_cache_write_input_tokens for r in measured),
    }
    recovery: dict[str, int] = {}
    for r in measured:
        for mechanism, state in r.optimization_evidence:
            if mechanism.startswith("recovery_"):
                recovery[f"{mechanism}:{state}"] = recovery.get(f"{mechanism}:{state}", 0) + 1
    return {
        "scope": INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
        "runs": len(measured),
        "requests": requests,
        "provider_reported_total_observed": provider_total,
        "provider_total_complete": complete,
        "accepted_tasks": accepted,
        # Request-boundary ratio only; not verified task-level consumption.
        "observed_tokens_per_accepted_task": (
            provider_total / accepted if provider_total is not None and accepted else None
        ),
        # Provider-reported components stay separate: their semantics are not
        # established for an arbitrary OpenAI-compatible gateway.
        "provider_component_totals": components,
        "observed_input_tokens_per_request": (
            components["input_tokens"] / requests if requests else None
        ),
        "uncached_input_tokens": max(
            0, components["input_tokens"] - components["cached_input_tokens"]
        ),
        "cache_hit_ratio": (
            components["cached_input_tokens"] / components["input_tokens"]
            if components["input_tokens"] > 0
            else None
        ),
        "requests_per_task": (requests / len(measured) if measured else None),
        "epoch_compactions": sum(r.interceptor_epoch_compactions for r in measured),
        "schema_bytes_saved": sum(r.interceptor_schema_bytes_saved for r in measured),
        "grounding_requests": sum(r.interceptor_grounding_requests for r in measured),
        "tools_pruned": sum(r.interceptor_tools_pruned for r in measured),
        "system_bytes_saved": sum(r.interceptor_system_bytes_saved for r in measured),
        "failed_tasks": len(failed_runs),
        "failed_task_provider_total_observed": failed_total,
        "failed_task_provider_usage_missing": sum(
            1 for r in failed_runs if r.interceptor_provider_total is None
        ),
        "provider_usage_missing": missing,
        "provider_usage_contradicted": contradicted,
        "provider_usage_malformed": malformed,
        "provider_usage_unverified_semantics": sum(
            r.interceptor_provider_unverified for r in measured
        ),
        "failed_requests": sum(r.interceptor_failed_requests for r in measured),
        "interrupted_requests": sum(r.interceptor_interrupted_requests for r in measured),
        "stream_outcomes": {
            outcome: sum(r.interceptor_stream_outcomes.get(outcome, 0) for r in measured)
            for outcome in sorted({o for r in measured for o in r.interceptor_stream_outcomes})
        },
        "optimization_overhead_ms": sum(r.interceptor_optimization_ms for r in measured),
        "optimized_messages": sum(r.interceptor_optimized_messages for r in measured),
        "bypassed_messages": sum(r.interceptor_bypassed_messages for r in measured),
        "recovery_activity": recovery,
        "latency": _interceptor_latency(measured),
    }


def _interceptor_matched_pairs(
    records: list[RunRecord], plan: InterceptorPlan
) -> tuple[dict[tuple[str, int], dict[str, RunRecord]], dict[str, list[str]]]:
    """Unique (workload, trial) identities with one consistent run per arm.

    A duplicated arm, an arm without its counterpart, an unknown workload or a
    record whose on-disk configuration was not verified is rejected from every
    valid comparison instead of being silently overwritten or dropped.
    """
    baseline, treatment = plan.arm_configs
    expected = {"native": baseline, "terse": treatment}
    known_tasks = {task.task_id for task in ALL_TASKS}
    grouped: dict[tuple[str, int], list[RunRecord]] = {}
    for record in records:
        if record.synthetic:
            continue
        grouped.setdefault((record.task_id, record.trial), []).append(record)
    pairs: dict[tuple[str, int], dict[str, RunRecord]] = {}
    rejected: dict[str, list[str]] = {
        "duplicate": [],
        "unmatched": [],
        "configuration_inconsistent": [],
    }
    for key, group in sorted(grouped.items()):
        label = f"{key[0]}:{key[1]}"
        arms = [record.arm for record in group]
        if len(arms) != len(set(arms)):
            rejected["duplicate"].append(label)
            continue
        if key[0] not in known_tasks or set(arms) != {"native", "terse"}:
            rejected["unmatched"].append(label)
            continue
        by_arm = {record.arm: record for record in group}
        if any(
            record.arm_config_verified is not True or record.arm_config != expected[record.arm]
            for record in by_arm.values()
        ):
            rejected["configuration_inconsistent"].append(label)
            continue
        pairs[key] = by_arm
    return pairs, rejected


def _interceptor_paired_ci(
    records: list[RunRecord], plan: InterceptorPlan, *, seed: int, iterations: int = 2000
) -> tuple[float, float] | None:
    """Paired bootstrap over provider totals; None unless evidence is complete.

    Matched (task, trial) pairs are resampled within each workload stratum, and
    both arms move together. The objective is the same one the point estimate
    reports: provider-reported tokens / correctly accepted tasks.
    """
    pairs, rejected = _interceptor_matched_pairs(records, plan)
    if any(rejected.values()):
        return None
    strata: dict[str, list[tuple[int, int, bool, bool]]] = {}
    for _key, arms in sorted(pairs.items()):
        native_run, terse_run = arms["native"], arms["terse"]
        if not _interceptor_run_complete(native_run) or not _interceptor_run_complete(terse_run):
            return None
        strata.setdefault(native_run.task_id, []).append(
            (
                native_run.interceptor_provider_total or 0,
                terse_run.interceptor_provider_total or 0,
                native_run.correct,
                terse_run.correct,
            )
        )
    total_pairs = sum(len(pool) for pool in strata.values())
    if total_pairs < 5 or any(len(pool) < 2 for pool in strata.values()):
        return None
    rng = random.Random(seed)
    estimates: list[float] = []
    undefined = 0
    for _ in range(iterations):
        sample: list[tuple[int, int, bool, bool]] = []
        for task_id in sorted(strata):
            pool = strata[task_id]
            sample.extend(pool[rng.randrange(len(pool))] for _ in range(len(pool)))
        native_tokens = sum(p[0] for p in sample)
        terse_tokens = sum(p[1] for p in sample)
        native_accepted = sum(1 for p in sample if p[2])
        terse_accepted = sum(1 for p in sample if p[3])
        if native_accepted == 0 or terse_accepted == 0 or native_tokens <= 0:
            undefined += 1
            continue
        native_ratio = native_tokens / native_accepted
        terse_ratio = terse_tokens / terse_accepted
        estimates.append(1.0 - terse_ratio / native_ratio)
    if len(estimates) < max(5, iterations // 2):
        return None
    estimates.sort()
    return (
        estimates[int(0.025 * len(estimates))],
        estimates[min(len(estimates) - 1, int(0.975 * len(estimates)))],
    )


def _interceptor_effectiveness(
    records: list[RunRecord],
    plan: InterceptorPlan,
    *,
    seed: int,
    planned_pairs: set[tuple[str, int]] | None = None,
) -> dict[str, Any]:
    """Matched per-arm effectiveness from provider-observed totals only.

    The point estimate and the bootstrap interval share one objective:
    provider-reported tokens / correctly accepted tasks. Raw token totals are
    reported separately as descriptive evidence. Identities are unique
    (workload, trial) pairs; duplicated, unmatched or configuration-inconsistent
    records are rejected from every valid comparison.
    """
    baseline, treatment = plan.arm_configs
    observed = [r for r in records if not r.synthetic]
    pairs, rejected = _interceptor_matched_pairs(observed, plan)
    complete_pairs = {
        key: arms
        for key, arms in pairs.items()
        if _interceptor_run_complete(arms["native"]) and _interceptor_run_complete(arms["terse"])
    }
    planned = set(planned_pairs) if planned_pairs is not None else None
    observed_identities = {(r.task_id, r.trial) for r in observed}
    missing_pairs = sorted(planned - observed_identities) if planned is not None else []
    unexpected_pairs = sorted(observed_identities - planned) if planned is not None else []
    rejected_count = sum(len(labels) for labels in rejected.values())

    per_workload: dict[str, Any] = {}
    valid_workloads: list[str] = []
    incomplete_workloads: dict[str, list[str]] = {}
    for task in ALL_TASKS:
        runs = [r for r in observed if r.task_id == task.task_id]
        if not runs:
            continue
        task_pairs = {key: arms for key, arms in pairs.items() if key[0] == task.task_id}
        task_rejected = [
            label
            for labels in rejected.values()
            for label in labels
            if label.startswith(f"{task.task_id}:")
        ]
        task_planned = (
            {key for key in planned if key[0] == task.task_id} if planned is not None else None
        )
        arms = {
            baseline: _interceptor_arm_summary([r for r in runs if r.arm == "native"]),
            treatment: _interceptor_arm_summary([r for r in runs if r.arm == "terse"]),
        }
        matched = {
            baseline: _interceptor_arm_summary([pair["native"] for pair in task_pairs.values()]),
            treatment: _interceptor_arm_summary([pair["terse"] for pair in task_pairs.values()]),
        }
        problems: list[str] = []
        if task_rejected:
            problems.append("duplicate, unmatched or configuration-inconsistent identities")
        if not task_pairs:
            problems.append("no matched pairs")
        elif task_planned is not None and set(task_pairs) != task_planned:
            problems.append("planned trials incomplete")
        for name, summary in matched.items():
            if summary["runs"] == 0:
                problems.append(f"{name}: no matched runs")
            elif not summary["provider_total_complete"]:
                problems.append(f"{name}: provider usage incomplete")
            elif summary["accepted_tasks"] == 0:
                problems.append(f"{name}: no accepted tasks")
        comparison: dict[str, Any]
        if problems:
            incomplete_workloads[task.task_id] = problems
            comparison = {
                "state": "incomplete",
                "label": "incomplete_comparison",
                "problems": problems,
                "uncertainty": "not_estimated: evidence is incomplete",
            }
        else:
            native_total = matched[baseline]["provider_reported_total_observed"]
            terse_total = matched[treatment]["provider_reported_total_observed"]
            assert native_total is not None and terse_total is not None
            native_accepted = matched[baseline]["accepted_tasks"]
            terse_accepted = matched[treatment]["accepted_tasks"]
            native_ratio = native_total / native_accepted
            terse_ratio = terse_total / terse_accepted
            valid_workloads.append(task.task_id)
            comparison = {
                "state": "valid",
                "label": "valid_matched_workload",
                "matched_pairs": len(task_pairs),
                "primary_metric": {
                    "baseline_tokens_per_accepted_task": native_ratio,
                    "treatment_tokens_per_accepted_task": terse_ratio,
                    "relative_reduction": (
                        1 - terse_ratio / native_ratio if native_ratio else None
                    ),
                },
                "descriptive_provider_total_delta": native_total - terse_total,
                "uncertainty": (
                    "not_estimated_per_workload: see "
                    "matched_comparison.primary_metric.paired_bootstrap_ci95"
                ),
            }
        per_workload[task.task_id] = {
            "arms": arms,
            "matched": matched,
            "comparison": comparison,
        }

    raw_ci = _interceptor_paired_ci(records, plan, seed=seed)
    ci = None if planned is not None and (missing_pairs or unexpected_pairs) else raw_ci
    matched_arms = {
        baseline: _interceptor_arm_summary([pair["native"] for pair in complete_pairs.values()]),
        treatment: _interceptor_arm_summary([pair["terse"] for pair in complete_pairs.values()]),
    }
    native_total = matched_arms[baseline]["provider_reported_total_observed"]
    terse_total = matched_arms[treatment]["provider_reported_total_observed"]
    native_accepted = matched_arms[baseline]["accepted_tasks"]
    terse_accepted = matched_arms[treatment]["accepted_tasks"]
    native_ratio = (
        native_total / native_accepted if native_total is not None and native_accepted else None
    )
    terse_ratio = (
        terse_total / terse_accepted if terse_total is not None and terse_accepted else None
    )
    primary_reduction: float | None = None
    if rejected_count == 0 and native_ratio and terse_ratio is not None:
        primary_reduction = 1 - terse_ratio / native_ratio

    if planned is not None and (missing_pairs or unexpected_pairs):
        schedule_state = "incomplete_planned_schedule"
    elif rejected_count or len(complete_pairs) != len(pairs):
        schedule_state = "incomplete_matched_sample"
    elif planned is not None:
        schedule_state = "completed_matched_sample"
    else:
        schedule_state = "unknown_planned_schedule"

    if rejected_count:
        label = "rejected_matched_identities"
    elif schedule_state == "incomplete_planned_schedule":
        label = "incomplete_planned_schedule"
    elif schedule_state == "incomplete_matched_sample":
        label = "incomplete_matched_sample"
    elif primary_reduction is None:
        label = "incomplete_primary_metric"
    elif ci is None:
        label = "matched_sample_insufficient_for_ci"
    else:
        label = "descriptive_matched"

    return {
        "scope": INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
        "substitutions": {"byte_reduction_used": False, "harness_estimates_used": False},
        "arms": {
            baseline: _interceptor_arm_summary([r for r in observed if r.arm == "native"]),
            treatment: _interceptor_arm_summary([r for r in observed if r.arm == "terse"]),
        },
        "per_workload": per_workload,
        "matched_comparison": {
            "objective": "observed provider-reported tokens / correctly accepted tasks",
            "scope": INTERCEPTOR_ACCOUNTING_SCOPE,
            "verified_task_level_consumption": False,
            "schedule": {
                "state": schedule_state,
                "planned_pairs": len(planned) if planned is not None else None,
                "observed_identities": len(observed_identities),
                "valid_matched_pairs": len(pairs),
                "complete_matched_pairs": len(complete_pairs),
                "missing_pairs": [f"{task}:{trial}" for task, trial in missing_pairs],
                "unexpected_pairs": [f"{task}:{trial}" for task, trial in unexpected_pairs],
                "rejected": rejected,
            },
            "valid_workloads": valid_workloads,
            "incomplete_workloads": incomplete_workloads,
            "primary_metric": {
                "objective": "provider_reported_tokens / accepted_tasks",
                "baseline": {
                    "provider_total": native_total,
                    "accepted_tasks": native_accepted,
                    "tokens_per_accepted_task": native_ratio,
                },
                "treatment": {
                    "provider_total": terse_total,
                    "accepted_tasks": terse_accepted,
                    "tokens_per_accepted_task": terse_ratio,
                },
                "relative_reduction": primary_reduction,
                "paired_bootstrap_ci95": list(ci) if ci is not None else None,
                "label": label,
            },
            "descriptive_raw_tokens": {
                "baseline_provider_total": native_total,
                "treatment_provider_total": terse_total,
                "delta": (
                    native_total - terse_total
                    if native_total is not None and terse_total is not None
                    else None
                ),
                "note": "descriptive only; raw totals are not the primary metric",
            },
        },
    }


_MICROBENCH_COMMANDS: dict[str, tuple[str, ...]] = {
    "investigate-failure": ("python3", "-m", "pytest", "-v", "test_alloc.py", "."),
    "recover-evidence": ("python3", "-m", "pytest", "-v", "test_suite.py", "."),
    "verbose-test-fix": ("python3", "-m", "pytest", "-v", "tests/test_calc_engine.py"),
}


def compiler_microbench() -> dict[str, Any]:
    """Deterministic compiler effect on the tasks' real tool output, no model.

    Exact model requests are not replayed: interceptor records deliberately
    contain no prompt or tool content. The same fixture commands are re-run and
    their outputs passed through the real filter with blob retention, isolating
    reduction from model behavior while preserving original bytes for exact
    recovery.
    """
    from terse.application import TerseService
    from terse.core.interception import CompilationPolicy, plan_compilation
    from terse.core.measurement import estimate_tokens
    from terse.core.optimization import (
        compact_aged_tool_result,
        compact_read_result,
        extract_query_terms,
    )
    from terse.core.protocols import apply_patches, decode_request, verify_protocol_request

    task_by_id = {task.task_id: task for task in ALL_TASKS}
    results: dict[str, Any] = {}
    for task_id, command in _MICROBENCH_COMMANDS.items():
        with tempfile.TemporaryDirectory(prefix=f"terse-microbench-{task_id}-") as tmp:
            workspace = Path(tmp)
            task = task_by_id[task_id]
            task.build(workspace)
            proc = subprocess.run(
                command, cwd=workspace, capture_output=True, text=True, timeout=120
            )
            output = proc.stdout + proc.stderr
            query_terms = list(extract_query_terms([task.prompt]))
            service = TerseService(workspace, snapshot_blobs=True, record_decisions=True)
            reply = service.filter_tool_output(
                {
                    "tool": "bash",
                    "command": " ".join(command),
                    "output": output,
                    "status": "success" if proc.returncode == 0 else "failure",
                    "exit_code": proc.returncode,
                    "snapshot_original": True,
                    "query_terms": query_terms,
                }
            )
            reduced = str(reply.get("output") or "")
            ref = reply.get("recover_ref")
            recovered = service.recover(ref) if isinstance(ref, str) and ref else None
            original_bytes = len(output.encode())
            reduced_bytes = len(reduced.encode())
            entry: dict[str, Any] = {
                "suite": task.suite,
                "command": " ".join(command),
                "exit_code": proc.returncode,
                "action": reply.get("action"),
                "omitted_lines": reply.get("omitted_lines"),
                "original_bytes": original_bytes,
                "reduced_bytes": reduced_bytes,
                "byte_reduction": original_bytes - reduced_bytes,
                "original_token_estimate": estimate_tokens(original_bytes),
                "reduced_token_estimate": estimate_tokens(reduced_bytes),
                "recovery_verified": bool(
                    recovered is not None
                    and recovered.status == "ok"
                    and recovered.data == output.encode()
                ),
            }
            if task_id == "recover-evidence":
                entry["query_evidence_preserved"] = "test_zebra_quota_marker" in reduced
            results[task_id] = entry

    # Multi-turn supersession + epoch age-out microbenchmark on multi-file-refactor.
    with tempfile.TemporaryDirectory(prefix="terse-microbench-multiturn-") as tmp:
        workspace = Path(tmp)
        task = task_by_id["multi-file-refactor"]
        task.build(workspace)
        service = TerseService(workspace, snapshot_blobs=True, record_decisions=True)
        models_txt = (workspace / "app/models.py").read_text(encoding="utf-8")
        pricing_txt = (workspace / "app/pricing.py").read_text(encoding="utf-8")
        checkout_txt = (workspace / "app/checkout.py").read_text(encoding="utf-8")
        payload: dict[str, object] = {
            "model": "m",
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": task.prompt},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": "app/models.py"}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c1", "content": models_txt},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c2",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": "app/pricing.py"}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c2", "content": pricing_txt},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c3",
                            "type": "function",
                            "function": {
                                "name": "edit_file",
                                "arguments": json.dumps({"path": "app/pricing.py"}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c3", "content": "ok"},
                {
                    "role": "assistant",
                    "tool_calls": [
                        {
                            "id": "c4",
                            "type": "function",
                            "function": {
                                "name": "read_file",
                                "arguments": json.dumps({"path": "app/checkout.py"}),
                            },
                        }
                    ],
                },
                {"role": "tool", "tool_call_id": "c4", "content": checkout_txt},
            ],
        }
        conv = decode_request("chat_completions", payload)
        plan = plan_compilation(
            conv, policy=CompilationPolicy(epoch_watermark_tokens=500, age_out_min_turns=3)
        )
        patches: dict[str, str] = {}
        recovered_ok = True
        by_slot = {r.slot_id: r for r in conv.tool_results}
        for act in plan.actions:
            raw_content = by_slot[act.slot_id].content
            digest = service.retain_tool_snapshot(
                raw_content, mechanism="history_compaction", format_name="read_stub"
            )
            assert digest is not None
            patches[act.slot_id] = (
                compact_aged_tool_result(
                    raw_content, tool_name="read_file", reason=act.reason, digest=digest
                )
                if act.mode == "age_out"
                else compact_read_result(
                    raw_content, path=act.file_path, reason=act.reason, digest=digest
                )
            )
            rec = service.recover(f"blob:{digest}")
            if rec.status != "ok" or rec.data != raw_content.encode("utf-8"):
                recovered_ok = False
        patched = apply_patches("chat_completions", payload, patches)
        integrity = verify_protocol_request(
            "chat_completions", payload, patched, frozenset(patches)
        )
        orig_bytes = len(json.dumps(payload).encode("utf-8"))
        red_bytes = len(json.dumps(patched).encode("utf-8"))
        results["multi-file-refactor"] = {
            "suite": task.suite,
            "action": "epoch_compaction" if plan.epoch_triggered else "deferred",
            "compacted_slots": len(patches),
            "integrity_ok": integrity.ok,
            "original_bytes": orig_bytes,
            "reduced_bytes": red_bytes,
            "byte_reduction": orig_bytes - red_bytes,
            "original_token_estimate": estimate_tokens(orig_bytes),
            "reduced_token_estimate": estimate_tokens(red_bytes),
            "recovery_verified": recovered_ok and bool(patches),
        }
    return {
        "kind": "terse-compiler-microbench",
        "scope": INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
        "note": "deterministic fixture commands; no model request is made",
        "tasks": results,
    }


def build_report(
    records: list[RunRecord],
    *,
    model: str,
    mode: str,
    harness_version: str,
    planned_pairs: set[tuple[str, int]] | None = None,
    seed: int = DEFAULT_SEED,
    pilot: PilotConfig | None = None,
    interrupted: bool = False,
    stop_reason: str = "",
) -> dict[str, Any]:
    """Report whose predicates are all derived from recorded evidence."""
    known_tasks = {t.task_id for t in ALL_TASKS}
    tasks: dict[str, Any] = {}
    for task in ALL_TASKS:
        native_list = [r for r in records if r.task_id == task.task_id and r.arm == "native"]
        terse_list = [r for r in records if r.task_id == task.task_id and r.arm == "terse"]
        if task not in TASKS and not native_list and not terse_list:
            continue
        native = ArmSummary.from_records(native_list)
        terse = ArmSummary.from_records(terse_list)
        tasks[task.task_id] = {
            "family": task.family,
            "suite": task.suite,
            "representative": task.representative,
            "native": asdict(native),
            "terse": asdict(terse),
            "saving": saving(native.tokens_per_accepted, terse.tokens_per_accepted),
        }
    native_all = ArmSummary.from_records([r for r in records if r.arm == "native"])
    terse_all = ArmSummary.from_records([r for r in records if r.arm == "terse"])
    overall_saving = saving(native_all.tokens_per_accepted, terse_all.tokens_per_accepted)

    semantics_flags = [r.token_semantics_verified for r in records if not r.synthetic]
    if any(flag is False for flag in semantics_flags):
        token_semantics: bool | None = False
    elif any(flag is True for flag in semantics_flags):
        # Verified by at least one run; other runs may not have exercised a
        # subset (zero cache/reasoning is valid), but none contradicted it.
        token_semantics = True
    else:
        token_semantics = None
    coverage_complete = (
        bool(records)
        and native_all.coverage == 1.0
        and terse_all.coverage == 1.0
        and (token_semantics is True or not semantics_flags)
    )

    # Schedule validation against the planned pairs, not only the records
    # that happened to arrive (C06).
    observed: dict[tuple[str, int], list[RunRecord]] = {}
    for r in records:
        observed.setdefault((r.task_id, r.trial), []).append(r)
    unknown_tasks = sorted({r.task_id for r in records} - known_tasks)
    duplicate_pairs = sorted(
        key for key, group in observed.items() if len(group) != len({r.arm for r in group})
    )
    malformed_pairs = sorted(
        key
        for key, group in observed.items()
        if sorted(r.arm for r in group) != ["native", "terse"]
    )
    plan_known = planned_pairs is not None
    complete_observed = {
        key
        for key, group in observed.items()
        if sorted(r.arm for r in group) == ["native", "terse"]
    }
    missing_pairs = sorted(planned_pairs - complete_observed) if plan_known else []
    unexpected_pairs = sorted(set(observed) - planned_pairs) if plan_known else []
    pairs_matched = (
        plan_known
        and bool(observed)
        and not unknown_tasks
        and not duplicate_pairs
        and not malformed_pairs
        and not missing_pairs
        and not unexpected_pairs
    )
    fixture_match: bool | None
    if not observed or not all(r.fixture_hash for r in records):
        fixture_match = None
    else:
        fixture_match = all(
            len({r.fixture_hash for r in group}) == 1 for group in observed.values()
        )
    fingerprints = {r.env_fingerprint for r in records if r.env_fingerprint}
    env_complete = bool(records) and all(r.env_fingerprint for r in records)
    env_match: bool | None = (len(fingerprints) == 1) if env_complete else None

    # Configuration equivalence: within each matched pair the arms must share
    # fixture and environment and differ only by an Terse installation that was
    # observed on disk, not inferred from an arm label (D04/E04).
    config_evidence = [r.arm_config for r in records]
    observed_config = [r.arm_config_verified for r in records if not r.synthetic]
    if not records or any(not value for value in config_evidence):
        configuration_equivalent: bool | None = None
    else:
        config_mismatch = any(flag is False for flag in observed_config)
        config_incomplete = any(flag is None for flag in observed_config)
        for group in observed.values():
            by_arm = {r.arm: r for r in group}
            if set(by_arm) != {"native", "terse"}:
                config_incomplete = True
                continue
            native_run, terse_run = by_arm["native"], by_arm["terse"]
            baseline_config, treatment_config = _expected_arm_configs(pilot)
            if native_run.arm_config != baseline_config or terse_run.arm_config != treatment_config:
                config_mismatch = True
            if native_run.fixture_hash != terse_run.fixture_hash:
                config_mismatch = True
            if native_run.env_fingerprint != terse_run.env_fingerprint:
                config_mismatch = True
        configuration_equivalent = (
            False if config_mismatch else (None if config_incomplete else True)
        )

    oracle_flags = [r.oracle_intact for r in records if not r.synthetic]
    if any(flag is False for flag in oracle_flags):
        oracle_intact: bool | None = False
    elif oracle_flags and all(flag is True for flag in oracle_flags):
        oracle_intact = True
    else:
        oracle_intact = None

    optimization_exercised = _optimization_predicate(records)
    interceptor_accounting = _interceptor_accounting_predicate(records, pilot)

    any_synthetic = any(r.synthetic for r in records) or mode == "dry-run"
    explicit_integrity_violation = bool(
        unknown_tasks
        or duplicate_pairs
        or malformed_pairs
        or unexpected_pairs
        or fixture_match is False
        or env_match is False
        or oracle_intact is False
    )
    if any_synthetic or explicit_integrity_violation:
        integrity: bool | None = False
    elif not plan_known or not pairs_matched or not env_complete or oracle_intact is not True:
        integrity = None
    else:
        integrity = True

    if native_all.scheduled and terse_all.scheduled:
        correctness: bool | None = (
            terse_all.accepted / terse_all.scheduled >= native_all.accepted / native_all.scheduled
        )
    else:
        correctness = None

    # Aggregate correctness can hide a single regressed workload: keep both.
    per_task_rates = [
        (
            t.task_id,
            tasks[t.task_id]["native"]["accepted"] / tasks[t.task_id]["native"]["scheduled"],
            tasks[t.task_id]["terse"]["accepted"] / tasks[t.task_id]["terse"]["scheduled"],
        )
        for t in TASKS
        if tasks[t.task_id]["native"]["scheduled"] and tasks[t.task_id]["terse"]["scheduled"]
    ]
    regressed_tasks = [
        task_id for task_id, native_rate, terse_rate in per_task_rates if terse_rate < native_rate
    ]
    per_workload_correctness: bool | None = (
        not regressed_tasks if len(per_task_rates) == len(TASKS) else None
    )

    if records and any(r.isolated is False for r in records):
        security: bool | None = False
    elif records and all(r.isolated is True for r in records):
        security = True
    else:
        # A subprocess in a temp dir is not a sandbox: unknown, never ok.
        security = None

    saving_ci = _paired_saving_ci(records, seed=seed)
    uncertainty_ok = saving_ci is not None and saving_ci[0] > 0

    strata_complete = all(
        tasks[t.task_id]["native"]["scheduled"] > 0 and tasks[t.task_id]["terse"]["scheduled"] > 0
        for t in TASKS
    )
    secondary: bool | None = True if strata_complete else (False if records else None)

    raw_eligibility = evaluate_eligibility(
        integrity_ok=integrity is True,
        correctness_ok=correctness is True and per_workload_correctness is True,
        security_ok=security is True,
        demonstrated_saving=overall_saving,
        coverage_complete=coverage_complete,
        secondary_ok=secondary is True,
    )
    explicit_violation = (
        integrity is False
        or correctness is False
        or per_workload_correctness is False
        or security is False
    )
    # Missing evidence is EXPERIMENTAL, never a hard rejection and never PASS.
    eligibility = (
        raw_eligibility if raw_eligibility != "rejected" or explicit_violation else "experimental"
    )

    per_task_trials = [
        len([r for r in records if r.task_id == t.task_id and r.arm == arm])
        for t in TASKS
        for arm in ("native", "terse")
    ]
    min_trials = min(per_task_trials) if per_task_trials else 0
    small_n = min_trials < 3
    per_task_savings = [v["saving"] for v in tasks.values() if isinstance(v["saving"], float)]

    blockers: list[str] = []
    if any_synthetic:
        blockers.append("synthetic_data")
    if small_n:
        blockers.append("pilot_scale_sample")
    pilot_scope = pilot is not None and pilot.scope == "pilot"
    if pilot_scope:
        # A pilot is a small sample by construction: it can report pilot
        # evidence, but it can never be an AC-14 qualification.
        blockers.append("pilot_scope_not_qualification")
    hard_predicates: dict[str, bool | None] = {
        "integrity": integrity,
        "correctness_aggregate": correctness,
        "correctness_per_workload": per_workload_correctness,
        "security": security,
        "optimization_exercised": optimization_exercised,
        "token_semantics": token_semantics,
        "configuration_equivalent": configuration_equivalent,
        "uncertainty": (True if uncertainty_ok else (False if saving_ci is not None else None)),
    }
    if pilot is not None and pilot.interceptor is not None:
        # The interceptor experiment enforces its own request-boundary gates
        # without replacing the harness-level acceptance requirements.
        hard_predicates["interceptor_accounting"] = interceptor_accounting
    if any(value is not True for value in hard_predicates.values()):
        blockers.append("missing_hard_constraint_evidence")
    if token_semantics is not True and semantics_flags:
        blockers.append("unverified_token_semantics")
    if configuration_equivalent is False:
        blockers.append("configuration_mismatch")
    if interceptor_accounting is False:
        blockers.append("interceptor_accounting_incomplete")
    if not coverage_complete:
        blockers.append("incomplete_usage")
    if not pairs_matched:
        blockers.append("unmatched_pairs")
    if not all(t.representative for t in TASKS):
        blockers.append("unrepresentative_workloads")
    if correctness is False:
        blockers.append("correctness_regression")
    if per_workload_correctness is False:
        blockers.append("per_workload_regression")
    if optimization_exercised is False:
        blockers.append("optimization_not_exercised")
    if saving_ci is None or saving_ci[0] <= 0:
        blockers.append("uncertain_saving")
    if overall_saving is None or overall_saving <= 0:
        blockers.append("no_demonstrated_token_reduction")

    uncertainty_tri: bool | None = (
        True if uncertainty_ok else (False if saving_ci is not None else None)
    )
    blocker_details: list[dict[str, Any]] = []

    def detail(predicate: str, state: str, reason: str) -> None:
        if state != "ok":
            blocker_details.append({"predicate": predicate, "state": state, "reason": reason})

    detail(
        "security",
        _tri(security),
        "a subprocess with a temp dir and timeout is not a sandbox; bubblewrap is "
        "available on this host but not validated for live model runs, so isolation "
        "is unknown rather than claimed",
    )
    detail(
        "token_semantics",
        _tri(token_semantics),
        f"subset semantics for {TOKEN_SEMANTICS_DOC['version']} are validated only "
        "from versioned, exercised provider events",
    )
    detail(
        "configuration_equivalent",
        _tri(configuration_equivalent),
        "arm configuration must be observed on disk and match within each matched pair",
    )
    if pilot is not None and pilot.interceptor is not None:
        detail(
            "interceptor_accounting",
            _tri(interceptor_accounting),
            "request-boundary records must be present, finalized, attributed and "
            "carry non-contradictory provider usage; this is never verified "
            "task-level consumption",
        )
    detail(
        "optimization_exercised",
        _tri(optimization_exercised),
        "each applicable task's targeted mechanism needs verified evidence; a correct "
        "bypass is accepted only on a declared bypass workload",
    )
    detail(
        "uncertainty",
        _tri(uncertainty_tri),
        "the paired bootstrap CI lower bound must be positive; a point estimate is not uncertainty",
    )
    if not coverage_complete:
        blocker_details.append(
            {
                "predicate": "usage_accounting",
                "state": "unknown",
                "reason": "complete provider usage is required; missing, partial and "
                "estimated usage stay distinct and block coverage",
            }
        )

    conclusion = (
        "pilot-scale sample: no statistical significance claimed"
        if small_n
        else "multi-trial paired sample; see per-task strata before claiming eligibility"
    )
    pilot_tasks = list(pilot.tasks) if pilot is not None else [t.task_id for t in TASKS]
    interceptor_records = [r for r in records if r.interceptor_requests]
    interceptor_runs = (
        [r for r in records if not r.synthetic]
        if pilot is not None and pilot.interceptor is not None
        else []
    )
    observed_provider_totals = [
        r.interceptor_provider_total
        for r in interceptor_records
        if r.interceptor_provider_total is not None
    ]
    interceptor_measurement = {
        "runs_with_records": len(interceptor_records),
        "runs_without_records": sum(
            1 for r in interceptor_runs if not r.interceptor_record_file_present
        ),
        "requests": sum(r.interceptor_requests for r in interceptor_records),
        "optimized_messages": sum(r.interceptor_optimized_messages for r in interceptor_records),
        "provider_reported_total_observed": (
            sum(observed_provider_totals) if observed_provider_totals else None
        ),
        "provider_usage_missing": sum(r.interceptor_provider_missing for r in interceptor_records),
        "provider_usage_contradicted": sum(
            r.interceptor_provider_contradicted for r in interceptor_records
        ),
        "provider_usage_malformed": sum(
            r.interceptor_provider_malformed for r in interceptor_records
        ),
        "provider_usage_unverified_semantics": sum(
            r.interceptor_provider_unverified for r in interceptor_records
        ),
        "failed_requests": sum(r.interceptor_failed_requests for r in interceptor_records),
        "interrupted_requests": sum(
            r.interceptor_interrupted_requests for r in interceptor_records
        ),
        "malformed_records": sum(r.interceptor_malformed_records for r in interceptor_records),
        "unfinalized_records": sum(
            1 for r in interceptor_runs if not r.interceptor_record_finalized
        ),
        "provenance_violations": sum(
            r.interceptor_provenance_violations for r in interceptor_records
        ),
        "unattributed_requests": sum(
            r.interceptor_unattributed_requests for r in interceptor_records
        ),
        "duplicate_request_ids": sum(
            r.interceptor_duplicate_request_ids for r in interceptor_records
        ),
        "optimization_ms": sum(r.interceptor_optimization_ms for r in interceptor_records),
        "request_ids": sorted(
            {request_id for r in interceptor_records for request_id in r.interceptor_request_ids}
        ),
        "stream_outcomes": {
            outcome: sum(r.interceptor_stream_outcomes.get(outcome, 0) for r in interceptor_records)
            for outcome in sorted(
                {o for r in interceptor_records for o in r.interceptor_stream_outcomes}
            )
        },
        "gate": _tri(interceptor_accounting),
        "scope": INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
        "hidden_provider_retries_visible": False,
        "note": (
            "request-boundary usage only: failed attempts stay counted as failures, "
            "missing usage stays missing, and no hidden provider-side request or "
            "retry is claimed visible"
        ),
    }
    interceptor_experiment = (
        {
            "mode": "request",
            "baseline": pilot.interceptor.arm_configs[0],
            "treatment": pilot.interceptor.arm_configs[1],
            "provider_id": pilot.interceptor.provider_id,
            "model_id": pilot.interceptor.model_id,
            "recovery_surface": pilot.interceptor.recovery_surface,
            "upstream_url": pilot.interceptor.upstream_url,
            "provider_smoke": pilot.interceptor.provider_smoke,
            "independent_tool_plugin": False,
            "matched_fields": [
                "provider",
                "model",
                "harness_version",
                "recovery_tool_exposure",
                "workload",
                "isolation_policy",
                "accounting_boundary",
            ],
            "measurement": interceptor_measurement,
            "effectiveness": _interceptor_effectiveness(
                records, pilot.interceptor, seed=seed, planned_pairs=planned_pairs
            ),
        }
        if pilot is not None and pilot.interceptor is not None
        else None
    )
    return {
        "kind": "terse-paired-evaluation",
        "mode": mode,
        "model": model,
        "harness_version": harness_version,
        "design": {
            "scope": pilot.scope if pilot is not None else "full",
            "qualification_scope": (
                "pilot only: these workloads are a small sample, not a qualification "
                "of every supported workload"
                if pilot is not None and pilot.scope == "pilot"
                else "full declared workload set"
            ),
            "pilot_tasks": pilot_tasks,
            "experiments": {
                "whole_system": {
                    "contrast": "native vs native+terse",
                    "primary_metric": (
                        "total attributable tokens (failed attempts included) / "
                        "accepted completed tasks"
                    ),
                    "arm_order": "seeded balanced per (task, trial)",
                },
                "mechanism_evidence": {
                    "scope": "pilot" if pilot_scope else "full",
                    "generalizes_to_architecture": False,
                    "note": (
                        "per-mechanism states describe that mechanism only; they are "
                        "not an architecture-wide ablation"
                        + (
                            ", and pilot workload evidence is not an AC-14 qualification"
                            if pilot_scope
                            else ""
                        )
                    ),
                    "per_task": {
                        task.task_id: {
                            "targets": list(task.optimization_targets),
                            "expect_bypass": task.expect_bypass,
                            "terse_states": [
                                dict(r.optimization_evidence)
                                for r in records
                                if r.arm == "terse" and r.task_id == task.task_id
                            ],
                        }
                        for task in TASKS
                    },
                },
            },
        },
        "interceptor_experiment": interceptor_experiment,
        "runtime": {
            "harness_version": harness_version,
            "harness_version_known": bool(harness_version)
            and harness_version != "opencode unavailable",
            "python": sys.version.split()[0],
            "platform": platform.platform(),
            "isolation": _isolation_evidence(),
        },
        "token_semantics": {
            "parser_assumptions": OPENCODE_TOKEN_SEMANTICS,
            "normalization": (token_semantics_doc(harness_version) or TOKEN_SEMANTICS_DOC)[
                "normalization"
            ],
            "harness_version": harness_version,
            "documented_version": (token_semantics_doc(harness_version) or TOKEN_SEMANTICS_DOC)[
                "version"
            ],
            "source": (token_semantics_doc(harness_version) or TOKEN_SEMANTICS_DOC)["source"],
            "validated_components": (token_semantics_doc(harness_version) or TOKEN_SEMANTICS_DOC)[
                "validated_components"
            ],
            "unvalidated_claims": (token_semantics_doc(harness_version) or TOKEN_SEMANTICS_DOC)[
                "unvalidated_claims"
            ],
            "cache_write_accounting": ("normalized as a separate prompt component (other_tokens)"),
            # step_finish serializes SessionUsage.record().tokens, which may be
            # context-sized when contextTokens is defined. The CLI event does
            # not expose contextTokens, so consumption versus occupancy cannot
            # be distinguished from this stream alone.
            "context_sizing": "unknown",
            "verified_against_harness": (
                harness_version
                if token_semantics is True and token_semantics_doc(harness_version) is not None
                else None
            ),
            "verification": _tri(token_semantics),
            "note": (
                "opencode --format json step_finish part.tokens; components are "
                "exclusive prompt/completion counts, so the event total sums all "
                "of them exactly once. Zero cache or reasoning components are "
                "valid measured usage; a component relationship counts as "
                "validated only once exercised by versioned observed events "
                "(D04/E04). The prompt may be context-sized rather than billed; "
                "contextTokens is not exposed by the CLI event."
            ),
        },
        "schedule": {
            "planned_pairs": [list(k) for k in sorted(planned_pairs)] if plan_known else None,
            "observed_pairs": [list(k) for k in sorted(observed)],
            "missing_pairs": [list(k) for k in missing_pairs],
            "unexpected_pairs": [list(k) for k in unexpected_pairs],
            "duplicate_pairs": [list(k) for k in duplicate_pairs],
            "malformed_pairs": [list(k) for k in malformed_pairs],
            "unknown_task_ids": unknown_tasks,
            "seed": seed,
            "interrupted": interrupted,
            "stop_reason": stop_reason,
        },
        "tasks": tasks,
        "records": [asdict(r) for r in records],
        "instrumentation": {
            "total_s": round(sum(r.instrumentation_s for r in records), 4),
            "basis": (
                "post-run evidence collection (decision log, retention and recovery "
                "checks); excluded from each arm's wall time"
            ),
        },
        "pilot": (
            {
                "configuration": pilot.summary(),
                "limits": pilot_limits(pilot),
                "authorized": False,
            }
            if pilot is not None
            else None
        ),
        "pilot_evidence": (
            {
                "scope": "pilot",
                "tasks": pilot_tasks,
                "optimization_exercised": _tri(
                    _optimization_predicate(
                        records, [t for t in ALL_TASKS if t.task_id in set(pilot.tasks)]
                    )
                ),
                "note": (
                    "pilot workload evidence only: reported separately and never an "
                    "AC-14 qualification"
                ),
            }
            if pilot is not None
            else None
        ),
        "overall": {
            "native": asdict(native_all),
            "terse": asdict(terse_all),
            "saving": overall_saving,
            "eligibility": eligibility,
            "coverage_complete": coverage_complete,
            "predicates": {
                "integrity": _tri(integrity),
                "correctness": _tri(correctness),
                "per_workload_correctness": _tri(per_workload_correctness),
                "security": _tri(security),
                "secondary": _tri(secondary),
                "optimization_exercised": _tri(optimization_exercised),
                "token_semantics": _tri(token_semantics),
                "configuration_equivalent": _tri(configuration_equivalent),
                "uncertainty": _tri(uncertainty_tri),
                **(
                    {"interceptor_accounting": _tri(interceptor_accounting)}
                    if pilot is not None and pilot.interceptor is not None
                    else {}
                ),
            },
            "pairs_matched": pairs_matched,
            "min_trials_per_task_arm": min_trials,
            "isolation": {
                "value": _tri(security),
                "basis": (
                    "a subprocess with a temp dir and timeout bounds resources but "
                    "shares the user account, filesystem and network; that is not a "
                    "security sandbox, so isolation is never inferred from it"
                ),
            },
        },
        "uncertainty": {
            "primary_objective": (
                "total attributable tokens (failed attempts included) / accepted "
                "completed tasks, per arm; relative difference"
            ),
            "per_task_saving": {k: v["saving"] for k, v in tasks.items()},
            "saving_range": (
                [min(per_task_savings), max(per_task_savings)] if per_task_savings else None
            ),
            "paired_bootstrap_ci95": list(saving_ci) if saving_ci is not None else None,
            "ci_lower_bound_positive": uncertainty_ok,
            # Descriptive only: never the basis for significance.
            "mean_per_pair_saving": _mean_pair_saving(records),
            "note": (
                "Point estimate is not a qualification: the paired bootstrap CI "
                "of the primary objective's lower bound must be positive, and no "
                "significance is claimed below 3 trials per task and arm."
            ),
        },
        "ac14_blockers": blockers,
        "blocker_details": blocker_details,
        "conclusion": conclusion,
        # Every required predicate must be demonstrated, not assumed (B07/C06).
        "ac14": "EXPERIMENTAL" if blockers else "DEMONSTRATED",
    }


def _dry_run_records(
    seed: int = DEFAULT_SEED,
    *,
    tasks: list[Task] | None = None,
    trials: int = 1,
    arm_configs: tuple[str, str] = ("baseline", "terse-plugin"),
) -> list[RunRecord]:
    """Validate fixtures/oracles/aggregation without any model call."""
    records: list[RunRecord] = []
    tmp = Path(tempfile.mkdtemp(prefix="terse-eval-dry-"))
    order_index = 0
    try:
        for task in tasks if tasks is not None else list(TASKS):
            pristine = tmp / f"{task.task_id}-pristine"
            pristine.mkdir()
            task.build(pristine)
            assert not task.oracle(pristine, "", None), task.task_id
            solved = tmp / f"{task.task_id}-solved"
            solved.mkdir()
            task.build(solved)
            fixture_hash = _fixture_hash(solved)
            text = task.golden(solved)
            assert task.oracle(solved, text, None), task.task_id
            for trial in range(trials):
                for arm, base in (("native", 10_000), ("terse", 8_000)):
                    records.append(
                        RunRecord(
                            task_id=task.task_id,
                            arm=arm,
                            trial=trial,
                            correct=True,
                            total_tokens=base,
                            coverage_events=2,
                            missing_events=0,
                            tool_calls=1,
                            wall_s=0.01,
                            env_fingerprint="dry-run-not-measured",
                            fixture_hash=fixture_hash,
                            usage_complete=True,
                            usage_state="measured",
                            arm_config=(arm_configs[1] if arm == "terse" else arm_configs[0]),
                            arm_config_verified=True,
                            isolated=None,
                            oracle_intact=True,
                            optimization_evidence=(
                                (("tool_output_reduction", "verified"),) if arm == "terse" else ()
                            ),
                            synthetic=True,
                            order_index=order_index,
                        )
                    )
                    order_index += 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    _ = seed
    return records


def _probe_harness_version() -> str:
    try:
        proc = subprocess.run(
            ["opencode", "--version"], capture_output=True, text=True, timeout=10, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return "opencode unavailable"
    return proc.stdout.strip() or "opencode unavailable"


def _available_models() -> list[str] | None:
    """Models the harness itself lists; None means availability is unknown."""
    try:
        proc = subprocess.run(
            ["opencode", "models"], capture_output=True, text=True, timeout=20, check=False
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    models = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    return models or None


def _emit(payload: dict[str, Any], out: str) -> None:
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    print(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="validate infra; no model calls")
    parser.add_argument("--pilot", default="", help="authoritative pilot TOML configuration")
    parser.add_argument(
        "--readiness-report",
        action="store_true",
        help="emit the machine-readable pilot readiness report (requires --pilot)",
    )
    parser.add_argument(
        "--compiler-microbench",
        action="store_true",
        help="measure deterministic tool-output reduction on real fixtures; no model calls",
    )
    parser.add_argument("--trials", type=int, default=None)
    parser.add_argument("--seed", type=int, default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--out", default="")
    parser.add_argument("--tasks", default=None, help="comma-separated task ids (default: all)")
    parser.add_argument(
        "--max-total-tokens", type=int, default=None, help="stop the live schedule past this spend"
    )
    parser.add_argument(
        "--max-wall-seconds", type=int, default=None, help="stop the live schedule after this time"
    )
    args = parser.parse_args(argv)

    pilot: PilotConfig | None = None
    if args.pilot:
        try:
            pilot = load_pilot_config(Path(args.pilot))
        except PilotConfigError as exc:
            print(f"invalid pilot config: {exc}", file=sys.stderr)
            return 2

    version = _probe_harness_version()

    if args.compiler_microbench:
        _emit(compiler_microbench(), args.out)
        return 0

    if args.readiness_report:
        if pilot is None:
            print("--readiness-report requires --pilot", file=sys.stderr)
            return 2
        _emit(_pilot_readiness_now(pilot, version), args.out)
        return 0

    def resolve(name: str, cli: Any, configured: Any, fallback: Any) -> Any:
        if pilot is None:
            return cli if cli is not None else fallback
        if cli is not None and cli != configured:
            raise PilotConfigError(f"--{name} {cli!r} conflicts with pilot config {configured!r}")
        return configured

    try:
        trials = resolve("trials", args.trials, pilot.trials if pilot else None, 1)
        seed = resolve("seed", args.seed, pilot.seed if pilot else None, DEFAULT_SEED)
        model = resolve(
            "model",
            args.model if args.model is not None else (os.environ.get("TERSE_EVAL_MODEL") or None),
            pilot.model if pilot else None,
            os.environ.get("TERSE_EVAL_MODEL", ""),
        )
        max_total_tokens = resolve(
            "max-total-tokens",
            args.max_total_tokens,
            pilot.max_total_tokens if pilot else None,
            0,
        )
        max_wall_seconds = resolve(
            "max-wall-seconds",
            args.max_wall_seconds,
            pilot.max_wall_seconds if pilot else None,
            0,
        )
        tasks_arg = resolve("tasks", args.tasks, ",".join(pilot.tasks) if pilot else None, "")
    except PilotConfigError as exc:
        print(f"invalid invocation: {exc}", file=sys.stderr)
        return 2

    wanted = {t.strip() for t in str(tasks_arg).split(",") if t.strip()}
    selected = [t for t in ALL_TASKS if not wanted or t.task_id in wanted]
    if pilot is not None:
        # Config order is authoritative for the persisted schedule.
        by_id = {t.task_id: t for t in ALL_TASKS}
        selected = [by_id[task_id] for task_id in pilot.tasks]

    if args.dry_run:
        records = _dry_run_records(
            seed=seed,
            tasks=selected,
            trials=trials,
            arm_configs=_expected_arm_configs(pilot),
        )
        report = build_report(
            records,
            model="dry-run-synthetic",
            mode="dry-run",
            harness_version=version,
            planned_pairs={(r.task_id, r.trial) for r in records},
            seed=seed,
            pilot=pilot,
        )
        # A dry run never writes the configured live artifact destination.
        _emit(report, args.out)
        return 0

    if os.environ.get("TERSE_LIVE_EVAL") != "1":
        print(
            "refusing live evaluation: set TERSE_LIVE_EVAL=1 (explicit authorization) "
            "and --model / TERSE_EVAL_MODEL, or use --dry-run",
            file=sys.stderr,
        )
        return 2
    if not model:
        print("refusing live evaluation: --model / TERSE_EVAL_MODEL required", file=sys.stderr)
        return 2
    allowed, denial = _live_gate(pilot, version)
    if not allowed:
        print(denial, file=sys.stderr)
        return 2
    if pilot is not None and args.out and args.out != pilot.out:
        print(
            f"refusing: live artifacts go to the configured destination {pilot.out}",
            file=sys.stderr,
        )
        return 2

    fingerprint = _env_fingerprint(str(model), version, seed)
    interrupted = False
    stop_reason = ""
    if pilot is not None:
        if pilot.interceptor is not None:
            # Run-attributed request-boundary evidence lives beside the
            # persisted schedule, never in the model-writable workspace.
            interceptor_evidence = Path(pilot.out).with_name(
                Path(pilot.out).name + ".interceptor.jsonl"
            )
            interceptor_evidence.unlink(missing_ok=True)
            run_fn = functools.partial(
                run_live,
                interceptor=pilot.interceptor,
                interceptor_evidence=interceptor_evidence,
            )
        else:
            run_fn = run_live
        outcome = _execute_schedule(
            pilot,
            selected,
            run_fn=run_fn,
            model=str(model),
            env_fingerprint=fingerprint,
            harness_version=version,
            out_path=Path(pilot.out),
        )
        records = outcome.records
        interrupted = outcome.interrupted
        stop_reason = outcome.stop_reason
        if stop_reason:
            # Missing pairs stay visible in the schedule; the report is not
            # silently completed or rerun toward a nicer interval.
            print(f"stopped early: {stop_reason}", file=sys.stderr)
        if interrupted:
            print("interrupted: completed records were persisted", file=sys.stderr)
    else:
        records = []
        order_index = 0
        started = time.time()
        for task in selected:
            if stop_reason:
                break
            for trial in range(trials):
                if stop_reason:
                    break
                for arm in _arm_order(seed, task.task_id, trial):
                    spent = sum(r.total_tokens or 0 for r in records)
                    if max_total_tokens and spent >= max_total_tokens:
                        stop_reason = f"token threshold reached ({spent})"
                        break
                    if max_wall_seconds and time.time() - started >= max_wall_seconds:
                        stop_reason = "wall-time budget reached"
                        break
                    records.append(
                        run_live(
                            task,
                            arm,
                            trial,
                            str(model),
                            env_fingerprint=fingerprint,
                            order_index=order_index,
                            harness_version=version,
                        )
                    )
                    order_index += 1

    report = build_report(
        records,
        model=str(model),
        mode="live",
        harness_version=version,
        planned_pairs={(task.task_id, trial) for task in selected for trial in range(trials)},
        seed=seed,
        pilot=pilot,
        interrupted=interrupted,
        stop_reason=stop_reason,
    )
    _emit(report, pilot.out if pilot is not None else args.out)
    return 130 if interrupted else 0


if __name__ == "__main__":
    raise SystemExit(main())
