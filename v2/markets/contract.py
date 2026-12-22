"""The markets.json contract. agent/assets/markets-contract.mjs mirrors it for the page."""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

SCHEMA_VERSION = 1
SYMBOL_IDS = ("i95-nb", "i95-sb", "i66-eb", "i66-wb")
UNIT_PER_MILE = "usd_per_mile"
UNIT_LONGEST_TRIP = "usd_longest_trip"
Money = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Instant = Annotated[str, Field(pattern=r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")]
LocalTime = Annotated[str, Field(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Candle(Strict):
    time: int
    open: Money
    high: Money
    low: Money
    close: Money
    average: Money | None
    usual: Money | None

    @model_validator(mode="after")
    def ordered(self) -> Candle:
        if (
            not self.low
            <= min(self.open, self.close)
            <= max(self.open, self.close)
            <= self.high
        ):
            raise ValueError("candle prices must satisfy low <= open, close <= high")
        return self


class Candles(Strict):
    m30: list[Candle]
    h1: list[Candle]
    d1: list[Candle]

    @model_validator(mode="after")
    def ascending(self) -> Candles:
        for series in (self.m30, self.h1, self.d1):
            times = [candle.time for candle in series]
            if times != sorted(set(times)):
                raise ValueError("candles must be unique and in ascending time order")
        return self


class TolledHours(Strict):
    days: Literal["weekdays"]
    start: LocalTime
    end: LocalTime


class LastPrice(Strict):
    time: int
    value: Money


class Stretch(Strict):
    from_zone: str = Field(alias="from")
    to_zone: str = Field(alias="to")
    price: Money


class Symbol(Strict):
    id: Literal["i95-nb", "i95-sb", "i66-eb", "i66-wb"]
    code: str
    name: str
    corridor: Literal["i95", "i66"]
    priced_now: bool
    tolled_hours: TolledHours | None
    last: LastPrice | None
    usual_now: Money | None
    candles: Candles
    heatmap: list[list[Money | None]]
    stretches: list[Stretch]

    @model_validator(mode="after")
    def shaped(self) -> Symbol:
        if len(self.heatmap) != 7 or any(len(row) != 24 for row in self.heatmap):
            raise ValueError("heatmap must be 7 weekdays (Monday first) by 24 hours")
        if self.priced_now and self.last is None:
            raise ValueError("a symbol priced now needs a last price")
        return self


class Mover(Strict):
    symbol: Literal["i95-nb", "i95-sb", "i66-eb", "i66-wb"]
    from_zone: str = Field(alias="from")
    to_zone: str = Field(alias="to")
    price: Money
    usual: Money | None
    distance_miles: Money | None


class Pipeline(Strict):
    last_poll_at: Instant | None
    polls_received_today: Annotated[int, Field(ge=0)]
    polls_expected_today: Annotated[int, Field(ge=0)]
    ingest_delay_seconds: Money | None
    history_days: Annotated[int, Field(ge=0)]


class Snapshot(Strict):
    schema_version: Literal[1]
    generated_at: Instant
    simulated: bool
    unit: Literal["usd_per_mile", "usd_longest_trip"]
    symbols: list[Symbol]
    movers: list[Mover]
    pipeline: Pipeline

    @model_validator(mode="after")
    def complete(self) -> Snapshot:
        if tuple(symbol.id for symbol in self.symbols) != SYMBOL_IDS:
            raise ValueError(f"symbols must be exactly {SYMBOL_IDS} in that order")
        return self


class SnapshotContractError(ValueError):
    pass


def validate(document: object) -> dict[str, object]:
    """Return the document as plain JSON data, or refuse it."""
    try:
        snapshot = Snapshot.model_validate(document)
    except ValidationError as error:
        raise SnapshotContractError(str(error)) from error
    return snapshot.model_dump(mode="json", by_alias=True)
