"""Idempotent factory automation definitions."""

from uuid import UUID, uuid5

from . import repository
from .schemas import AgentDefinition, DefinitionCreate, DefinitionMetadata, generate_definition_id

_FACTORY_NAMESPACE = UUID("a7826d5c-b7c1-4fef-97cf-5f1250e27584")

_FACTORY_AGENTS = (
    (
        "llm_only",
        "LLM-only assistant",
        "A general assistant without tools",
        "General assistant",
        "Answer the user's request clearly and accurately.",
    ),
    (
        "nl2sql_agent",
        "NL2SQL assistant",
        "An assistant intended for allowlisted NL2SQL tools",
        "Database analyst",
        "Answer database questions using only the tools selected by the task.",
    ),
    (
        "vecsearch_flow",
        "Vector search assistant",
        "An assistant intended for retrieval-augmented tasks",
        "Research assistant",
        "Answer from the selected retrieval sources and distinguish evidence from inference.",
    ),
)


async def seed_factory_definitions() -> None:
    """Create stable built-in examples once without overwriting later edits."""
    for key, name, description, role, instructions in _FACTORY_AGENTS:
        definition_id = generate_definition_id("agent", uuid5(_FACTORY_NAMESPACE, key))
        try:
            await repository.get_definition(definition_id, include_archived=True)
        except repository.DefinitionNotFoundError:
            await repository.create_definition(
                DefinitionCreate(
                    name=name,
                    description=description,
                    spec=AgentDefinition(
                        kind="agent",
                        role=role,
                        instructions=instructions,
                        metadata=DefinitionMetadata(provenance="factory", source=key),
                    ),
                ),
                actor=None,
                definition_id=definition_id,
            )
