"""
Call loop machinery
"""

from __future__ import annotations

from collections.abc import Generator
from collections.abc import Mapping
from collections.abc import Sequence
from typing import cast
from typing import NoReturn
import warnings

from ._hooks import HookImpl
from ._result import HookCallError
from ._result import Result
from ._warnings import PluggyTeardownRaisedWarning


# Need to distinguish between old- and new-style hook wrappers.
# Wrapping with a tuple is the fastest type-safe way I found to do it.
Teardown = Generator[None, object, object]


def run_old_style_hookwrapper(
    hook_impl: HookImpl, hook_name: str, args: Sequence[object]
) -> Teardown:
    """
    backward compatibility wrapper to run a old style hookwrapper as a wrapper
    """

    teardown: Teardown = cast(Teardown, hook_impl.function(*args))
    try:
        next(teardown)
    except StopIteration:
        _raise_wrapfail(teardown, "did not yield")
    try:
        res = yield
        result = Result(res, None)
    except BaseException as exc:
        result = Result(None, exc)
    try:
        teardown.send(result)
    except StopIteration:
        pass
    except BaseException as e:
        _warn_teardown_exception(hook_name, hook_impl, e)
        raise
    else:
        _raise_wrapfail(teardown, "has second yield")
    finally:
        teardown.close()
    return result.get_result()


def _raise_wrapfail(
    wrap_controller: Generator[None, object, object],
    msg: str,
) -> NoReturn:
    co = wrap_controller.gi_code  # type: ignore[attr-defined]
    raise RuntimeError(
        f"wrap_controller at {co.co_name!r} {co.co_filename}:{co.co_firstlineno} {msg}"
    )


def _warn_teardown_exception(
    hook_name: str, hook_impl: HookImpl, e: BaseException
) -> None:
    msg = "A plugin raised an exception during an old-style hookwrapper teardown.\n"
    msg += f"Plugin: {hook_impl.plugin_name}, Hook: {hook_name}\n"
    msg += f"{type(e).__name__}: {e}\n"
    msg += "For more information see https://pluggy.readthedocs.io/en/stable/api_reference.html#pluggy.PluggyTeardownRaisedWarning"  # noqa: E501
    warnings.warn(PluggyTeardownRaisedWarning(msg), stacklevel=6)


def _multicall(
    hook_name: str,
    hook_impls: Sequence[HookImpl],
    caller_kwargs: Mapping[str, object],
    firstresult: bool,
    veto: bool = False,
) -> object | list[object]:
    """Execute a call into multiple python functions/methods and return the
    result(s).

    ``caller_kwargs`` comes from HookCaller.__call__().
    """
    if veto:
        return _veto_multicall(hook_name, hook_impls, caller_kwargs)

    __tracebackhide__ = True
    results: list[object] = []
    exception = None
    try:  # run impl and wrapper setup functions in a loop
        teardowns: list[Teardown] = []
        try:
            for hook_impl in reversed(hook_impls):
                try:
                    args = [caller_kwargs[argname] for argname in hook_impl.argnames]
                except KeyError as e:
                    # coverage bug - this is tested
                    for argname in hook_impl.argnames:  # pragma: no cover
                        if argname not in caller_kwargs:
                            raise HookCallError(
                                f"hook call must provide argument {argname!r}"
                            ) from e

                if hook_impl.hookwrapper:
                    function_gen = run_old_style_hookwrapper(hook_impl, hook_name, args)

                    next(function_gen)  # first yield
                    teardowns.append(function_gen)

                elif hook_impl.wrapper:
                    try:
                        # If this cast is not valid, a type error is raised below,
                        # which is the desired response.
                        res = hook_impl.function(*args)
                        function_gen = cast(Generator[None, object, object], res)
                        next(function_gen)  # first yield
                        teardowns.append(function_gen)
                    except StopIteration:
                        _raise_wrapfail(function_gen, "did not yield")
                else:
                    res = hook_impl.function(*args)
                    if res is not None:
                        results.append(res)
                        if firstresult:  # halt further impl calls
                            break
        except BaseException as exc:
            exception = exc
    finally:
        if firstresult:  # first result hooks return a single value
            result = results[0] if results else None
        else:
            result = results

        # run all wrapper post-yield blocks
        for teardown in reversed(teardowns):
            try:
                if exception is not None:
                    try:
                        teardown.throw(exception)
                    except RuntimeError as re:
                        # StopIteration from generator causes RuntimeError
                        # even for coroutine usage - see #544
                        if (
                            isinstance(exception, StopIteration)
                            and re.__cause__ is exception
                        ):
                            teardown.close()
                            continue
                        else:
                            raise
                else:
                    teardown.send(result)
                # Following is unreachable for a well behaved hook wrapper.
                # Try to force finalizers otherwise postponed till GC action.
                # Note: close() may raise if generator handles GeneratorExit.
                teardown.close()
            except StopIteration as si:
                result = si.value
                exception = None
                continue
            except BaseException as e:
                exception = e
                continue
            _raise_wrapfail(teardown, "has second yield")

    if exception is not None:
        raise exception
    else:
        return result


