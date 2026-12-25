"""Strict input and stored boundaries with explicit observation or inferred availability."""

import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from kwb.stations import cli_product_pattern, climate_bounds, get_station


def utc_timestamp(value: str | datetime) -> datetime:
    if isinstance(value, str):
        if (
            re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)", value)
            is None
        ):
            raise ValueError("Expected an ISO UTC timestamp with at most microsecond precision")
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError("Timestamp must be timezone-aware UTC")
    if value.utcoffset() != timedelta(0):
        raise ValueError("Timestamp must be timezone-aware UTC")
    return value.astimezone(UTC)


def fixed_point(value: str) -> str:
    # Preserve the lexeme. Decimal validates it; it never becomes a binary float.
    if not isinstance(value, str) or re.fullmatch(r"\d+(?:\.\d+)?", value) is None:
        raise ValueError("Expected a nonnegative fixed-point string")
    if not Decimal(value).is_finite():
        raise ValueError("Expected a finite fixed-point string")
    return value


def price(value: str) -> str:
    value = fixed_point(value)
    if Decimal(value) > 1:
        raise ValueError("Binary price must be between zero and one dollar")
    return value


def quote_fixed_point(value: str) -> str:
    """Recognize fixed-point notation without interpreting terminal quote values."""
    if not isinstance(value, str) or re.fullmatch(r"-?[0-9]+(?:\.[0-9]+)?", value) is None:
        raise ValueError("Expected a fixed-point string")
    return value


UTCTimestamp = Annotated[datetime, BeforeValidator(utc_timestamp)]
FixedPoint = Annotated[str, BeforeValidator(fixed_point)]
Price = Annotated[str, BeforeValidator(price)]
QuoteValue = Annotated[str, BeforeValidator(quote_fixed_point)]
Nonempty = Annotated[str, Field(min_length=1)]
Int32 = Annotated[int, Field(ge=-(2**31), le=2**31 - 1)]


