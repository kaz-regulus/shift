from __future__ import annotations

import pytest
from pydantic import ValidationError

from shift_planner.domain import RequestType
from shift_planner.schemas import PartNthWeekdayDefaultItem, PartWeeklyDefaultItem


@pytest.mark.parametrize(
    ("model", "payload", "expected_message"),
    [
        (
            PartWeeklyDefaultItem,
            {"weekday": 0, "request_type": RequestType.SHIFT},
            "通常曜日既定の勤務希望には勤務区分が必要です",
        ),
        (
            PartNthWeekdayDefaultItem,
            {"nth": 1, "weekday": 0, "request_type": RequestType.SHIFT},
            "第n曜日既定の勤務希望には勤務区分が必要です",
        ),
    ],
)
def test_part_default_validation_errors_are_readable(
    model, payload: dict[str, object], expected_message: str
) -> None:
    with pytest.raises(ValidationError) as captured:
        model.model_validate(payload)

    assert expected_message in str(captured.value)
