"""Cash is integer cents of a dollar. Option premiums are integer cents per share."""

from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

CONTRACT_MULTIPLIER = 100
DISCLAIMER = (
    "Simulated paper only. Not a profitability claim. "
    "A leg synthetic BBO is not a verified combo quote."
)


class PriceFormatError(ValueError):
    pass


def require_int(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise PriceFormatError(f"{name} must be an int")
    return value


def parse_exact_cent_ticks(value: object) -> int:
    """Parse an option premium to cents. Reject floats and off-tick prices."""
    if isinstance(value, float) or isinstance(value, bool):
        raise PriceFormatError("float prices are rejected")
    if isinstance(value, int):
        raise PriceFormatError("use a decimal string for prices")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PriceFormatError("malformed price") from exc
    if dec != dec.quantize(Decimal("0.01")):
        raise PriceFormatError("option price is not on a one-cent tick")
    return int(dec * 100)


def parse_equity_cents(value: object) -> int:
    """Parse an equity price to cents. Sub-penny values round half up.

    The strike window is five dollars, so a half-cent on SPY does not change
    which strikes qualify. Option premiums never use this helper.
    """
    if isinstance(value, float) or isinstance(value, bool):
        raise PriceFormatError("float prices are rejected")
    if isinstance(value, int):
        raise PriceFormatError("use a decimal string for prices")
    try:
        dec = Decimal(str(value))
    except (InvalidOperation, ValueError) as exc:
        raise PriceFormatError("malformed price") from exc
    quantized = dec.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return int(quantized * 100)


def premium_to_cash_cents(premium_ticks: int, qty: int) -> int:
    require_int(premium_ticks, "premium")
    require_int(qty, "qty")
    return premium_ticks * CONTRACT_MULTIPLIER * qty


def net_pnl_cash_cents(
    entry_debit_ticks: int,
    exit_credit_ticks: int,
    qty: int,
    fees_cash_cents: int,
) -> int:
    """(exit_credit - entry_debit) * 100 * qty - fees, in cash cents."""
    require_int(entry_debit_ticks, "entry")
    require_int(exit_credit_ticks, "exit")
    require_int(qty, "qty")
    require_int(fees_cash_cents, "fees")
    gross = (exit_credit_ticks - entry_debit_ticks) * CONTRACT_MULTIPLIER * qty
    return gross - fees_cash_cents


def max_loss_cash_cents(debit_ticks: int, qty: int, fees_cash_cents: int) -> int:
    return premium_to_cash_cents(debit_ticks, qty) + fees_cash_cents


def cash_cents_to_str(cents: int) -> str:
    require_int(cents, "cents")
    sign = "-" if cents < 0 else ""
    absolute = abs(cents)
    return f"{sign}{absolute // 100}.{absolute % 100:02d}"