class Boundary(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class Envelope(Boundary):
    request_url: Nonempty
    request_params: dict[str, str | int | list[str]]
    http_status: Annotated[int, Field(ge=100, le=599)]
    requested_at: UTCTimestamp
    received_at: UTCTimestamp
    body: str
    body_encoding: Literal["base64"] | None = None


class PriceRange(Boundary):
    start: Price
    end: Price
    step: FixedPoint


class MarketInput(Boundary):
    """Observed v2 market fields, including explicitly supported optional metadata.

    Optional provider fields stay optional; required prices and counts never get
    fabricated defaults. Unknown fields require a conscious schema update.
    """

    ticker: Nonempty
    event_ticker: Nonempty
    market_type: Literal["binary"]
    title: str
    subtitle: str | None = None
    yes_sub_title: str
    no_sub_title: str
    created_time: UTCTimestamp
    updated_time: UTCTimestamp
    open_time: UTCTimestamp
    close_time: UTCTimestamp
    expected_expiration_time: UTCTimestamp | None = None
    expiration_time: UTCTimestamp | None = None
    latest_expiration_time: UTCTimestamp
    occurrence_datetime: UTCTimestamp | None = None
    settlement_timer_seconds: int
    status: Literal[
        "initialized",
        "inactive",
        "active",
        "closed",
        "determined",
        "disputed",
        "amended",
        "finalized",
        "paused",
    ]
    yes_bid_dollars: Price
    yes_ask_dollars: Price
    no_bid_dollars: Price
    no_ask_dollars: Price
    last_price_dollars: Price
    previous_yes_bid_dollars: Price
    previous_yes_ask_dollars: Price
    previous_price_dollars: Price
    notional_value_dollars: FixedPoint
    volume_fp: FixedPoint
    volume_24h_fp: FixedPoint
    open_interest_fp: FixedPoint
    yes_bid_size_fp: FixedPoint | None = None
    yes_ask_size_fp: FixedPoint | None = None
    liquidity_dollars: FixedPoint | None = None
    result: Literal["", "yes", "no", "scalar"]
    expiration_value: str
    can_close_early: bool
    early_close_condition: str | None = None
    rules_primary: Nonempty
    rules_secondary: str
    strike_type: Literal["less", "greater", "between"] | None = None
    floor_strike: Int32 | None = None
    cap_strike: Int32 | None = None
    functional_strike: str | None = None
    custom_strike: dict[str, Any] | None = None
    price_level_structure: str
    price_ranges: list[PriceRange]
    settlement_bounds_type: str | None = None
    settlement_value_dollars: Price | None = None
    settlement_floor_dollars: Price | None = None
    settlement_ts: UTCTimestamp | None = None
    fee_waiver_expiration_time: UTCTimestamp | None = None
    fractional_trading_enabled: bool | None = None
    exchange_index: int | None = None
    primary_participant_key: str | None = None
    is_provisional: bool | None = None
    mve_collection_ticker: str | None = None
    mve_selected_legs: list[dict[str, Any]] | None = None


class MarketsInput(Boundary):
    cursor: str
    markets: list[MarketInput]


class BookInput(Boundary):
    yes_dollars: list[tuple[Price, FixedPoint]]
    no_dollars: list[tuple[Price, FixedPoint]]

    @field_validator("yes_dollars", "no_dollars", mode="before")
    @classmethod
    def accept_json_pairs(cls, value):
        if not isinstance(value, list) or any(not isinstance(pair, list) for pair in value):
            raise ValueError("Expected an array of price/quantity arrays")
        return [tuple(pair) for pair in value]


class BatchBookInput(Boundary):
    ticker: Nonempty
    orderbook_fp: BookInput


class BooksInput(Boundary):
    orderbooks: list[BatchBookInput]


class SingleBookInput(Boundary):
    orderbook_fp: BookInput


class Provenance(Boundary):
    source_id: Nonempty
    source_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    requested_at: UTCTimestamp
    available_at: UTCTimestamp
    available_date: date


class MarketDetails(Provenance):
    ticker: Nonempty
    event_ticker: Nonempty
    series_ticker: Nonempty
    target_date: date
    market_type: Literal["binary"]
    status: str
    strike_type: Literal["less", "greater", "between"] | None
    floor_strike: Int32 | None
    cap_strike: Int32 | None
    lower_bound_f: Int32 | None
    upper_bound_f: Int32 | None
    lower_inclusive: bool
    upper_inclusive: bool
    bounds_source: Literal["structured", "rules"]
    rules_primary: str
    rules_secondary: str
    created_time: UTCTimestamp
    updated_time: UTCTimestamp
    open_time: UTCTimestamp
    close_time: UTCTimestamp


class MarketSnapshot(MarketDetails):
    yes_bid_dollars: Price
    yes_ask_dollars: Price
    no_bid_dollars: Price
    no_ask_dollars: Price
    last_price_dollars: Price
    previous_yes_bid_dollars: Price
    previous_yes_ask_dollars: Price
    previous_price_dollars: Price
    notional_value_dollars: FixedPoint
    volume_fp: FixedPoint
    volume_24h_fp: FixedPoint
    open_interest_fp: FixedPoint
    yes_bid_size_fp: FixedPoint | None
    yes_ask_size_fp: FixedPoint | None
    liquidity_dollars: FixedPoint | None
    price_level_structure: str
    price_ranges: list[PriceRange]


class SettlementInput(MarketInput):
    """Labels remain strict; terminal quotes are recognized but are never stored."""

    status: Literal["finalized"]
    settlement_ts: UTCTimestamp
    settlement_value_dollars: Price
    yes_bid_dollars: QuoteValue
    yes_ask_dollars: QuoteValue
    no_bid_dollars: QuoteValue
    no_ask_dollars: QuoteValue
    last_price_dollars: QuoteValue
    previous_yes_bid_dollars: QuoteValue
    previous_yes_ask_dollars: QuoteValue
    previous_price_dollars: QuoteValue
    notional_value_dollars: QuoteValue
    volume_fp: QuoteValue
    volume_24h_fp: QuoteValue
    open_interest_fp: QuoteValue
    yes_bid_size_fp: QuoteValue | None = None
    yes_ask_size_fp: QuoteValue | None = None
    liquidity_dollars: QuoteValue | None = None


class Settlement(MarketDetails):
    status: Literal["finalized"]
    price_level_structure: str
    price_ranges: list[PriceRange]
    result: Literal["yes", "no", "scalar"]
    expiration_value: str
    settlement_ts: UTCTimestamp
    settlement_value_dollars: Price
    settlement_floor_dollars: Price | None
    settlement_bounds_type: str | None
    label_status: Literal["labeled", "exception"]
    label: Literal["yes", "no"] | None

    @model_validator(mode="after")
    def labels_follow_exception_status(self):
        if self.label_status == "exception":
            if self.label is not None:
                raise ValueError("An excepted event must carry no label")
        elif self.result not in {"yes", "no"} or self.label != self.result:
            raise ValueError("A labeled settlement must label its binary result")
        return self


class OrderBookHeader(Provenance):
    ticker: Nonempty
    yes_level_count: Annotated[int, Field(ge=0)]
    no_level_count: Annotated[int, Field(ge=0)]


class OrderBookLevel(Provenance):
    ticker: Nonempty
    side: Literal["yes", "no"]
    level_index: Annotated[int, Field(ge=0)]
    price_dollars: Price
    quantity_fp: FixedPoint


class OrderBookSnapshot(Boundary):
    header: OrderBookHeader
    levels: list[OrderBookLevel]


class NWSForecast(Boundary):
    """Archived KNYC MaxT with explicit filename-based inferred availability."""

    station: Nonempty
    key: Nonempty
    target_date: date
    filename_time: UTCTimestamp
    available_at: UTCTimestamp
    lag_seconds: Annotated[int, Field(ge=0)]
    lag_report: Nonempty
    lag_report_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    period_start: UTCTimestamp
    period_end: UTCTimestamp
    kelvin: Annotated[float, Field(gt=150, lt=350, allow_inf_nan=False)]
    fahrenheit: Annotated[float, Field(allow_inf_nan=False)]
    native_fahrenheit: Int32
    packing_quantum_k: Annotated[float, Field(gt=0, allow_inf_nan=False)]
    cell_row: Annotated[int, Field(ge=0)]
    cell_column: Annotated[int, Field(ge=0)]
    cell_centre_latitude: Annotated[float, Field(ge=-90, le=90, allow_inf_nan=False)]
    cell_centre_longitude: Annotated[float, Field(ge=-180, le=180, allow_inf_nan=False)]
    object_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def validate_forecast(self):
        from kwb.parse.ndfd import ObjectInfo, native_fahrenheit

        get_station(self.station)
        if self.filename_time != ObjectInfo(self.key, 1, "validation").filename_time:
            raise ValueError("Filename timestamp differs from key")
        if self.lag_seconds % 300 or self.available_at != self.filename_time + timedelta(
            seconds=self.lag_seconds
        ):
            raise ValueError("Availability must equal filename_time plus recorded L")
        if self.period_end - self.period_start != timedelta(hours=12):
            raise ValueError("MaxT period must be twelve hours")
        begin, day_end = climate_bounds(self.station, self.target_date)
        if not begin <= self.period_start < self.period_end <= day_end:
            raise ValueError("Period is not contained in its station standard-time climate day")
        if self.fahrenheit != (self.kelvin - 273.15) * 1.8 + 32:
            raise ValueError("Fahrenheit differs from Kelvin conversion")
        if self.native_fahrenheit != native_fahrenheit(self.kelvin, self.packing_quantum_k):
            raise ValueError("Native Fahrenheit differs from packing reconstruction")
        return self


class ClimateDayInput(Boundary):
    """CLI label fields and explicitly recognized unconsumed weather metadata."""

    station: Literal["KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KNYC", "KPHL"]
    valid: str
    product: Annotated[
        str, Field(pattern=r"^[0-9]{12}-K[A-Z]{3}-CDUS[0-9]{2}-CLI[A-Z]{3}(?:-(?:AA|CC|RR)[A-X])?$")
    ]
    high: int | Literal["M"]
    state: Any
    wfo: Any
    link: Any
    name: Any
    high_record: Any
    high_record_years: Any
    high_normal: Any
    high_depart: Any
    high_time: Any
    low: Any
    low_record: Any
    low_record_years: Any
    low_normal: Any
    low_depart: Any
    low_time: Any
    precip: Any
    precip_normal: Any
    precip_month: Any
    precip_month_normal: Any
    precip_jan1: Any
    precip_jan1_normal: Any
    precip_jun1: Any
    precip_jun1_normal: Any
    precip_jul1: Any
    precip_dec1: Any
    precip_dec1_normal: Any
    precip_record: Any
    precip_record_years: Any
    snow: Any
    snowdepth: Any
    snow_normal: Any
    snow_month: Any
    snow_jun1: Any
    snow_jul1: Any
    snow_dec1: Any
    snow_record: Any
    snow_record_years: Any
    snow_jul1_normal: Any
    snow_jul1_depart: Any
    snow_dec1_normal: Any
    snow_month_normal: Any
    average_sky_cover: Any
    resultant_wind_speed: Any
    resultant_wind_direction: Any
    highest_wind_speed: Any
    highest_wind_direction: Any
    highest_gust_speed: Any
    highest_gust_direction: Any
    average_wind_speed: Any

    @model_validator(mode="after")
    def product_belongs_to_the_station(self):
        if re.fullmatch(cli_product_pattern(self.station), self.product) is None:
            raise ValueError("CLI product does not belong to requested station")
        return self


class ClimateResponseInput(Boundary):
    generated_at: UTCTimestamp
    results: list[ClimateDayInput]


class ClimateHigh(Boundary):
    """A CLI issuance with inferred availability and separate observed receipt."""

    station: Literal["KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KNYC", "KPHL"]
    target_date: date
    product_id: Nonempty
    issued_at: UTCTimestamp
    received_at: UTCTimestamp
    available_at: UTCTimestamp
    availability_basis: Literal["product_issue_plus_24h"]
    high_f: int | None
    is_final: bool
    source_id: Nonempty
    source_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
    requested_at: UTCTimestamp

    @model_validator(mode="after")
    def validate_climate_high(self):
        if re.fullmatch(cli_product_pattern(self.station), self.product_id) is None:
            raise ValueError("Unexpected station CLI product id")
        issued = datetime.strptime(self.product_id[:12], "%Y%m%d%H%M").replace(tzinfo=UTC)
        if issued != self.issued_at or self.available_at != issued + timedelta(hours=24):
            raise ValueError("Climate availability must equal product issue plus 24 hours")
        _start, end = climate_bounds(self.station, self.target_date)
        if self.is_final != (issued >= end):
            raise ValueError("Climate finality differs from climate day end")
        return self

    @property
    def label(self) -> int | None:
        return self.high_f if self.is_final else None


def climate_product_order(row: ClimateHigh) -> tuple:
    """A BBB revision outranks the base heading, then progresses A through X."""
    parts = row.product_id.split("-")
    letter = parts[4][-1] if len(parts) == 5 else ""
    return row.issued_at, letter, row.received_at, row.source_id


def validate_climate_revision_types(rows: list[ClimateHigh]) -> None:
    types = {}
    for row in rows:
        parts = row.product_id.split("-")
        if len(parts) == 5:
            key = row.station, row.target_date, row.issued_at
            kind = parts[4][:2]
            if key in types and types[key] != kind:
                raise ValueError("Different BBB suffix types at the same issue time")
            types[key] = kind


class Observation(Boundary):
    """One METAR with inferred availability; no source records when it arrived.

    is_original is false when the archive no longer shows what was first transmitted:
    a correction (COR) that replaced the first report under the same valid time, two
    messages merged into one, or text the archive filled in later (IEM_GHCNH). When
    that text became public is unknown, so point-in-time accessors never return it.
    """

    station: Literal["KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KNYC", "KPHL"]
    valid_at: UTCTimestamp
    available_at: UTCTimestamp
    availability_basis: Literal["metar_valid_plus_30m"]
    is_original: bool
    temperature_tenths_c: Annotated[int, Field(ge=-600, le=600)] | None
    metar: Nonempty
    requested_at: UTCTimestamp
    received_at: UTCTimestamp
    source_id: Nonempty
    source_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def availability_is_the_valid_time_plus_thirty_minutes(self):
        if self.available_at != self.valid_at + timedelta(minutes=30):
            raise ValueError("METAR availability must equal valid time plus 30 minutes")
        return self


class NBHForecast(Boundary):
    """NBM hourly temperatures and their printed spread for the 25 hours after a cycle.

    This is not an NBMTextForecast: an hourly card has no daily-high column, so the
    high period that class requires would be invented.
    """

    station: Literal["KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KNYC", "KPHL"]
    key: Nonempty
    cycle_at: UTCTimestamp
    etag: Nonempty
    last_modified: UTCTimestamp
    available_at: UTCTimestamp
    availability_basis: Literal["s3_last_modified_plus_5m"]
    temperature_f: Annotated[tuple[int, ...], Field(min_length=25, max_length=25)]
    spread_f: Annotated[
        tuple[Annotated[int, Field(ge=0)], ...], Field(min_length=25, max_length=25)
    ]
    requested_at: UTCTimestamp
    received_at: UTCTimestamp
    source_id: Nonempty
    card_sha256: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]

    @model_validator(mode="after")
    def identity_and_availability_are_consistent(self):
        if self.key != nbh_key(self.cycle_at):
            raise ValueError("NBH object key disagrees with its cycle")
        if self.available_at != self.last_modified + timedelta(minutes=5):
            raise ValueError("NBH availability must equal S3 LastModified plus five minutes")
        if self.last_modified <= self.cycle_at:
            raise ValueError("NBH object predates its own cycle")
        return self

    def hours(self) -> tuple[tuple[datetime, int, int], ...]:
        """(valid time, temperature, spread) for each hour after the cycle."""
        return tuple(
            (self.cycle_at + timedelta(hours=lead), t, s)
            for lead, (t, s) in enumerate(
                zip(self.temperature_f, self.spread_f, strict=True), start=1
            )
        )


