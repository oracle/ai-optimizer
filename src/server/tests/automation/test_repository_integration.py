"""Real Oracle integration tests for the automation definition repository."""

from uuid import uuid4

import oracledb
import pytest

from server.app.automation import repository
from server.app.automation.repository import DefinitionConflictError
from server.app.automation.schemas import (
    AgentDefinition,
    DefinitionCreate,
    DefinitionUpdate,
    PipelineDefinition,
    SkillDefinition,
    TaskDefinition,
)
from server.app.database.config import close_pool
from server.app.database.registry import init_core_database
from server.app.database.sql import execute_sql
from server.tests.conftest import make_core_db_config


@pytest.mark.integration
@pytest.mark.db
async def test_definition_repository_revisions_dependencies_and_archive(configure_db_env, monkeypatch):
    """Definition writes are atomic, revisioned, actor-attributed, and queryable."""
    del configure_db_env
    config = make_core_db_config()
    pool = await init_core_database(config)
    monkeypatch.setattr(repository, "require_core_pool", lambda: pool)
    actor = uuid4()
    database_username = f"AUTO_{actor.hex[:20].upper()}"
    created_ids: list[str] = []

    async with pool.acquire() as conn:
        await execute_sql(
            conn,
            """
            INSERT INTO aio_users
                (user_id, username, auth_source, database_username, role, status)
            VALUES
                (:user_id, :username, 'DATABASE_END_USER', :database_username, 'ADMIN', 'ACTIVE')
            """,
            binds={"user_id": actor.bytes, "username": database_username, "database_username": database_username},
            ignored_error_codes=frozenset(),
        )
        await conn.commit()

    try:
        agent = await repository.create_definition(
            DefinitionCreate(
                name=f"Researcher {actor.hex[:8]}",
                spec=AgentDefinition(kind="agent", role="Researcher", instructions="Use evidence."),
            ),
            actor,
        )
        created_ids.append(agent.definition_id)
        duplicate_body = DefinitionCreate(
            name=f"Idempotent {actor.hex[:8]}",
            spec=AgentDefinition(kind="agent", role="Researcher", instructions="Use evidence."),
        )
        first = await repository.create_definition(duplicate_body, actor, idempotency_key="retry-key")
        created_ids.append(first.definition_id)
        again = await repository.create_definition(duplicate_body, actor, idempotency_key="retry-key")
        assert first.definition_id == again.definition_id
        skill = await repository.create_definition(
            DefinitionCreate(
                name=f"Evidence skill {actor.hex[:8]}",
                spec=SkillDefinition(kind="skill", content="Cite the source for every factual claim."),
            ),
            actor,
        )
        created_ids.append(skill.definition_id)
        task = await repository.create_definition(
            DefinitionCreate(
                name=f"Research task {actor.hex[:8]}",
                spec=TaskDefinition.model_validate(
                    {
                        "kind": "task",
                        "agent": {"definition_id": agent.definition_id, "revision": 1},
                        "input_schema": {
                            "type": "object",
                            "properties": {"question": {"type": "string"}},
                            "required": ["question"],
                        },
                        "instruction_template": "Answer {{ question }}",
                        "expected_output": "A sourced answer",
                        "output_schema": {
                            "type": "object",
                            "properties": {"answer": {"type": "string"}},
                            "required": ["answer"],
                        },
                        "model": {"provider": "openai", "id": "integration-model"},
                        "skills": [{"definition_id": skill.definition_id, "revision": 1}],
                    }
                ),
            ),
            actor,
        )
        created_ids.append(task.definition_id)

        pipeline = await repository.create_definition(
            DefinitionCreate(
                name=f"Research pipeline {actor.hex[:8]}",
                spec=PipelineDefinition.model_validate(
                    {
                        "kind": "pipeline",
                        "input_schema": {
                            "type": "object",
                            "properties": {"question": {"type": "string"}},
                            "required": ["question"],
                        },
                        "nodes": [
                            {
                                "name": "research",
                                "task": {"definition_id": task.definition_id, "revision": 1},
                            }
                        ],
                        "edges": [
                            {
                                "source": "$input",
                                "source_output": "question",
                                "target": "research",
                                "target_input": "question",
                            }
                        ],
                        "outputs": {"answer": "research.answer"},
                    }
                ),
            ),
            actor,
        )
        created_ids.append(pipeline.definition_id)
        assert {
            (item.dependency_definition_id, item.dependency_revision)
            for item in await repository.list_dependencies(pipeline.definition_id, 1)
        } == {(task.definition_id, 1)}

        async with pool.acquire() as conn:
            previous_autocommit = conn.autocommit
            conn.autocommit = False
            try:
                with pytest.raises(oracledb.IntegrityError):
                    await execute_sql(
                        conn,
                        "DELETE FROM aio_definition_revisions WHERE definition_id = :definition_id AND revision = 1",
                        binds={"definition_id": skill.definition_id},
                        ignored_error_codes=frozenset(),
                    )
                await conn.rollback()
            finally:
                conn.autocommit = previous_autocommit

        dependencies = await repository.list_dependencies(task.definition_id, 1)
        assert {(item.dependency_definition_id, item.dependency_revision) for item in dependencies} == {
            (agent.definition_id, 1),
            (skill.definition_id, 1),
        }
        assert task.created_by == actor
        assert task.revision.content_hash
        assert task.revision.spec.model_dump(mode="json")["instruction_template"] == "Answer {{ question }}"

        update = DefinitionUpdate(
            observed_revision=1,
            name=task.name,
            description="Updated description",
            spec=task.revision.spec,
            enabled=True,
        )
        updated = await repository.update_definition(task.definition_id, update, actor)
        assert updated.current_revision == 2
        assert [revision.revision for revision in await repository.list_revisions(task.definition_id)] == [2, 1]

        with pytest.raises(DefinitionConflictError, match="changed from revision 1 to 2"):
            await repository.update_definition(task.definition_id, update, actor)

        archived = await repository.archive_definition(task.definition_id, actor)
        assert archived.archived is True
        assert archived.enabled is False
        assert task.definition_id not in {
            item.definition_id for item in await repository.list_definitions(search=actor.hex[:8])
        }
        clone = await repository.clone_definition(
            task.definition_id,
            f"Cloned research task {actor.hex[:8]}",
            actor,
        )
        created_ids.append(clone.definition_id)
        assert clone.current_revision == 1
        assert clone.revision.spec == task.revision.spec
        async with pool.acquire() as conn:
            assert conn.autocommit is True
    finally:
        async with pool.acquire() as conn:
            for definition_id in reversed(created_ids):
                await execute_sql(
                    conn,
                    "DELETE FROM aio_definitions WHERE definition_id = :definition_id",
                    binds={"definition_id": definition_id},
                    ignored_error_codes=frozenset(),
                )
            await execute_sql(
                conn,
                "DELETE FROM aio_users WHERE user_id = :user_id",
                binds={"user_id": actor.bytes},
                ignored_error_codes=frozenset(),
            )
            await conn.commit()
        await close_pool(pool)
