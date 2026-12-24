"""Tests for the Agents definition authoring page."""

from unittest.mock import MagicMock, patch

import pytest

from client.tests.conftest import AttrDict, Rerun, make_http_error, make_mock_tabs

MODULE = "client.app.content.agents"

pytestmark = pytest.mark.unit


def test_placeholder_schema_draft_adds_only_missing_simple_fields():
    from client.app.content.agents import _placeholder_schema_draft

    schema = {
        "type": "object",
        "properties": {"existing": {"type": "integer"}},
        "required": ["existing"],
    }
    draft, missing = _placeholder_schema_draft(schema, "Use {{ existing }} and {{ repository }}")

    assert missing == ("repository",)
    assert draft["properties"]["existing"] == {"type": "integer"}
    assert draft["properties"]["repository"] == {"type": "string"}
    assert draft["required"] == ["existing", "repository"]
    assert "repository" not in schema["properties"]


def test_build_task_spec_preserves_exact_refs_and_stale_vector_binding():
    from client.app.content.agents import _build_task_spec

    catalog = {
        "models": [{"key": "openai/model", "metadata": {"provider": "openai"}}],
        "tools": [{"key": "search", "metadata": {"schema_hash": "a" * 64}}],
        "vector_stores": [],
    }
    values = {
        "agent": f"aio_agent_{'1' * 32}@3",
        "model": "openai/model",
        "input_schema": '{"type":"object","properties":{"question":{"type":"string"}},"required":["question"]}',
        "instruction_template": "Answer {{ question }}",
        "expected_output": "An answer",
        "output_schema": '{"type":"object","properties":{"answer":{"type":"string"}}}',
        "tools": ["search"],
        "skills": [f"aio_skill_{'2' * 32}@4"],
        "vector_stores": ["DATA/OLD_STORE"],
        "memory_stores": ["AIO_MEMORY_X"],
        "memory_access": "read_write",
        "max_retries": 2,
    }

    spec = _build_task_spec(values, catalog)

    assert spec["agent"]["revision"] == 3
    assert spec["skills"][0]["revision"] == 4
    assert spec["tools"] == [{"name": "search", "schema_hash": "a" * 64, "required_role": "member"}]
    assert spec["vector_stores"] == [{"database_alias": "DATA", "vector_store": "OLD_STORE"}]
    assert spec["agent_memory"] == [{"memory_store_id": "AIO_MEMORY_X", "access": "read_write"}]
    assert spec["retry"] == {
        "max_retries": 2,
        "initial_backoff_seconds": 1,
        "max_backoff_seconds": 60,
        "retryable_categories": [],
    }


def test_catalog_options_excludes_unavailable_new_choices_but_keeps_stale_selection():
    from client.app.content.agents import _catalog_options

    options, labels = _catalog_options(
        [
            {"key": "ready", "name": "Ready", "available": True},
            {"key": "down", "name": "Down", "available": False},
        ],
        existing=["old"],
    )

    assert options == ["ready", "old"]
    assert labels["old"].endswith("unavailable")


def test_changed_tool_contracts_are_detected_for_repair_guidance():
    from client.app.content.agents import _changed_tool_contracts

    spec = {"tools": [{"name": "changed", "schema_hash": "a" * 64}]}
    catalog = {"tools": [{"key": "changed", "metadata": {"schema_hash": "b" * 64}}]}

    assert _changed_tool_contracts(spec, catalog) == ("changed",)


def test_build_pipeline_spec_keeps_explicit_mapping_table():
    from client.app.content.agents import _build_pipeline_spec

    task_id = f"aio_task_{'3' * 32}"
    spec = _build_pipeline_spec(
        {
            "input_schema": '{"type":"object","properties":{"software":{"type":"string"}}}',
            "nodes": [{"name": "inspect", "task": f"{task_id}@2"}],
            "edges": [],
            "outputs": '{"report":"inspect.report"}',
        }
    )

    assert spec["nodes"] == [{"name": "inspect", "task": {"definition_id": task_id, "revision": 2}}]
    assert spec["outputs"] == {"report": "inspect.report"}


def test_load_definitions_caches_and_force_refreshes():
    from client.app.content.agents import _load_definitions

    page_state = AttrDict()
    with (
        patch(f"{MODULE}.state", page_state),
        patch(f"{MODULE}.is_admin", return_value=True),
        patch(f"{MODULE}.api_get", side_effect=[[{"name": "first"}], [{"name": "second"}]]) as api_get,
    ):
        assert _load_definitions() == [{"name": "first"}]
        assert _load_definitions() == [{"name": "first"}]
        assert _load_definitions(force=True) == [{"name": "second"}]

    assert api_get.call_count == 2
    api_get.assert_called_with("automation/definitions", params={"archived": "true"})


