"""
``PluginManager.add_hookspecs(..., atomic=True)`` unit and concurrency testing.
"""

from __future__ import annotations

import threading
from typing import Any
import warnings

import pytest

from pluggy import HookCaller
from pluggy import HookCallError
from pluggy import HookimplMarker
from pluggy import HookspecMarker
from pluggy import PluginManager
from pluggy import PluginValidationError


hookspec = HookspecMarker("example")
hookimpl = HookimplMarker("example")


@pytest.fixture
def pending_pm(pm: PluginManager) -> PluginManager:
    """A manager with a hookimpl registered before any hookspec exists,
    i.e. still pending validation."""

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            return arg + 1

    pm.register(Plugin1())
    return pm


@pytest.fixture
def subset_pm(pm: PluginManager) -> tuple[PluginManager, HookCaller, Any, Any]:
    """A manager with two plugins and a subset hook caller, obtained before
    any hookspec exists, which excludes the first plugin."""

    out = []

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            out.append(("plugin1", arg))
            return "plugin1"

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            out.append(("plugin2", arg))
            return "plugin2"

    plugin1, plugin2 = Plugin1(), Plugin2()
    pm.register(plugin1)
    pm.register(plugin2)
    subset = pm.subset_hook_caller("he_method1", [plugin1])
    return pm, subset, plugin1, plugin2


