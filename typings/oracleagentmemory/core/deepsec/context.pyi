from types import TracebackType
from typing import Self

class OracleMemoryEndUserSecurityContext:
    def __init__(self, security_context: object) -> None: ...
    async def __aenter__(self) -> Self: ...
    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None: ...