def test_save_definition_reports_concurrent_update_without_rerun():
    from client.app.content.agents import _save_definition

    conflict = make_http_error(409, "Definition changed from revision 1 to 2")
    with (
        patch(f"{MODULE}.api_put", side_effect=conflict),
        patch(f"{MODULE}.st") as streamlit,
    ):
        saved = _save_definition(
            f"aio_agent_{'4' * 32}",
            name="Researcher",
            description=None,
            enabled=True,
            spec={"kind": "agent", "role": "Researcher", "instructions": "Use evidence."},
            observed_revision=1,
        )

    assert saved is False
    assert "Concurrent update detected" in streamlit.error.call_args.args[0]
    streamlit.rerun.assert_not_called()


def test_validate_spec_displays_structured_server_issues():
    from client.app.content.agents import _validate_spec

    with (
        patch(
            f"{MODULE}.api_post",
            return_value={
                "valid": False,
                "issues": [
                    {"field": "tools.0", "message": "Selected tool input schema has changed"},
                    {"field": "dependencies", "message": "node inspect is missing mappings"},
                ],
            },
        ),
        patch(f"{MODULE}.st") as streamlit,
    ):
        valid = _validate_spec("draft", {"kind": "task"})

    assert valid is False
    assert [call.args[0] for call in streamlit.error.call_args_list] == [
        "tools.0: Selected tool input schema has changed",
        "dependencies: node inspect is missing mappings",
    ]


def test_save_definition_refreshes_selection_after_create():
    from client.app.content.agents import _save_definition

    definition_id = f"aio_agent_{'5' * 32}"
    page_state = AttrDict({"automation_definitions": [], "automation_catalog": {}})
    result = {"definition_id": definition_id, "name": "Researcher", "current_revision": 1}
    with (
        patch(f"{MODULE}.state", page_state),
        patch(f"{MODULE}.api_post", return_value=result) as api_post,
        patch(f"{MODULE}.st") as streamlit,
    ):
        streamlit.rerun.side_effect = Rerun
        with pytest.raises(Rerun):
            _save_definition(
                None,
                name="Researcher",
                description="Uses evidence",
                enabled=True,
                spec={"kind": "agent", "role": "Researcher", "instructions": "Use evidence."},
            )

    api_post.assert_called_once()
    assert page_state["automation_selected_id"] == definition_id
    assert "automation_definitions" not in page_state
    assert "automation_catalog" not in page_state


def test_member_page_is_read_only():
    from client.app.content.agents import main

    definition_id = f"aio_agent_{'6' * 32}"
    summary = {
        "definition_id": definition_id,
        "kind": "agent",
        "name": "Researcher",
        "current_revision": 1,
        "enabled": True,
        "archived": False,
    }
    detail = {
        **summary,
        "description": None,
        "revision": {"spec": {"kind": "agent", "role": "Researcher", "instructions": "Use evidence."}},
    }
    page_state = AttrDict({"automation_selected_id": definition_id})
    streamlit = MagicMock()
    streamlit.button.return_value = False
    streamlit.columns.return_value = [MagicMock(), MagicMock()]
    streamlit.selectbox.side_effect = ["agent", definition_id]
    streamlit.tabs.side_effect = [make_mock_tabs(5), make_mock_tabs(2)]
    with (
        patch(f"{MODULE}.state", page_state),
        patch(f"{MODULE}.st", streamlit),
        patch(f"{MODULE}.is_admin", return_value=False),
        patch(f"{MODULE}._load_definitions", return_value=[summary]),
        patch(f"{MODULE}._load_catalog", return_value={}),
        patch(f"{MODULE}._load_detail", return_value=detail),
        patch(f"{MODULE}._render_editor") as editor,
        patch(f"{MODULE}._render_admin_actions") as actions,
        patch(f"{MODULE}._render_history"),
        patch(f"{MODULE}._render_job_submit"),
        patch(f"{MODULE}._render_job_history"),
        patch(f"{MODULE}._render_schedules"),
        patch(f"{MODULE}._render_notifications"),
        patch(f"{MODULE}.api_get", return_value={"items": [], "unread_count": 0}),
        patch(f"{MODULE}.locked_notice") as notice,
    ):
        main()

    editor.assert_not_called()
    actions.assert_not_called()
    notice.assert_called_once()