def nbh_key(cycle: datetime) -> str:
    if cycle.minute or cycle.second or cycle.microsecond:
        raise ValueError("NBH cycles start on the hour")
    return cycle.strftime("blend.%Y%m%d/%H/text/blend_nbhtx.t%Hz")


class Bracket(Boundary):
    """Inclusive integer bounds, with None representing an unbounded tail."""

    ticker: Nonempty
    lower: int | None
    upper: int | None

    @model_validator(mode="after")
    def ordered_bounds(self):
        if self.lower is not None and self.upper is not None and self.lower > self.upper:
            raise ValueError("Bracket bounds are reversed")
        return self


class HistoricalQuoteOHLCInput(Boundary):
    open: Price
    low: Price
    high: Price
    close: Price


class HistoricalTradeOHLCInput(Boundary):
    open: Price | None
    low: Price | None
    high: Price | None
    close: Price | None
    mean: Price | None
    previous: Price | None


class LiveQuoteOHLCInput(Boundary):
    open_dollars: Price
    low_dollars: Price
    high_dollars: Price
    close_dollars: Price


class LiveTradeOHLCInput(Boundary):
    open_dollars: Price | None = None
    low_dollars: Price | None = None
    high_dollars: Price | None = None
    close_dollars: Price | None = None
    mean_dollars: Price | None = None
    previous_dollars: Price | None = None
    min_dollars: Price | None = None
    max_dollars: Price | None = None


