"""Fail a unit test whose function changes what it is given."""

from __future__ import annotations

from collections.abc import Generator
from copy import deepcopy
from dataclasses import fields, is_dataclass

import pytest


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, object, object]:
    """Run a unit test, and fail it for an input that changed."""
    if "e2e" in pyfuncitem.path.stem or not hasattr(pyfuncitem, "callspec"):
        return (yield)
    given = {
        **{
            name: each
            for name, each in vars(pyfuncitem.module).items()
            if name.isupper()
        },
        **pyfuncitem.callspec.params,
    }
    before = {name: _content(each) for name, each in given.items()}
    result = yield
    for name, content in before.items():
        if _content(given[name]) != content:
            pytest.fail(f"{pyfuncitem.originalname} changed {name}", pytrace=False)
    return result


def _content(value: object, *within: int) -> object:
    """Give what a value holds, to compare with what it holds later."""
    if id(value) in within:
        return "itself"
    path = (*within, id(value))
    if isinstance(value, dict):
        return [
            (_content(key, *path), _content(each, *path)) for key, each in value.items()
        ]
    if isinstance(value, list | tuple):
        return [_content(each, *path) for each in value]
    if isinstance(value, BaseException):
        # An exception is equal to itself alone, and so is a copy of it.
        return type(value), _content(value.args, *path), _content(vars(value), *path)
    if is_dataclass(value) and not isinstance(value, type):
        return type(value), [
            _content(getattr(value, field.name), *path) for field in fields(value)
        ]
    copied = deepcopy(value)
    # What is equal to no copy of it is told by what it is.
    return copied if copied == value else repr(value)
