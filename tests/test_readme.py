"""
Execute every ```python block in README.md, in order, in one namespace, so
the documentation can't drift from the code.  Use a different fence (```py,
```text, or none) for snippets that shouldn't run.
"""

import pathlib
import re

README = pathlib.Path(__file__).resolve().parent.parent / "README.md"


def python_blocks():
    return re.findall(r"^```python\n(.*?)^```", README.read_text("utf-8"), re.M | re.S)


def test_readme_has_examples():
    assert len(python_blocks()) >= 10


def test_readme_examples_run():
    namespace = {"__name__": "readme"}
    for number, block in enumerate(python_blocks(), start=1):
        try:
            exec(compile(block, "README.md block %d" % number, "exec"), namespace)
        except Exception as e:  # pragma: no cover - only on failure
            raise AssertionError(
                "README example %d failed: %r\n%s" % (number, e, block)
            ) from e