class HistoricalCandleInput(Boundary):
    end_period_ts: int
    yes_bid: HistoricalQuoteOHLCInput
    yes_ask: HistoricalQuoteOHLCInput
    price: HistoricalTradeOHLCInput
    volume: FixedPoint
    open_interest: FixedPoint


class LiveCandleInput(Boundary):
    end_period_ts: int
    yes_bid: LiveQuoteOHLCInput
    yes_ask: LiveQuoteOHLCInput
    price: LiveTradeOHLCInput
    volume_fp: FixedPoint
    open_interest_fp: FixedPoint


class HistoricalCandleResponseInput(Boundary):
    ticker: Nonempty
    candlesticks: list[HistoricalCandleInput]


class LiveCandleResponseInput(Boundary):
    ticker: Nonempty
    candlesticks: list[LiveCandleInput]


class EventCandleResponseInput(Boundary):
    market_tickers: list[Nonempty]
    market_candlesticks: list[list[LiveCandleInput]]
    adjusted_end_ts: int


class MarketCandle(Boundary):
    ticker: Nonempty
    series_ticker: Nonempty
    event_ticker: Nonempty
    target_date: date
    end_period_at: UTCTimestamp
    period_interval: Literal[1]
    yes_bid_dollars: Price
    yes_ask_dollars: Price
    available_at: UTCTimestamp
    availability_basis: Literal["period_end_plus_60s"]
    requested_at: UTCTimestamp
    received_at: UTCTimestamp
    source_id: Nonempty
    source_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
    tier: Literal["historical", "live"]

    @model_validator(mode="after")
    def candle_availability_is_inferred_from_period_end(self):
        if self.available_at != self.end_period_at + timedelta(seconds=60):
            raise ValueError("Candle availability must equal period end plus sixty seconds")
        if self.end_period_at.second or self.end_period_at.microsecond:
            raise ValueError("Candle period must end on a minute boundary")
        if self.requested_at > self.received_at:
            raise ValueError("Candle receipt precedes request")
        if self.event_ticker != self.ticker.rsplit("-", 1)[0]:
            raise ValueError("Candle event identity mismatch")
        return self


