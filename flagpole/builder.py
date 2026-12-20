"""
The flagpole 2.x core.

A :class:`Builder` holds a set of :class:`Field` objects.  Each field is a
function whose return value becomes one key in the dictionary that
:meth:`Builder.build` produces.  Fields declare what they depend on with
``needs=[...]``, referring to other fields by object (not by string), and
receive those dependencies' values as keyword arguments named after them::

    alb = Builder()

    @alb.field
    def listeners(arn, conn):
        return describe_listeners(load_balancer_arn=arn, **conn)

    @alb.field(needs=[listeners])
    def rules(listeners, conn):
        return [describe_rules(listener_arn=l["ListenerArn"], **conn) for l in listeners]

    alb.build(only=rules, inputs={"arn": arn, "conn": conn})
    # -> {"listeners": [...], "rules": [...]}

Because ``needs`` can only reference fields that already exist, dependency
cycles cannot be expressed.

Each field receives only its declared needs and inputs and returns a value;
fields never share a mutable dictionary.  That is what makes it safe to run
independent fields concurrently (``executor=`` / ``abuild``).  Treat the
values a field receives as read-only, since other fields may receive the same
objects at the same time.
"""

import asyncio
import concurrent.futures
import contextlib
import functools
import graphlib
import inspect
from collections.abc import Mapping

__all__ = ["Builder", "DependencyError", "ERRORS_KEY", "Field", "Selection"]


class Selection(frozenset):
    """An immutable set of fields, usually created with ``field_a | field_b``."""

    def __or__(self, other):
        other = _as_frozenset(other)
        if other is NotImplemented:
            return NotImplemented
        return Selection(frozenset.__or__(self, other))

    __ror__ = __or__

    def __repr__(self):
        return "Selection(%s)" % ", ".join(sorted(f.name for f in self))


def _as_frozenset(value):
    if isinstance(value, Field):
        return frozenset([value])
    if isinstance(value, frozenset):
        return value
    return NotImplemented


class Field:
    """
    A function registered on a :class:`Builder`.

    Created by the :meth:`Builder.field` decorator; not meant to be
    instantiated directly.  Calling a field calls the underlying function
    unchanged, which keeps fields easy to unit test.

    :ivar name: The key this field's value is stored under.
    :ivar needs: Tuple of fields whose values this field receives as keyword arguments.
    :ivar internal: If True, the value is computed for dependents but left out of the
        result unless the field is explicitly selected.
    :ivar builder: The :class:`Builder` this field belongs to.
    """

    def __init__(self, fn, *, name, needs, internal, builder):
        functools.update_wrapper(self, fn)
        self.fn = fn
        self.name = name
        self.needs = needs
        self.internal = internal
        self.builder = builder
        self.is_async = inspect.iscoroutinefunction(fn)

        params = inspect.signature(fn).parameters.values()
        positional_only = [p.name for p in params if p.kind is p.POSITIONAL_ONLY]
        if positional_only:
            raise TypeError(
                "field %r has positional-only parameters %s; fields are called with "
                "keyword arguments" % (name, positional_only)
            )
        self._accepts_var_kw = any(p.kind is p.VAR_KEYWORD for p in params)
        # name -> required?
        self._params = {
            p.name: p.default is p.empty
            for p in params
            if p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)
        }

        if not self._accepts_var_kw:
            for need in needs:
                if need.name not in self._params:
                    raise TypeError(
                        "field %r needs %r but has no %r parameter to receive it"
                        % (name, need.name, need.name)
                    )

    def __call__(self, /, *args, **kwargs):
        # `self` is positional-only so a field may have a parameter named "self".
        return self.fn(*args, **kwargs)

    def __reduce__(self):
        # Pickle by reference (module + qualified name), like a function.  The
        # decorated name in the module refers to this Field, not the original
        # function, so this is what lets process-based executors run fields.
        return self.__qualname__

    def __or__(self, other):
        return Selection([self]) | other

    __ror__ = __or__

    def __repr__(self):
        return "<Field %s>" % self.name


