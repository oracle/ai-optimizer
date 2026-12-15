from collections.abc import Sequence

from oracleagentmemory.apis.message import Message

class OracleContextCard:
    def __init__(
        self,
        summary: str,
        topics: Sequence[str] | None = ...,
        relevant_results: Sequence[object] | None = ...,
        recent_messages: Sequence[Message] | None = ...,
        message_format: str = ...,
    ) -> None: ...
    @property
    def content(self) -> str: ...
    @property
    def formatted_content(self) -> str: ...
