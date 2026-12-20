"""
flagpole: build a dictionary out of selectable, dependency-aware fields.

The 2.x API is :class:`Builder` / :class:`Field`.  The 1.x API (:class:`Flags`
and :class:`FlagRegistry`) is frozen in :mod:`flagpole.legacy` and re-exported
here so existing code keeps working unchanged.
"""

from flagpole.builder import ERRORS_KEY, Builder, DependencyError, Field, Selection
from flagpole.legacy import FlagRegistry, Flags

__all__ = [
    "Builder",
    "DependencyError",
    "ERRORS_KEY",
    "Field",
    "Selection",
    "FlagRegistry",
    "Flags",
]