class Builder:
    """
    A collection of fields that can be selectively built into a dictionary.

    :param name: Optional label used in error messages and ``repr``.
    """

    def __init__(self, name=None):
        self.name = name
        # Insertion order is a valid topological order: a field's needs must
        # already be registered when it is.
        self._fields = {}

    def __repr__(self):
        label = " %r" % self.name if self.name else ""
        return "<Builder%s fields=[%s]>" % (label, ", ".join(self._fields))

    @property
    def fields(self):
        """All registered fields, in registration order."""
        return tuple(self._fields.values())

    def __getitem__(self, name):
        try:
            return self._fields[name]
        except KeyError:
            raise KeyError(
                "unknown field %r; valid fields are: %s"
                % (name, ", ".join(self._fields) or "(none)")
            ) from None

    def __contains__(self, name):
        return name in self._fields

    def field(self, fn=None, *, name=None, needs=(), internal=False):
        """
        Register a function as a field.  Usable bare (``@b.field``) or with
        arguments (``@b.field(needs=[other])``).

        :param name: Key for this field's value.  Defaults to the function's name.
        :param needs: A field or iterable of fields from this builder.  Each one's value
            is passed to this function as a keyword argument named after that field.
        :param internal: Compute this field for its dependents, but leave it out of
            the result unless it is explicitly selected.
        :return: The :class:`Field`.
        """

        def decorator(fn):
            field_name = name or fn.__name__
            if field_name == ERRORS_KEY:
                raise ValueError(
                    "%r is reserved for recording errors; choose another field name"
                    % ERRORS_KEY
                )
            if field_name in self._fields:
                raise ValueError("field %r is already registered" % field_name)
            field_needs = (needs,) if isinstance(needs, Field) else tuple(needs)
            for need in field_needs:
                if not isinstance(need, Field):
                    raise TypeError(
                        "needs must contain Field objects, got %r for field %r"
                        % (need, field_name)
                    )
                self._check_owned(need)
            field = Field(
                fn,
                name=field_name,
                needs=field_needs,
                internal=internal,
                builder=self,
            )
            self._fields[field_name] = field
            return field

        return decorator(fn) if fn is not None else decorator

    def _check_owned(self, field):
        if field.builder is not self:
            raise ValueError("%r belongs to a different builder" % field)

    def _requested(self, only):
        """Normalize ``only`` into a set of fields."""
        if only is None:
            return frozenset(f for f in self._fields.values() if not f.internal)
        if isinstance(only, (Field, str)):
            only = [only]
        requested = set()
        for item in only:
            if isinstance(item, str):
                item = self[item]
            elif isinstance(item, Field):
                self._check_owned(item)
            else:
                raise TypeError(
                    "only must contain Fields or field names, got %r" % item
                )
            requested.add(item)
        return frozenset(requested)

    def plan(self, only=None):
        """
        Return the fields that ``build(only=...)`` would execute, in registration
        order.  Useful for debugging and testing selections.
        """
        return self._plan(self._requested(only))

    def _plan(self, requested):
        needed = set()
        stack = list(requested)
        while stack:
            field = stack.pop()
            if field not in needed:
                needed.add(field)
                stack.extend(field.needs)
        return [f for f in self._fields.values() if f in needed]

    # --- building ------------------------------------------------------------

    def build(self, only=None, *, inputs=None, on_error="raise", executor=None):
        """
        Execute the selected fields (and everything they need) and return
        their values as a new dictionary.

        :param only: What to build.  A field, a selection (``a | b``), a field name,
            or an iterable of fields and/or field names.  Defaults to every
            non-internal field.
        :param inputs: Mapping of values available to every field.  Each field
            receives only the inputs its signature names, or all of them if it
            accepts ``**kwargs``.
        :param on_error: What to do when a field raises an exception:

            - ``"raise"`` (default): stop and re-raise it.
            - ``"record"``: leave the field out of the result, and add it to
              ``result["_errors"]``, a ``{field_name: exception}`` dict.  Fields
              that need a failed field are skipped and recorded with a
              :class:`DependencyError`.
            - ``"skip"``: like ``"record"``, but without ``_errors``.

            Configuration mistakes (unknown fields, missing inputs) always raise,
            before any field runs.
        :param executor: A :class:`concurrent.futures.Executor` to run fields on,
            such as a ``ThreadPoolExecutor``.  Fields whose needs are satisfied run
            concurrently.  The caller owns the executor's lifecycle.  Defaults to
            running fields one at a time in the calling thread.
        :return: ``{field.name: value}`` for each successful field, in registration
            order.  Internal fields are omitted unless explicitly requested.
        """
        return self.build_many(
            [{}], only, inputs=inputs, on_error=on_error, executor=executor
        )[0]

    def build_many(
        self, items, only=None, *, inputs=None, on_error="raise", executor=None
    ):
        """
        Build one result per item.  Each item is a mapping of inputs specific to
        that item, layered over the shared ``inputs``::

            alb.build_many([{"arn": a} for a in arns], inputs={"conn": conn},
                           executor=pool)

        With an ``executor``, fields from *all* items share it, so total
        concurrency is bounded by the executor's workers rather than by the
        number of items.

        Parameters are the same as :meth:`build`.  With ``on_error="raise"``, the
        first failure in any item stops the whole batch; use ``"record"`` to keep
        going and collect errors per item.

        :return: A list of results, in the same order as ``items``.
        """
        job = self._job(only, inputs, on_error, sync=True)
        # Create (and so validate) every item's run before anything executes.
        runs = [job.run(item) for item in _check_items(items)]
        for _ in _stream(iter(runs), executor or _InlineExecutor(), window=None):
            pass
        return [run.result() for run in runs]

    def iter_build(
        self,
        items,
        only=None,
        *,
        inputs=None,
        on_error="raise",
        executor=None,
        window=100,
    ):
        """
        Like :meth:`build_many`, but yields ``(item, result)`` pairs as each item
        completes, instead of returning a list at the end::

            for item, result in alb.iter_build(arns_from_paginator(), executor=pool,
                                               on_error="record"):
                save(item["arn"], result)

        ``items`` is consumed lazily, so it can be a generator over more items
        than fit in memory.  At most ``window`` items are in progress at once;
        as each completes, the next is pulled from ``items``.  Fields of all
        in-progress items share the executor.

        Results arrive in completion order.  Each item is the mapping you
        supplied (not merged with ``inputs``), so you can tell results apart.

        Leaving the loop early (``break``, an exception) cancels queued work.
        While your loop body runs, fields already submitted to the executor
        keep running, but no new ones start until you ask for the next result.

        Arguments are validated before iteration starts, except per-item input
        problems, which raise when that item is reached.

        :param window: Maximum number of items in progress at once: a positive
            integer, or ``None`` for no limit.  This bounds memory, not
            concurrency; concurrency is bounded by the executor.
        """
        job = self._job(only, inputs, on_error, sync=True)
        _check_positive("window", window)
        items = _check_items(items)
        executor = executor or _InlineExecutor()

        def results():
            runs = (job.run(item) for item in items)
            for run in _stream(runs, executor, window):
                yield run.item, run.result()

        return results()

    async def abuild(self, only=None, *, inputs=None, on_error="raise", limit=None):
        """
        Async version of :meth:`build`.  ``async def`` fields are awaited; plain
        fields run in a worker thread via :func:`asyncio.to_thread` so they don't
        block the event loop.

        :param limit: Maximum number of fields running at once: a positive integer,
            or ``None`` (the default) for no limit.
        """
        results = await self.abuild_many(
            [{}], only, inputs=inputs, on_error=on_error, limit=limit
        )
        return results[0]

    async def abuild_many(
        self, items, only=None, *, inputs=None, on_error="raise", limit=None
    ):
        """
        Async version of :meth:`build_many`.  ``limit`` bounds the number of
        fields running at once across all items.
        """
        _check_positive("limit", limit)
        job = self._job(only, inputs, on_error, sync=False)
        runs = [job.run(item) for item in _check_items(items)]
        async for _ in _astream(_aiter(runs), limit, window=None):
            pass
        return [run.result() for run in runs]

    def aiter_build(
        self, items, only=None, *, inputs=None, on_error="raise", limit=None, window=100
    ):
        """
        Async version of :meth:`iter_build`.  ``items`` may be a regular or an
        async iterable (an async paginator, for example)::

            async with contextlib.aclosing(alb.aiter_build(items, limit=20)) as results:
                async for item, result in results:
                    ...

        Using :func:`contextlib.aclosing` makes leaving the loop early cancel
        in-flight fields immediately; otherwise that happens when the event
        loop finalizes the generator.

        :param limit: Maximum number of fields running at once (see :meth:`abuild`).
        :param window: Maximum number of items in progress at once (see
            :meth:`iter_build`).
        """
        _check_positive("limit", limit)
        _check_positive("window", window)
        job = self._job(only, inputs, on_error, sync=False)
        if not hasattr(items, "__aiter__"):
            items = _check_items(items)

        async def results():
            async def runs():
                if hasattr(items, "__aiter__"):
                    async for item in items:
                        yield job.run(item)
                else:
                    for item in items:
                        yield job.run(item)

            async for run in _astream(runs(), limit, window):
                yield run.item, run.result()

        return results()

    def _job(self, only, inputs, on_error, *, sync):
        if on_error not in _ON_ERROR:
            raise ValueError(
                "on_error must be one of %s, got %r" % (", ".join(_ON_ERROR), on_error)
            )
        job = _Job(self, self._requested(only), dict(inputs or {}), on_error)
        if sync:
            for field in job.plan:
                if field.is_async:
                    raise TypeError(
                        "field %r is async; use abuild(), abuild_many(), or "
                        "aiter_build()" % field.name
                    )
        return job


