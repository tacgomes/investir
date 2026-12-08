from datetime import date
from decimal import Decimal

import pytest
from moneyed import Money

from investir.config import CostsBasis, Country, config
from investir.exceptions import InvestirError
from investir.typing import TaxYear
from investir.utils import (
    boldify,
    date_to_tax_year,
    dict2str,
    money,
    multifilter,
    raise_or_warn,
    read_decimal,
    read_sterling,
    sterling,
    tax_year_full_date,
    tax_year_short_date,
)


def test_date_to_tax_year():
    assert date_to_tax_year(date(2023, 4, 5)) == 2023
    assert date_to_tax_year(date(2023, 4, 6)) == 2024
    assert date_to_tax_year(date(2024, 4, 5)) == 2024
    assert date_to_tax_year(date(2024, 4, 6)) == 2025


def test_tax_year_short_date():
    assert tax_year_short_date(TaxYear(2024)) == "2023/24"


def test_tax_year_full_date():
    assert tax_year_full_date(TaxYear(2024)) == "6th April 2023 to 5th April 2024"


def test_tax_year_calendar_year_fiscal():
    config.apply_country(Country.PT)

    assert date_to_tax_year(date(2023, 1, 1)) == 2023
    assert date_to_tax_year(date(2023, 12, 31)) == 2023
    assert date_to_tax_year(date(2024, 1, 1)) == 2024
    assert tax_year_short_date(TaxYear(2024)) == "2024"
    assert tax_year_full_date(TaxYear(2024)) == "1st January 2024 to 31st December 2024"


def test_apply_country_sets_currency_and_tax_year():
    config.apply_country(Country.PT)
    assert config.currency.code == "EUR"
    assert config.costs_basis == CostsBasis.FIFO
    assert config.calendar_year_fiscal

    config.apply_country(Country.UK)
    assert config.currency.code == "GBP"
    assert config.costs_basis == CostsBasis.HMRC
    assert not config.calendar_year_fiscal


@pytest.mark.parametrize(
    "start_day,expected_end",
    [
        (1, "28th February 2025"),
        (2, "1st March 2025"),
        (3, "2nd March 2025"),
        (4, "3rd March 2025"),
        (12, "11th March 2025"),
        (13, "12th March 2025"),
    ],
)
def test_tax_year_full_date_ordinal_suffixes(start_day, expected_end):
    config.tax_year_start_month = 3
    config.tax_year_start_day = start_day

    start, end = tax_year_full_date(TaxYear(2025)).split(" to ")
    assert start.endswith("March 2024")
    assert end == expected_end


def test_multifilter():
    nums = [1, 2, 3, 4, 5, 6]

    nums_filtered = multifilter(None, nums)
    assert nums_filtered == nums

    nums_filtered = multifilter([], nums)
    assert nums_filtered == nums

    nums_filtered = multifilter([lambda x: x % 2 == 0, lambda x: x > 3], nums)
    assert list(nums_filtered) == [4, 6]


def test_raise_or_warn():
    config.strict = True
    with pytest.raises(InvestirError):
        raise_or_warn(InvestirError("Error"))

    config.strict = False
    raise_or_warn(InvestirError("Error"))


def test_read_decimal():
    assert read_decimal("") == Decimal("0.0")
    assert read_decimal(" ") == Decimal("0.0")
    assert read_decimal("0.0") == Decimal("0.0")
    assert read_decimal("2.5") == Decimal("2.5")
    assert read_decimal("", Decimal("2.7")) == Decimal("2.7")


def test_money():
    assert money("1.2", "GBP") == Money("1.2", "GBP")
    assert money("56.2", "GBX") == Money("0.562", "GBP")


def test_read_sterling():
    assert read_sterling(None) is None
    assert read_sterling("") is None
    assert read_sterling(" ") is None
    assert read_sterling("0.0") == sterling("0.0")
    assert read_sterling("2.5") == sterling("2.5")


def test_sterling():
    assert sterling("3.52") == Money("3.52", "GBP")


def test_dict2str():
    d = {"a": "A", "b": "", "c": "C", "d": " "}
    assert dict2str(d) == "{'a': 'A', 'c': 'C'}"


def test_boldify():
    assert boldify("foo") == "\x1b[1mfoo\x1b[0m"
