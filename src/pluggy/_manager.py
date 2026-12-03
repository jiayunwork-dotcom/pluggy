from __future__ import annotations

from collections.abc import Iterable
from collections.abc import Mapping
from collections.abc import Sequence
import contextlib
import inspect
from threading import Lock
import types
from typing import Any
from typing import Callable
from typing import cast
from typing import Final
from typing import NamedTuple
from typing import TYPE_CHECKING
import warnings

from . import _tracing
from ._callers import _multicall
from ._hooks import _HookImplFunction
from ._hooks import _Namespace
from ._hooks import _Plugin
from ._hooks import _SubsetHookCaller
from ._hooks import HookCaller
from ._hooks import HookImpl
from ._hooks import HookimplOpts
from ._hooks import HookRelay
from ._hooks import HookSpec
from ._hooks import HookspecOpts
from ._hooks import normalize_hookimpl_opts
from ._result import Result


if TYPE_CHECKING:
    # importtlib.metadata import is slow, defer it.
    import importlib.metadata


_BeforeTrace = Callable[[str, Sequence[HookImpl], Mapping[str, Any]], None]
_AfterTrace = Callable[[Result[Any], str, Sequence[HookImpl], Mapping[str, Any]], None]


class _AtomicSpecPlan(NamedTuple):
    """One hook specification prepared for an atomic batch install."""

    #: Name of the hook.
    name: str
    #: The specification to install.
    candidate: HookSpec
    #: The caller found for the name during validation, or None if the hook
    #: was unknown. The commit phase re-checks that the relay still holds
    #: exactly this entry.
    caller: HookCaller | None
    #: The pre-built caller to publish when ``caller`` is None.
    new_caller: HookCaller | None
    #: The state version ``caller`` had while its implementations were
    #: validated. Unused when ``caller`` is None.
    version: int


def _warn_for_function(warning: Warning, function: Callable[..., object]) -> None:
    func = cast(types.FunctionType, function)
    warnings.warn_explicit(
        warning,
        type(warning),
        lineno=func.__code__.co_firstlineno,
        filename=func.__code__.co_filename,
    )


class PluginValidationError(Exception):
    """Plugin failed validation.

    :param plugin: The plugin which failed validation.
    :param message: Error message.
    """

    def __init__(self, plugin: _Plugin, message: str) -> None:
        super().__init__(message)
        #: The plugin which failed validation.
        self.plugin = plugin


class DistFacade:
    """Emulate a pkg_resources Distribution"""

    def __init__(self, dist: importlib.metadata.Distribution) -> None:
        self._dist = dist

    @property
    def project_name(self) -> str:
        name: str = self.metadata["name"]
        return name

    def __getattr__(self, attr: str, default: Any | None = None) -> Any:
        return getattr(self._dist, attr, default)

    def __dir__(self) -> list[str]:
        return sorted(dir(self._dist) + ["_dist", "project_name"])


