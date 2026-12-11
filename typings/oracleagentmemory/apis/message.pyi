from collections.abc import Sequence
from typing import Any, Literal

class TextContent:
    type: Literal["text"]
    text: str

    def __init__(self, text: str, *, id: str = ..., timestamp: str | None = ...) -> None: ...

class ImageContent:
    type: Literal["image"]
    bytes: bytes | None
    mime_type: Any
    description: str | None

    def __init__(
        self,
        bytes: bytes | None,
        mime_type: Any,
        description: str | None = ...,
        *,
        id: str = ...,
        timestamp: str | None = ...,
    ) -> None: ...

type MessageContent = TextContent | ImageContent

class Message:
    role: str
    content: str | Sequence[MessageContent]
    timestamp: str | None
    metadata: dict[str, Any] | None
    id: str | None

    def __init__(
        self,
        role: str,
        content: str | Sequence[MessageContent],
        timestamp: str | None = ...,
        metadata: dict[str, Any] | None = ...,
        id: str | None = ...,
    ) -> None: ...
