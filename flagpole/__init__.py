"""
flagpole: build a dictionary out of selectable, dependency-aware fields.

The 2.x API is :class:`Builder` / :class:`Field`.  The 1.x API (:class:`Flags`
and :class:`FlagRegistry`) is frozen in :mod:`flagpole.legacy` and re-exported
here so existing code keeps working unchanged.
"""

from flagpole.builder import Builder, Field, Selection
from flagpole.legacy import FlagRegistry, Flags

__all__ = ["Builder", "Field", "Selection", "FlagRegistry", "Flags"]
