"""Tests for ``veto=True`` hook specifications.

A veto hook aggregates boolean security verdicts from every participating
implementation. The final verdict is sticky: once any vote or wrapper layer
rejects, outer wrappers and call monitoring rewrites cannot turn it into
approval.
"""

from __future__ import annotations

import threading
from typing import Any

import pytest

from pluggy import HookimplMarker
from pluggy import HookimplOpts
from pluggy import HookspecMarker
from pluggy import PluggyTeardownRaisedWarning
from pluggy import PluginManager
from pluggy._callers import _multicall
from pluggy._hooks import HookImpl
from pluggy._hooks import normalize_hookimpl_opts


hookspec = HookspecMarker("example")
hookimpl = HookimplMarker("example")


def _veto_opts() -> HookimplOpts:
    opts: HookimplOpts = {
        "wrapper": False,
        "hookwrapper": False,
        "optionalhook": False,
        "trylast": False,
        "tryfirst": False,
        "specname": None,
    }
    normalize_hookimpl_opts(opts)
    return opts


def _add_veto_spec(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(veto=True)
        def check(self):
            """Aggregate boolean veto votes."""

    pm.add_hookspecs(Hooks)


# ---------------------------------------------------------------------------
# Specification declaration
# ---------------------------------------------------------------------------


def test_veto_option_defaults_to_false() -> None:
    class PlainHooks:
        @hookspec
        def check(self):
            pass

    class VetoHooks:
        @hookspec(veto=True)
        def check(self):
            pass

    assert PlainHooks.check.example_spec["veto"] is False  # type: ignore[attr-defined]
    assert VetoHooks.check.example_spec["veto"] is True  # type: ignore[attr-defined]


@pytest.mark.parametrize(
    "make_decorator",
    [
        pytest.param(lambda: hookspec(veto=True, historic=True), id="historic"),
        pytest.param(lambda: hookspec(veto=True, firstresult=True), id="firstresult"),
    ],
)
def test_veto_conflicts_with_historic_and_firstresult(make_decorator) -> None:
    decorate = make_decorator()
    with pytest.raises(ValueError, match="cannot have a veto"):

        @decorate
        def check():
            pass


def test_veto_conflict_also_with_direct_function_form() -> None:
    with pytest.raises(ValueError, match="veto"):

        @hookspec(veto=True, firstresult=True)
        def check():
            pass


# ---------------------------------------------------------------------------
# Vote aggregation through pm.hook.check()
# ---------------------------------------------------------------------------


def test_veto_without_implementations_denies(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    assert pm.hook.check() is False


def test_veto_registered_true_approves(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Plugin:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Plugin())
    assert pm.hook.check() is True


def test_veto_none_is_abstention(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    class Abstainer:
        @hookimpl
        def check(self) -> None:
            return None

    pm.register(Approver())
    pm.register(Abstainer())
    assert pm.hook.check() is True


@pytest.mark.parametrize(
    "ballot",
    [False, 0, 1, 2, "", "yes", object(), [], {}],
    ids=["False", "zero", "one", "two", "empty-str", "str", "object", "list", "dict"],
)
def test_veto_non_literal_true_values_reject(pm: PluginManager, ballot: Any) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    class Balloter:
        @hookimpl
        def check(self) -> Any:
            return ballot

    pm.register(Approver())
    pm.register(Balloter())
    # ``1``/``0`` are not the literal singleton ``True``/``False`` identity
    # check, so they behave as non-boolean ballots.
    assert pm.hook.check() is False


def test_veto_false_ballot_rejects_even_with_registered_true(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    pm.register(Approver())
    pm.register(Denier())
    assert pm.hook.check() is False


@pytest.mark.parametrize("exc_type", [ValueError, RuntimeError, KeyError, OSError])
def test_veto_exception_ballot_rejects_and_keeps_collecting(
    pm: PluginManager, exc_type: type[BaseException]
) -> None:
    _add_veto_spec(pm)
    calls: list[str] = []

    class Raiser:
        @hookimpl
        def check(self) -> bool:
            calls.append("raiser")
            raise exc_type("check failed")

    class Approver:
        @hookimpl
        def check(self) -> bool:
            calls.append("approver")
            return True

    # Register the approver first and the raiser last: the chain iterates in
    # reverse registration order, so the raising ballot is collected first
    # and its Exception must not stop the approver's vote.
    pm.register(Approver())
    pm.register(Raiser())

    assert pm.hook.check() is False
    assert calls == ["raiser", "approver"]


def test_veto_collects_each_vote_once_in_call_order(pm: PluginManager) -> None:
    order: list[str] = []
    _add_veto_spec(pm)

    class Plain:
        @hookimpl
        def check(self) -> None:
            order.append("plain")
            return None

    class TryFirst:
        @hookimpl(tryfirst=True)
        def check(self) -> bool:
            order.append("tryfirst")
            return True

    class TryLast:
        @hookimpl(trylast=True)
        def check(self) -> bool:
            order.append("trylast")
            return True

    pm.register(Plain())
    pm.register(TryFirst())
    pm.register(TryLast())

    assert pm.hook.check() is True
    # The call chain is iterated in reverse of the stored ordering:
    # tryfirst non-wrappers, plain non-wrappers, trylast non-wrappers.
    assert order == ["tryfirst", "plain", "trylast"]


def test_veto_participating_implementations_are_fixed_at_entry(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    late_calls: list[str] = []

    class LatePlugin:
        @hookimpl
        def check(self) -> bool:
            late_calls.append("late")
            return True

    class EarlyPlugin:
        @hookimpl
        def check(self) -> bool:
            # Registering during the call must not add the new implementation
            # to the vote set snapshotted at call entry.
            pm.register(LatePlugin())
            return True

    pm.register(EarlyPlugin())

    assert pm.hook.check() is True
    assert late_calls == []

    # The next call sees the newly registered implementation.
    assert pm.hook.check() is True
    assert late_calls == ["late"]


def test_veto_forwards_keyword_arguments(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(veto=True)
        def check(self, value: int):
            """Check ``value``."""

    pm.add_hookspecs(Hooks)
    seen: dict[str, int] = {}

    class Plugin:
        @hookimpl
        def check(self, value: int) -> bool:
            seen["value"] = value
            return value == 42

    pm.register(Plugin())

    assert pm.hook.check(value=42) is True
    assert seen == {"value": 42}
    assert pm.hook.check(value=1) is False
    assert seen == {"value": 1}


# ---------------------------------------------------------------------------
# call_extra and subset callers
# ---------------------------------------------------------------------------


def test_veto_call_extra_temp_true_alone_cannot_approve(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    assert pm.hook.check.call_extra([lambda: True], {}) is False


def test_veto_call_extra_temp_none_abstains_alongside_registered_true(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Approver())
    assert pm.hook.check.call_extra([lambda: None], {}) is True


def test_veto_call_extra_temp_false_vetoes_registered_approval(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Approver())
    assert pm.hook.check.call_extra([lambda: False], {}) is False


def test_veto_call_extra_temp_exception_vetoes(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Approver())

    def temp_check() -> bool:
        raise ValueError("temporary check failed")

    assert pm.hook.check.call_extra([temp_check], {}) is False


def test_veto_call_extra_collects_temp_votes_in_order(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    calls: list[str] = []

    class Approver:
        @hookimpl
        def check(self) -> bool:
            calls.append("registered")
            return True

    pm.register(Approver())

    def temp_abstain() -> None:
        calls.append("temp-abstain")
        return None

    def temp_deny() -> bool:
        calls.append("temp-deny")
        return False

    assert pm.hook.check.call_extra([temp_abstain, temp_deny], {}) is False
    # Temporary methods are inserted among the ordinary implementations and
    # the chain is iterated in reverse.
    assert calls == ["temp-deny", "temp-abstain", "registered"]


def test_veto_subset_hook_caller(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    class Vetoer:
        @hookimpl
        def check(self) -> bool:
            return False

    approver = Approver()
    vetoer = Vetoer()
    pm.register(approver)
    pm.register(vetoer)

    assert pm.hook.check() is False

    approved_only = pm.subset_hook_caller("check", [vetoer])
    assert approved_only() is True

    veto_only = pm.subset_hook_caller("check", [approver])
    assert veto_only() is False
    # A temporary True still cannot approve a subset call on its own.
    assert veto_only.call_extra([lambda: True], {}) is False


# ---------------------------------------------------------------------------
# New-style wrappers (wrapper=True)
# ---------------------------------------------------------------------------


def test_veto_wrapper_receives_current_verdict_and_passes_it_on(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    observed: list[Any] = []

    class Checks:
        @hookimpl
        def check(self) -> bool:
            return True

    class PassThroughWrapper:
        @hookimpl(wrapper=True)
        def check(self):
            verdict = yield
            observed.append(verdict)
            return verdict

    pm.register(Checks())
    pm.register(PassThroughWrapper())

    assert pm.hook.check() is True
    assert observed == [True]


def test_veto_wrapper_returning_true_cannot_undo_sticky_rejection(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    observed: list[tuple[str, Any]] = []

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    class InnerWrapper:
        @hookimpl(wrapper=True, trylast=True)
        def check(self):
            verdict = yield
            observed.append(("inner", verdict))
            return True  # attempts to force approval

    class OuterWrapper:
        @hookimpl(wrapper=True, tryfirst=True)
        def check(self):
            verdict = yield
            observed.append(("outer", verdict))
            return True  # also attempts to force approval

    pm.register(Approver())
    pm.register(Denier())
    pm.register(InnerWrapper())
    pm.register(OuterWrapper())

    assert pm.hook.check() is False
    # Every post-yield layer observes the sticky verdict, not the raw return
    # of the layer below.
    assert observed == [("inner", False), ("outer", False)]


@pytest.mark.parametrize("layer_result", [False, 0, "approved", None])
def test_veto_wrapper_non_literal_true_result_rejects(
    pm: PluginManager, layer_result: Any
) -> None:
    _add_veto_spec(pm)

    class Checks:
        @hookimpl
        def check(self) -> bool:
            return True

    class Wrapper:
        @hookimpl(wrapper=True)
        def check(self):
            yield
            return layer_result

    pm.register(Checks())
    pm.register(Wrapper())
    assert pm.hook.check() is False


def test_veto_wrapper_teardown_exception_is_rejection_and_outer_finishes(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    events: list[str] = []

    class Checks:
        @hookimpl
        def check(self) -> bool:
            return True

    class FailingTeardown:
        @hookimpl(wrapper=True, trylast=True)
        def check(self):
            yield
            events.append("inner teardown raises")
            raise ValueError("wrapper teardown boom")

    class OuterWrapper:
        @hookimpl(wrapper=True, tryfirst=True)
        def check(self):
            try:
                yield
            except Exception as exc:
                events.append(f"outer caught {type(exc).__name__}")
                raise
            finally:
                events.append("outer finished")
            return True  # pragma: no cover

    pm.register(Checks())
    pm.register(FailingTeardown())
    pm.register(OuterWrapper())

    assert pm.hook.check() is False
    assert events == [
        "inner teardown raises",
        "outer caught ValueError",
        "outer finished",
    ]


def test_veto_wrapper_two_yields_still_raises_wrapfail(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class DoubleYieldWrapper:
        @hookimpl(wrapper=True)
        def check(self):
            yield
            yield

    pm.register(DoubleYieldWrapper())

    with pytest.raises(RuntimeError, match="has second yield"):
        pm.hook.check()


def test_veto_wrapper_pre_yield_exception_stops_later_implementations(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    events: list[str] = []

    class LaterLeaf:
        @hookimpl
        def check(self) -> bool:
            events.append("later leaf")
            return True  # pragma: no cover

    def raise_setup_error() -> None:
        raise RuntimeError("wrapper setup boom")

    class BadSetupWrapper:
        @hookimpl(wrapper=True)
        def check(self):
            events.append("bad setup")
            raise_setup_error()
            yield  # pragma: no cover

    class OuterWrapper:
        @hookimpl(wrapper=True, tryfirst=True)
        def check(self):
            events.append("outer setup")
            try:
                yield
            except Exception:
                events.append("outer saw exception")
                raise
            finally:
                events.append("outer teardown finished")

    pm.register(LaterLeaf())
    pm.register(BadSetupWrapper())
    pm.register(OuterWrapper())

    assert pm.hook.check() is False
    assert events == [
        "outer setup",
        "bad setup",
        "outer saw exception",
        "outer teardown finished",
    ]
    assert "later leaf" not in events


# ---------------------------------------------------------------------------
# Old-style hookwrappers (hookwrapper=True)
# ---------------------------------------------------------------------------


def test_veto_hookwrapper_reads_current_verdict_from_result(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    seen: dict[str, Any] = {}

    class Checks:
        @hookimpl
        def check(self) -> bool:
            return True

    class OldStyleWrapper:
        @hookimpl(hookwrapper=True)
        def check(self):
            outcome = yield
            seen["result"] = outcome.get_result()
            seen["exception"] = outcome.exception

    pm.register(Checks())
    pm.register(OldStyleWrapper())

    assert pm.hook.check() is True
    assert seen == {"result": True, "exception": None}


def test_veto_hookwrapper_force_result_true_cannot_override(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    observed: list[bool] = []

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    class OldStyleWrapper:
        @hookimpl(hookwrapper=True)
        def check(self):
            outcome = yield
            observed.append(outcome.get_result())
            outcome.force_result(True)

    pm.register(Denier())
    pm.register(OldStyleWrapper())

    assert pm.hook.check() is False
    assert observed == [False]


def test_veto_hookwrapper_teardown_exception_vetoes(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Checks:
        @hookimpl
        def check(self) -> bool:
            return True

    class FailingOldWrapper:
        @hookimpl(hookwrapper=True)
        def check(self):
            yield
            raise OSError("old-style teardown boom")

    pm.register(Checks())
    pm.register(FailingOldWrapper())

    with pytest.warns(PluggyTeardownRaisedWarning, match="check"):
        assert pm.hook.check() is False


# ---------------------------------------------------------------------------
# BaseException (not Exception) keeps the original propagation rules
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("exc_type", [SystemExit, KeyboardInterrupt])
def test_veto_baseexception_propagates_after_wrapper_unwind(
    pm: PluginManager, exc_type: type[BaseException]
) -> None:
    _add_veto_spec(pm)
    events: list[tuple[str, str] | str] = []

    class Raiser:
        @hookimpl
        def check(self) -> None:
            events.append("raiser")
            raise exc_type(1)

    class Wrapper:
        @hookimpl(wrapper=True)
        def check(self):
            events.append("wrapper setup")
            try:
                yield
            except BaseException as exc:
                events.append(("wrapper caught", type(exc).__name__))
                raise
            finally:
                events.append("wrapper teardown")

    pm.register(Raiser())
    pm.register(Wrapper())

    with pytest.raises(exc_type):
        pm.hook.check()

    assert events == [
        "wrapper setup",
        "raiser",
        ("wrapper caught", exc_type.__name__),
        "wrapper teardown",
    ]


# ---------------------------------------------------------------------------
# Call monitoring (add_hookcall_monitoring)
# ---------------------------------------------------------------------------


def test_veto_monitoring_before_and_after(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    events: list[tuple[Any, ...]] = []

    class Checks:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Checks())

    def before(hook_name, hook_impls, kwargs):
        events.append(("before", hook_name, len(hook_impls), dict(kwargs)))

    def after(outcome, hook_name, hook_impls, kwargs):
        events.append(
            (
                "after",
                hook_name,
                len(hook_impls),
                outcome.get_result(),
                outcome.exception,
            )
        )

    undo = pm.add_hookcall_monitoring(before, after)
    try:
        assert pm.hook.check() is True
    finally:
        undo()

    assert events == [
        ("before", "check", 1, {}),
        ("after", "check", 1, True, None),
    ]
    # Monitoring removal restores the unwrapped executor.
    assert pm.hook.check() is True


def test_veto_monitoring_after_initially_sees_post_teardown_verdict(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    seen: list[Any] = []

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    class VerdictWrapper:
        @hookimpl(wrapper=True)
        def check(self):
            verdict = yield
            return verdict

    pm.register(Denier())
    pm.register(VerdictWrapper())

    def after(outcome, hook_name, hook_impls, kwargs):
        seen.append(outcome.get_result())

    undo = pm.add_hookcall_monitoring(lambda *a: None, after)
    try:
        assert pm.hook.check() is False
    finally:
        undo()

    assert seen == [False]


def test_veto_monitoring_result_rewrite_is_local_to_callback(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    local_reads: list[Any] = []

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    pm.register(Denier())

    def after(outcome, hook_name, hook_impls, kwargs):
        assert outcome.get_result() is False
        outcome.force_result(True)
        # The rewrite is observable inside this callback only.
        local_reads.append(outcome.get_result())

    undo = pm.add_hookcall_monitoring(lambda *a: None, after)
    try:
        assert pm.hook.check() is False
    finally:
        undo()

    assert local_reads == [True]


def test_veto_monitoring_rewrite_cannot_demote_approval(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Approver())

    def after(outcome, hook_name, hook_impls, kwargs):
        outcome.force_result(False)

    undo = pm.add_hookcall_monitoring(lambda *a: None, after)
    try:
        assert pm.hook.check() is True
    finally:
        undo()


def test_veto_nested_monitoring_layers_each_see_canonical_verdict(
    pm: PluginManager,
) -> None:
    _add_veto_spec(pm)
    inner_seen: list[Any] = []
    outer_seen: list[Any] = []

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    pm.register(Denier())

    def inner_after(outcome, hook_name, hook_impls, kwargs):
        inner_seen.append(outcome.get_result())
        outcome.force_result(True)

    def outer_after(outcome, hook_name, hook_impls, kwargs):
        outer_seen.append(outcome.get_result())

    undo_inner = pm.add_hookcall_monitoring(lambda *a: None, inner_after)
    undo_outer = pm.add_hookcall_monitoring(lambda *a: None, outer_after)
    try:
        assert pm.hook.check() is False
    finally:
        undo_outer()
        undo_inner()

    assert inner_seen == [False]
    assert outer_seen == [False]


@pytest.mark.parametrize("which", ["before", "after"])
def test_veto_monitoring_callback_exceptions_propagate(
    pm: PluginManager, which: str
) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    pm.register(Approver())

    def before(hook_name, hook_impls, kwargs):
        if which == "before":
            raise ValueError("before monitoring boom")

    def after(outcome, hook_name, hook_impls, kwargs):
        if which == "after":
            raise RuntimeError("after monitoring boom")

    undo = pm.add_hookcall_monitoring(before, after)
    try:
        with pytest.raises((ValueError, RuntimeError), match="monitoring boom"):
            pm.hook.check()
    finally:
        undo()


# ---------------------------------------------------------------------------
# Nested and concurrent calls tally independently
# ---------------------------------------------------------------------------


def test_veto_nested_hooks_tally_independently(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(veto=True)
        def outer(self):
            """Outer security check."""

        @hookspec(veto=True)
        def inner(self):
            """Inner security check."""

    pm.add_hookspecs(Hooks)

    class OuterPlugin:
        def __init__(self, manager: PluginManager) -> None:
            self.pm = manager

        @hookimpl
        def outer(self):
            return self.pm.hook.inner()

    class InnerDenier:
        @hookimpl
        def inner(self) -> bool:
            return False

    pm.register(OuterPlugin(pm))
    pm.register(InnerDenier())

    assert pm.hook.outer() is False

    # A separate manager with an approving inner hook lets the outer call pass.
    pm2 = PluginManager("example")
    pm2.add_hookspecs(Hooks)

    class InnerApprover:
        @hookimpl
        def inner(self) -> bool:
            return True

    pm2.register(OuterPlugin(pm2))
    pm2.register(InnerApprover())
    assert pm2.hook.outer() is True


def test_veto_reentrant_same_hook_calls_tally_separately(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(veto=True)
        def check(self, depth: int):
            """Re-entrant check."""

    pm.add_hookspecs(Hooks)
    nested_verdict: list[bool] = []

    class ReentrantPlugin:
        @hookimpl
        def check(self, depth: int) -> bool:
            if depth == 0:
                nested_verdict.append(pm.hook.check(depth=1))
            return True

    pm.register(ReentrantPlugin())

    assert pm.hook.check(depth=0) is True
    assert nested_verdict == [True]


def test_veto_concurrent_calls_have_independent_tallies(pm: PluginManager) -> None:
    _add_veto_spec(pm)
    vote_count = 0
    lock = threading.Lock()

    class Checks:
        @hookimpl
        def check(self) -> bool:
            nonlocal vote_count
            with lock:
                vote_count += 1
            return True

    pm.register(Checks())

    results: list[bool] = []
    errors: list[BaseException] = []

    def run_five_checks() -> None:
        for _ in range(5):
            results.append(pm.hook.check())

    threads = [threading.Thread(target=run_five_checks) for _ in range(16)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert errors == []
    assert results == [True] * (16 * 5)
    assert vote_count == 16 * 5


def test_veto_concurrent_rejections_all_return_false(pm: PluginManager) -> None:
    _add_veto_spec(pm)

    class Approver:
        @hookimpl
        def check(self) -> bool:
            return True

    class Denier:
        @hookimpl
        def check(self) -> bool:
            return False

    pm.register(Approver())
    pm.register(Denier())

    results: list[bool] = []
    threads = [
        threading.Thread(target=lambda: results.append(pm.hook.check()))
        for _ in range(32)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results == [False] * 32


# ---------------------------------------------------------------------------
# Direct _multicall entry with temporary HookImpls (testing fixture style)
# ---------------------------------------------------------------------------


def test_veto_multicall_direct_temporary_and_registered_impls() -> None:
    votes: list[str] = []
    opts = _veto_opts()

    def registered_vote() -> bool:
        votes.append("registered")
        return True

    def temp_abstain() -> None:
        votes.append("temp-abstain")
        return None

    def temp_deny() -> bool:
        votes.append("temp-deny")
        return False

    impls = [
        HookImpl(object(), "registered", registered_vote, opts),
        HookImpl(None, "<temp>", temp_abstain, opts),
        HookImpl(None, "<temp>", temp_deny, opts),
    ]

    assert _multicall("check", impls, {}, False, veto=True) is False
    assert votes == ["temp-deny", "temp-abstain", "registered"]


def test_non_veto_hook_keeps_list_result_behavior(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def check(self, value: int):
            """Ordinary (non-veto) hook."""

    pm.add_hookspecs(Hooks)

    class Plugin:
        @hookimpl
        def check(self, value: int) -> int:
            return value + 1

    class Wrapper:
        @hookimpl(wrapper=True)
        def check(self, value: int):
            result = yield
            return [item * 10 for item in result]

    pm.register(Plugin())
    pm.register(Wrapper())

    assert pm.hook.check(value=1) == [20]