class NBMTextObject(Boundary):
    """One immutable view of a public NBM text object."""

    bucket: Literal["noaa-nbm-grib2-pds"]
    key: Nonempty
    product: Literal["NBP", "NBS"]
    cycle_at: UTCTimestamp
    etag: Nonempty
    object_size: Annotated[int, Field(gt=0)]
    last_modified: UTCTimestamp

    @model_validator(mode="after")
    def key_matches_product_and_cycle(self):
        expected = self.cycle_at.strftime("blend.%Y%m%d/%H/text/blend_")
        expected += self.product.lower() + self.cycle_at.strftime("tx.t%Hz")
        if self.key != expected or self.cycle_at.minute or self.cycle_at.second:
            raise ValueError("NBM object key disagrees with product or cycle")
        return self


class NBMTextRaw(Boundary):
    object: NBMTextObject
    requested_at: UTCTimestamp | None
    received_at: UTCTimestamp | None
    http_status: int
    headers: dict[str, str]
    range_start: Annotated[int, Field(ge=0)]
    range_end: Annotated[int, Field(ge=0)]
    body_base64: str
    source_sha256: str
    original_client_receipt_missing: bool = False
    archive_source: str | None = None
    archive_source_sha256: str | None = None

    @model_validator(mode="after")
    def missing_receipts_are_explicit_only_for_retained_survey_archives(self):
        missing = self.requested_at is None or self.received_at is None
        if missing != self.original_client_receipt_missing:
            raise ValueError("Missing original client receipt must be explicit")
        if missing and (
            self.requested_at is not None
            or self.received_at is not None
            or not self.archive_source
            or not self.archive_source_sha256
        ):
            raise ValueError("Survey source identity is required for unrecorded client times")
        return self


