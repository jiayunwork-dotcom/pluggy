"""
``PluginManager`` unit and public API testing.
"""

import importlib.metadata
import threading
from typing import Any

import pytest

from pluggy import HookCallError
from pluggy import HookimplMarker
from pluggy import HookspecMarker
from pluggy import PluginManager
from pluggy import PluginValidationError


hookspec = HookspecMarker("example")
hookimpl = HookimplMarker("example")


def test_plugin_double_register(pm: PluginManager) -> None:
    """Registering the same plugin more then once isn't allowed"""
    pm.register(42, name="abc")
    with pytest.raises(ValueError):
        pm.register(42, name="abc")
    with pytest.raises(ValueError):
        pm.register(42, name="def")


def test_pm(pm: PluginManager) -> None:
    """Basic registration with objects"""

    class A:
        pass

    a1, a2 = A(), A()
    pm.register(a1)
    assert pm.is_registered(a1)
    pm.register(a2, "hello")
    assert pm.is_registered(a2)
    out = pm.get_plugins()
    assert a1 in out
    assert a2 in out
    assert pm.get_plugin("hello") == a2
    assert pm.unregister(a1) == a1
    assert not pm.is_registered(a1)

    out2 = pm.list_name_plugin()
    assert len(out2) == 1
    assert out2 == [("hello", a2)]


def test_has_plugin(pm: PluginManager) -> None:
    class A:
        pass

    a1 = A()
    pm.register(a1, "hello")
    assert pm.is_registered(a1)
    assert pm.has_plugin("hello")


def test_register_dynamic_attr(he_pm: PluginManager) -> None:
    class A:
        def __getattr__(self, name):
            if name[0] != "_":
                return 42
            raise AttributeError(name)

    a = A()
    a.test

    he_pm.register(a)
    assert not he_pm.get_hookcallers(a)


def test_pm_name(pm: PluginManager) -> None:
    class A:
        pass

    a1 = A()
    name = pm.register(a1, name="hello")
    assert name == "hello"
    pm.unregister(a1)
    assert pm.get_plugin("hello") is None
    assert not pm.is_registered(a1)
    assert not pm.get_plugins()
    name2 = pm.register(a1, name="hello")
    assert name2 == name
    pm.unregister(name="hello")
    assert pm.get_plugin("hello") is None
    assert not pm.is_registered(a1)
    assert not pm.get_plugins()


def test_set_blocked(pm: PluginManager) -> None:
    class A:
        pass

    a1 = A()
    name = pm.register(a1)
    assert name is not None
    assert pm.is_registered(a1)
    assert not pm.is_blocked(name)
    assert pm.get_plugins() == {a1}

    pm.set_blocked(name)
    assert pm.is_blocked(name)
    assert not pm.is_registered(a1)
    assert pm.get_plugins() == set()

    pm.set_blocked("somename")
    assert pm.is_blocked("somename")
    assert not pm.register(A(), "somename")
    pm.unregister(name="somename")
    assert pm.is_blocked("somename")
    assert pm.get_plugins() == set()

    # Unblock.
    assert not pm.unblock("someothername")
    assert pm.unblock("somename")
    assert not pm.is_blocked("somename")
    assert not pm.unblock("somename")
    assert pm.register(A(), "somename")


def test_register_mismatch_method(he_pm: PluginManager) -> None:
    class hello:
        @hookimpl
        def he_method_notexists(self):
            pass  # pragma: no cover

    plugin = hello()

    he_pm.register(plugin)
    with pytest.raises(PluginValidationError) as excinfo:
        he_pm.check_pending()
    assert excinfo.value.plugin is plugin


def test_register_mismatch_arg(he_pm: PluginManager) -> None:
    class hello:
        @hookimpl
        def he_method1(self, qlwkje):
            pass  # pragma: no cover

    plugin = hello()

    with pytest.raises(PluginValidationError) as excinfo:
        he_pm.register(plugin)
    assert excinfo.value.plugin is plugin


def test_register_hookwrapper_not_a_generator_function(he_pm: PluginManager) -> None:
    class hello:
        @hookimpl(hookwrapper=True)
        def he_method1(self):
            pass  # pragma: no cover

    plugin = hello()

    with pytest.raises(PluginValidationError, match="generator function") as excinfo:
        he_pm.register(plugin)
    assert excinfo.value.plugin is plugin


