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
cycles cannot be expressed, and registration order is always a valid
execution order.
"""

import functools
import inspect

__all__ = ["Builder", "Field", "Selection"]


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

    def __call__(self, *args, **kwargs):
        return self.fn(*args, **kwargs)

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
        Return the fields that ``build(only=...)`` would execute, in execution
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

    def build(self, only=None, *, inputs=None):
        """
        Execute the selected fields (and everything they need) and return
        their values as a new dictionary.

        :param only: What to build.  A field, a selection (``a | b``), a field name,
            or an iterable of fields and/or field names.  Defaults to every
            non-internal field.
        :param inputs: Mapping of values available to every field.  Each field
            receives only the inputs its signature names, or all of them if it
            accepts ``**kwargs``.
        :return: ``{field.name: value}`` for each executed field.  Internal fields
            are omitted unless explicitly requested.
        """
        inputs = dict(inputs or {})
        clashes = sorted(set(inputs) & set(self._fields))
        if clashes:
            raise ValueError(
                "inputs %s have the same names as fields; rename one to avoid ambiguity"
                % clashes
            )

        requested = self._requested(only)
        values = {}
        for field in self._plan(requested):
            values[field] = field.fn(**self._arguments(field, values, inputs))

        return {
            f.name: v for f, v in values.items() if not f.internal or f in requested
        }

    def _arguments(self, field, values, inputs):
        kwargs = {need.name: values[need] for need in field.needs}
        for param, required in field._params.items():
            if param in kwargs:
                continue
            if param in inputs:
                kwargs[param] = inputs[param]
            elif required:
                hint = ""
                if param in self._fields:
                    hint = " (did you mean needs=[%s]?)" % param
                raise TypeError(
                    "field %r requires %r, which is neither in its needs nor a "
                    "provided input%s" % (field.name, param, hint)
                )
        if field._accepts_var_kw:
            for key, value in inputs.items():
                kwargs.setdefault(key, value)
        return kwargs
