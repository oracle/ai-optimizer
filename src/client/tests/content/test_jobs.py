"""Jobs page exposes the job workflow separately from definition authoring."""

from unittest.mock import MagicMock, patch

from client.app.content import jobs


def test_jobs_page_renders_workflow_tabs():
    ui = MagicMock()
    tabs = [MagicMock() for _ in range(4)]
    ui.tabs.return_value = tabs
    with (
        patch.object(jobs, "st", ui),
        patch.object(jobs, "api_get", return_value={"items": [], "unread_count": 2}),
        patch.object(jobs, "_render_job_submit") as submit,
        patch.object(jobs, "_render_schedules") as schedules,
        patch.object(jobs, "_render_job_history") as history,
        patch.object(jobs, "_render_notifications") as inbox,
    ):
        jobs.main()
    ui.tabs.assert_called_once_with(["Submit", "Schedules", "History", "Notifications (2)"])
    submit.assert_called_once()
    schedules.assert_called_once()
    history.assert_called_once()
    inbox.assert_called_once()
