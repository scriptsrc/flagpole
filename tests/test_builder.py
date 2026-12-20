import pytest

from flagpole import Builder, Field, Selection


@pytest.fixture
def alb():
    """A small ALB-like builder with a chain, a diamond, and an internal field."""
    b = Builder("alb")
    b.calls = []

    @b.field
    def base(arn):
        b.calls.append("base")
        return {"arn": arn}

    @b.field(needs=[base])
    def listeners(base, conn):
        b.calls.append("listeners")
        return ["%s/listener/%s" % (base["arn"], conn["region"])]

    @b.field(needs=[listeners])
    def rules(listeners):
        b.calls.append("rules")
        return {listener: ["rule"] for listener in listeners}

    @b.field(needs=[base], internal=True)
    def raw_acl(base):
        b.calls.append("raw_acl")
        return {"Grants": ["g1"], "Owner": "me"}

    @b.field(needs=[raw_acl])
    def grants(raw_acl):
        return raw_acl["Grants"]

    @b.field(needs=[raw_acl])
    def owner(raw_acl):
        return raw_acl["Owner"]

    # Diamond: summary -> base and summary -> listeners -> base.
    @b.field(needs=[base, listeners])
    def summary(base, listeners):
        return "%s has %d listeners" % (base["arn"], len(listeners))

    return b


INPUTS = {"arn": "arn:alb", "conn": {"region": "us-east-1"}}


def test_build_all_omits_internal(alb):
    result = alb.build(inputs=INPUTS)
    assert list(result) == ["base", "listeners", "rules", "grants", "owner", "summary"]
    assert "raw_acl" not in result
    assert result["summary"] == "arn:alb has 1 listeners"


def test_dependencies_are_pulled_in_and_returned(alb):
    result = alb.build(only=alb["rules"], inputs=INPUTS)
    assert list(result) == ["base", "listeners", "rules"]


def test_each_field_runs_once_in_a_diamond(alb):
    alb.build(only=alb["summary"], inputs=INPUTS)
    assert alb.calls == ["base", "listeners"]


def test_shared_internal_dependency_runs_once(alb):
    result = alb.build(only=alb["grants"] | alb["owner"], inputs=INPUTS)
    assert result == {"base": {"arn": "arn:alb"}, "grants": ["g1"], "owner": "me"}
    assert alb.calls.count("raw_acl") == 1


def test_internal_field_included_when_explicitly_selected(alb):
    result = alb.build(only=alb["raw_acl"], inputs=INPUTS)
    assert "raw_acl" in result


@pytest.mark.parametrize(
    "only",
    [
        "rules",
        ["rules"],
        ["rules", "listeners"],
        lambda b: b["rules"],
        lambda b: [b["rules"], "listeners"],
        lambda b: b["rules"] | b["listeners"],
    ],
)
def test_only_accepts_fields_names_and_selections(alb, only):
    if callable(only):
        only = only(alb)
    assert list(alb.build(only=only, inputs=INPUTS)) == ["base", "listeners", "rules"]


def test_plan_is_in_registration_order(alb):
    assert [f.name for f in alb.plan(alb["summary"])] == [
        "base",
        "listeners",
        "summary",
    ]


def test_selection_operators():
    b = Builder()

    @b.field
    def one():
        return 1

    @b.field
    def two():
        return 2

    @b.field
    def three():
        return 3

    sel = one | two
    assert isinstance(sel, Selection)
    assert sel == {one, two}
    assert (sel | three) == {one, two, three}
    assert (three | sel) == {one, two, three}
    assert repr(sel) == "Selection(one, two)"
    with pytest.raises(TypeError):
        one | "two"


def test_inputs_are_filtered_by_signature():
    b = Builder()

    @b.field
    def only_arn(arn):
        return arn

    @b.field
    def everything(**kwargs):
        return sorted(kwargs)

    @b.field
    def with_default(arn, region="default"):
        return region

    result = b.build(inputs={"arn": "a", "extra": "x"})
    assert result == {
        "only_arn": "a",
        "everything": ["arn", "extra"],
        "with_default": "default",
    }


def test_var_kwargs_field_receives_needs_and_inputs():
    b = Builder()

    @b.field
    def one():
        return 1

    @b.field(needs=[one])
    def two(**kwargs):
        return kwargs

    assert b.build(only=two, inputs={"x": 9})["two"] == {"one": 1, "x": 9}