def _veto_multicall(
    hook_name: str,
    hook_impls: Sequence[HookImpl],
    caller_kwargs: Mapping[str, object],
) -> bool:
    """Execute a ``veto=True`` hook call and return its boolean verdict.

    Every ordinary (non-wrapper) implementation casts exactly one vote in the
    usual call order. ``None`` is an abstention, literal ``True`` is an
    approval vote (only votes from registered, i.e. non-temporary,
    implementations can establish approval), and ``False``, any other
    non-``None`` value or a raised :class:`Exception` is a rejection. Votes
    are collected even after a rejection.

    Wrapper and old-style hookwrapper layers run with the same enter/teardown
    protocol as :func:`_multicall`; at their ``yield`` they receive the
    current sticky verdict (old-style wrappers read it through ``Result``).
    A layer whose normal completion value is not literally ``True``, or which
    raises an :class:`Exception`, rejects the call permanently; an outer layer
    returning ``True`` cannot restore it. ``BaseException`` that is not an
    :class:`Exception` keeps the original propagation/unwind behavior.
    """
    __tracebackhide__ = True

    # Whether at least one registered ordinary implementation voted True.
    approved_registered = False
    # Sticky rejection: once set, no wrapper return or monitoring rewrite can
    # turn the verdict back into approval.
    rejected = False
    exception: BaseException | None = None
    try:  # run impl and wrapper setup functions in a loop
        teardowns: list[Teardown] = []
        try:
            for hook_impl in reversed(hook_impls):
                try:
                    args = [caller_kwargs[argname] for argname in hook_impl.argnames]
                except KeyError as e:
                    # coverage bug - this is tested
                    for argname in hook_impl.argnames:  # pragma: no cover
                        if argname not in caller_kwargs:
                            raise HookCallError(
                                f"hook call must provide argument {argname!r}"
                            ) from e

                if hook_impl.hookwrapper:
                    function_gen = run_old_style_hookwrapper(hook_impl, hook_name, args)

                    next(function_gen)  # first yield
                    teardowns.append(function_gen)

                elif hook_impl.wrapper:
                    try:
                        # If this cast is not valid, a type error is raised below,
                        # which is the desired response.
                        res = hook_impl.function(*args)
                        function_gen = cast(Generator[None, object, object], res)
                        next(function_gen)  # first yield
                        teardowns.append(function_gen)
                    except StopIteration:
                        _raise_wrapfail(function_gen, "did not yield")
                else:
                    # Ordinary implementation: cast exactly one veto vote.
                    try:
                        vote = hook_impl.function(*args)
                    except Exception:
                        # An Exception from a check is a rejection vote. Keep
                        # collecting the remaining votes. Non-Exception
                        # BaseException is left to the outer unwind below.
                        rejected = True
                        continue

                    if vote is None:
                        # Abstention.
                        continue
                    if vote is True:
                        # Only a registered ordinary implementation can grant
                        # approval; temporary call_extra functions may veto
                        # but their True alone cannot pass the call.
                        if hook_impl.plugin is not None:
                            approved_registered = True
                        continue
                    # False or any non-boolean, non-None value is a veto.
                    rejected = True
        except BaseException as exc:
            # A wrapper failed before its yield (or argument resolution
            # failed): stop starting further implementations. Entered
            # wrappers are torn down in the finally block below.
            exception = exc
            if isinstance(exc, Exception):
                rejected = True
    finally:
        # The verdict the innermost post-yield layer observes: the aggregate
        # of all ordinary votes so far.
        current: object = approved_registered and not rejected

        # run all wrapper post-yield blocks
        for teardown in reversed(teardowns):
            try:
                if exception is not None:
                    try:
                        teardown.throw(exception)
                    except RuntimeError as re:
                        # StopIteration from generator causes RuntimeError
                        # even for coroutine usage - see #544
                        if (
                            isinstance(exception, StopIteration)
                            and re.__cause__ is exception
                        ):
                            teardown.close()
                            continue
                        else:
                            raise
                else:
                    teardown.send(current)
                # Following is unreachable for a well behaved hook wrapper.
                # Try to force finalizers otherwise postponed till GC action.
                # Note: close() may raise if generator handles GeneratorExit.
                teardown.close()
            except StopIteration as si:
                layer_result = si.value
                exception = None
                # A layer finishing with anything but literal True rejects
                # the call. The rejection is sticky; outer layers receive
                # the recomputed verdict below rather than this raw value.
                if layer_result is not True:
                    rejected = True
                current = approved_registered and not rejected
                continue
            except BaseException as e:
                exception = e
                if isinstance(e, Exception):
                    rejected = True
                continue
            _raise_wrapfail(teardown, "has second yield")

    if exception is not None and not isinstance(exception, Exception):
        # BaseException outside Exception (SystemExit, KeyboardInterrupt,
        # ...) follows the original propagation rules.
        raise exception

    # Every Exception-class failure and every non-True layer result has been
    # folded into the sticky boolean verdict.
    return approved_registered and not rejected
