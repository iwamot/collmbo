"""Hold the unit tests to their form: tables, of functions that change nothing.

Only the pure functions of the `*_logic` modules have unit tests. Each is a
table, whose rows hold the whole input and the expected value, so a test only
calls the function and compares. The end-to-end tests are the others there are.
"""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Generator
from copy import deepcopy
from dataclasses import fields, is_dataclass

import pytest

# What puts a value together, or decides on one, where a row should state it.
_COMPUTING = (
    ast.BinOp,
    ast.Dict,
    ast.DictComp,
    ast.For,
    ast.GeneratorExp,
    ast.If,
    ast.IfExp,
    ast.JoinedStr,
    ast.List,
    ast.ListComp,
    ast.Set,
    ast.SetComp,
    ast.While,
)


@pytest.hookimpl(wrapper=True)
def pytest_pyfunc_call(pyfuncitem: pytest.Function) -> Generator[None, object, object]:
    """Run a unit test, and fail it for its form or for an input that changed."""
    if "e2e" in pyfuncitem.path.stem:
        return (yield)
    problem = _problem_of(pyfuncitem)
    if problem is not None:
        pytest.fail(f"{pyfuncitem.originalname} {problem}", pytrace=False)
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


def _problem_of(test: pytest.Function) -> str | None:
    """Say what keeps a test from being a table test of a pure function."""
    if "_logic" not in test.path.stem:
        return "tests no *_logic module"
    if not hasattr(test, "callspec"):
        return "has no table"
    [function] = ast.parse(textwrap.dedent(inspect.getsource(test.function))).body
    if not isinstance(function, ast.FunctionDef):
        return "is no plain function"
    for statement in function.body:
        for node in ast.walk(statement):
            if isinstance(node, _COMPUTING):
                return f"computes in its body: {ast.unparse(node)}"
    return None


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