class NBMTextForecast(NBMTextObject):
    station: Literal["KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KNYC", "KPHL"]
    target_date: date
    header_version: str | None
    header_version_missing: bool
    original_header_base64: Nonempty
    requested_at: UTCTimestamp | None
    received_at: UTCTimestamp | None
    available_at: UTCTimestamp
    availability_basis: Literal["s3_last_modified_plus_5m"]
    source_id: Nonempty
    source_sha256: Nonempty
    card_start: Annotated[int, Field(ge=0)]
    card_end: Annotated[int, Field(ge=0)]
    card_sha256: Nonempty
    high_valid_at: UTCTimestamp
    period_start: UTCTimestamp
    period_end: UTCTimestamp

    @model_validator(mode="after")
    def availability_and_high_period_are_explicit(self):
        missing = self.requested_at is None or self.received_at is None
        if missing != self.source_id.startswith("survey-archive-receipt-missing:"):
            raise ValueError(
                "Only explicitly identified survey archives may lack client receipt metadata"
            )
        if missing and (self.requested_at is not None or self.received_at is not None):
            raise ValueError("Both unrecorded survey client timestamps must be null")
        if self.header_version_missing != (self.header_version is None):
            raise ValueError("Missing-version flag disagrees with printed version")
        if (
            self.header_version is not None
            and re.fullmatch(r"[0-9]+\.[0-9]+", self.header_version) is None
        ):
            raise ValueError("Malformed printed header version")
        begin = datetime.combine(self.target_date, datetime.min.time(), UTC)
        if self.available_at != self.last_modified + timedelta(minutes=5):
            raise ValueError("NBM availability must equal S3 LastModified plus five minutes")
        if (self.high_valid_at, self.period_start, self.period_end) != (
            begin + timedelta(days=1),
            begin + timedelta(hours=12),
            begin + timedelta(hours=30),
        ):
            raise ValueError("NBM high must be the next-day 00Z column for the 18-hour maximum")
        if not 0 <= self.card_start <= self.card_end < self.object_size:
            raise ValueError("Card range is outside object")
        return self


