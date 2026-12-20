"""Module-level fields for the ProcessPoolExecutor test (must be importable)."""

import os

from flagpole import Builder

builder = Builder("process")


@builder.field
def pid():
    return os.getpid()


@builder.field(needs=[pid])
def doubled(pid, n):
    return (pid, n * 2)