def _check_items(items):
    if isinstance(items, Mapping):
        raise TypeError(
            "items must be an iterable of mappings; to build a single item use build()"
        )
    return items


def _check_positive(name, value):
    if value is None:
        return
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError("%s must be a positive integer or None, got %r" % (name, value))
    if value < 1:
        raise ValueError(
            "%s must be a positive integer or None, got %r" % (name, value)
        )


async def _aiter(iterable):
    for value in iterable:
        yield value


class _Job:
    """Settings shared by every item of one build call, validated once."""

    def __init__(self, builder, requested, shared_inputs, on_error):
        self.builder = builder
        self.requested = requested
        self.plan = builder._plan(requested)
        self.order = {f: i for i, f in enumerate(self.plan)}
        self.shared_inputs = shared_inputs
        self.on_error = on_error

    def run(self, item):
        if not isinstance(item, Mapping):
            raise TypeError("each item must be a mapping of inputs, got %r" % (item,))
        return _Run(self, item)


_ON_ERROR = ("raise", "record", "skip")
ERRORS_KEY = "_errors"


class DependencyError(Exception):
    """
    Recorded for a field that was skipped because a field it needs failed.

    :ivar field: Name of the skipped field.
    :ivar dependency: Name of the failed field it needed.
    """

    def __init__(self, field, dependency):
        super().__init__("field %r skipped because %r failed" % (field, dependency))
        self.field = field
        self.dependency = dependency


