"""Submit, schedule, and inspect durable automation jobs."""

import httpx
import streamlit as st

from client.app.content.agents import _render_job_history, _render_job_submit, _render_notifications, _render_schedules
from client.app.core.api import api_get


def main() -> None:
    st.title("Jobs")
    try:
        notifications = api_get("automation/notifications")
    except httpx.HTTPError:
        notifications = {"items": [], "unread_count": 0}
    count = notifications.get("unread_count", 0)
    label = f"Notifications ({count})" if count else "Notifications"
    submit, schedules, history, inbox = st.tabs(["Submit", "Schedules", "History", label])
    with submit:
        _render_job_submit()
    with schedules:
        _render_schedules()
    with history:
        _render_job_history()
    with inbox:
        _render_notifications(notifications)


if __name__ == "__main__":
    main()