class NBPForecast(NBMTextForecast):
    product: Literal["NBP"]
    txnmn: Int32
    txnsd: Annotated[int, Field(ge=0)]
    txnp1: Int32
    txnp2: Int32
    txnp5: Int32
    txnp7: Int32
    txnp9: Int32


class NBSForecast(NBMTextForecast):
    product: Literal["NBS"]
    txn: Int32
    xnd: Annotated[int, Field(ge=0)]
    tmp_06: Int32
    tmp_09: Int32
    tmp_12: Int32
    tmp_06_valid_at: UTCTimestamp
    tmp_09_valid_at: UTCTimestamp
    tmp_12_valid_at: UTCTimestamp

    @model_validator(mode="after")
    def overnight_temperatures_have_the_required_valid_times(self):
        begin = datetime.combine(self.target_date, datetime.min.time(), UTC)
        for hour in (6, 9, 12):
            if getattr(self, f"tmp_{hour:02}_valid_at") != begin + timedelta(hours=hour):
                raise ValueError("Overnight temperature has the wrong valid time")
        return self


class LiveHistoryBatch(Boundary):
    """Immutable selected inputs and all captured label revisions; no imputation."""

    forecasts: tuple[NWSForecast, ...] = ()
    nbp: tuple[NBPForecast, ...] = ()
    nbs: tuple[NBSForecast, ...] = ()
    climate: tuple[ClimateHigh, ...] = ()


class LiveStationForecast(Boundary):
    station: Literal["KAUS", "KMDW", "KDEN", "KLAX", "KMIA", "KNYC", "KPHL"]
    baseline2: dict[str, Any] | None
    neural: dict[str, Any] | None
    features: tuple[float, ...] | None
    eligible: tuple[bool, ...] | None
    reasons: tuple[str, ...]
    inputs: dict[str, Any]


class LiveForecast(Boundary):
    day: date
    as_of: UTCTimestamp
    run_at: UTCTimestamp
    mode: Literal["candidate", "replay"]
    code_commit: Nonempty
    recipe_hashes: dict[str, str]
    stations: tuple[LiveStationForecast, ...]

    @model_validator(mode="after")
    def forecast_has_the_fixed_cutoff_and_unique_stations(self):
        cutoff = datetime.combine(self.day, datetime.min.time(), UTC) - timedelta(hours=6)
        if self.as_of != cutoff or len({s.station for s in self.stations}) != len(self.stations):
            raise ValueError("Invalid live cutoff or duplicate station")
        return self


class LivePublication(Boundary):
    day: date
    forecast_commit: Nonempty
    activity_id: int
    pushed_at: UTCTimestamp
    ref: Literal["refs/heads/forecast-log", "refs/heads/forecast-log-rehearsal"]
    status: Literal["live", "missed", "replay"]
