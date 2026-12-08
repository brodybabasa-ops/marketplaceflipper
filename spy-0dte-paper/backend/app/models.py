"""Market and order records. Premiums are cents per share. Cash is cents."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Literal

SourceName = Literal["demo", "replay", "robinhood"]
LabelName = Literal["SYNTHETIC", "RECORDED", "LIVE"]
RightName = Literal["call", "put"]


@dataclass(frozen=True)
class LegQuote:
    instrument_id: str
    strike_ticks: int
    right: RightName
    bid_ticks: int
    ask_ticks: int
    bid_size: int | None
    ask_size: int | None
    source_time: datetime | None
    receipt_time: datetime
    expiration: date
    multiplier: int = 100

    @property
    def spread_id_part(self) -> str:
        return f"{self.right}:{self.strike_ticks}:{self.expiration.isoformat()}"


@dataclass(frozen=True)
class UnderlyingQuote:
    symbol: str
    bid_ticks: int
    ask_ticks: int
    bid_size: int | None
    ask_size: int | None
    source_time: datetime | None
    receipt_time: datetime


@dataclass(frozen=True)
class MarketSnapshot:
    underlying: UnderlyingQuote
    legs: tuple[LegQuote, ...]
    generation: int
    source: SourceName
    label: LabelName
    receipt_time: datetime

    def __post_init__(self) -> None:
        if self.generation < 1:
            raise ValueError("generation must be positive")
        if self.label == "LIVE" and self.source != "robinhood":
            raise ValueError("LIVE label is only valid for robinhood source")
        if self.source == "robinhood" and self.label != "LIVE":
            raise ValueError("robinhood source must be labeled LIVE")
        if self.source == "demo" and self.label != "SYNTHETIC":
            raise ValueError("demo source must be labeled SYNTHETIC")
        if self.source == "replay" and self.label not in ("SYNTHETIC", "RECORDED"):
            raise ValueError("replay source must be labeled SYNTHETIC or RECORDED")


@dataclass(frozen=True)
class SyntheticBBO:
    bid_ticks: int
    ask_ticks: int

    @property
    def width_ticks(self) -> int:
        return self.ask_ticks - self.bid_ticks

    @property
    def mid_times_two(self) -> int:
        return self.bid_ticks + self.ask_ticks


@dataclass(frozen=True)
class Decision:
    spread_id: str
    right: RightName
    long_strike_ticks: int
    short_strike_ticks: int
    width_dollars: int
    expiration: date
    accepted: bool
    reason: str
    limit_ticks: int | None
    synthetic: SyntheticBBO | None
    score: int | None
    probability_model: str = "NONE"
    long_instrument_id: str = ""
    short_instrument_id: str = ""
    details: dict = field(default_factory=dict)

    def as_dict(self) -> dict:
        syn = None
        if self.synthetic is not None:
            syn = {
                "bid_ticks": self.synthetic.bid_ticks,
                "ask_ticks": self.synthetic.ask_ticks,
                "width_ticks": self.synthetic.width_ticks,
            }
        return {
            "spread_id": self.spread_id,
            "right": self.right,
            "long_strike_ticks": self.long_strike_ticks,
            "short_strike_ticks": self.short_strike_ticks,
            "width_dollars": self.width_dollars,
            "expiration": self.expiration.isoformat(),
            "accepted": self.accepted,
            "reason": self.reason,
            "limit_ticks": self.limit_ticks,
            "synthetic": syn,
            "heuristic_score_uncalibrated": self.score,
            "probability_model": "NONE",
            "long_instrument_id": self.long_instrument_id,
            "short_instrument_id": self.short_instrument_id,
            "details": self.details,
        }