def test_register_both_wrapper_and_hookwrapper(he_pm: PluginManager) -> None:
    class hello:
        @hookimpl(wrapper=True, hookwrapper=True)
        def he_method1(self):
            yield  # pragma: no cover

    plugin = hello()

    with pytest.raises(
        PluginValidationError, match="wrapper.*hookwrapper.*mutually exclusive"
    ) as excinfo:
        he_pm.register(plugin)
    assert excinfo.value.plugin is plugin


def test_register(pm: PluginManager) -> None:
    class MyPlugin:
        @hookimpl
        def he_method1(self): ...  # pragma: no cover

    my = MyPlugin()
    pm.register(my)
    assert pm.get_plugins() == {my}
    my2 = MyPlugin()
    pm.register(my2)
    assert pm.get_plugins() == {my, my2}

    assert pm.is_registered(my)
    assert pm.is_registered(my2)
    pm.unregister(my)
    assert not pm.is_registered(my)
    assert pm.get_plugins() == {my2}

    with pytest.raises(AssertionError, match=r"not registered"):
        pm.unregister(my)


def test_unregister_blocked(pm: PluginManager) -> None:
    class Plugin:
        pass

    p = Plugin()
    pm.set_blocked("error")
    pm.register(p, "error")
    # bloked plugins can be unregistred many times atm
    pm.unregister(p, "error")
    pm.unregister(p, "error")


def test_register_unknown_hooks(pm: PluginManager) -> None:
    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            return arg + 1

    pname = pm.register(Plugin1())
    assert pname is not None

    class Hooks:
        @hookspec
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    # assert not pm._unverified_hooks
    assert pm.hook.he_method1(arg=1) == [2]
    hookcallers = pm.get_hookcallers(pm.get_plugin(pname))
    assert hookcallers is not None
    assert len(hookcallers) == 1


def test_register_historic(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    pm.hook.he_method1.call_historic(kwargs=dict(arg=1))
    out = []

    class Plugin:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    pm.register(Plugin())
    assert out == [1]

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg * 10)

    pm.register(Plugin2())
    assert out == [1, 10]
    pm.hook.he_method1.call_historic(kwargs=dict(arg=12))
    assert out == [1, 10, 120, 12]


def test_historic_with_subset_hook_caller(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    out = []

    class Plugin:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    plugin = Plugin()
    pm.register(plugin)

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg * 10)

    shc = pm.subset_hook_caller("he_method1", remove_plugins=[plugin])
    shc.call_historic(kwargs=dict(arg=1))

    pm.register(Plugin2())
    assert out == [10]

    pm.register(Plugin())
    assert out == [10, 1]


# ---------------------------------------------------------------------------
# scoped historic hooks
# ---------------------------------------------------------------------------


def test_scoped_history_requires_historic() -> None:
    """scoped_history can only be enabled together with historic."""
    with pytest.raises(ValueError, match="scoped_history can only be enabled"):

        class Hooks:
            @hookspec(scoped_history=True)
            def he_method1(self, arg): ...