class _Run:
    """
    The state of building one item: which fields are ready, done, or failed.

    Drivers ask for ``ready()`` work, execute it however they like, and report
    back with ``finish()``.  All state changes happen on the driver's thread.
    """

    def __init__(self, job, item):
        inputs = {**job.shared_inputs, **item}
        builder = job.builder
        clashes = sorted(set(inputs) & set(builder._fields))
        if clashes:
            raise ValueError(
                "inputs %s have the same names as fields; rename one to avoid ambiguity"
                % clashes
            )
        self.item = item
        self.requested = job.requested
        self.plan = job.plan
        self.order = job.order
        self.on_error = job.on_error
        self.values = {}
        self.errors = {}
        # Resolve every field's input arguments up front, so configuration
        # mistakes surface before any field (and any API call) runs.
        self.input_kwargs = {f: _input_kwargs(builder, f, inputs) for f in self.plan}
        self.sorter = graphlib.TopologicalSorter({f: f.needs for f in self.plan})
        self.sorter.prepare()

    @property
    def active(self):
        return self.sorter.is_active()

    def ready(self):
        """Return ``[(field, kwargs)]`` that can run now, in registration order."""
        work = []
        batch = self.sorter.get_ready()
        while batch:
            for field in sorted(batch, key=self.order.__getitem__):
                failed = next((n for n in field.needs if n in self.errors), None)
                if failed is not None:
                    self.errors[field] = DependencyError(field.name, failed.name)
                    self.sorter.done(field)
                    continue
                kwargs = {need.name: self.values[need] for need in field.needs}
                kwargs.update(self.input_kwargs[field])
                work.append((field, kwargs))
            # Skipping a field may have released more fields to skip.
            batch = self.sorter.get_ready()
        return work

    def finish(self, field, future):
        """Record the outcome of a field from a completed future."""
        exc = future.exception()
        if exc is None:
            self.values[field] = future.result()
        elif not isinstance(exc, Exception):
            raise exc  # KeyboardInterrupt, SystemExit, ...
        elif self.on_error == "raise":
            if hasattr(exc, "add_note"):  # Python 3.11+
                exc.add_note("while building field %r" % field.name)
            raise exc
        else:
            self.errors[field] = exc
        self.sorter.done(field)

    def result(self):
        result = {
            f.name: self.values[f]
            for f in self.plan
            if f in self.values and (not f.internal or f in self.requested)
        }
        if self.on_error == "record" and self.errors:
            result[ERRORS_KEY] = {
                f.name: self.errors[f] for f in self.plan if f in self.errors
            }
        return result


