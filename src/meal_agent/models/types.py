"""Shared field types.

`UrlStr` exists because LangGraph checkpoints state with msgpack, and pydantic's
`HttpUrl` deserializes to a `pydantic_core.Url` object that msgpack cannot
encode. Since the approval node interrupts - meaning every run *must* survive a
checkpoint round trip - any field that reaches graph state has to be a plain
serializable type.

So: validate as a URL, store as `str`.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, HttpUrl, TypeAdapter

_URL = TypeAdapter(HttpUrl)


def _validate_url(value: str) -> str:
    _URL.validate_python(value)
    return str(value)


UrlStr = Annotated[str, AfterValidator(_validate_url)]
