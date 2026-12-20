# flagpole

Build a dictionary out of optional, dependency-aware fields.

[![Version](http://img.shields.io/pypi/v/flagpole.svg?style=flat)](https://pypi.python.org/pypi/flagpole/)

[![Build Status](https://github.com/scriptsrc/flagpole/actions/workflows/pythonpackage.yml/badge.svg)](https://github.com/scriptsrc/flagpole/actions/workflows/pythonpackage.yml)

[![Coverage Status](https://coveralls.io/repos/github/scriptsrc/flagpole/badge.svg?branch=master&1)](https://coveralls.io/github/scriptsrc/flagpole?branch=master)

[![Code style: black](https://img.shields.io/badge/code%20style-black-000000.svg)](https://github.com/psf/black)

flagpole is for describing a record (a cloud resource, a user, an order) as a
set of **fields**, each computed by a function, where callers choose which
fields they want and flagpole works out what has to run, in what order, and
optionally in parallel. It has no dependencies.

- Fields declare what they **need**; flagpole runs those first and passes their values in.
- Callers select fields with autocomplete-friendly references (`listeners | rules`) or by name (`"rules"`).
- A failing field can be recorded instead of failing the whole record.
- Independent fields can run concurrently on threads or asyncio, across one record or thousands.

> Coming from flagpole 1.x? `Flags` and `FlagRegistry` still work unchanged.
> See [Migrating from 1.x](#migrating-from-1x).

## Install

```
pip install flagpole
```

Requires Python 3.10+.

## Quick start

```python
from flagpole import Builder


# Stand-ins for real API calls (boto3, say), so these examples run as-is.
def describe_listeners(arn):
    return [{"ListenerArn": arn + "/l1"}, {"ListenerArn": arn + "/l2"}]


def describe_rules(listener_arn):
    return [{"RuleArn": listener_arn + "/r1"}]


alb = Builder("alb")


@alb.field
def listeners(arn):
    return describe_listeners(arn)


@alb.field(needs=[listeners])
def rules(listeners):
    return [rule for l in listeners for rule in describe_rules(l["ListenerArn"])]


@alb.field
def region(conn):
    return conn["region"]


inputs = {"arn": "alb", "conn": {"region": "us-east-1"}}

assert alb.build(only=rules, inputs=inputs) == {
    "listeners": [{"ListenerArn": "alb/l1"}, {"ListenerArn": "alb/l2"}],
    "rules": [{"RuleArn": "alb/l1/r1"}, {"RuleArn": "alb/l2/r1"}],
}
```

Asking for `rules` pulled in `listeners` automatically, and `region` didn't run
at all.

## Fields and needs

`@builder.field` turns a function into a `Field`. Its return value is stored
under the function's name, or under `name=` if given.

`needs=[...]` lists the fields this one depends on. Each dependency's value
arrives as a keyword argument named after that field:

```python
@alb.field(name="rule_count", needs=[rules])
def count_rules(rules):
    return len(rules)
```

`needs` takes `Field` objects, not strings, so a typo is a `NameError` when the
module is imported, and your editor can autocomplete and rename them. A field
can only need fields that already exist, which means **dependency cycles are
impossible to write**.

Fields are still plain callables, which keeps them easy to unit test:

```python
assert count_rules(rules=[1, 2, 3]) == 3
```

## Choosing what to build

`only=` accepts any of:

```python
alb.build(only=rules, inputs=inputs)                    # one field
alb.build(only=listeners | region, inputs=inputs)       # a selection
alb.build(only="rules", inputs=inputs)                  # a name
alb.build(only=["rules", region], inputs=inputs)        # a mix
everything = alb.build(inputs=inputs)                   # default: all fields
assert list(everything) == ["listeners", "rules", "region", "rule_count"]
```

Names are handy when the selection comes from outside your code (a CLI flag, a
config file, an API request). An unknown name raises a `KeyError` listing the
valid ones.

Results always include the dependencies that ran, and keys always follow the
order fields were registered in. `plan()` shows what a selection would run
without running it:

```python
assert [f.name for f in alb.plan(count_rules)] == ["listeners", "rules", "rule_count"]
```

## Inputs

`inputs=` holds values that aren't fields: identifiers, connections, options.
Each field receives only the inputs named in its signature (`listeners` above
gets `arn`, `region` gets `conn`), or all of them if it accepts `**kwargs`.
Parameters with defaults are optional.

Mistakes are caught before any field runs, so a typo can't leave you with half
an API crawl:

```python
try:
    alb.build(only=region, inputs={"arn": "alb"})
except TypeError as e:
    assert str(e) == (
        "field 'region' requires 'conn', which is neither in its needs "
        "nor a provided input"
    )
```

An input with the same name as a field is rejected as ambiguous.

## Internal fields: one call, several keys

Sometimes one API call yields several values. Make the call an `internal`
field and derive the others from it. The call runs once, and its raw value is
left out of the result unless you select it explicitly:

```python
bucket = Builder("bucket")


@bucket.field(internal=True)
def acl(name):
    return {"Owner": "alice", "Grants": ["READ"]}  # e.g. get_bucket_acl()


@bucket.field(needs=[acl])
def owner(acl):
    return acl["Owner"]


@bucket.field(needs=[acl])
def grants(acl):
    return acl["Grants"]


assert bucket.build(inputs={"name": "logs"}) == {"owner": "alice", "grants": ["READ"]}
```

## Handling errors

By default, the first exception stops the build and is re-raised unchanged
(on Python 3.11+ with a note naming the field). For inventory-style work you
usually want the rest of the record anyway:

```python
from flagpole import ERRORS_KEY, DependencyError

lb = Builder("lb")


@lb.field
def attributes(arn):
    return {"idle_timeout": 60}


@lb.field
def tags(arn):
    raise PermissionError("AccessDenied")


@lb.field(needs=[tags])
def owner_tag(tags):
    return tags.get("owner")


result = lb.build(inputs={"arn": "lb"}, on_error="record")
assert result["attributes"] == {"idle_timeout": 60}
assert isinstance(result[ERRORS_KEY]["tags"], PermissionError)
assert isinstance(result[ERRORS_KEY]["owner_tag"], DependencyError)  # skipped
```

| `on_error` | Behavior |
| --- | --- |
| `"raise"` (default) | Stop and re-raise the exception. |
| `"record"` | Omit failed fields; add `result["_errors"] = {field_name: exception}`. Fields needing a failed field are skipped and recorded as `DependencyError`. The key is only present when something failed. |
| `"skip"` | Like `"record"`, without `_errors`. |

Exceptions such as `KeyboardInterrupt` are never recorded, and configuration
mistakes (unknown fields, missing inputs) always raise.

## Running fields concurrently

Each field gets only its declared needs and inputs and returns a value, so
fields that don't depend on each other are safe to run at the same time. Pass
any `concurrent.futures` executor:

```python
from concurrent.futures import ThreadPoolExecutor

with ThreadPoolExecutor(max_workers=8) as pool:
    result = alb.build(inputs=inputs, executor=pool)
```

Here `listeners` and `region` run at the same time, `rules` starts as soon as
`listeners` finishes, and you own the executor's lifecycle. For I/O-bound work
like API calls, a `ThreadPoolExecutor` is the usual choice.

For asyncio, use `abuild`. `async def` fields are awaited, and plain fields run
in a worker thread so they don't block the event loop. `limit=` caps how many
fields run at once:

```python
import asyncio

svc = Builder("service")


@svc.field
async def health(url):
    await asyncio.sleep(0)  # e.g. an aiohttp request
    return "ok"


@svc.field
def version(url):  # sync fields work too
    return "1.2.3"


assert asyncio.run(svc.abuild(inputs={"url": "https://example"}, limit=10)) == {
    "health": "ok",
    "version": "1.2.3",
}
```

Treat the values a field receives as read-only: in concurrent builds, several
fields may receive the same object at once.

## Building many items

`build_many` builds one result per item. Each item is a mapping of inputs
layered over the shared `inputs`:

```python
arns = ["alb-1", "alb-2", "alb-3"]

with ThreadPoolExecutor(max_workers=16) as pool:
    results = alb.build_many(
        [{"arn": arn} for arn in arns],
        only=rules,
        inputs={"conn": {"region": "us-east-1"}},
        executor=pool,
        on_error="record",
    )

assert [r["rules"][0]["RuleArn"] for r in results] == [
    "alb-1/l1/r1",
    "alb-2/l1/r1",
    "alb-3/l1/r1",
]
```

Fields from *all* items share the executor, so 3 items × 2 fields keep 16
workers busy instead of running item by item. That's also the knob for API rate
limits: total concurrency is the executor's `max_workers` (or `limit=` for
`abuild_many`), no matter how many items you pass. With `on_error="raise"`, the
first failure in any item stops the batch, so `"record"` is usually what you
want here.

For CPU-heavy fields, a `ProcessPoolExecutor` works too, as long as the fields
are defined at module level and their inputs and values can be pickled. Other
executors (including ones that distribute work to other machines) should work
if their `submit()` returns standard `concurrent.futures.Future` objects.

### Streaming results for large batches

`build_many` returns a list once everything is done. For large or unbounded
inputs, `iter_build` yields `(item, result)` pairs as each item completes:

```python
def every_arn():  # e.g. walking a paginated list API
    for page in range(3):
        for i in range(10):
            yield {"arn": "alb-%d-%d" % (page, i)}


saved = {}
with ThreadPoolExecutor(max_workers=16) as pool:
    for item, result in alb.iter_build(
        every_arn(),
        only=rules,
        executor=pool,
        on_error="record",
        window=100,
    ):
        saved[item["arn"]] = result  # e.g. write to a database

assert len(saved) == 30
```

- `items` is consumed lazily, so it can be a generator over millions of
  resources.
- At most `window` items (default 100) are in progress at once. That bounds
  memory; the executor still bounds concurrency.
- Results arrive in completion order. The `item` is your own mapping, so you
  know which result is which.
- Leaving the loop early cancels queued work.

`aiter_build` is the asyncio version. It also accepts async iterables, such as
an async paginator. Wrap it in `contextlib.aclosing` so that leaving the loop
early cancels in-flight fields right away:

```python
import contextlib


async def stream_versions():
    async def services():
        for n in range(5):
            yield {"url": "https://svc-%d" % n}

    found = []
    async with contextlib.aclosing(svc.aiter_build(services(), limit=10)) as results:
        async for item, result in results:
            found.append((item["url"], result["version"]))
    return found


assert len(asyncio.run(stream_versions())) == 5
```

## Migrating from 1.x

flagpole 2.x adds a new API alongside the old one. `Flags` and `FlagRegistry`
are unchanged and still importable from `flagpole`, so nothing breaks when you
upgrade; migrate when convenient. (Their docs are in
[docs/legacy.md](https://github.com/scriptsrc/flagpole/blob/master/docs/legacy.md).)

A 1.x registry:

```python
from flagpole import FlagRegistry, Flags

FLAGS = Flags("LISTENERS", "RULES")
registry = FlagRegistry()


@registry.register(flag=FLAGS.LISTENERS, key="listeners")
def get_listeners(item):
    return describe_listeners(item["arn"])


@registry.register(flag=FLAGS.RULES, depends_on=FLAGS.LISTENERS, key="rules")
def get_rules(item):
    return [r for l in item["listeners"] for r in describe_rules(l["ListenerArn"])]


v1 = registry.build_out(FLAGS.RULES, start_with={"arn": "alb"}, pass_datastructure=True)
```

The same thing in 2.x:

```python
v2_builder = Builder()


@v2_builder.field
def listeners(arn):
    return describe_listeners(arn)


@v2_builder.field(needs=[listeners])
def rules(listeners):
    return [r for l in listeners for r in describe_rules(l["ListenerArn"])]


v2 = {"arn": "alb", **v2_builder.build(only=rules, inputs={"arn": "alb"})}
assert v2 == v1
```

| 1.x | 2.x |
| --- | --- |
| `FLAGS = Flags("A", "B")` | Not needed: refer to fields directly. Combine with `a \| b`. |
| `@registry.register(flag=FLAGS.X, key="x")` | `@builder.field` on a function named `x`, or `name="x"` |
| `depends_on=FLAGS.Y` | `needs=[y]` |
| Dependencies read from the result dict passed as the first argument | Each dependency arrives as a keyword argument |
| `flag=(A, B), key=("a", "b")` multiple return values | An `internal=True` field plus one small field per key |
| `build_out(FLAGS.X \| FLAGS.Y, ...)` | `build(only=x \| y, ...)` |
| `FLAGS.ALL` | `only=None` (the default) |
| `*args` / `**kwargs` passed to every method | `inputs={...}`, filtered by each field's signature |
| `pass_datastructure=True` | Not needed |
| `start_with=d` | `{**d, **builder.build(...)}` |
| `Circular Dependency Error` at runtime | Cycles can't be written |
| | New: `on_error=`, `executor=`, `abuild()`, `build_many()`, `iter_build()` |
