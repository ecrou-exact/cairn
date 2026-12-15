"""Inputs for the owner's pull request form and API."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field, StringConstraints

from app.core.schema.common import Strict

Branch = Annotated[str, Field(min_length=1, max_length=250, pattern=r"^[^\s\x00-\x1f\x7f]+$")]
Token = Annotated[str, Field(min_length=1, max_length=120000)]


class PullSource(Strict):
    folder: Annotated[str, StringConstraints(min_length=1, max_length=4096, strip_whitespace=False)]
    branch: Branch


class PullDraft(PullSource):
    destination: Annotated[str, Field(min_length=1, max_length=350)]
    base: Branch | None = None


class PullReview(Strict):
    draft_token: Token
    title: Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\x00-\x1f\x7f]+$")]
    body: Annotated[str, StringConstraints(max_length=20000, strip_whitespace=False)]
    draft: bool = True


class PullConfirm(Strict):
    confirmation: Token
