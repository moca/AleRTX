"""The suite's guard against real AWS, in every interpreter the suite starts: tests/conftest.py
puts this directory on PYTHONPATH, so Python imports this module at start-up. Once botocore is
imported, each of its sessions refuses, before it is sent, any request to a host that isn't the
emulator or a test-local fake (tests/test_no_real_aws.py)."""

from __future__ import annotations

import importlib.abc
import importlib.machinery
import sys
from typing import Any
from urllib.parse import urlsplit

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "[::1]")
"""The hosts a test may send to: the emulator and test-local fakes."""


class RealAwsRefused(RuntimeError):
    """A test tried to send a request to real AWS."""


def refuse_real_aws(request: Any, **_: Any) -> None:
    host = urlsplit(request.url).hostname or ""
    if host not in LOCAL_HOSTS and not host.endswith(".localhost"):
        raise RealAwsRefused(f"refused to send to real AWS: {request.url}")


def guard(session_class: Any) -> None:
    """Every ``session_class`` (botocore's Session) registers the refusal first, so no other
    handler answers instead."""
    made = session_class.__init__
    if getattr(made, "guarded", False):
        return

    def guarded(self: Any, *args: Any, **kwargs: Any) -> None:
        made(self, *args, **kwargs)
        self.register("before-send", refuse_real_aws)

    guarded.guarded = True  # type: ignore[attr-defined]
    session_class.__init__ = guarded


class _Finder(importlib.abc.MetaPathFinder):
    """Guards ``botocore.session`` as it is imported: an interpreter that never uses it pays nothing."""

    def find_spec(self, name: str, path: Any, target: Any = None) -> Any:
        if name != "botocore.session":
            return None
        spec = importlib.machinery.PathFinder.find_spec(name, path)
        if spec is None or spec.loader is None:
            return spec
        load = spec.loader.exec_module

        def exec_module(module: Any) -> None:
            load(module)
            guard(module.Session)

        spec.loader.exec_module = exec_module  # type: ignore[method-assign]
        return spec


if "botocore.session" in sys.modules:
    guard(sys.modules["botocore.session"].Session)
else:
    sys.meta_path.insert(0, _Finder())
