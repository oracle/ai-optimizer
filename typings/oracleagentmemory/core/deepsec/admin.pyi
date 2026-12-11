from oracleagentmemory.core.deepsec.policies import UserOwnRowsDeepDataSecurityPolicy

class OciGroupPrincipal:
    def __init__(self, group_name: str) -> None: ...

class LocalEndUserPrincipal:
    def __init__(self, username: str) -> None: ...

def add_deep_data_security_policies(
    connection: object,
    owner_schema: str,
    memory_store_id: str,
    policies: list[UserOwnRowsDeepDataSecurityPolicy],
) -> None: ...
def grant_agent_memory_policies(
    connection: object,
    memory_store_id: str,
    owner_schema: str,
    principals: list[OciGroupPrincipal | LocalEndUserPrincipal],
    policies: list[UserOwnRowsDeepDataSecurityPolicy],
) -> None: ...