class PluginManager:
    """Core class which manages registration of plugin objects and 1:N hook
    calling.

    You can register new hooks by calling :meth:`add_hookspecs(module_or_class)
    <PluginManager.add_hookspecs>`.

    You can register plugin objects (which contain hook implementations) by
    calling :meth:`register(plugin) <PluginManager.register>`.

    For debugging purposes you can call :meth:`PluginManager.enable_tracing`
    which will subsequently send debug information to the trace helper.

    :param project_name:
        The short project name. Prefer snake case. Make sure it's unique!
    """

    def __init__(self, project_name: str) -> None:
        #: The project name.
        self.project_name: Final = project_name
        self._name2plugin: Final[dict[str, _Plugin]] = {}
        self._plugin_distinfo: Final[list[tuple[_Plugin, DistFacade]]] = []
        #: The "hook relay", used to call a hook on all registered plugins.
        #: See :ref:`calling`.
        self.hook: Final = HookRelay()
        #: The tracing entry point. See :ref:`tracing`.
        self.trace: Final[_tracing.TagTracerSub] = _tracing.TagTracer().get(
            "pluginmanage"
        )
        # Serializes structural commits: publishing hook callers to the hook
        # relay and committing hook specification installs. Never held while
        # running user code (discovery, validation warnings, hook calls or
        # history replays), so a stalled plugin cannot block unrelated
        # registrations, calls or installs through it.
        self._commit_lock: Final = Lock()
        self._inner_hookexec = _multicall

    def _hookexec(
        self,
        hook_name: str,
        methods: Sequence[HookImpl],
        kwargs: Mapping[str, object],
        firstresult: bool,
    ) -> object | list[object]:
        # called from all hookcaller instances.
        # enable_tracing will set its own wrapping function at self._inner_hookexec
        return self._inner_hookexec(hook_name, methods, kwargs, firstresult)

    def register(
        self,
        plugin: _Plugin,
        name: str | None = None,
        *,
        historic_audiences: tuple[str, ...] = (),
    ) -> str | None:
        """Register a plugin and return its name.

        :param name:
            The name under which to register the plugin. If not specified, a
            name is generated using :func:`get_canonical_name`.

        :param historic_audiences:
            A tuple of non-empty strings naming the scoped-history audiences
            this plugin subscribes to. Historic calls published to one of
            these audiences are delivered to the plugin's implementations
            live and, if the plugin is registered later, replayed. It is an
            error to pass audiences for a hook which is not a scoped historic
            hook, or to provide anything but a tuple of non-empty strings.

        :returns:
            The plugin name. If the name is blocked from registering, returns
            ``None``.

        If the plugin is already registered, raises a :exc:`ValueError`.
        """
        self._validate_historic_audiences(historic_audiences)
        plugin_name = name or self.get_canonical_name(plugin)

        if plugin_name in self._name2plugin:
            if self._name2plugin.get(plugin_name, -1) is None:
                return None  # blocked plugin, return None to indicate no registration
            raise ValueError(
                "Plugin name already registered: "
                f"{plugin_name}={plugin}\n{self._name2plugin}"
            )

        if plugin in self._name2plugin.values():
            raise ValueError(
                "Plugin already registered under a different name: "
                f"{plugin_name}={plugin}\n{self._name2plugin}"
            )

        # Discover and validate every hook implementation before mutating any
        # state, so that a failing registration never partially takes effect.
        # Newly created hook callers are not attached to the hook relay until
        # the whole registration succeeds.
        #
        # Each pending entry is (hook, hookimpl, existing, had_spec): whether
        # the caller already was on the relay, and whether it carried a
        # specification when it was discovered. A specification can never be
        # removed once installed, so a caller discovered with one is still in
        # the validated state when the commit phase reaches it.
        pending: list[tuple[HookCaller, HookImpl, bool, bool]] = []
        created_callers: list[tuple[str, HookCaller]] = []
        created_by_name: dict[str, HookCaller] = {}
        for attr in dir(plugin):
            hookimpl_opts = self.parse_hookimpl_opts(plugin, attr)
            if hookimpl_opts is not None:
                normalize_hookimpl_opts(hookimpl_opts)
                method: _HookImplFunction[object] = getattr(plugin, attr)
                hookimpl = HookImpl(
                    plugin,
                    plugin_name,
                    method,
                    hookimpl_opts,
                    historic_audiences=historic_audiences,
                )
                hook_name = hookimpl_opts.get("specname") or attr
                hook: HookCaller | None = getattr(self.hook, hook_name, None)
                if hook is None:
                    # Reuse the caller created for a previous attribute of
                    # this same registration; it has not been published yet.
                    hook = created_by_name.get(hook_name)
                    if hook is None:
                        hook = HookCaller(hook_name, self._hookexec)
                        created_by_name[hook_name] = hook
                        created_callers.append((hook_name, hook))
                    pending.append((hook, hookimpl, False, False))
                else:
                    has_spec = hook.has_spec()
                    if has_spec:
                        self._verify_hook(hook, hookimpl)
                        if historic_audiences and not hook.is_scoped_history():
                            raise ValueError(
                                f"Plugin {plugin_name!r} registered with "
                                f"historic_audiences={historic_audiences!r} "
                                f"but hook {hook_name!r} is not a scoped "
                                "historic hook"
                            )
                    # Only existing callers get history applied and the impl
                    # added directly; brand-new callers are committed below
                    # together with the plugin's registry entry.
                    pending.append((hook, hookimpl, True, has_spec))
        # The commit phase. ``added`` and ``attached`` journal the mutations
        # so a failure can roll the whole registration back.
        added: list[tuple[HookCaller, HookImpl]] = []
        attached: list[tuple[str, HookCaller]] = []
        try:
            for hook, hookimpl, existing, had_spec in pending:
                if not existing:
                    continue
                if had_spec:
                    if hook.is_scoped_history():
                        # Replays the matching history and only makes the
                        # implementation visible once the replay has finished.
                        hook._apply_scoped_history(hookimpl)
                    else:
                        hook._maybe_apply_history(hookimpl)
                        hook._add_hookimpl(hookimpl)
                else:
                    self._commit_hookimpl_without_spec(
                        hook, hookimpl, historic_audiences
                    )
                added.append((hook, hookimpl))
            # Add the implementations to newly created callers while they are
            # still invisible, then publish them together with their
            # implementations in one step.
            for hook, hookimpl, existing, had_spec in pending:
                if not existing:
                    hook._add_hookimpl(hookimpl)
            redirect: dict[HookCaller, HookCaller] = {}
            with self._commit_lock:
                for hook_name, hook in created_callers:
                    current = getattr(self.hook, hook_name, None)
                    if current is None:
                        setattr(self.hook, hook_name, hook)
                        attached.append((hook_name, hook))
                    elif current is not hook:
                        redirect[hook] = current
            for orphan, target in redirect.items():
                for hook, hookimpl, existing, had_spec in pending:
                    if hook is orphan:
                        # Another registration or specification install
                        # published a caller for this name first: the
                        # implementations move to that caller, validated
                        # against its specification if it has one.
                        self._commit_hookimpl_without_spec(
                            target, hookimpl, historic_audiences
                        )
                        added.append((target, hookimpl))
        except BaseException:
            # Roll back whatever was already committed: the whole registration
            # must behave as if it never happened. History entries and effects
            # of already executed callbacks are intentionally preserved.
            for hook, hookimpl in added:
                if hookimpl in hook.get_hookimpls():
                    hook._remove_plugin(plugin)
            with self._commit_lock:
                for hook_name, hook in attached:
                    if getattr(self.hook, hook_name, None) is hook:
                        delattr(self.hook, hook_name)
            raise
        # The plugin becomes discoverable only after every replay is done.
        self._name2plugin[plugin_name] = plugin
        return plugin_name

    def _commit_hookimpl_without_spec(
        self,
        hook: HookCaller,
        hookimpl: HookImpl,
        historic_audiences: tuple[str, ...],
    ) -> None:
        """Commit a hookimpl to a caller which had no specification when it
        was discovered during registration.

        If a specification was installed concurrently, this registration is
        ordered after that install: the implementation is validated against
        the new specification and any history is replayed before it becomes
        visible.
        """
        with hook._history_lock:
            if hook.spec is None:
                hook._add_hookimpl_locked(hookimpl)
                return
            spec = hook.spec
        if historic_audiences and not spec.opts.get("scoped_history", False):
            raise ValueError(
                f"Plugin {hookimpl.plugin_name!r} registered with "
                f"historic_audiences={historic_audiences!r} "
                f"but hook {hook.name!r} is not a scoped historic hook"
            )
        self._verify_hookimpl(hook.name, spec, hookimpl)
        if spec.opts.get("historic"):
            if spec.opts.get("scoped_history"):
                hook._apply_scoped_history(hookimpl)
            else:
                hook._maybe_apply_history(hookimpl)
                hook._add_hookimpl(hookimpl)
        else:
            hook._add_hookimpl(hookimpl)

    @staticmethod
    def _validate_historic_audiences(historic_audiences: tuple[str, ...]) -> None:
        if not isinstance(historic_audiences, tuple):
            raise ValueError(
                "historic_audiences must be a tuple of non-empty strings, "
                f"got {type(historic_audiences).__name__}"
            )
        for audience in historic_audiences:
            if not isinstance(audience, str) or not audience:
                raise ValueError(
                    "historic_audiences must be a tuple of non-empty strings, "
                    f"got {historic_audiences!r}"
                )

    def parse_hookimpl_opts(self, plugin: _Plugin, name: str) -> HookimplOpts | None:
        """Try to obtain a hook implementation from an item with the given name
        in the given plugin which is being searched for hook impls.

        :returns:
            The parsed hookimpl options, or None to skip the given item.

        This method can be overridden by ``PluginManager`` subclasses to
        customize how hook implementation are picked up. By default, returns the
        options for items decorated with :class:`HookimplMarker`.
        """
        method: object = getattr(plugin, name)
        if not inspect.isroutine(method):
            return None
        try:
            res: HookimplOpts | None = getattr(
                method, self.project_name + "_impl", None
            )
        except Exception:  # pragma: no cover
            res = {}  # type: ignore[assignment] #pragma: no cover
        if res is not None and not isinstance(res, dict):
            # false positive
            res = None  # type:ignore[unreachable] #pragma: no cover
        return res

    def unregister(
        self, plugin: _Plugin | None = None, name: str | None = None
    ) -> Any | None:
        """Unregister a plugin and all of its hook implementations.

        The plugin can be specified either by the plugin object or the plugin
        name. If both are specified, they must agree.

        Returns the unregistered plugin, or ``None`` if not found.
        """
        if name is None:
            assert plugin is not None, "one of name or plugin needs to be specified"
            name = self.get_name(plugin)
            assert name is not None, "plugin is not registered"

        if plugin is None:
            plugin = self.get_plugin(name)
            if plugin is None:
                return None

        hookcallers = self.get_hookcallers(plugin)
        if hookcallers:
            for hookcaller in hookcallers:
                hookcaller._remove_plugin(plugin)

        # if self._name2plugin[name] == None registration was blocked: ignore
        if self._name2plugin.get(name):
            assert name is not None
            del self._name2plugin[name]

        return plugin

    def set_blocked(self, name: str) -> None:
        """Block registrations of the given name, unregister if already registered."""
        self.unregister(name=name)
        self._name2plugin[name] = None

    def is_blocked(self, name: str) -> bool:
        """Return whether the given plugin name is blocked."""
        return name in self._name2plugin and self._name2plugin[name] is None

    def unblock(self, name: str) -> bool:
        """Unblocks a name.

        Returns whether the name was actually blocked.
        """
        if self._name2plugin.get(name, -1) is None:
            del self._name2plugin[name]
            return True
        return False

    def add_hookspecs(
        self, module_or_class: _Namespace, *, atomic: bool = False
    ) -> None:
        """Add new hook specifications defined in the given ``module_or_class``.

        Functions are recognized as hook specifications if they have been
        decorated with a matching :class:`HookspecMarker`.

        :param atomic:
            If ``True``, the specifications are installed as one indivisible
            batch: every specification is discovered and every already
            registered hook implementation is validated before anything is
            published, and a failure (for example a hook which already has a
            specification, or an implementation which does not match its
            specification) leaves the manager exactly as it was, ready for a
            retry with a corrected namespace. If ``False`` (the default),
            the specifications are installed one by one and a failure may
            leave the earlier ones in effect.
        """
        if atomic:
            self._add_hookspecs_atomic(module_or_class)
            return
        names = []
        for name in dir(module_or_class):
            spec_opts = self.parse_hookspec_opts(module_or_class, name)
            if spec_opts is not None:
                hc: HookCaller | None = getattr(self.hook, name, None)
                if hc is None:
                    hc = HookCaller(name, self._hookexec, module_or_class, spec_opts)
                    with self._commit_lock:
                        setattr(self.hook, name, hc)
                else:
                    # Plugins registered this hook without knowing the spec.
                    hc.set_specification(module_or_class, spec_opts)
                    for hookfunction in hc.get_hookimpls():
                        self._verify_hook(hc, hookfunction)
                names.append(name)

        if not names:
            raise ValueError(
                f"did not find any {self.project_name!r} hooks in {module_or_class!r}"
            )

    def _add_hookspecs_atomic(self, module_or_class: _Namespace) -> None:
        """Install all hook specifications of ``module_or_class`` as one
        indivisible batch. See :meth:`add_hookspecs` with ``atomic=True``."""
        # Discovery runs without any lock: user code in
        # ``parse_hookspec_opts`` or in the namespace's ``__getattr__`` may
        # block without stalling hook calls, ``check_pending()`` or unrelated
        # registrations, unregistrations and installs.
        discovered: list[tuple[str, HookspecOpts]] = []
        for name in dir(module_or_class):
            spec_opts = self.parse_hookspec_opts(module_or_class, name)
            if spec_opts is not None:
                discovered.append((name, spec_opts))
        if not discovered:
            raise ValueError(
                f"did not find any {self.project_name!r} hooks in {module_or_class!r}"
            )

        while True:
            # Validation: build the candidate specifications and verify the
            # implementations registered so far against them. Nothing is
            # mutated in this phase, and no lock is held while running user
            # code (for example the warnings verification may emit).
            plan: list[_AtomicSpecPlan] = []
            for name, spec_opts in discovered:
                candidate = HookSpec(module_or_class, name, spec_opts)
                caller: HookCaller | None = getattr(self.hook, name, None)
                if caller is None:
                    new_caller = HookCaller(name, self._hookexec)
                    # Not published yet: no lock needed.
                    new_caller._set_specification_locked(candidate)
                    plan.append(_AtomicSpecPlan(name, candidate, None, new_caller, 0))
                    continue
                with caller._history_lock:
                    installed = caller.spec
                    hookimpls = caller.get_hookimpls()
                    version = caller._state_version
                if installed is not None:
                    raise ValueError(
                        f"Hook {installed.name!r} is already registered "
                        f"within namespace {installed.namespace}"
                    )
                for hookimpl in hookimpls:
                    self._verify_hookimpl(name, candidate, hookimpl)
                plan.append(_AtomicSpecPlan(name, candidate, caller, None, version))

            # Commit: re-check that everything validated above still holds
            # and publish the whole batch. Only bookkeeping runs here, never
            # user code, so the commit neither waits for in-flight hook
            # calls nor blocks unrelated operations for more than these few
            # memory operations.
            with self._commit_lock:
                callers = sorted(
                    (item.caller for item in plan if item.caller is not None),
                    key=id,
                )
                with contextlib.ExitStack() as stack:
                    for caller in callers:
                        stack.enter_context(caller._history_lock)
                    stale = False
                    for item in plan:
                        if getattr(self.hook, item.name, None) is not item.caller:
                            stale = True
                            break
                        if (
                            item.caller is not None
                            and item.caller._state_version != item.version
                        ):
                            stale = True
                            break
                    if not stale:
                        for item in plan:
                            if item.caller is None:
                                assert item.new_caller is not None
                                setattr(self.hook, item.name, item.new_caller)
                            else:
                                item.caller._set_specification_locked(item.candidate)
                        return
            # The state changed between validation and commit: a
            # registration, unregistration or another install was ordered in
            # between. Re-validate against the fresh state and retry, so the
            # batch always covers exactly the implementations registered
            # before its commit point.

    def parse_hookspec_opts(
        self, module_or_class: _Namespace, name: str
    ) -> HookspecOpts | None:
        """Try to obtain a hook specification from an item with the given name
        in the given module or class which is being searched for hook specs.

        :returns:
            The parsed hookspec options for defining a hook, or None to skip the
            given item.

        This method can be overridden by ``PluginManager`` subclasses to
        customize how hook specifications are picked up. By default, returns the
        options for items decorated with :class:`HookspecMarker`.
        """
        method = getattr(module_or_class, name)
        opts: HookspecOpts | None = getattr(method, self.project_name + "_spec", None)
        return opts

    def get_plugins(self) -> set[Any]:
        """Return a set of all registered plugin objects."""
        return {x for x in self._name2plugin.values() if x is not None}

    def is_registered(self, plugin: _Plugin) -> bool:
        """Return whether the plugin is already registered."""
        return any(plugin == val for val in self._name2plugin.values())

    def get_canonical_name(self, plugin: _Plugin) -> str:
        """Return a canonical name for a plugin object.

        Note that a plugin may be registered under a different name
        specified by the caller of :meth:`register(plugin, name) <register>`.
        To obtain the name of a registered plugin use :meth:`get_name(plugin)
        <get_name>` instead.
        """
        name: str | None = getattr(plugin, "__name__", None)
        return name or str(id(plugin))

    def get_plugin(self, name: str) -> Any | None:
        """Return the plugin registered under the given name, if any."""
        return self._name2plugin.get(name)

    def has_plugin(self, name: str) -> bool:
        """Return whether a plugin with the given name is registered."""
        return self.get_plugin(name) is not None

    def get_name(self, plugin: _Plugin) -> str | None:
        """Return the name the plugin is registered under, or ``None`` if
        is isn't."""
        for name, val in self._name2plugin.items():
            if plugin == val:
                return name
        return None

    def _verify_hook(self, hook: HookCaller, hookimpl: HookImpl) -> None:
        assert hook.spec is not None
        self._verify_hookimpl(hook.name, hook.spec, hookimpl)

    def _verify_hookimpl(
        self, hook_name: str, spec: HookSpec, hookimpl: HookImpl
    ) -> None:
        """Verify one hook implementation against a hook specification.

        The specification is passed explicitly (rather than read off a hook
        caller) so it can also be used for candidates which have not been
        installed yet.
        """
        if spec.opts.get("historic") and (hookimpl.hookwrapper or hookimpl.wrapper):
            raise PluginValidationError(
                hookimpl.plugin,
                f"Plugin {hookimpl.plugin_name!r}\nhook {hook_name!r}\n"
                "historic incompatible with yield/wrapper/hookwrapper",
            )

        if spec.warn_on_impl:
            _warn_for_function(spec.warn_on_impl, hookimpl.function)

        # positional arg checking
        notinspec = set(hookimpl.argnames) - set(spec.argnames)
        if notinspec:
            raise PluginValidationError(
                hookimpl.plugin,
                f"Plugin {hookimpl.plugin_name!r} for hook {hook_name!r}\n"
                f"hookimpl definition: {_formatdef(hookimpl.function)}\n"
                f"Argument(s) {notinspec} are declared in the hookimpl but "
                "can not be found in the hookspec",
            )

        if spec.warn_on_impl_args:
            for hookimpl_argname in hookimpl.argnames:
                argname_warning = spec.warn_on_impl_args.get(hookimpl_argname)
                if argname_warning is not None:
                    _warn_for_function(argname_warning, hookimpl.function)

        if (
            hookimpl.wrapper or hookimpl.hookwrapper
        ) and not inspect.isgeneratorfunction(hookimpl.function):
            raise PluginValidationError(
                hookimpl.plugin,
                f"Plugin {hookimpl.plugin_name!r} for hook {hook_name!r}\n"
                f"hookimpl definition: {_formatdef(hookimpl.function)}\n"
                "Declared as wrapper=True or hookwrapper=True "
                "but function is not a generator function",
            )

        if hookimpl.wrapper and hookimpl.hookwrapper:
            raise PluginValidationError(
                hookimpl.plugin,
                f"Plugin {hookimpl.plugin_name!r} for hook {hook_name!r}\n"
                f"hookimpl definition: {_formatdef(hookimpl.function)}\n"
                "The wrapper=True and hookwrapper=True options are mutually exclusive",
            )

    def check_pending(self) -> None:
        """Verify that all hooks which have not been verified against a
        hook specification are optional, otherwise raise
        :exc:`PluginValidationError`."""
        # Iterate over a snapshot: a concurrent registration or specification
        # install may attach new callers to the relay while this runs.
        for name, hook in list(self.hook.__dict__.items()):
            if name[0] == "_":
                continue
            if not hook.has_spec():
                for hookimpl in hook.get_hookimpls():
                    if not hookimpl.optionalhook:
                        raise PluginValidationError(
                            hookimpl.plugin,
                            f"unknown hook {name!r} in plugin {hookimpl.plugin!r}",
                        )

    def load_setuptools_entrypoints(self, group: str, name: str | None = None) -> int:
        """Load modules from querying the specified setuptools ``group``.

        :param group:
            Entry point group to load plugins.
        :param name:
            If given, loads only plugins with the given ``name``.

        :return:
            The number of plugins loaded by this call.
        """
        import importlib.metadata

        count = 0
        for dist in list(importlib.metadata.distributions()):
            for ep in dist.entry_points:
                if (
                    ep.group != group
                    or (name is not None and ep.name != name)
                    # already registered
                    or self.get_plugin(ep.name)
                    or self.is_blocked(ep.name)
                ):
                    continue
                plugin = ep.load()
                self.register(plugin, name=ep.name)
                self._plugin_distinfo.append((plugin, DistFacade(dist)))
                count += 1
        return count

    def list_plugin_distinfo(self) -> list[tuple[_Plugin, DistFacade]]:
        """Return a list of (plugin, distinfo) pairs for all
        setuptools-registered plugins."""
        return list(self._plugin_distinfo)

    def list_name_plugin(self) -> list[tuple[str, _Plugin]]:
        """Return a list of (name, plugin) pairs for all registered plugins."""
        return list(self._name2plugin.items())

    def get_hookcallers(self, plugin: _Plugin) -> list[HookCaller] | None:
        """Get all hook callers for the specified plugin.

        :returns:
            The hook callers, or ``None`` if ``plugin`` is not registered in
            this plugin manager.
        """
        if self.get_name(plugin) is None:
            return None
        hookcallers = []
        # Iterate over a snapshot: a concurrent registration or specification
        # install may attach new callers to the relay while this runs.
        for hookcaller in list(self.hook.__dict__.values()):
            for hookimpl in hookcaller.get_hookimpls():
                if hookimpl.plugin is plugin:
                    hookcallers.append(hookcaller)
        return hookcallers

    def add_hookcall_monitoring(
        self, before: _BeforeTrace, after: _AfterTrace
    ) -> Callable[[], None]:
        """Add before/after tracing functions for all hooks.

        Returns an undo function which, when called, removes the added tracers.

        ``before(hook_name, hook_impls, kwargs)`` will be called ahead
        of all hook calls and receive a hookcaller instance, a list
        of HookImpl instances and the keyword arguments for the hook call.

        ``after(outcome, hook_name, hook_impls, kwargs)`` receives the
        same arguments as ``before`` but also a :class:`~pluggy.Result` object
        which represents the result of the overall hook call.
        """
        oldcall = self._inner_hookexec

        def traced_hookexec(
            hook_name: str,
            hook_impls: Sequence[HookImpl],
            caller_kwargs: Mapping[str, object],
            firstresult: bool,
        ) -> object | list[object]:
            before(hook_name, hook_impls, caller_kwargs)
            outcome = Result.from_call(
                lambda: oldcall(hook_name, hook_impls, caller_kwargs, firstresult)
            )
            after(outcome, hook_name, hook_impls, caller_kwargs)
            return outcome.get_result()

        self._inner_hookexec = traced_hookexec

        def undo() -> None:
            self._inner_hookexec = oldcall

        return undo

    def enable_tracing(self) -> Callable[[], None]:
        """Enable tracing of hook calls.

        Returns an undo function which, when called, removes the added tracing.
        """
        hooktrace = self.trace.root.get("hook")

        def before(
            hook_name: str, methods: Sequence[HookImpl], kwargs: Mapping[str, object]
        ) -> None:
            hooktrace.root.indent += 1
            hooktrace(hook_name, kwargs)

        def after(
            outcome: Result[object],
            hook_name: str,
            methods: Sequence[HookImpl],
            kwargs: Mapping[str, object],
        ) -> None:
            if outcome.exception is None:
                hooktrace("finish", hook_name, "-->", outcome.get_result())
            hooktrace.root.indent -= 1

        return self.add_hookcall_monitoring(before, after)

    def subset_hook_caller(
        self, name: str, remove_plugins: Iterable[_Plugin]
    ) -> HookCaller:
        """Return a proxy :class:`~pluggy.HookCaller` instance for the named
        method which manages calls to all registered plugins except the ones
        from remove_plugins."""
        orig: HookCaller = getattr(self.hook, name)
        plugins_to_remove = {plug for plug in remove_plugins if hasattr(plug, name)}
        if plugins_to_remove:
            return _SubsetHookCaller(orig, plugins_to_remove)
        return orig


def _formatdef(func: Callable[..., object]) -> str:
    return f"{func.__name__}{inspect.signature(func)}"