def test_atomic_success_returns_none(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

        @hookspec
        def he_method2(self): ...

    assert pm.add_hookspecs(Hooks, atomic=True) is None  # type: ignore[func-returns-value]
    assert pm.hook.he_method1.has_spec()
    assert pm.hook.he_method2.has_spec()


def test_atomic_default_is_false(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    assert pm.add_hookspecs(Hooks) is None  # type: ignore[func-returns-value]
    assert pm.hook.he_method1.has_spec()


def test_atomic_empty_batch_raises(pm: PluginManager) -> None:
    class NoHooks:
        pass

    with pytest.raises(ValueError, match="did not find any 'example' hooks"):
        pm.add_hookspecs(NoHooks, atomic=True)


def test_atomic_failure_installs_nothing(pending_pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_a_new(self): ...

        @hookspec
        def he_method1(self, mismatched_arg): ...

    with pytest.raises(PluginValidationError):
        pending_pm.add_hookspecs(Hooks, atomic=True)
    # The new hook name must not appear at all.
    assert not hasattr(pending_pm.hook, "he_a_new")
    # The existing caller keeps its state: no spec, impls untouched.
    caller = pending_pm.hook.he_method1
    assert not caller.has_spec()
    assert len(caller.get_hookimpls()) == 1
    # check_pending() judges exactly as before the failed install.
    with pytest.raises(PluginValidationError, match="unknown hook 'he_method1'"):
        pending_pm.check_pending()


def test_atomic_failure_then_retry_with_compatible_specs(
    pending_pm: PluginManager,
) -> None:
    class BadHooks:
        @hookspec
        def he_method1(self, mismatched_arg): ...

    with pytest.raises(PluginValidationError):
        pending_pm.add_hookspecs(BadHooks, atomic=True)

    class GoodHooks:
        @hookspec(firstresult=True)
        def he_method1(self, arg): ...

    # The same manager accepts a corrected, compatible namespace.
    assert pending_pm.add_hookspecs(GoodHooks, atomic=True) is None  # type: ignore[func-returns-value]
    assert pending_pm.hook.he_method1.has_spec()
    pending_pm.check_pending()
    assert pending_pm.hook.he_method1(arg=1) == 2


def test_atomic_batch_with_existing_spec_raises_valueerror(
    pending_pm: PluginManager,
) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    pending_pm.add_hookspecs(Hooks, atomic=True)

    class DupHooks:
        @hookspec
        def he_method1(self, arg): ...

        @hookspec
        def he_brand_new(self): ...

    with pytest.raises(ValueError, match="already registered within namespace"):
        pending_pm.add_hookspecs(DupHooks, atomic=True)
    # The duplicate aborts the whole batch: the other name is not installed.
    assert not hasattr(pending_pm.hook, "he_brand_new")


def test_atomic_nonatomic_keeps_partial_installs(pm: PluginManager) -> None:
    class Plugin1:
        @hookimpl
        def he_zbad(self, arg): ...

    pm.register(Plugin1())

    class Hooks:
        @hookspec
        def he_a_good(self): ...

        @hookspec
        def he_zbad(self, mismatched_arg): ...

    # Legacy behavior (atomic=False): the failure leaves earlier specs in,
    # including the half-installed one whose implementations failed
    # validation, and a retry with a fixed namespace reports the duplicate.
    with pytest.raises(PluginValidationError):
        pm.add_hookspecs(Hooks)
    assert pm.hook.he_a_good.has_spec()
    assert pm.hook.he_zbad.has_spec()

    class FixedHooks:
        @hookspec
        def he_zbad(self, arg): ...

    with pytest.raises(ValueError, match="already registered within namespace"):
        pm.add_hookspecs(FixedHooks)


def test_atomic_existing_handle_uses_new_spec(pending_pm: PluginManager) -> None:
    handle = pending_pm.hook.he_method1
    assert handle(arg=1) == [2]

    class Hooks:
        @hookspec(firstresult=True)
        def he_method1(self, arg): ...

    pending_pm.add_hookspecs(Hooks, atomic=True)
    # The handle lent out before the install keeps working, now following
    # the new specification: firstresult decides a scalar result, and
    # argument checking warns about missing arguments.
    assert handle(arg=1) == 2
    with pytest.warns(UserWarning, match="cannot be found in this hook call"):
        with pytest.raises(HookCallError):
            handle()


def test_atomic_subset_handle_still_excludes(
    subset_pm: tuple[PluginManager, HookCaller, Any, Any],
) -> None:
    pm, subset, plugin1, plugin2 = subset_pm

    class Hooks:
        @hookspec(firstresult=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks, atomic=True)
    # The subset handle obtained before the install still excludes plugin1
    # and follows the new specification (firstresult).
    assert subset(arg=1) == "plugin2"
    # The full relay handle sees both plugins again.
    assert pm.hook.he_method1(arg=1) == "plugin2"  # firstresult: plugin2 runs first
    pm.unregister(plugin2)
    assert subset(arg=1) is None


def test_atomic_check_pending_before_and_after_install(
    pending_pm: PluginManager,
) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    # Before the install the impl is pending: check_pending raises.
    with pytest.raises(PluginValidationError):
        pending_pm.check_pending()
    pending_pm.add_hookspecs(Hooks, atomic=True)
    # After the successful install the pending impl is verified.
    pending_pm.check_pending()


class _BlockingDiscoveryPM(PluginManager):
    """A manager whose hookspec discovery can be stalled once, to simulate
    user code blocking while a batch install is being prepared."""

    def __init__(self) -> None:
        super().__init__("example")
        self.discovery_gate = threading.Event()
        self.discovery_entered = threading.Event()
        self.discovery_armed = False

    def parse_hookspec_opts(self, module_or_class, name):
        if self.discovery_armed:
            self.discovery_armed = False
            self.discovery_entered.set()
            self.discovery_gate.wait(timeout=10)
        return super().parse_hookspec_opts(module_or_class, name)


def test_stalled_discovery_does_not_block_calls_or_pending() -> None:
    pm = _BlockingDiscoveryPM()

    class ExistingHooks:
        @hookspec
        def he_existing(self, arg): ...

    pm.add_hookspecs(ExistingHooks)

    class Plugin1:
        @hookimpl
        def he_existing(self, arg):
            return arg * 2

    pm.register(Plugin1())

    class BatchHooks:
        @hookspec
        def he_new1(self): ...

        @hookspec
        def he_new2(self): ...

    pm.discovery_armed = True
    installer = threading.Thread(
        target=pm.add_hookspecs, args=(BatchHooks,), kwargs={"atomic": True}
    )
    installer.start()
    assert pm.discovery_entered.wait(timeout=5)

    # Existing hook calls keep working on the old state.
    assert pm.hook.he_existing(arg=3) == [6]
    # check_pending() keeps working on the old state.
    pm.check_pending()

    # Unrelated registrations and unregistrations complete first.
    class Other:
        @hookimpl
        def he_other(self): ...

    other = Other()
    pm.register(other)
    pm.unregister(other)

    # An unrelated specification install completes first.
    class MoreHooks:
        @hookspec
        def he_more(self): ...

    pm.add_hookspecs(MoreHooks, atomic=True)
    assert pm.hook.he_more.has_spec()

    pm.discovery_gate.set()
    installer.join(timeout=5)
    assert not installer.is_alive()
    assert pm.hook.he_new1.has_spec()
    assert pm.hook.he_new2.has_spec()


def test_register_during_stalled_install_participates_in_validation() -> None:
    pm = _BlockingDiscoveryPM()

    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    errors = []

    def install() -> None:
        try:
            pm.add_hookspecs(Hooks, atomic=True)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    pm.discovery_armed = True
    installer = threading.Thread(target=install)
    installer.start()
    assert pm.discovery_entered.wait(timeout=5)

    # This registration is ordered before the install's commit: it completes
    # and its implementations take part in the batch's validation.
    class Bad:
        @hookimpl
        def he_method1(self, mismatched_arg): ...

    pm.register(Bad())

    pm.discovery_gate.set()
    installer.join(timeout=5)
    assert not installer.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], PluginValidationError)
    # The failed batch installed nothing; the caller keeps no spec.
    assert not pm.hook.he_method1.has_spec()
    with pytest.raises(PluginValidationError, match="unknown hook 'he_method1'"):
        pm.check_pending()


def test_unregister_during_stalled_install() -> None:
    pm = _BlockingDiscoveryPM()

    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    class Bad:
        @hookimpl
        def he_method1(self, mismatched_arg): ...

    bad = Bad()
    pm.register(bad)

    errors = []

    def install() -> None:
        try:
            pm.add_hookspecs(Hooks, atomic=True)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    pm.discovery_armed = True
    installer = threading.Thread(target=install)
    installer.start()
    assert pm.discovery_entered.wait(timeout=5)

    # Removing the incompatible implementation before the commit lets the
    # batch validate and install cleanly.
    pm.unregister(bad)

    pm.discovery_gate.set()
    installer.join(timeout=5)
    assert not installer.is_alive()
    assert errors == []
    assert pm.hook.he_method1.has_spec()


def test_stalled_validation_register_revalidates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pm = PluginManager("example")

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            return arg

    pm.register(Plugin1())

    class Hooks:
        @hookspec(warn_on_impl=UserWarning("he_method1 is deprecated"))
        def he_method1(self, arg): ...

    warning_blocked = threading.Event()
    release_warning = threading.Event()

    def blocking_showwarning(*args: Any, **kwargs: Any) -> None:
        warning_blocked.set()
        release_warning.wait(timeout=10)

    monkeypatch.setattr(warnings, "showwarning", blocking_showwarning)

    errors = []

    def install() -> None:
        try:
            pm.add_hookspecs(Hooks, atomic=True)
        except BaseException as e:  # noqa: BLE001
            errors.append(e)

    with warnings.catch_warnings():
        warnings.simplefilter("always")
        installer = threading.Thread(target=install)
        installer.start()
        # The install is stalled inside validation, delivering the
        # warn_on_impl warning for the already registered implementation.
        assert warning_blocked.wait(timeout=5)

        # Existing hook calls and check_pending() keep working on the old
        # state while the validation is stalled.
        assert pm.hook.he_method1(arg=1) == [1]
        with pytest.raises(PluginValidationError, match="unknown hook 'he_method1'"):
            pm.check_pending()

        # A registration ordered before the commit completes and joins the
        # state the batch is validated against.
        class Bad:
            @hookimpl
            def he_method1(self, mismatched_arg): ...

        pm.register(Bad())

        release_warning.set()
        installer.join(timeout=5)
    assert not installer.is_alive()
    # The commit noticed the changed state, re-validated including the new
    # implementation, and failed the whole batch.
    assert len(errors) == 1
    assert isinstance(errors[0], PluginValidationError)
    assert not pm.hook.he_method1.has_spec()


def test_install_commit_does_not_wait_for_inflight_call(pm: PluginManager) -> None:
    release_call = threading.Event()
    call_entered = threading.Event()

    class Slow:
        @hookimpl
        def he_method1(self, arg):
            if arg == "block":
                call_entered.set()
                release_call.wait(timeout=10)
            return arg

    pm.register(Slow())
    handle = pm.hook.he_method1

    results = []
    caller = threading.Thread(target=lambda: results.append(handle(arg="block")))
    caller.start()
    assert call_entered.wait(timeout=5)

    class Hooks:
        @hookspec(firstresult=True)
        def he_method1(self, arg): ...

    # The call is already inside the plugin; the install commits without
    # waiting for it to return.
    done = threading.Event()

    def install() -> None:
        pm.add_hookspecs(Hooks, atomic=True)
        done.set()

    installer = threading.Thread(target=install)
    installer.start()
    assert done.wait(timeout=5)
    assert pm.hook.he_method1.has_spec()

    # The in-flight call finishes by the original rules: its snapshot had no
    # specification, so no firstresult applies and it returns a list.
    release_call.set()
    caller.join(timeout=5)
    assert results == [["block"]]
    # New calls through the same handle follow the new specification.
    assert handle(arg="x") == "x"


def test_concurrent_atomic_installs_serialize() -> None:
    class BarrierPM(PluginManager):
        def __init__(self) -> None:
            super().__init__("example")
            self.gate = threading.Event()
            self.both_entered = threading.Event()
            self._entered = 0
            self._armed = 2
            self._count_lock = threading.Lock()

        def parse_hookspec_opts(self, module_or_class, name):
            with self._count_lock:
                block = self._armed > 0
                if block:
                    self._armed -= 1
                    self._entered += 1
                    if self._entered == 2:
                        self.both_entered.set()
            if block:
                self.gate.wait(timeout=10)
            return super().parse_hookspec_opts(module_or_class, name)

    pm = BarrierPM()

    class HooksA:
        @hookspec
        def he_method1(self, arg): ...

    class HooksB:
        @hookspec
        def he_method1(self, arg): ...

    outcomes = []

    def install(namespace, tag) -> None:
        try:
            pm.add_hookspecs(namespace, atomic=True)
            outcomes.append((tag, "installed"))
        except ValueError:
            outcomes.append((tag, "duplicate"))

    first = threading.Thread(target=install, args=(HooksA, "A"))
    second = threading.Thread(target=install, args=(HooksB, "B"))
    first.start()
    second.start()
    assert pm.both_entered.wait(timeout=5)
    pm.gate.set()
    first.join(timeout=5)
    second.join(timeout=5)
    assert not first.is_alive()
    assert not second.is_alive()
    # The two installs are serialized: exactly one commits its batch, the
    # other one then finds the specification already registered.
    assert sorted(outcomes) == [("A", "duplicate"), ("B", "installed")] or sorted(
        outcomes
    ) == [("A", "installed"), ("B", "duplicate")]
    assert pm.hook.he_method1.has_spec()


def test_register_after_install_validated_against_new_spec(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks, atomic=True)

    # A registration ordered after the install is validated against the
    # specification in effect at that time.
    class Bad:
        @hookimpl
        def he_method1(self, mismatched_arg): ...

    with pytest.raises(PluginValidationError):
        pm.register(Bad())

    class Good:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    pm.register(Good())
    assert pm.hook.he_method1(arg=2) == [20]
