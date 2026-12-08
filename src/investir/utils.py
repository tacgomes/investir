import logging
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import date, timedelta
from decimal import Decimal
from typing import Final

from moneyed import GBP, Money

from investir.config import config
from investir.typing import TaxYear

logger = logging.getLogger(__name__)

MONTHS: Final = (
    "January",
    "February",
    "March",
    "April",
    "May",
    "June",
    "July",
    "August",
    "September",
    "October",
    "November",
    "December",
)


def _ordinal(n: int) -> str:
    if 11 <= n % 100 <= 13:
        return f"{n}th"
    return f"{n}{({1: 'st', 2: 'nd', 3: 'rd'}).get(n % 10, 'th')}"


def date_to_tax_year(d: date) -> TaxYear:
    if config.calendar_year_fiscal:
        # The tax year is simply the calendar year.
        return TaxYear(d.year)

    ty_start = date(d.year, config.tax_year_start_month, config.tax_year_start_day)
    return TaxYear(d.year + 1) if d >= ty_start else TaxYear(d.year)


def tax_year_short_date(tax_year: TaxYear) -> str:
    if config.calendar_year_fiscal:
        return str(tax_year)

    return f"{tax_year - 1}/{(tax_year) % 100}"


def tax_year_full_date(tax_year: TaxYear) -> str:
    if config.calendar_year_fiscal:
        return f"1st January {tax_year} to 31st December {tax_year}"

    start = date(tax_year - 1, config.tax_year_start_month, config.tax_year_start_day)
    end = start.replace(year=tax_year) - timedelta(days=1)

    return (
        f"{_ordinal(start.day)} {MONTHS[start.month - 1]} {start.year} "
        f"to {_ordinal(end.day)} {MONTHS[end.month - 1]} {end.year}"
    )


def multifilter(filters: Sequence[Callable] | None, iterable: Iterable) -> Iterable:
    if not filters:
        return iterable
    return filter(lambda x: all(f(x) for f in filters), iterable)


def raise_or_warn(ex: Exception) -> None:
    if config.strict:
        raise ex
    logger.warning(ex)


def read_decimal(val: str, default: Decimal = Decimal("0.0")) -> Decimal:
    return Decimal(val) if val.strip() else default


def read_sterling(amount: str | None) -> Money | None:
    return (
        Money(amount=amount, currency="GBP")
        if amount is not None and amount.strip()
        else None
    )


def money(amount: Decimal | str, currency: str) -> Money:
    if currency == "GBX":
        return Money(amount=Decimal(amount) / 100, currency="GBP")
    else:
        return Money(amount=amount, currency=currency)


def sterling(amount: str) -> Money:
    return Money(amount=amount, currency=GBP)


def dict2str(d: Mapping[str, str]) -> str:
    return str({k: v for k, v in d.items() if v.strip()})


def boldify(text: str) -> str:
    return f"\033[1m{text}\033[0m"
