"""A turn's Stop signal and the Skip scopes nested inside it.

Every client of a turn shares one :class:`AbortToken`. ``abort()`` is Stop: one-shot and turn-wide. A turn's pipeline also
opens :class:`SkipScope` s around the steps a user may Skip; ``skip(id)`` cuts the calls running inside that one scope, and
inside any scope nested in it, and the turn carries on once the scope closes. Two readings follow, and every caller picks one:

* ``is_aborted`` -- the turn is over. Only Stop sets it.
* ``is_cut`` -- the call running now must end and its partial output is discarded: Stop, or a Skip of the innermost open
  scope (or of a scope enclosing it). Outside every scope it is ``is_aborted``, so callers that never open one see Stop only.

Work that runs beside the turn's steps has a :meth:`AbortToken.child` of its own, since the scopes nest and a Skip of the step
open now would otherwise cut it too.

Waits race :meth:`AbortToken.wait_cut`, which binds to the innermost scope open when it is called, so a Skip never reaches a
call started outside the scope it targets. Scope ids grow monotonically per token and a closed scope leaves the stack, so a
Skip that names a scope already closed is refused and can never cut a later step.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncGenerator, AsyncIterator, Coroutine, Iterator
from typing import Any, Literal, TypedDict, TypeVar

_T = TypeVar("_T")

Interruption = Literal["stopped", "skipped", ""]


class SkipTarget(TypedDict):
    """One scope a Skip may name, as the turn announces it."""

    id: int
    step: str
    label: str


class SkipScope:
    """One skippable step of a turn, open while its calls run.

    ``cut`` is sticky: it still answers after the scope closed, so a step can decide what to keep once its call returned.
    """

    __slots__ = ("_token", "armed", "cut_event", "id", "label", "step")

    def __init__(self, token: AbortToken, scope_id: int, step: str, label: str, *, armed: bool) -> None:
        self._token = token
        # Set by a Skip of this scope or one enclosing it, and by Stop. Owned by the token: only it sets the event.
        self.cut_event = asyncio.Event()
        self.id = scope_id
        self.step = step
        self.label = label
        # A scope that is not armed yet runs normally but cannot be skipped: the Writer arms at its first visible token.
        self.armed = armed

    @property
    def cut(self) -> bool:
        """Whether the work inside this scope was cut short, by Stop or by a Skip of it or an enclosing scope."""
        return self.cut_event.is_set() or self._token.is_aborted

    def interruption(self) -> Interruption:
        """``"stopped"``, ``"skipped"``, or ``""`` when the scope ran uncut."""
        if self._token.is_aborted:
            return "stopped"
        return "skipped" if self.cut_event.is_set() else ""

    def arm(self) -> None:
        """Let a Skip target this scope from now on."""
        self.armed = True


class AbortToken:
    """Shared Stop signal for all clients in one turn, and the stack of Skip scopes open inside it.

    All clients in a turn hold the same token, so calling ``abort()`` once stops every ongoing completion -- no per-client
    fan-out needed.
    """

    def __init__(self) -> None:
        self._event = asyncio.Event()
        self._scopes: list[SkipScope] = []
        self._children: list[AbortToken] = []
        self._last_id = 0

    def abort(self) -> None:
        """Stop the turn: every call, in or out of a scope, ends, and no new one starts."""
        self._event.set()
        for scope in self._scopes:
            scope.cut_event.set()
        for child in self._children:
            child.abort()

    def child(self) -> AbortToken:
        """A token for work that runs beside this turn's steps: Stop reaches it, a Skip of one of the steps never does."""
        child = AbortToken()
        self._children.append(child)
        if self.is_aborted:
            child.abort()
        return child

    @property
    def is_aborted(self) -> bool:
        """Whether the turn was stopped. A Skip never sets this."""
        return self._event.is_set()

    @property
    def is_cut(self) -> bool:
        """Whether the call running now must end: the turn stopped, or a Skip cut the innermost open scope."""
        return self.cut_signal().is_set()

    async def wait(self) -> None:
        """Wait for Stop."""
        await self._event.wait()

    def cut_signal(self) -> asyncio.Event:
        """The event that cuts the call starting now: its innermost scope's, or Stop's outside every scope. Read it only.

        Stop sets every open scope's event, and a scope opened after Stop or inside a cut scope starts cut, so this event is set
        exactly when the call running now is cut.
        """
        return self._scopes[-1].cut_event if self._scopes else self._event

    def wait_cut(self) -> Coroutine[Any, Any, Any]:
        """Wait until the call running now is cut: Stop, or a Skip of the scope that is innermost *now*.

        The scope is bound when this is called, not when the coroutine first runs, so a waiter created for a call cannot be
        moved onto a later step's scope.
        """
        return self.cut_signal().wait()

    @contextlib.contextmanager
    def skippable(self, step: str, label: str = "", *, armed: bool = True) -> Iterator[SkipScope]:
        """Open a scope a Skip may cut, nested in the scope open now; close it on exit.

        A scope opened inside one already cut, or after Stop, starts cut: its calls end at once.
        """
        self._last_id += 1
        scope = SkipScope(self, self._last_id, step, label, armed=armed)
        if self.is_cut:
            scope.cut_event.set()
        self._scopes.append(scope)
        try:
            yield scope
        finally:
            # Normally the top; a generator finalised late may close out of order.
            if self._scopes and self._scopes[-1] is scope:
                self._scopes.pop()
            else:
                with contextlib.suppress(ValueError):
                    self._scopes.remove(scope)

    def skip(self, scope_id: int) -> bool:
        """Cut the open scope *scope_id* and every scope inside it; whether one was cut.

        A scope that closed already, is not armed yet, or was cut before is refused, so a late Skip changes nothing.
        """
        for index, scope in enumerate(self._scopes):
            if scope.id != scope_id:
                continue
            if not scope.armed or scope.cut_event.is_set():
                return False
            for inner in self._scopes[index:]:
                inner.cut_event.set()
            return True
        return False

    def skip_targets(self) -> list[SkipTarget]:
        """The open scopes a Skip may target now, outermost first; empty when nothing can be skipped."""
        targets: list[SkipTarget] = []
        for scope in self._scopes:
            if scope.cut_event.is_set():
                break
            if scope.armed:
                targets.append({"id": scope.id, "step": scope.step, "label": scope.label})
        return targets


async def until_aborted(events: AsyncIterator[_T], token: AbortToken) -> AsyncGenerator[_T, None]:
    """Yield *events* until *token* cuts the call, then interrupt the source.

    The call is cut by Stop, or by a Skip of the scope innermost when this starts (Stop only outside every scope). Each step is
    raced against that signal. On a cut (or if the caller is cancelled) the pending step is cancelled and awaited, and the source
    is closed, so work it had in flight -- a local rewrite, a remote render -- is torn down rather than left running unread. An
    event that arrives once the call is cut is discarded: it may have been built from a call the cut ended.
    """
    it = aiter(events)
    signal = token.cut_signal()
    abort_wait = asyncio.ensure_future(signal.wait())
    step: asyncio.Future[_T] | None = None
    try:
        while not signal.is_set():
            step = asyncio.ensure_future(anext(it))
            await asyncio.wait({step, abort_wait}, return_when=asyncio.FIRST_COMPLETED)
            if signal.is_set():
                return
            try:
                event = step.result()
            except StopAsyncIteration:
                return
            step = None
            yield event
    finally:
        abort_wait.cancel()
        if step is not None:
            step.cancel()
            with contextlib.suppress(BaseException):
                await step
        aclose = getattr(it, "aclose", None)
        if aclose is not None:
            with contextlib.suppress(Exception):
                await aclose()
