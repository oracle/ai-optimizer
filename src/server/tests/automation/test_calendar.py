"""Cron translation rules used by Oracle Scheduler."""

import pytest

from server.app.automation.calendar import parse_cron


@pytest.mark.unit
def test_cron_fields_and_day_union():
    calendar = parse_cron("*/15 1-3 1,15 * 1,7")
    assert len(calendar.expressions) == 2
    assert "BYMINUTE=0,15,30,45" in calendar.expressions[0]
    assert "BYHOUR=1,2,3" in calendar.expressions[0]
    assert "BYMONTHDAY=1,15" in calendar.expressions[0]
    assert "BYDAY=SUN,MON" in calendar.expressions[1]


@pytest.mark.unit
@pytest.mark.parametrize("expression", ["* * * *", "60 * * * *", "*/0 * * * *", "* * * * MON", "1-0 * * * *"])
def test_rejects_invalid_cron(expression):
    with pytest.raises(ValueError):
        parse_cron(expression)