def test_scoped_history_invalid_register_audiences(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    class Plugin:
        @hookimpl
        def he_method1(self, arg): ...

    for bad in (["a"], ("",), (1,), ("a", "")):
        with pytest.raises(ValueError, match="historic_audiences"):
            pm.register(Plugin(), historic_audiences=bad)  # type: ignore[arg-type]
    # Nothing was registered.
    assert pm.get_plugins() == set()


def test_scoped_history_audiences_rejected_on_plain_historic(
    pm: PluginManager,
) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    class Plugin:
        @hookimpl
        def he_method1(self, arg): ...

    plugin = Plugin()
    with pytest.raises(ValueError, match="not a scoped historic hook"):
        pm.register(plugin, historic_audiences=("a",))
    assert not pm.is_registered(plugin)
    assert pm.get_plugins() == set()


def test_scoped_history_call_requires_audience(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    with pytest.raises(ValueError, match="requires a non-empty 'audience'"):
        pm.hook.he_method1.call_historic(kwargs=dict(arg=1))
    with pytest.raises(ValueError, match="requires a non-empty 'audience'"):
        pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="")
    # Invalid calls are not memorized.
    assert pm.hook.he_method1._scoped_call_history == []


def test_plain_historic_rejects_audience(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    with pytest.raises(ValueError, match="is not a scoped historic hook"):
        pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")
    assert pm.hook.he_method1._call_history == []


def test_scoped_history_delivery_and_replay(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    out = []

    class Plugin:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        @hookimpl
        def he_method1(self, arg):
            out.append((self.tag, arg))

    live_a = Plugin("live-a")
    live_b = Plugin("live-b")
    pm.register(live_a, historic_audiences=("a",))
    pm.register(live_b, historic_audiences=("b",))

    # Only the matching audience gets the live call.
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")
    assert out == [("live-a", 1)]

    # Late subscribers: matching audience receives the replay, others don't.
    late_a = Plugin("late-a")
    pm.register(late_a, historic_audiences=("a",))
    assert out == [("live-a", 1), ("late-a", 1)]

    late_b = Plugin("late-b")
    pm.register(late_b, historic_audiences=("b",))
    assert out == [("live-a", 1), ("late-a", 1)]

    # A plugin may subscribe to several audiences.
    multi = Plugin("multi")
    pm.register(multi, historic_audiences=("a", "b"))
    assert out == [("live-a", 1), ("late-a", 1), ("multi", 1)]

    pm.hook.he_method1.call_historic(kwargs=dict(arg=2), audience="b")
    received_b = {tag for tag, arg in out if arg == 2}
    assert received_b == {"live-b", "late-b", "multi"}
    assert all(arg != 2 for tag, arg in out if tag in ("live-a", "late-a"))


def test_scoped_history_replay_in_publication_order_once(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    for i in range(5):
        pm.hook.he_method1.call_historic(kwargs=dict(arg=i), audience="a")
    # A call to another audience must not be delivered to the new plugin.
    pm.hook.he_method1.call_historic(kwargs=dict(arg=99), audience="other")

    out = []

    class Plugin:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    pm.register(Plugin(), historic_audiences=("a",))
    assert out == [0, 1, 2, 3, 4]

    # Registering another implementation does not redeliver to the first one.
    out.clear()
    pm.register(Plugin(), historic_audiences=("a",))
    assert out == [0, 1, 2, 3, 4]


def test_scoped_history_new_calls_during_registration_are_caught_up(
    pm: PluginManager,
) -> None:
    """Calls published while a registration is replaying history are either
    replayed to the new implementation or reach it live, exactly once."""
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    out = []
    release = threading.Event()
    entered = threading.Event()

    class SlowPlugin:
        @hookimpl
        def he_method1(self, arg):
            if arg == 1:
                entered.set()
                release.wait(timeout=5)
            out.append(arg)

    t = threading.Thread(
        target=pm.register,
        args=(SlowPlugin(),),
        kwargs={"historic_audiences": ("a",)},
    )
    t.start()
    assert entered.wait(timeout=5)

    # Published while the replay is still in progress.
    pm.hook.he_method1.call_historic(kwargs=dict(arg=2), audience="a")
    release.set()
    t.join(timeout=5)
    assert not t.is_alive()
    assert sorted(out) == [1, 2], out


def test_scoped_history_remembers_subset_exclusions(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    out = []

    class Plugin:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        @hookimpl
        def he_method1(self, arg):
            out.append((self.tag, arg))

    excluded = Plugin("excluded")
    kept = Plugin("kept")
    pm.register(excluded, historic_audiences=("a",))
    pm.register(kept, historic_audiences=("a",))

    shc = pm.subset_hook_caller("he_method1", remove_plugins=[excluded])
    shc.call_historic(kwargs=dict(arg=1), audience="a")
    assert out == [("kept", 1)]

    # Re-registering the very same object, even under another name, does not
    # give it access to the call it was excluded from.
    pm.unregister(excluded)
    pm.register(excluded, name="renamed", historic_audiences=("a",))
    assert out == [("kept", 1)]

    # A different object still receives the matching replay.
    fresh = Plugin("fresh")
    pm.register(fresh, historic_audiences=("a",))
    assert out == [("kept", 1), ("fresh", 1)]

    # A later, unfiltered publication reaches the renamed object too.
    pm.hook.he_method1.call_historic(kwargs=dict(arg=2), audience="a")
    assert {tag for tag, arg in out if arg == 2} == {
        "kept",
        "excluded",
        "fresh",
    }


def test_scoped_history_result_callback_only_non_none(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    class Returning:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    class Silent:
        @hookimpl
        def he_method1(self, arg):
            return None

    pm.register(Returning(), name="ret-live", historic_audiences=("a",))
    pm.register(Silent(), name="silent-live", historic_audiences=("a",))

    results: list[Any] = []
    pm.hook.he_method1.call_historic(
        result_callback=results.append, kwargs=dict(arg=1), audience="a"
    )
    assert results == [10]

    pm.register(Returning(), name="ret-late", historic_audiences=("a",))
    assert results == [10, 10]

    # A non-subscriber is never called, so the callback gets nothing for it.
    pm.register(Returning(), name="ret-other", historic_audiences=("b",))
    assert results == [10, 10]


def test_scoped_history_failed_replay_undoes_registration(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    class Boom:
        @hookimpl
        def he_method1(self, arg):
            raise RuntimeError("boom")

    before = pm.get_plugins()
    plugin = Boom()
    with pytest.raises(RuntimeError, match="boom"):
        pm.register(plugin, historic_audiences=("a",))

    # The whole registration is undone: plugin, name and hookimpl.
    assert pm.get_plugins() == before
    assert not pm.is_registered(plugin)
    assert pm.hook.he_method1.get_hookimpls() == []
    # History and already executed callbacks are left untouched.
    history = pm.hook.he_method1._scoped_call_history
    assert history is not None
    assert len(history) == 1


def test_scoped_history_registration_invisible_until_replay_done(
    pm: PluginManager,
) -> None:
    """While history is replayed, the registering plugin is not yet visible
    to other hooks or to concurrent live deliveries."""
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    seen_during_replay = []
    release = threading.Event()
    entered = threading.Event()

    class ReplayingPlugin:
        @hookimpl
        def he_method1(self, arg):
            entered.set()
            release.wait(timeout=5)
            seen_during_replay.append(pm.get_plugins())

    replaying = ReplayingPlugin()
    t = threading.Thread(
        target=pm.register,
        args=(replaying,),
        kwargs={"historic_audiences": ("a",)},
    )
    t.start()
    assert entered.wait(timeout=5)
    # The plugin cannot be looked up while its replay is still running.
    assert pm.get_plugins() == set()
    assert pm.get_hookcallers(replaying) is None
    release.set()
    t.join(timeout=5)
    assert not t.is_alive()
    assert len(pm.get_plugins()) == 1


def test_scoped_history_stuck_replay_does_not_block_publishing(
    pm: PluginManager,
) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    release = threading.Event()
    entered = threading.Event()

    class Slow:
        @hookimpl
        def he_method1(self, arg):
            entered.set()
            release.wait(timeout=5)

    t = threading.Thread(
        target=pm.register, args=(Slow(),), kwargs={"historic_audiences": ("a",)}
    )
    t.start()
    assert entered.wait(timeout=5)

    published = threading.Event()

    def publish():
        pm.hook.he_method1.call_historic(kwargs=dict(arg=2), audience="a")
        published.set()

    pt = threading.Thread(target=publish)
    pt.start()
    assert published.wait(timeout=5)
    release.set()
    t.join(timeout=5)
    pt.join(timeout=5)


def test_scoped_history_concurrent_register_publish_exactly_once(
    pm: PluginManager,
) -> None:
    """A publication racing with a registration is delivered live or replayed,
    but never twice to the same implementation.

    A blocking replay holds the registering implementation back while another
    thread publishes in the window between the last replay and the moment the
    implementation becomes visible for live calls.
    """
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    # One event so the registration has history to replay.
    pm.hook.he_method1.call_historic(kwargs=dict(arg=0), audience="a")

    release = threading.Event()
    replay_started = threading.Event()
    can_publish = threading.Event()
    publish_done = threading.Event()

    received: list[int] = []

    class RacingPlugin:
        @hookimpl
        def he_method1(self, arg):
            received.append(arg)
            if arg == 0:
                replay_started.set()
                # Hold the replay open so the publisher can fire while this
                # implementation is still invisible to live calls.
                can_publish.set()
                release.wait(timeout=5)

    plugin = RacingPlugin()
    t = threading.Thread(
        target=pm.register, args=(plugin,), kwargs={"historic_audiences": ("a",)}
    )
    t.start()
    assert replay_started.wait(timeout=5)
    assert can_publish.wait(timeout=5)

    def publish():
        # This call lands after the replay snapshot but before the impl is
        # appended: the publisher's own snapshot must therefore not contain
        # the impl, yet the registration must still deliver it exactly once.
        pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")
        publish_done.set()

    pt = threading.Thread(target=publish)
    pt.start()
    assert publish_done.wait(timeout=5)
    release.set()
    t.join(timeout=5)
    pt.join(timeout=5)

    history = pm.hook.he_method1._scoped_call_history
    assert history is not None
    assert len(history) == 2
    # The racing event did not reach the impl live (it was still replaying),
    # so it had to be caught by the second replay pass: each event once.
    assert history[1].delivered_tokens == frozenset()
    assert sorted(received) == [0, 1]
    assert pm.is_registered(plugin)


def test_scoped_history_replay_can_publish_again_same_thread(
    pm: PluginManager,
) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    out = []

    class Nested:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)
            if arg == 1:
                # Re-entrant publishing from the replay callback itself.
                pm.hook.he_method1.call_historic(
                    kwargs=dict(arg=2), audience="a"
                )

    pm.register(Nested(), historic_audiences=("a",))
    assert sorted(out) == [1, 2]


def test_scoped_history_monitoring_sees_only_actual_deliveries(
    pm: PluginManager,
) -> None:
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    class Plugin:
        def __init__(self, tag: str) -> None:
            self.tag = tag

        @hookimpl
        def he_method1(self, arg):
            return self.tag

    pa = Plugin("a")
    pb = Plugin("b")
    pm.register(pa, historic_audiences=("a",))
    pm.register(pb, historic_audiences=("b",))

    seen = []

    def before(hook_name, hook_impls, kwargs):
        seen.append([impl.plugin for impl in hook_impls])

    def after(outcome, hook_name, hook_impls, kwargs):
        pass

    undo = pm.add_hookcall_monitoring(before, after)
    try:
        pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")
        assert seen == [[pa]]
        pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="b")
        assert seen == [[pa], [pb]]

        late = Plugin("late-a")
        pm.register(late, historic_audiences=("a",))
        assert seen[-1] == [late]
    finally:
        undo()


def test_scoped_history_unregister_and_reregister_is_new_registration(
    pm: PluginManager,
) -> None:
    """Unregistering and registering again replays the still-matching history
    to the new registration, but exclusions stay tied to the object."""
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    out = []

    class Plugin:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    plugin = Plugin()
    pm.register(plugin, historic_audiences=("a",))
    assert out == [1]

    pm.unregister(plugin)
    pm.register(plugin, historic_audiences=("a",))
    assert out == [1, 1]


def test_scoped_history_plugin_without_audiences_never_called(
    pm: PluginManager,
) -> None:
    """A registration without historic_audiences gets no scoped deliveries."""
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")

    out = []

    class Plugin:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    pm.register(Plugin())
    assert out == []
    pm.hook.he_method1.call_historic(kwargs=dict(arg=2), audience="a")
    assert out == []


def test_scoped_history_multiple_impls_one_failure_rolls_back(
    pm: PluginManager,
) -> None:
    """A failing replay for any hook of a plugin undoes the whole plugin."""
    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

        @hookspec(historic=True, scoped_history=True)
        def he_method2(self, arg): ...

    pm.add_hookspecs(Hooks)
    pm.hook.he_method1.call_historic(kwargs=dict(arg=1), audience="a")
    pm.hook.he_method2.call_historic(kwargs=dict(arg=1), audience="a")

    class Good:
        @hookimpl
        def he_method1(self, arg):
            return arg

    class Both:
        @hookimpl
        def he_method1(self, arg):
            return arg

        @hookimpl
        def he_method2(self, arg):
            raise RuntimeError("boom method2")

    before = set(pm.get_plugins())
    pm.register(Good(), name="good", historic_audiences=("a",))
    plugin = Both()
    with pytest.raises(RuntimeError, match="boom method2"):
        pm.register(plugin, historic_audiences=("a",))

    assert pm.get_plugins() == before | {pm.get_plugin("good")}
    assert plugin not in pm.get_plugins()
    # Neither hook keeps an implementation from the failed registration.
    assert all(
        impl.plugin is not plugin
        for hook_name in ("he_method1", "he_method2")
        for impl in getattr(pm.hook, hook_name).get_hookimpls()
    )
    # Both histories are preserved.
    history1 = pm.hook.he_method1._scoped_call_history
    history2 = pm.hook.he_method2._scoped_call_history
    assert history1 is not None and history2 is not None
    assert len(history1) == 1
    assert len(history2) == 1


def test_unscoped_historic_keeps_original_behaviour(pm: PluginManager) -> None:
    """Historic hooks without scoped_history are unaffected by the feature."""
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)
    assert not pm.hook.he_method1.is_scoped_history()

    pm.hook.he_method1.call_historic(kwargs=dict(arg=1))
    out = []

    class Plugin:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    # Registering without audiences works exactly as before.
    pm.register(Plugin())
    assert out == [1]


@pytest.mark.parametrize("result_callback", [True, False])
def test_scoped_history_with_result_memorized(
    pm: PluginManager, result_callback: bool
) -> None:
    out: list[Any] = []
    callback = out.append if result_callback else None

    class Hooks:
        @hookspec(historic=True, scoped_history=True)
        def he_method1(self, arg): ...

    pm.add_hookspecs(Hooks)

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    pm.register(Plugin1(), historic_audiences=("a",))
    pm.hook.he_method1.call_historic(
        result_callback=callback, kwargs=dict(arg=1), audience="a"
    )

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    pm.register(Plugin2(), historic_audiences=("a",))
    if result_callback:
        assert out == [10, 10]
    else:
        assert out == []


@pytest.mark.parametrize("result_callback", [True, False])
def test_with_result_memorized(pm: PluginManager, result_callback: bool) -> None:
    """Verify that ``HookCaller._maybe_apply_history()`
    correctly applies the ``result_callback`` function, when provided,
    to the result from calling each newly registered hook.
    """
    out = []
    if not result_callback:
        callback = None
    else:

        def callback(res) -> None:
            out.append(res)

    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    pm.register(Plugin1())

    he_method1 = pm.hook.he_method1
    he_method1.call_historic(result_callback=callback, kwargs=dict(arg=1))

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    pm.register(Plugin2())
    if result_callback:
        assert out == [10, 10]
    else:
        assert out == []


def test_with_callbacks_immediately_executed(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            return arg * 10

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            return arg * 20

    class Plugin3:
        @hookimpl
        def he_method1(self, arg):
            return arg * 30

    out = []
    pm.register(Plugin1())
    pm.register(Plugin2())

    he_method1 = pm.hook.he_method1
    he_method1.call_historic(lambda res: out.append(res), dict(arg=1))
    assert out == [20, 10]
    pm.register(Plugin3())
    assert out == [20, 10, 30]


def test_register_historic_incompat_hookwrapper(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    out = []

    class Plugin:
        @hookimpl(hookwrapper=True)
        def he_method1(self, arg):
            out.append(arg)  # pragma: no cover

    with pytest.raises(PluginValidationError):
        pm.register(Plugin())


def test_register_historic_incompat_wrapper(pm: PluginManager) -> None:
    class Hooks:
        @hookspec(historic=True)
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    class Plugin:
        @hookimpl(wrapper=True)
        def he_method1(self, arg):
            yield  # pragma: no cover

    with pytest.raises(PluginValidationError):
        pm.register(Plugin())


def test_call_extra(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    def he_method1(arg):
        return arg * 10

    out = pm.hook.he_method1.call_extra([he_method1], dict(arg=1))
    assert out == [10]


def test_call_with_too_few_args(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            0 / 0

    pm.register(Plugin1())
    with pytest.raises(ZeroDivisionError):
        pm.hook.he_method1(arg="works")

    with pytest.raises(HookCallError):
        with pytest.warns(UserWarning):
            pm.hook.he_method1()


def test_subset_hook_caller(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)

    out = []

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg)

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            out.append(arg * 10)

    class PluginNo:
        pass

    plugin1, plugin2, plugin3 = Plugin1(), Plugin2(), PluginNo()
    pm.register(plugin1)
    pm.register(plugin2)
    pm.register(plugin3)
    pm.hook.he_method1(arg=1)
    assert out == [10, 1]
    out[:] = []

    hc = pm.subset_hook_caller("he_method1", [plugin1])
    hc(arg=2)
    assert out == [20]
    out[:] = []

    hc = pm.subset_hook_caller("he_method1", [plugin2])
    hc(arg=2)
    assert out == [2]
    out[:] = []

    pm.unregister(plugin1)
    hc(arg=2)
    assert out == []
    out[:] = []

    pm.hook.he_method1(arg=1)
    assert out == [10]

    assert repr(hc) == "<_SubsetHookCaller 'he_method1'>"


def test_get_hookimpls(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self, arg):
            pass

    pm.add_hookspecs(Hooks)
    assert pm.hook.he_method1.get_hookimpls() == []

    class Plugin1:
        @hookimpl
        def he_method1(self, arg):
            pass

    class Plugin2:
        @hookimpl
        def he_method1(self, arg):
            pass

    class PluginNo:
        pass

    plugin1, plugin2, plugin3 = Plugin1(), Plugin2(), PluginNo()
    pm.register(plugin1)
    pm.register(plugin2)
    pm.register(plugin3)

    hookimpls = pm.hook.he_method1.get_hookimpls()
    hook_plugins = [item.plugin for item in hookimpls]
    assert hook_plugins == [plugin1, plugin2]


def test_get_hookcallers(pm: PluginManager) -> None:
    class Hooks:
        @hookspec
        def he_method1(self): ...

        @hookspec
        def he_method2(self): ...

    pm.add_hookspecs(Hooks)

    class Plugin1:
        @hookimpl
        def he_method1(self): ...

        @hookimpl
        def he_method2(self): ...

    class Plugin2:
        @hookimpl
        def he_method1(self): ...

    class Plugin3:
        @hookimpl
        def he_method2(self): ...

    plugin1 = Plugin1()
    pm.register(plugin1)
    plugin2 = Plugin2()
    pm.register(plugin2)
    plugin3 = Plugin3()
    pm.register(plugin3)

    hookcallers1 = pm.get_hookcallers(plugin1)
    assert hookcallers1 is not None
    assert len(hookcallers1) == 2
    hookcallers2 = pm.get_hookcallers(plugin2)
    assert hookcallers2 is not None
    assert len(hookcallers2) == 1
    hookcallers3 = pm.get_hookcallers(plugin3)
    assert hookcallers3 is not None
    assert len(hookcallers3) == 1
    assert hookcallers1 == hookcallers2 + hookcallers3

    assert pm.get_hookcallers(object()) is None


def test_add_hookspecs_nohooks(pm: PluginManager) -> None:
    class NoHooks:
        pass

    with pytest.raises(ValueError):
        pm.add_hookspecs(NoHooks)


def test_load_setuptools_instantiation(monkeypatch, pm: PluginManager) -> None:
    class EntryPoint:
        name = "myname"
        group = "hello"
        value = "myname:foo"

        def load(self):
            class PseudoPlugin:
                x = 42

            return PseudoPlugin()

    class Distribution:
        entry_points = (EntryPoint(),)

    dist = Distribution()

    def my_distributions():
        return (dist,)

    monkeypatch.setattr(importlib.metadata, "distributions", my_distributions)
    num = pm.load_setuptools_entrypoints("hello")
    assert num == 1
    plugin = pm.get_plugin("myname")
    assert plugin is not None
    assert plugin.x == 42
    ret = pm.list_plugin_distinfo()
    # poor man's `assert ret == [(plugin, mock.ANY)]`
    assert len(ret) == 1
    assert len(ret[0]) == 2
    assert ret[0][0] == plugin
    assert ret[0][1]._dist == dist  # type: ignore[comparison-overlap]
    num = pm.load_setuptools_entrypoints("hello")
    assert num == 0  # no plugin loaded by this call


def test_add_tracefuncs(he_pm: PluginManager) -> None:
    out: list[Any] = []

    class api1:
        @hookimpl
        def he_method1(self):
            out.append("he_method1-api1")

    class api2:
        @hookimpl
        def he_method1(self):
            out.append("he_method1-api2")

    he_pm.register(api1())
    he_pm.register(api2())

    def before(hook_name, hook_impls, kwargs):
        out.append((hook_name, list(hook_impls), kwargs))

    def after(outcome, hook_name, hook_impls, kwargs):
        out.append((outcome, hook_name, list(hook_impls), kwargs))

    undo = he_pm.add_hookcall_monitoring(before, after)

    he_pm.hook.he_method1(arg=1)
    assert len(out) == 4
    assert out[0][0] == "he_method1"
    assert len(out[0][1]) == 2
    assert isinstance(out[0][2], dict)
    assert out[1] == "he_method1-api2"
    assert out[2] == "he_method1-api1"
    assert len(out[3]) == 4
    assert out[3][1] == out[0][0]

    undo()
    he_pm.hook.he_method1(arg=1)
    assert len(out) == 4 + 2


def test_hook_tracing(he_pm: PluginManager) -> None:
    saveindent = []

    class api1:
        @hookimpl
        def he_method1(self):
            saveindent.append(he_pm.trace.root.indent)

    class api2:
        @hookimpl
        def he_method1(self):
            saveindent.append(he_pm.trace.root.indent)
            raise ValueError()

    he_pm.register(api1())
    out: list[Any] = []
    he_pm.trace.root.setwriter(out.append)
    undo = he_pm.enable_tracing()
    try:
        indent = he_pm.trace.root.indent
        he_pm.hook.he_method1(arg=1)
        assert indent == he_pm.trace.root.indent
        assert len(out) == 2
        assert "he_method1" in out[0]
        assert "finish" in out[1]

        out[:] = []
        he_pm.register(api2())

        with pytest.raises(ValueError):
            he_pm.hook.he_method1(arg=1)
        assert he_pm.trace.root.indent == indent
        assert saveindent[0] > indent
    finally:
        undo()


@pytest.mark.parametrize("historic", [False, True])
def test_register_while_calling(
    pm: PluginManager,
    historic: bool,
) -> None:
    """Test that registering an impl of a hook while it is being called does
    not affect the call itself, only later calls.

    For historic hooks however, the hook is called immediately on registration.

    Regression test for #438.
    """
    hookspec = HookspecMarker("example")

    class Hooks:
        @hookspec(historic=historic)
        def configure(self) -> int:
            raise NotImplementedError()

    class Plugin1:
        @hookimpl
        def configure(self) -> int:
            return 1

    class Plugin2:
        def __init__(self) -> None:
            self.already_registered = False

        @hookimpl
        def configure(self) -> int:
            if not self.already_registered:
                pm.register(Plugin4())
                pm.register(Plugin5())
                pm.register(Plugin6())
                self.already_registered = True
            return 2

    class Plugin3:
        @hookimpl
        def configure(self) -> int:
            return 3

    class Plugin4:
        @hookimpl(tryfirst=True)
        def configure(self) -> int:
            return 4

    class Plugin5:
        @hookimpl()
        def configure(self) -> int:
            return 5

    class Plugin6:
        @hookimpl(trylast=True)
        def configure(self) -> int:
            return 6

    pm.add_hookspecs(Hooks)
    pm.register(Plugin1())
    pm.register(Plugin2())
    pm.register(Plugin3())

    if not historic:
        result = pm.hook.configure()
        assert result == [3, 2, 1]
        result = pm.hook.configure()
        assert result == [4, 5, 3, 2, 1, 6]
    else:
        result = []
        pm.hook.configure.call_historic(result.append)
        assert result == [4, 5, 6, 3, 2, 1]
        result = []
        pm.hook.configure.call_historic(result.append)
        assert result == [4, 5, 3, 2, 1, 6]


def test_check_pending_skips_underscore(pm: PluginManager) -> None:
    # todo: determine what we want to do with the namespace
    class Plugin:
        @hookimpl
        def _problem(self):
            pass

    pm.register(Plugin())
    pm.hook._problem()
    pm.check_pending()


def test_check_pending_optionalhook(
    pm: PluginManager,
) -> None:
    class Plugin:
        @hookimpl(optionalhook=True)
        def a_hook(self, param):
            pass

    pm.register(Plugin())
    pm.hook.a_hook(param=1)
    pm.check_pending()


def test_check_pending_nonspec_hook(
    pm: PluginManager,
) -> None:
    hookimpl = HookimplMarker("example")

    class Plugin:
        @hookimpl
        def a_hook(self, param):
            pass

    pm.register(Plugin())
    with pytest.raises(HookCallError, match="hook call must provide argument 'param'"):
        pm.hook.a_hook()

    with pytest.raises(
        PluginValidationError, match="unknown hook 'a_hook' in plugin .*"
    ):
        pm.check_pending()