def _input_kwargs(builder, field, inputs):
    """The inputs ``field`` receives, validating that nothing required is missing."""
    need_names = {need.name for need in field.needs}
    kwargs = {}
    for param, required in field._params.items():
        if param in need_names:
            continue
        if param in inputs:
            kwargs[param] = inputs[param]
        elif required:
            hint = ""
            if param in builder._fields:
                hint = " (did you mean needs=[%s]?)" % param
            raise TypeError(
                "field %r requires %r, which is neither in its needs nor a "
                "provided input%s" % (field.name, param, hint)
            )
    if field._accepts_var_kw:
        for key, value in inputs.items():
            if key not in need_names:
                kwargs.setdefault(key, value)
    return kwargs


class _InlineExecutor:
    """Runs each submitted call immediately, in the calling thread."""

    def submit(self, fn, /, **kwargs):
        future = concurrent.futures.Future()
        try:
            future.set_result(fn(**kwargs))
        except BaseException as exc:
            future.set_exception(exc)
        return future


def _stream(runs, executor, window):
    """
    Execute runs on ``executor``, yielding each run as it completes.

    ``runs`` is an iterator, consumed lazily so that at most ``window`` runs
    (``None``: unlimited) are in progress at once.  Closing the generator
    early cancels queued work.
    """
    active = []
    pending = {}
    exhausted = False
    try:
        while True:
            while not exhausted and (window is None or len(active) < window):
                run = next(runs, None)
                if run is None:
                    exhausted = True
                else:
                    active.append(run)
            if not active:
                return

            submitted = finished = False
            for run in active:
                for field, kwargs in run.ready():
                    future = executor.submit(field, **kwargs)
                    submitted = True
                    if future.done():
                        # Inline (or very fast) results: record immediately so a
                        # failure in "raise" mode stops before more work starts.
                        run.finish(field, future)
                        finished = True
                    else:
                        pending[future] = (run, field)

            completed = [run for run in active if not run.active]
            if completed:
                active = [run for run in active if run.active]
                for run in completed:
                    yield run
                continue
            if finished:
                # Those results may have released more fields.  Submit them
                # before blocking, or they would sit idle behind unrelated
                # pending work (and deadlock if that work waits on them).
                continue
            if pending:
                done, _ = concurrent.futures.wait(
                    pending, return_when=concurrent.futures.FIRST_COMPLETED
                )
                for future in done:
                    run, field = pending.pop(future)
                    run.finish(field, future)
            elif not submitted:  # pragma: no cover - defensive
                # ready() drains everything it can, so an active run with nothing
                # submitted and nothing pending would loop forever.
                raise RuntimeError("flagpole: no progress possible; please report this")
    finally:
        for future in pending:
            future.cancel()
        concurrent.futures.wait(pending)


async def _astream(runs, limit, window):
    """
    Async version of :func:`_stream`.  ``runs`` is an async iterator; ``limit``
    caps how many fields run at once.
    """
    if limit is None:
        semaphore = contextlib.nullcontext()
    else:
        semaphore = asyncio.Semaphore(limit)

    async def call(field, kwargs):
        async with semaphore:
            if field.is_async:
                return await field.fn(**kwargs)
            return await asyncio.to_thread(field.fn, **kwargs)

    active = []
    pending = {}
    exhausted = False
    try:
        while True:
            while not exhausted and (window is None or len(active) < window):
                try:
                    active.append(await anext(runs))
                except StopAsyncIteration:
                    exhausted = True
            if not active:
                return

            for run in active:
                for field, kwargs in run.ready():
                    pending[asyncio.ensure_future(call(field, kwargs))] = (run, field)

            completed = [run for run in active if not run.active]
            if completed:
                active = [run for run in active if run.active]
                for run in completed:
                    yield run
                continue
            if not pending:  # pragma: no cover - defensive
                raise RuntimeError("flagpole: no progress possible; please report this")
            done, _ = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                run, field = pending.pop(task)
                run.finish(field, task)
    finally:
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
