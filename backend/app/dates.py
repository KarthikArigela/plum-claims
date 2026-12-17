from datetime import date, datetime
from typing import Annotated

from pydantic import BeforeValidator, PlainSerializer

DATE_FORMAT = "%d-%m-%Y"


def parse_date(value: object) -> date:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value, DATE_FORMAT).date()
        except ValueError as exc:
            message = f"Expected a date in DD-MM-YYYY format: {value}"
            raise ValueError(message) from exc
    message = f"Unsupported date value: {value!r}"
    raise ValueError(message)


def format_date(value: date) -> str:
    return value.strftime(DATE_FORMAT)


AppDate = Annotated[
    date,
    BeforeValidator(parse_date),
    PlainSerializer(format_date, return_type=str, when_used="json"),
]