@pytest.mark.parametrize("use_pool", [False, True])
def test_self_is_an_ordinary_input_name(use_pool):
    from concurrent.futures import ThreadPoolExecutor

    b = Builder()

    @b.field
    def echo(self):
        return self

    @b.field
    def spread(**kwargs):
        return kwargs

    assert echo(self=7) == 7
    with ThreadPoolExecutor(max_workers=2) as pool:
        result = b.build(inputs={"self": 7}, executor=pool if use_pool else None)
    assert result == {"echo": 7, "spread": {"self": 7}}


@pytest.mark.parametrize("use_pool", [False, True])
def test_self_is_an_ordinary_field_name(use_pool):
    from concurrent.futures import ThreadPoolExecutor

    b = Builder()

    @b.field(name="self")
    def me():
        return 1

    @b.field(needs=[me])
    def doubled(self):
        return self * 2

    with ThreadPoolExecutor(max_workers=2) as pool:
        result = b.build(executor=pool if use_pool else None)
    assert result == {"self": 1, "doubled": 2}


def test_build_does_not_mutate_inputs(alb):
    inputs = dict(INPUTS)
    alb.build(inputs=inputs)
    assert inputs == INPUTS


def test_field_name_override_controls_key_and_kwarg():
    b = Builder()

    @b.field(name="listener_list")
    def get_listeners():
        return ["l1"]

    @b.field(needs=[get_listeners])
    def count(listener_list):
        return len(listener_list)

    assert get_listeners.name == "listener_list"
    assert b.build() == {"listener_list": ["l1"], "count": 1}


def test_needs_accepts_a_single_field():
    b = Builder()

    @b.field
    def one():
        return 1

    @b.field(needs=one)
    def two(one):
        return one + 1

    assert b.build() == {"one": 1, "two": 2}


def test_field_is_directly_callable_and_keeps_metadata(alb):
    rules = alb["rules"]
    assert isinstance(rules, Field)
    assert rules(listeners=["x"]) == {"x": ["rule"]}
    assert rules.__name__ == "rules"
    assert repr(rules) == "<Field rules>"


# --- errors ---------------------------------------------------------------


def test_missing_input_error_names_field_and_parameter(alb):
    with pytest.raises(TypeError, match="field 'listeners' requires 'conn'"):
        alb.build(only="listeners", inputs={"arn": "a"})


def test_missing_needs_hint():
    b = Builder()

    @b.field
    def one():
        return 1

    @b.field
    def two(one):  # forgot needs=[one]
        return one

    with pytest.raises(TypeError, match=r"did you mean needs=\[one\]"):
        b.build(only=two)


def test_need_without_matching_parameter_fails_at_registration():
    b = Builder()

    @b.field
    def one():
        return 1

    with pytest.raises(TypeError, match="needs 'one' but has no 'one' parameter"):

        @b.field(needs=[one])
        def two(something_else):
            pass


def test_needs_from_another_builder_rejected():
    a, b = Builder(), Builder()

    @a.field
    def one():
        return 1

    with pytest.raises(ValueError, match="different builder"):

        @b.field(needs=[one])
        def two(one):
            pass

    with pytest.raises(ValueError, match="different builder"):
        b.build(only=one)


def test_needs_must_be_fields():
    b = Builder()
    with pytest.raises(TypeError, match="needs must contain Field objects"):

        @b.field(needs=["one"])
        def two(one):
            pass


def test_duplicate_name_rejected():
    b = Builder()

    @b.field
    def one():
        return 1

    with pytest.raises(ValueError, match="already registered"):

        @b.field(name="one")
        def another():
            pass


def test_unknown_name_lists_valid_fields(alb):
    with pytest.raises(KeyError, match="unknown field 'rulez'; valid fields are: base"):
        alb.build(only="rulez")


def test_input_clashing_with_field_name_rejected(alb):
    with pytest.raises(ValueError, match=r"inputs \['base'\]"):
        alb.build(inputs=dict(INPUTS, base="oops"))


def test_positional_only_parameters_rejected():
    b = Builder()
    with pytest.raises(TypeError, match="positional-only"):

        @b.field
        def bad(arn, /):
            pass


def test_only_rejects_other_types(alb):
    with pytest.raises(TypeError, match="only must contain"):
        alb.build(only=[42])


def test_legacy_api_still_importable():
    from flagpole import FlagRegistry, Flags
    from flagpole.legacy import FlagRegistry as LegacyRegistry

    assert FlagRegistry is LegacyRegistry
    assert Flags("A").A == 1


def test_builder_introspection(alb):
    assert [f.name for f in alb.fields][:3] == ["base", "listeners", "rules"]
    assert "rules" in alb
    assert "nope" not in alb
    assert repr(alb).startswith("<Builder 'alb' fields=[base, listeners, rules")
    assert repr(Builder()) == "<Builder fields=[]>"
