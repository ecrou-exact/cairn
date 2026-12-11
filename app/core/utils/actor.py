"""Who is acting right now: the owner, an agent session or a module.

Every write records its actor (`created_by`, activity log). Web requests act as
`user`; background work wraps itself in `acting_as("<provider>:<session-id>")` or
`acting_as("module:<id>")`.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from app.core.agents import AGENTS

_PROVIDERS = "|".join(re.escape(provider) for provider in AGENTS)
_ACTOR_PATTERN = re.compile(rf"^(user|system|(?:{_PROVIDERS}):[\w-]{{1,64}}|module:[\w.-]{{1,64}})$")
_current: ContextVar[str] = ContextVar("cairn_actor", default="user")


def current_actor() -> str:
    return _current.get()


@contextmanager
def acting_as(actor: str) -> Iterator[None]:
    if not _ACTOR_PATTERN.match(actor):
        raise ValueError(f"Invalid actor '{actor}'.")
    token = _current.set(actor)
    try:
        yield
    finally:
        _current.reset(token)
