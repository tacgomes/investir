import logging
import re
from collections.abc import Callable, Sequence
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

import pytest
from moneyed import EUR, GBP, USD, Money

from investir.config import CostsBasis, Country, config
from investir.exceptions import IncompleteRecordsError, InvestirError
from investir.findata import (
    FinancialData,
    RequestError,
    SecurityInfo,
    Split,
    YahooFinanceHistoricalExchangeRateProvider,
    YahooFinanceLiveExchangeRateProvider,
    YahooFinanceSecurityInfoProvider,
)
from investir.output import OutputGenerator
from investir.prettytable import OutputFormat
from investir.taxcalculator import TaxCalculator
from investir.transaction import Acquisition, Disposal, Fees, Order
from investir.trhistory import TransactionHistory
from investir.typing import ISIN, TaxYear, Ticker
from investir.utils import sterling


@pytest.fixture
def make_tax_calculator(mocker, tmp_path) -> Callable:
    def _wrapper(
        orders: Sequence[Order],
        splits: Sequence[Split] | None = None,
        price: Money | Exception | None = None,
        live_rate: Decimal | Exception | None = None,
        historical_rates: Sequence[Decimal] | Exception | None = None,
    ) -> TaxCalculator:
        if splits is None:
            splits = []
        else:
            assert all(orders[0].isin == o.isin for o in orders)

        security_info_provider = YahooFinanceSecurityInfoProvider()
        live_rates_provider = YahooFinanceLiveExchangeRateProvider()
        historical_rates_provider = YahooFinanceHistoricalExchangeRateProvider()

        mocker.patch.object(
            security_info_provider,
            "get_info",
            return_value=SecurityInfo(splits=splits),
        )
        mocker.patch.object(
            security_info_provider,
            "get_price",
            side_effect=[price],
        )
        mocker.patch.object(live_rates_provider, "get_rate", side_effect=[live_rate])
        mocker.patch.object(
            historical_rates_provider, "get_rate", side_effect=historical_rates
        )

        trhistory = TransactionHistory(orders=orders)
        findata = FinancialData(
            security_info_provider, live_rates_provider, historical_rates_provider
        )

        return TaxCalculator(trhistory, findata)

    return _wrapper


def test_section_104_disposal(make_tax_calculator):
    order1 = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1400"),
        quantity=Decimal("50.0"),
    )

    order2 = Acquisition(
        datetime(2018, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1600"),
        quantity=Decimal("50.0"),
    )

    order3 = Disposal(
        datetime(2023, 5, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("4000.0"),
        quantity=Decimal("20.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1
    assert capital_gains == taxcalc.capital_gains(2024)

    cg = capital_gains[0]
    assert cg.disposal.date == date(2023, 5, 1)
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("600.0")
    assert cg.gain_loss == Decimal("3400.0")
    assert str(cg) == (
        "2023-05-01 X    quantity: 20.0, cost: £600.00"
        ", proceeds: £4000.0, gain: £3400.00"
        ", identification: Section 104"
    )

    holding = taxcalc.holding(Ticker("X"))
    assert holding.quantity == Decimal("80.0")
    assert holding.cost == Decimal("2400.0")


def test_section_104_with_no_disposal_made(make_tax_calculator):
    order1 = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1400.0"),
        quantity=Decimal("50.0"),
    )

    order2 = Acquisition(
        datetime(2018, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1600.0"),
        quantity=Decimal("50.0"),
    )

    taxcalc = make_tax_calculator([order1, order2])
    assert not taxcalc.capital_gains()
    holding = taxcalc.holding(Ticker("X"))
    assert holding.quantity == Decimal("100.0")
    assert holding.cost == Decimal("3000.0")


def test_same_day_rule(make_tax_calculator):
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 20, 14, 0, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("70.0"),
        quantity=Decimal("1.0"),
    )

    order3 = Acquisition(
        datetime(2019, 1, 20, 15, 0, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("60.0"),
        quantity=Decimal("1.0"),
    )

    order4 = Acquisition(
        datetime(2019, 1, 20, 16, 0, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("65.0"),
        quantity=Decimal("2.0"),
    )

    order5 = Disposal(
        datetime(2019, 1, 20, 17, 0, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("280.0"),
        quantity=Decimal("4.0"),
    )

    order6 = Acquisition(
        datetime(2019, 1, 20, 18, 0, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("55.0"),
        quantity=Decimal("2.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4, order5, order6])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.acquisition_date == date(2019, 1, 20)
    assert cg.disposal.total == order2.total + order5.total
    assert cg.cost == order3.total.amount + order4.total.amount + order6.total.amount
    assert cg.gain_loss == Decimal("170.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("100.0")
    assert holding.quantity == Decimal("10.0")


@pytest.mark.parametrize("days_elapsed", range(1, 31))
def test_bed_and_breakfast_rule(days_elapsed, make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("150.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Acquisition(
        order2.timestamp + timedelta(days=days_elapsed),
        isin=ISIN("X"),
        total=sterling("120.0"),
        quantity=Decimal("5.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.acquisition_date == order2.date + timedelta(days=days_elapsed)
    assert cg.cost == Decimal("120.0")
    assert cg.gain_loss == Decimal("30.0")
    assert str(cg) == (
        f"2019-01-20 X    quantity: 5.0, cost: £120.00"
        f", proceeds: £150.0, gain: £30.00"
        f", identification: Bed & B. ({cg.acquisition_date})"
    )

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("100.0")
    assert holding.quantity == Decimal("10.0")


def test_acquisitions_are_not_matched_after_thirty_days_of_disposal_date(
    make_tax_calculator,
):
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 19, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("150.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Acquisition(
        datetime(2019, 2, 19, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("120.0"),
        quantity=Decimal("5.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("50.0")
    assert cg.gain_loss == Decimal("100.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("170.0")
    assert holding.quantity == Decimal("10.0")


def test_acquisitions_are_not_matched_before_disposal_date(make_tax_calculator):
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Acquisition(
        datetime(2019, 2, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("200.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Disposal(
        datetime(2019, 2, 19, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("150.0"),
        quantity=Decimal("5.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("100.0")
    assert cg.gain_loss == Decimal("50.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("200.0")
    assert holding.quantity == Decimal("10.0")


def test_same_day_rule_has_priority_to_bed_and_breakfast_rule(make_tax_calculator):
    """
    Verify that the same day rule has priority over the bed and
    breakfast rule.
    """
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("150.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Acquisition(
        datetime(2019, 1, 25, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("150.0"),
        quantity=Decimal("5.0"),
    )

    order4 = Disposal(
        datetime(2019, 1, 25, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("170.0"),
        quantity=Decimal("5.0"),
    )

    order5 = Acquisition(
        datetime(2019, 1, 27, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("300.0"),
        quantity=Decimal("5.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4, order5])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    cg = capital_gains[0]  # Bed and breakfast disposal event
    assert cg.acquisition_date == date(2019, 1, 27)
    assert cg.cost == Decimal("300.0")
    assert cg.gain_loss == Decimal("-150.0")

    cg = capital_gains[1]  # Same day disposal event
    assert cg.acquisition_date == date(2019, 1, 25)
    assert cg.cost == Decimal("150.0")
    assert cg.gain_loss == Decimal("20.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("100.0")
    assert holding.quantity == Decimal("10.0")


def test_matching_disposals_with_larger_acquisition(make_tax_calculator):
    """
    Test splitting an acquisition in two to match the first disposal,
    and then using the remaining part to match the second disposal.
    """
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("60.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Disposal(
        datetime(2019, 1, 21, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("11.0"),
        quantity=Decimal("1.0"),
    )

    order4 = Acquisition(
        datetime(2019, 1, 22, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("70.0"),
        quantity=Decimal("7.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    cg = capital_gains[0]
    assert cg.acquisition_date == date(2019, 1, 22)
    assert cg.cost == Decimal("50.0")
    assert cg.gain_loss == Decimal("10.0")

    cg = capital_gains[1]
    assert cg.acquisition_date == date(2019, 1, 22)
    assert cg.cost == Decimal("10.0")
    assert cg.gain_loss == Decimal("1.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.quantity == Decimal("11.0")
    assert holding.cost == Decimal("110.0")


def test_matching_disposal_with_multiple_smaller_acquisitions(make_tax_calculator):
    """
    Test multiple tax events derived from a single disposal
       - 1 share matched due same day rule
       - 2 shares matched due bed and breakfast rule on 2019/1/25
       - 1 shares matched due bed and breakfast rule on 2019/1/27
       - 1 share from the Section 104 pool

    In addition, verify that the second disposal does not match
    against acquisitions that were already matched for the first
    disposal.
    """
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("30.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("50.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Acquisition(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("9.0"),
        quantity=Decimal("1.0"),
    )

    order4 = Acquisition(
        datetime(2019, 1, 25, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("16.0"),
        quantity=Decimal("2.0"),
    )

    order5 = Acquisition(
        datetime(2019, 1, 27, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("5.0"),
        quantity=Decimal("1.0"),
    )

    order6 = Disposal(
        datetime(2019, 3, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("7.0"),
        quantity=Decimal("1.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4, order5, order6])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 5

    cg = capital_gains[0]  # Same day
    assert cg.acquisition_date == date(2019, 1, 20)
    assert cg.cost == Decimal("9.0")
    assert cg.gain_loss == Decimal("1.0")

    cg = capital_gains[1]  # First bed and breakfast match
    assert cg.acquisition_date == date(2019, 1, 25)
    assert cg.cost == Decimal("16.0")
    assert cg.gain_loss == Decimal("4.0")

    cg = capital_gains[2]  # Second bed and breakfast match
    assert cg.acquisition_date == date(2019, 1, 27)
    assert cg.cost == Decimal("5.0")
    assert cg.gain_loss == Decimal("5.0")

    cg = capital_gains[3]  # Section 104 pool
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("3.0")
    assert cg.gain_loss == Decimal("7.0")

    cg = capital_gains[4]  # Section 104 pool
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("3.0")
    assert cg.gain_loss == Decimal("4.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("24.0")
    assert holding.quantity == Decimal("8.0")


def test_capital_gains_on_orders_with_fees_incurred(make_tax_calculator):
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("31.5"),
        quantity=Decimal("10.0"),
        fees=Fees(stamp_duty=sterling("1.5")),
    )

    order2 = Acquisition(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("40.5"),
        quantity=Decimal("5.0"),
        fees=Fees(stamp_duty=sterling("0.5")),
    )

    order3 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("49.6"),
        quantity=Decimal("5.0"),
        fees=Fees(stamp_duty=sterling("0.4")),
    )

    order4 = Disposal(
        datetime(2019, 3, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("49.2"),
        quantity=Decimal("5.0"),
        fees=Fees(stamp_duty=sterling("0.8")),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    # Acquisition cost = 40.0 + 0.4 + 0.5 = 40.9
    # Gain/Loss        = 50.0 - 40.9 = 33.45 = 9.1
    cg = capital_gains[1]
    cg = capital_gains[0]
    assert cg.acquisition_date == date(2019, 1, 20)
    assert cg.cost == Decimal("40.9")
    assert cg.gain_loss == Decimal("9.1")

    # S104 pool cost   = 30.0 + 1.5 = 31.5
    # Acquisition cost = 31.5 * (5.0/10.0) + 0.8 = 16.55
    # Gain/Loss        = 50.0 - 16.55 = 33.45
    cg = capital_gains[1]
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("16.55")
    assert cg.gain_loss == Decimal("33.45")

    # New S104 pool cost = 31.5 - 31.5 * (5.0/10.0) = 15.75
    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("15.75")
    assert holding.quantity == Decimal("5.0")


def test_disposals_on_different_tickers(make_tax_calculator):
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("Y"),
        total=sterling("200.0"),
        quantity=Decimal("20.0"),
    )

    order3 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("11.0"),
        quantity=Decimal("1.0"),
    )

    order4 = Disposal(
        datetime(2019, 1, 21, tzinfo=timezone.utc),
        isin=ISIN("Y"),
        total=sterling("22.0"),
        quantity=Decimal("2.0"),
    )

    order5 = Acquisition(
        datetime(2019, 1, 21, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("8.0"),
        quantity=Decimal("2.0"),
    )

    order6 = Acquisition(
        datetime(2019, 1, 22, tzinfo=timezone.utc),
        isin=ISIN("Y"),
        total=sterling("6.0"),
        quantity=Decimal("2.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4, order5, order6])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    cg = capital_gains[0]
    assert cg.acquisition_date == date(2019, 1, 21)
    assert cg.disposal.isin == ISIN("X")
    assert cg.cost == Decimal("4.0")
    assert cg.gain_loss == Decimal("7.0")

    cg = capital_gains[1]
    assert cg.acquisition_date == date(2019, 1, 22)
    assert cg.disposal.isin == ISIN("Y")
    assert cg.cost == Decimal("6.0")
    assert cg.gain_loss == Decimal("16.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("104.0")
    assert holding.quantity == Decimal("11.0")

    holding = taxcalc.holding(Ticker("Y"))
    assert holding.cost == Decimal("200.0")
    assert holding.quantity == Decimal("20.0")


def test_integrity_disposal_without_acquisition(make_tax_calculator):
    order = Disposal(
        datetime(2019, 1, 17, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("120.0"),
        quantity=Decimal("5.0"),
    )

    taxcalc = make_tax_calculator([order])
    with pytest.raises(IncompleteRecordsError):
        taxcalc.capital_gains()

    taxcalc = make_tax_calculator([order])
    config.strict = False
    taxcalc.capital_gains()


def test_integrity_disposing_more_than_acquired(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("5.0"),
    )

    order2 = Disposal(
        datetime(2019, 3, 17, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("120.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order1, order2])
    with pytest.raises(IncompleteRecordsError):
        taxcalc.capital_gains()

    taxcalc = make_tax_calculator([order1, order2])
    config.strict = False
    taxcalc.capital_gains()


def test_capital_gains_on_orders_not_realised_in_pound_sterling(make_tax_calculator):
    order1 = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=Money("1000.0", "USD"),
        quantity=Decimal("10.0"),
        fees=Fees(finra=Money("0.5", "USD")),
    )

    order2 = Disposal(
        datetime(2018, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=Money("1500.0", "USD"),
        quantity=Decimal("5.0"),
        fees=Fees(finra=Money("0.6", "USD")),
    )

    taxcalc = make_tax_calculator(
        [order1, order2],
        historical_rates=[
            Decimal("0.775"),
            Decimal("0.775"),
            Decimal("0.76"),
            Decimal("0.76"),
        ],
    )

    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.cost == Decimal("387.9560")
    assert cg.quantity == Decimal("5.0")
    assert cg.gain_loss == Decimal("752.5000")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("387.5")
    assert holding.quantity == Decimal("5.0")

    taxcalc = make_tax_calculator(
        [order1, order2],
        historical_rates=RequestError,
    )

    with pytest.raises(InvestirError):
        taxcalc.capital_gains()


def test_capital_gains_on_orders_not_realised_in_pound_sterling_when_rate_not_available(
    make_tax_calculator,
):
    order = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=Money("1000.0", "USD"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator(
        [order],
        historical_rates=RequestError,
    )

    with pytest.raises(InvestirError):
        taxcalc.capital_gains()


def test_capital_gains_on_orders_with_fees_in_different_currencies(make_tax_calculator):
    order1 = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1000.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2018, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1500.0"),
        quantity=Decimal("5.0"),
        fees=Fees(finra=Money("1.5", "USD"), sec=Money("2.4", "EUR")),
    )

    taxcalc = make_tax_calculator(
        [order1, order2],
        historical_rates=[
            Decimal("0.775"),
            Decimal("0.854"),
        ],
    )

    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    # Disposal fees are added to the cost. So
    # Cost (GBP) = 500 + (1.5 * 0.775) + (2.4 * 0.854)
    assert cg.cost == Decimal("503.2121")
    assert cg.quantity == Decimal("5.0")
    assert cg.gain_loss == Decimal("1000.0")


def test_capital_gains_on_orders_with_forex_fees_excluded(
    make_tax_calculator,
):
    order1 = Acquisition(
        datetime(2018, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("52.0"),
        quantity=Decimal("5.0"),
        fees=Fees(forex=sterling("2.0")),
    )

    order2 = Acquisition(
        datetime(2018, 1, 2, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("50.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("197.0"),
        quantity=Decimal("5.0"),
        fees=Fees(forex=sterling("3.0")),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    config.include_fx_fees = False
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("50.0")
    assert cg.gain_loss == Decimal("150.0")


def test_section_104_disposal_with_share_split(make_tax_calculator):
    order1 = Acquisition(
        datetime(2014, 5, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("3300.0"),
        quantity=Decimal("11.0"),
    )

    order2 = Disposal(
        datetime(2014, 6, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("500.0"),
        quantity=Decimal("1.0"),
    )

    order3 = Acquisition(
        datetime(2014, 8, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1000.0"),
        quantity=Decimal("10.0"),
    )

    order4 = Disposal(
        datetime(2014, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1100.0"),
        quantity=Decimal("5.0"),
    )

    taxcalc = make_tax_calculator(
        [order1, order2, order3, order4],
        [Split(datetime(2014, 7, 1, tzinfo=timezone.utc), Decimal("3.0"))],
    )
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    cg = capital_gains[0]
    assert cg.disposal.date == date(2014, 6, 1)
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("300.0")
    assert cg.quantity == Decimal("1.0")
    assert cg.gain_loss == Decimal("200.0")

    cg = capital_gains[1]
    assert cg.disposal.date == date(2014, 9, 1)
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("500.0")
    assert cg.quantity == Decimal("5.0")
    assert cg.gain_loss == Decimal("600.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("3500.0")
    assert holding.quantity == Decimal("35.0")


def test_bed_and_breakfast_rule_with_share_split(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 20, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("150.0"),
        quantity=Decimal("5.0"),
    )

    order3 = Acquisition(
        datetime(2019, 1, 30, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("160.0"),
        quantity=Decimal("20.0"),
    )

    taxcalc = make_tax_calculator(
        [order1, order2, order3],
        [Split(datetime(2019, 1, 25, tzinfo=timezone.utc), Decimal("3.0"))],
    )
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.acquisition_date == order3.date
    assert cg.cost == Decimal("120.0")
    assert cg.quantity == Decimal("5.0")
    assert cg.gain_loss == Decimal("30.0")

    holding = taxcalc.holding(Ticker("X"))
    assert holding.cost == Decimal("140.0")
    assert holding.quantity == Decimal("35.0")


def test_get_holding_value(make_tax_calculator):
    order = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        ticker="TICKER",
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order], price=Money("15.0", GBP))
    assert taxcalc.get_holding_value(ISIN("X")) == Decimal("150.0")


def test_get_holding_value_with_currency_conversion(make_tax_calculator):
    order = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        ticker="TICKER",
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator(
        [order],
        price=Money("15.0", USD),
        live_rate=Decimal("0.75"),
    )
    assert taxcalc.get_holding_value(ISIN("X")) == Decimal("112.5")


def test_get_holding_value_when_price_or_fx_rate_not_available(
    make_tax_calculator,
):
    order = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        ticker="TICKER",
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order], price=RequestError)
    assert taxcalc.get_holding_value(ISIN("X")) is None


#######################################################################
# Tests based on calculation examples provided online
#######################################################################


# https://assets.publishing.service.gov.uk/media/65f993439316f5001164c2d7/HS284_Example_3_2024.pdf
def test_hmrc_example_section_104_disposal(make_tax_calculator):
    order1 = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("LOBS"),
        total=sterling("4150.0"),
        quantity=Decimal("1000.0"),
        fees=Fees(stamp_duty=sterling("150.0")),
    )

    order2 = Acquisition(
        datetime(2018, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("LOBS"),
        total=sterling("2130"),
        quantity=Decimal("500.0"),
        fees=Fees(stamp_duty=sterling("80.0")),
    )

    order3 = Disposal(
        datetime(2023, 5, 1, tzinfo=timezone.utc),
        isin=ISIN("LOBS"),
        total=sterling("3260.0"),
        quantity=Decimal("700.0"),
        fees=Fees(stamp_duty=sterling("100.0")),
    )

    order4 = Disposal(
        datetime(2024, 2, 1, tzinfo=timezone.utc),
        isin=ISIN("LOBS"),
        total=sterling("1975"),
        quantity=Decimal("400.0"),
        fees=Fees(stamp_duty=sterling("105.0")),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2
    assert capital_gains == taxcalc.capital_gains(2024)

    cg = capital_gains[0]
    assert cg.disposal.date == date(2023, 5, 1)
    assert cg.acquisition_date is None
    assert cg.cost.quantize(Decimal("0.00")) == Decimal("3030.67")
    assert cg.gain_loss.quantize(Decimal("0.00")) == Decimal("329.33")
    assert str(cg) == (
        "2023-05-01 LOBS quantity: 700.0, cost: £3030.67"
        ", proceeds: £3360.0, gain: £329.33"
        ", identification: Section 104"
    )

    cg = capital_gains[1]
    assert cg.disposal.date == date(2024, 2, 1)
    assert cg.acquisition_date is None
    assert cg.cost.quantize(Decimal("0.00")) == Decimal("1779.67")
    assert cg.gain_loss.quantize(Decimal("0.00")) == Decimal("300.33")

    holding = taxcalc.holding(Ticker("LOBS"))
    assert holding.cost.quantize(Decimal("0.00")) == Decimal("1674.67")
    assert holding.quantity == Decimal("400.0")


# https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22251
def test_hmrc_example_crypto22251(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-A"),
        total=sterling("1000.0"),
        quantity=Decimal("100.0"),
    )

    order2 = Acquisition(
        datetime(2020, 9, 18, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-A"),
        total=sterling("125000.0"),
        quantity=Decimal("50.0"),
    )

    order3 = Disposal(
        datetime(2020, 12, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-A"),
        total=sterling("300000.0"),
        quantity=Decimal("50.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.disposal.date == date(2020, 12, 1)
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("42000.0")
    assert cg.gain_loss == Decimal("258000.0")

    holding = taxcalc.holding(ISIN("TOKEN-A"))
    assert holding.cost == Decimal("84000.0")
    assert holding.quantity == Decimal("100.0")


# https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22252
def test_hmrc_example_crypto22252(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-B"),
        total=sterling("500.0"),
        quantity=Decimal("5000.0"),
    )

    order2 = Disposal(
        datetime(2020, 6, 23, 9, 0, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-B"),
        total=sterling("800.0"),
        quantity=Decimal("1000.0"),
    )

    order3 = Acquisition(
        datetime(2020, 6, 23, 13, 0, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-B"),
        total=sterling("1000.0"),
        quantity=Decimal("1600.0"),
    )

    order4 = Disposal(
        datetime(2020, 6, 23, 19, 0, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-B"),
        total=sterling("600.0"),
        quantity=Decimal("500.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    assert cg.disposal.date == date(2020, 6, 23)
    assert cg.acquisition_date == date(2020, 6, 23)
    assert cg.cost == Decimal("937.5")
    assert cg.gain_loss == Decimal("462.5")

    holding = taxcalc.holding(ISIN("TOKEN-B"))
    assert holding.cost == Decimal("562.5")
    assert holding.quantity == Decimal("5100.0")


# https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22253
def test_hmrc_example_crypto22253(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-C"),
        total=sterling("1000.0"),
        quantity=Decimal("2000.0"),
    )

    order2 = Disposal(
        datetime(2020, 3, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-C"),
        total=sterling("400.0"),
        quantity=Decimal("1000.0"),
    )

    order3 = Disposal(
        datetime(2020, 4, 20, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-C"),
        total=sterling("150.0"),
        quantity=Decimal("500.0"),
    )

    order4 = Acquisition(
        datetime(2020, 4, 21, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-C"),
        total=sterling("175.0"),
        quantity=Decimal("700.0"),
    )

    order5 = Acquisition(
        datetime(2020, 4, 28, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-C"),
        total=sterling("100.0"),
        quantity=Decimal("500.0"),
    )

    order6 = Acquisition(
        datetime(2020, 5, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-C"),
        total=sterling("150.0"),
        quantity=Decimal("500.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4, order5, order6])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 4

    cg = capital_gains[0]
    assert cg.disposal.date == date(2020, 3, 31)
    assert cg.acquisition_date == date(2020, 4, 21)
    assert cg.cost == Decimal("175.0")
    assert cg.gain_loss == Decimal("105.0")

    cg = capital_gains[1]
    assert cg.disposal.date == date(2020, 3, 31)
    assert cg.acquisition_date == date(2020, 4, 28)
    assert cg.cost == Decimal("60.0")
    assert cg.gain_loss == Decimal("60.0")

    cg = capital_gains[2]
    assert cg.disposal.date == date(2020, 4, 20)
    assert cg.acquisition_date == date(2020, 4, 28)
    assert cg.cost == Decimal("40.0")
    assert cg.gain_loss == Decimal("20.0")

    cg = capital_gains[3]
    assert cg.disposal.date == date(2020, 4, 20)
    assert cg.acquisition_date == date(2020, 5, 1)
    assert cg.cost == Decimal("90.0")
    assert cg.gain_loss == Decimal("0.0")

    holding = taxcalc.holding(ISIN("TOKEN-C"))
    assert holding.cost == Decimal("1060.0")
    assert holding.quantity == Decimal("2200.0")


#  https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22254
def test_hmrc_example_crypto22254(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("1000.0"),
        quantity=Decimal("8000.0"),
    )

    order2 = Disposal(
        datetime(2020, 1, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("500.0"),
        quantity=Decimal("5000.0"),
    )

    order3 = Acquisition(
        datetime(2020, 1, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("320.0"),
        quantity=Decimal("4000.0"),
    )

    order4 = Acquisition(
        datetime(2020, 1, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("75.0"),
        quantity=Decimal("1000.0"),
    )

    order5 = Acquisition(
        datetime(2020, 1, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("70.0"),
        quantity=Decimal("1000.0"),
    )

    order6 = Disposal(
        datetime(2020, 1, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("142.0"),
        quantity=Decimal("2000.0"),
    )

    order7 = Acquisition(
        datetime(2020, 1, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-D"),
        total=sterling("35.0"),
        quantity=Decimal("500.0"),
    )

    taxcalc = make_tax_calculator(
        [order1, order2, order3, order4, order5, order6, order7]
    )
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    cg = capital_gains[0]
    assert cg.disposal.date == date(2020, 1, 31)
    assert cg.acquisition_date == date(2020, 1, 31)
    assert cg.cost == Decimal("500.0")
    assert cg.gain_loss.quantize(Decimal("0.00")) == Decimal("96.14")

    cg = capital_gains[1]
    assert cg.disposal.date == date(2020, 1, 31)
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("62.5")
    assert cg.gain_loss.quantize(Decimal("0.00")) == Decimal("-16.64")

    holding = taxcalc.holding(ISIN("TOKEN-D"))
    assert holding.cost == Decimal("937.5")
    assert holding.quantity == Decimal("7500.0")


# https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22255
def test_hmrc_example_crypto22255(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-E"),
        total=sterling("200000.0"),
        quantity=Decimal("14000.0"),
    )

    order2 = Disposal(
        datetime(2020, 8, 30, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-E"),
        total=sterling("160000.0"),
        quantity=Decimal("4000.0"),
    )

    order3 = Acquisition(
        datetime(2020, 9, 11, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-E"),
        total=sterling("17500.0"),
        quantity=Decimal("500.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 2

    cg = capital_gains[0]
    assert cg.disposal.date == date(2020, 8, 30)
    assert cg.acquisition_date == date(2020, 9, 11)
    assert cg.cost == Decimal("17500.0")
    assert cg.gain_loss == Decimal("2500.0")

    cg = capital_gains[1]
    assert cg.disposal.date == date(2020, 8, 30)
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("50000.0")
    assert cg.gain_loss == Decimal("90000.0")

    holding = taxcalc.holding(ISIN("TOKEN-E"))
    assert holding.cost == Decimal("150000.0")
    assert holding.quantity == Decimal("10500.0")


# https://www.gov.uk/hmrc-internal-manuals/cryptoassets-manual/crypto22256
def test_hmrc_example_crypto22256(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-F"),
        total=sterling("300000.0"),
        quantity=Decimal("100000.0"),
    )

    order2 = Acquisition(
        datetime(2020, 7, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-F"),
        total=sterling("45000.0"),
        quantity=Decimal("10000.0"),
    )

    order3 = Disposal(
        datetime(2020, 7, 31, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-F"),
        total=sterling("150000.0"),
        quantity=Decimal("30000.0"),
    )

    order4 = Disposal(
        datetime(2020, 8, 5, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-F"),
        total=sterling("100000.0"),
        quantity=Decimal("20000.0"),
    )

    order5 = Acquisition(
        datetime(2020, 8, 6, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-F"),
        total=sterling("225000.0"),
        quantity=Decimal("50000.0"),
    )

    order6 = Disposal(
        datetime(2020, 8, 7, tzinfo=timezone.utc),
        isin=ISIN("TOKEN-F"),
        total=sterling("150000.0"),
        quantity=Decimal("100000.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4, order5, order6])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 4

    cg = capital_gains[0]
    assert cg.disposal.date == date(2020, 7, 31)
    assert cg.acquisition_date == date(2020, 7, 31)
    assert cg.cost == Decimal("45000.0")
    assert cg.gain_loss == Decimal("5000.0")

    cg = capital_gains[1]
    assert cg.disposal.date == date(2020, 7, 31)
    assert cg.acquisition_date == date(2020, 8, 6)
    assert cg.cost == Decimal("90000.0")
    assert cg.gain_loss == Decimal("10000.0")

    cg = capital_gains[2]
    assert cg.disposal.date == date(2020, 8, 5)
    assert cg.acquisition_date == date(2020, 8, 6)
    assert cg.cost == Decimal("90000.0")
    assert cg.gain_loss == Decimal("10000.0")

    cg = capital_gains[3]
    assert cg.disposal.date == date(2020, 8, 7)
    assert cg.acquisition_date is None
    assert cg.cost.quantize(Decimal("0.00")) == Decimal("313636.36")
    assert cg.gain_loss.quantize(Decimal("0.00")) == Decimal("-163636.36")

    holding = taxcalc.holding(ISIN("TOKEN-F"))
    assert holding.cost.quantize(Decimal("0.00")) == Decimal("31363.64")
    assert holding.quantity == Decimal("10000.0")


# https://rppaccounts.co.uk/taxation-of-shares/
def test_rawlinson_pryde_and_partners_accounts_example(make_tax_calculator):
    order1 = Acquisition(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("12025.0"),
        quantity=Decimal("4.0"),
    )

    order2 = Disposal(
        datetime(2019, 1, 18, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("9100.0"),
        quantity=Decimal("3.0"),
    )

    order3 = Disposal(
        datetime(2019, 1, 19, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("5000.0"),
        quantity=Decimal("1.0"),
    )

    order4 = Acquisition(
        datetime(2019, 1, 22, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("2000.0"),
        quantity=Decimal("1.0"),
    )

    order5 = Acquisition(
        datetime(2019, 1, 23, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("15000.0"),
        quantity=Decimal("5.0"),
    )

    order6 = Disposal(
        datetime(2019, 1, 24, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("8000.0"),
        quantity=Decimal("2.0"),
    )

    order7 = Acquisition(
        datetime(2019, 1, 25, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("3300.0"),
        quantity=Decimal("1.0"),
    )

    order8 = Disposal(
        datetime(2019, 1, 25, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("3500.0"),
        quantity=Decimal("1.0"),
    )

    order9 = Acquisition(
        datetime(2019, 1, 26, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("17000.0"),
        quantity=Decimal("4.0"),
    )

    order10 = Disposal(
        datetime(2019, 1, 27, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("70000.0"),
        quantity=Decimal("8.0"),
    )

    taxcalc = make_tax_calculator(
        [
            order1,
            order2,
            order3,
            order4,
            order5,
            order6,
            order7,
            order8,
            order9,
            order10,
        ]
    )
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 5

    cg = capital_gains[0]
    assert cg.acquisition_date == date(2019, 1, 18)
    assert cg.cost == Decimal("9018.75")
    assert cg.gain_loss == Decimal("81.25")

    cg = capital_gains[1]
    assert cg.acquisition_date == date(2019, 1, 22)
    assert cg.cost == Decimal("2000.00")
    assert cg.gain_loss == Decimal("3000.0")

    cg = capital_gains[2]
    assert cg.acquisition_date == date(2019, 1, 26)
    assert cg.cost == Decimal("8500.0")
    assert cg.gain_loss == Decimal("-500.0")

    cg = capital_gains[3]
    assert cg.acquisition_date == date(2019, 1, 25)
    assert cg.cost == Decimal("3300.0")
    assert cg.gain_loss == Decimal("200.0")

    cg = capital_gains[4]
    assert cg.acquisition_date is None
    assert cg.cost == Decimal("26506.25")
    assert cg.gain_loss == Decimal("43493.75")

    assert taxcalc.holding(Ticker("X")) is None


# ---------------------------------------------------------------------------
# FIFO (First In, First Out)
# ---------------------------------------------------------------------------


@pytest.fixture
def fifo():
    config.costs_basis = CostsBasis.FIFO


def euro(amount: str) -> Money:
    return Money(amount=amount, currency=EUR)


def test_costs_basis_defaults_to_hmrc():
    assert config.costs_basis == CostsBasis.HMRC


def test_fifo_disposal_consumes_oldest_acquisition_first(fifo, make_tax_calculator):
    order1 = Acquisition(
        datetime(2015, 4, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1000.0"),
        quantity=Decimal("10.0"),
    )
    order2 = Acquisition(
        datetime(2018, 9, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("3000.0"),
        quantity=Decimal("10.0"),
    )
    order3 = Disposal(
        datetime(2023, 5, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("2000.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])
    capital_gains = taxcalc.capital_gains()
    assert len(capital_gains) == 1

    cg = capital_gains[0]
    # Only the oldest acquisition (£1000) is used, not the pool average (£2000).
    assert cg.cost == Decimal("1000.0")
    assert cg.gain_loss == Decimal("1000.0")
    assert cg.acquisition_date == date(2015, 4, 1)
    assert cg.identification == "FIFO"
    assert str(cg) == (
        "2023-05-01 X    quantity: 10.0, cost: £1000.00"
        ", proceeds: £2000.0, gain: £1000.00"
        ", identification: FIFO"
    )

    holding = taxcalc.holding(ISIN("X"))
    assert holding is not None
    assert holding.quantity == Decimal("10.0")
    assert holding.cost == Decimal("3000.0")


def test_fifo_disposal_partially_consumes_an_acquisition(fifo, make_tax_calculator):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1000.0"),
        quantity=Decimal("10.0"),
    )
    order2 = Disposal(
        datetime(2021, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("400.0"),
        quantity=Decimal("4.0"),
    )

    taxcalc = make_tax_calculator([order1, order2])

    (cg,) = taxcalc.capital_gains()
    assert cg.cost == Decimal("400.0")
    assert cg.gain_loss == Decimal("0.0")

    holding = taxcalc.holding(ISIN("X"))
    assert holding is not None
    assert holding.quantity == Decimal("6.0")
    assert holding.cost == Decimal("600.0")


def test_fifo_disposal_spanning_multiple_acquisitions(fifo, make_tax_calculator):
    orders = [
        Acquisition(
            datetime(2020, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("100.0"),
            quantity=Decimal("10.0"),
        ),
        Acquisition(
            datetime(2020, 2, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("400.0"),
            quantity=Decimal("20.0"),
        ),
        Acquisition(
            datetime(2020, 3, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("900.0"),
            quantity=Decimal("30.0"),
        ),
        Disposal(
            datetime(2021, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("1000.0"),
            quantity=Decimal("40.0"),
        ),
    ]

    taxcalc = make_tax_calculator(orders)

    (cg,) = taxcalc.capital_gains()
    # 10 @ £10 + 20 @ £20 + 10 @ £30
    assert cg.cost == Decimal("100.0") + Decimal("400.0") + Decimal("300.0")
    assert cg.gain_loss == Decimal("200.0")
    # The acquisition date is the one of the first acquisition consumed.
    assert cg.acquisition_date == date(2020, 1, 1)

    holding = taxcalc.holding(ISIN("X"))
    assert holding is not None
    assert holding.quantity == Decimal("20.0")
    assert holding.cost == Decimal("600.0")


def test_fifo_consecutive_disposals_continue_where_the_last_one_stopped(
    fifo, make_tax_calculator
):
    orders = [
        Acquisition(
            datetime(2020, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("100.0"),
            quantity=Decimal("10.0"),
        ),
        Acquisition(
            datetime(2020, 2, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("200.0"),
            quantity=Decimal("10.0"),
        ),
        Disposal(
            datetime(2021, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("150.0"),
            quantity=Decimal("5.0"),
        ),
        Disposal(
            datetime(2021, 2, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("150.0"),
            quantity=Decimal("10.0"),
        ),
    ]

    taxcalc = make_tax_calculator(orders)
    cg1, cg2 = taxcalc.capital_gains()

    assert cg1.cost == Decimal("50.0")
    assert cg1.acquisition_date == date(2020, 1, 1)

    # 5 shares left from the first acquisition (£50) + 5 from the second (£100).
    assert cg2.cost == Decimal("150.0")
    assert cg2.acquisition_date == date(2020, 1, 1)

    holding = taxcalc.holding(ISIN("X"))
    assert holding is not None
    assert holding.quantity == Decimal("5.0")
    assert holding.cost == Decimal("100.0")


def test_fifo_does_not_apply_same_day_or_bed_and_breakfast_rules(
    fifo, make_tax_calculator
):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1000.0"),
        quantity=Decimal("10.0"),
    )
    # Would be matched by the HMRC same day rule.
    order2 = Acquisition(
        datetime(2021, 1, 1, 9, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("5000.0"),
        quantity=Decimal("10.0"),
    )
    order3 = Disposal(
        datetime(2021, 1, 1, 15, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("2000.0"),
        quantity=Decimal("10.0"),
    )
    # Would be matched by the HMRC bed and breakfast rule.
    order4 = Acquisition(
        datetime(2021, 1, 10, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("9000.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3, order4])

    (cg,) = taxcalc.capital_gains()
    assert cg.cost == Decimal("1000.0")
    assert cg.acquisition_date == date(2020, 1, 1)
    assert cg.identification == "FIFO"


def test_fifo_disposal_is_not_matched_with_later_acquisitions(
    fifo, make_tax_calculator
):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("5.0"),
    )
    order2 = Disposal(
        datetime(2020, 6, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("200.0"),
        quantity=Decimal("10.0"),
    )
    order3 = Acquisition(
        datetime(2020, 7, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("500.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order1, order2, order3])

    with pytest.raises(IncompleteRecordsError):
        taxcalc.capital_gains()


def test_fifo_capital_gains_on_orders_with_fees_incurred(fifo, make_tax_calculator):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1010.0"),
        quantity=Decimal("10.0"),
        fees=Fees(stamp_duty=sterling("10.0")),
    )
    order2 = Disposal(
        datetime(2021, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1990.0"),
        quantity=Decimal("10.0"),
        fees=Fees(forex=sterling("10.0")),
    )

    taxcalc = make_tax_calculator([order1, order2])

    (cg,) = taxcalc.capital_gains()
    # Acquisition total (incl. its fees) + disposal fees.
    assert cg.cost == Decimal("1020.0")
    assert cg.disposal.gross_proceeds == sterling("2000.0")
    assert cg.gain_loss == Decimal("980.0")
    assert taxcalc.holding(ISIN("X")) is None


def test_fifo_is_calculated_per_security(fifo, make_tax_calculator):
    orders = [
        Acquisition(
            datetime(2020, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("A"),
            total=sterling("100.0"),
            quantity=Decimal("10.0"),
        ),
        Acquisition(
            datetime(2020, 1, 2, tzinfo=timezone.utc),
            isin=ISIN("B"),
            total=sterling("999.0"),
            quantity=Decimal("10.0"),
        ),
        Disposal(
            datetime(2021, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("A"),
            total=sterling("150.0"),
            quantity=Decimal("10.0"),
        ),
    ]

    taxcalc = make_tax_calculator(orders)

    (cg,) = taxcalc.capital_gains()
    assert cg.disposal.isin == ISIN("A")
    assert cg.cost == Decimal("100.0")
    assert taxcalc.holding(ISIN("A")) is None
    assert taxcalc.holding(ISIN("B")) is not None


def test_fifo_integrity_disposal_without_acquisition(fifo, make_tax_calculator):
    order = Disposal(
        datetime(2021, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )

    taxcalc = make_tax_calculator([order])

    with pytest.raises(IncompleteRecordsError):
        taxcalc.capital_gains()


def test_fifo_integrity_non_strict_mode_ignores_the_incomplete_disposal(
    fifo, make_tax_calculator
):
    config.strict = False

    orders = [
        Acquisition(
            datetime(2020, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("100.0"),
            quantity=Decimal("10.0"),
        ),
        Disposal(
            datetime(2021, 1, 1, tzinfo=timezone.utc),
            isin=ISIN("X"),
            total=sterling("200.0"),
            quantity=Decimal("11.0"),
        ),
    ]

    taxcalc = make_tax_calculator(orders)

    assert taxcalc.capital_gains() == []
    assert taxcalc.holding(ISIN("X")) is None


def test_fifo_integrity_disposing_more_than_acquired(fifo, make_tax_calculator):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("100.0"),
        quantity=Decimal("10.0"),
    )
    order2 = Disposal(
        datetime(2021, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("200.0"),
        quantity=Decimal("11.0"),
    )

    taxcalc = make_tax_calculator([order1, order2])

    with pytest.raises(IncompleteRecordsError):
        taxcalc.capital_gains()


def test_fifo_capital_gains_on_orders_not_realised_in_base_currency(
    fifo, make_tax_calculator
):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=Money("100.0", USD),
        quantity=Decimal("10.0"),
    )
    order2 = Disposal(
        datetime(2021, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=Money("300.0", USD),
        quantity=Decimal("10.0"),
    )

    # Rates applied to the USD amounts: 0.5 at acquisition and 0.25 at disposal.
    taxcalc = make_tax_calculator(
        [order1, order2], historical_rates=[Decimal("0.5"), Decimal("0.25")]
    )

    (cg,) = taxcalc.capital_gains()
    assert cg.cost == Decimal("50.0")
    assert cg.disposal.gross_proceeds == sterling("75.0")
    assert cg.gain_loss == Decimal("25.0")


def test_fifo_with_share_split(fifo, make_tax_calculator):
    order1 = Acquisition(
        datetime(2020, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("1000.0"),
        quantity=Decimal("10.0"),
    )
    order2 = Disposal(
        datetime(2022, 1, 1, tzinfo=timezone.utc),
        isin=ISIN("X"),
        total=sterling("600.0"),
        quantity=Decimal("30.0"),
    )
    split = Split(date_effective=datetime(2021, 1, 1, tzinfo=timezone.utc), ratio=4)

    taxcalc = make_tax_calculator([order1, order2], splits=[split])

    (cg,) = taxcalc.capital_gains()
    # 30 of the 40 post-split shares are sold: 3/4 of the £1000 cost.
    assert cg.cost == Decimal("750.0")
    assert cg.gain_loss == Decimal("-150.0")

    holding = taxcalc.holding(ISIN("X"))
    assert holding is not None
    assert holding.quantity == Decimal("10.0")
    assert holding.cost == Decimal("250.0")


def test_fifo_same_timestamp_orders_keep_the_order_they_were_provided():
    # Orders with the same timestamp must be processed in a deterministic
    # order, otherwise the FIFO lots matched to each disposal would change
    # from one execution to another.
    ts = datetime(2024, 12, 2, 11, 38, 39, tzinfo=timezone.utc)
    orders = [
        Disposal(ts, isin=ISIN(f"X{i}"), total=sterling(str(i)), quantity=Decimal(i))
        for i in range(1, 50)
    ]

    history = TransactionHistory(orders=orders)
    assert list(history.orders) == orders


# Real orders taken from a Trading212 statement (amounts in EUR) used to
# validate the FIFO calculation for the 2024 calendar year (the fiscal year
# in Portugal). The orders realised after 2024 are irrelevant for this
# year, as FIFO only looks at what was acquired in the past.
#
# Format: (ISIN, timestamp, quantity, total in EUR)
FIFO_REAL_ACQUISITIONS = [
    ("DE0007100000", "2024-07-30 08:18:03", "0.1671960000", "10.36"),
    ("IE00B3WJKG14", "2024-07-29 12:57:23", "17.5100640000", "500.00"),
    ("IE00B3WJKG14", "2024-08-05 10:53:56", "19.9123810000", "500.00"),
    ("IE00B3WJKG14", "2024-08-21 14:55:30", "18.0000000000", "514.80"),
    ("IE00B3WJKG14", "2024-10-09 10:20:42", "89.2109840000", "2646.89"),
    ("IE00B3WJKG14", "2024-10-16 13:07:40", "17.6108950000", "530.00"),
    ("IE00B3WJKG14", "2024-11-01 12:05:28", "12.0000000000", "352.56"),
    ("IE00B3WJKG14", "2024-11-01 12:05:28", "49.0000000000", "1439.62"),
    ("IE00B3WJKG14", "2024-11-01 12:05:30", "7.0723120000", "207.82"),
    ("IE00B3WJKG14", "2024-11-25 13:06:07", "99.0000000000", "3147.71"),
    ("IE00B3WJKG14", "2024-11-25 13:06:23", "11.0817830000", "352.29"),
    ("IE00B3WJKG14", "2024-11-27 09:41:45", "39.1971536600", "1238.63"),
    ("IE00B3WJKG14", "2024-11-27 09:41:46", "11.4357540000", "361.37"),
    ("IE00B3WJKG14", "2024-11-27 12:45:32", "42.3173870000", "1335.33"),
    ("IE00B3WJKG14", "2024-11-27 12:45:33", "21.0640070000", "664.67"),
    ("IE00B3WJKG14", "2024-11-27 15:57:35", "96.4630190000", "3000.00"),
    ("IE00B3WJKG14", "2024-11-27 16:02:48", "50.4254940000", "1566.97"),
    ("IE00B3WJKG14", "2024-11-27 16:02:49", "10.7169000000", "333.03"),
    ("IE00B3WJKG14", "2024-12-11 11:38:41", "278.0000000000", "8986.35"),
    ("IE00B3WJKG14", "2024-12-11 11:38:41", "13.4621122100", "435.16"),
    ("IE00B3WJKG14", "2024-12-11 11:38:43", "17.8931980000", "578.49"),
    ("IE00B3WJKG14", "2024-12-17 15:07:37", "273.0000000000", "8977.61"),
    ("IE00B3WJKG14", "2024-12-17 15:07:38", "31.0898550000", "1022.39"),
    ("IE00B3WJKG14", "2024-12-19 09:02:54", "153.9408830000", "5000.00"),
    ("JE00BN2CJ301", "2024-11-01 12:06:13", "4.0000000000", "1008.00"),
    ("JE00BN2CJ301", "2024-11-01 12:06:25", "0.7740254000", "195.07"),
    ("JE00BN2CJ301", "2024-11-26 10:14:54", "7.0000000000", "1742.72"),
    ("JE00BN2CJ301", "2024-11-26 10:14:55", "1.0334186000", "257.28"),
]

FIFO_REAL_DISPOSALS = [
    ("DE0007100000", "2024-08-21 15:22:57", "0.1671960000", "10.34"),
    ("IE00B3WJKG14", "2024-10-08 14:50:07", "55.4224450000", "1636.35"),
    ("IE00B3WJKG14", "2024-12-02 16:22:59", "556.0000000000", "17853.16"),
    ("IE00B3WJKG14", "2024-12-02 16:23:01", "0.5956886600", "19.13"),
    ("JE00BN2CJ301", "2024-12-02 11:38:39", "3.3369000000", "833.56"),
    ("JE00BN2CJ301", "2024-12-02 11:38:39", "6.6026000000", "1649.46"),
    ("JE00BN2CJ301", "2024-12-02 11:38:42", "2.8679440000", "716.53"),
]


def make_real_fifo_orders() -> list[Order]:
    def ts(value: str) -> datetime:
        return datetime.fromisoformat(value).replace(tzinfo=timezone.utc)

    acquisitions = [
        Acquisition(ts(t), isin=ISIN(i), total=euro(total), quantity=Decimal(q))
        for i, t, q, total in FIFO_REAL_ACQUISITIONS
    ]
    disposals = [
        Disposal(ts(t), isin=ISIN(i), total=euro(total), quantity=Decimal(q))
        for i, t, q, total in FIFO_REAL_DISPOSALS
    ]
    return [*acquisitions, *disposals]


@pytest.fixture
def fifo_portugal(make_tax_calculator):
    config.apply_country(Country.PT)
    config.costs_basis = CostsBasis.FIFO
    return make_tax_calculator(make_real_fifo_orders())


def test_fifo_real_data_2024_each_disposal(fifo_portugal):
    capital_gains = fifo_portugal.capital_gains(2024)

    # (disposal date, ISIN, quantity, cost, proceeds, gain/loss, acquisition date)
    expected = [
        ("2024-08-21", "DE0007100000", "0.167196", "10.36", "10.34", "-0.02",
         "2024-07-30"),
        ("2024-10-08", "IE00B3WJKG14", "55.422445", "1514.80", "1636.35", "121.55",
         "2024-07-29"),
        # The 3 gold disposals consume, in order, the 4.0 + 0.7740254 +
        # 7.0 + 1.0334186 units acquired.
        ("2024-12-02", "JE00BN2CJ301", "3.3369", "840.90", "833.56", "-7.34",
         "2024-11-01"),
        ("2024-12-02", "JE00BN2CJ301", "6.6026", "1648.17", "1649.46", "1.29",
         "2024-11-01"),
        ("2024-12-02", "JE00BN2CJ301", "2.867944", "714.00", "716.53", "2.53",
         "2024-11-26"),
        ("2024-12-02", "IE00B3WJKG14", "556", "17158.38", "17853.16", "694.78",
         "2024-10-09"),
        ("2024-12-02", "IE00B3WJKG14", "0.59568866", "18.51", "19.13", "0.62",
         "2024-11-27"),
    ]  # fmt: skip

    actual = [
        (
            cg.disposal.date.isoformat(),
            cg.disposal.isin,
            cg.quantity,
            round(cg.cost, 2),
            round(cg.disposal.gross_proceeds.amount, 2),
            round(cg.gain_loss, 2),
            cg.acquisition_date.isoformat() if cg.acquisition_date else None,
        )
        for cg in capital_gains
    ]

    assert len(actual) == len(expected)
    for got, want in zip(actual, expected, strict=True):
        assert got[0] == want[0]
        assert got[1] == want[1]
        assert got[2] == Decimal(want[2])
        assert got[3] == Decimal(want[3])
        assert got[4] == Decimal(want[4])
        assert got[5] == Decimal(want[5])
        assert got[6] == want[6]

    assert all(cg.identification == "FIFO" for cg in capital_gains)


def test_fifo_real_data_2024_cost_of_a_disposal_covering_whole_acquisitions(
    fifo_portugal,
):
    # The 55.422445 shares sold on 2024-10-08 are exactly the sum of the
    # first three QDVE acquisitions: 17.510064 + 19.912381 + 18.
    cg = next(
        cg
        for cg in fifo_portugal.capital_gains(2024)
        if cg.disposal.date == date(2024, 10, 8)
    )
    assert cg.quantity == Decimal("17.510064") + Decimal("19.912381") + Decimal("18")
    assert cg.cost == Decimal("500.00") + Decimal("500.00") + Decimal("514.80")


def test_fifo_real_data_2024_partial_acquisition_cost(fifo_portugal):
    # 3.3369 of the first 4.0 gold units (cost 1008.00) are sold first.
    cg = next(
        cg
        for cg in fifo_portugal.capital_gains(2024)
        if cg.disposal.isin == "JE00BN2CJ301" and cg.quantity == Decimal("3.3369")
    )
    assert cg.cost == Decimal("1008.00") * Decimal("3.3369") / Decimal("4.0")
    assert cg.cost == Decimal("840.8988")


def test_fifo_real_data_2024_totals(fifo_portugal):
    capital_gains = fifo_portugal.capital_gains(2024)

    proceeds = sum(round(cg.disposal.gross_proceeds.amount, 2) for cg in capital_gains)
    costs = sum(round(cg.cost, 2) for cg in capital_gains)
    gains = sum(cg.gain_loss for cg in capital_gains if cg.gain_loss > 0)
    losses = sum(abs(cg.gain_loss) for cg in capital_gains if cg.gain_loss < 0)

    assert proceeds == Decimal("22718.53")
    assert costs == Decimal("21905.12")
    assert round(gains - losses, 2) == Decimal("813.41")

    # Gain of the year without any rounding of the individual disposals.
    assert round(sum(cg.gain_loss for cg in capital_gains), 2) == Decimal("813.41")


def test_fifo_real_data_2024_has_no_disposals_in_other_years(fifo_portugal):
    assert fifo_portugal.disposal_years() == [2024]
    assert fifo_portugal.capital_gains(2023) == []
    assert fifo_portugal.capital_gains(2025) == []


def test_fifo_real_data_2024_remaining_holdings(fifo_portugal):
    # Mercedes-Benz and the gold ETC were fully sold.
    assert fifo_portugal.holding(ISIN("DE0007100000")) is None
    assert fifo_portugal.holding(ISIN("JE00BN2CJ301")) is None

    # Whatever was not sold of the QDVE ETF remains: acquired - disposed.
    acquired = [a for a in FIFO_REAL_ACQUISITIONS if a[0] == "IE00B3WJKG14"]
    disposed = [d for d in FIFO_REAL_DISPOSALS if d[0] == "IE00B3WJKG14"]
    expected_quantity = sum(Decimal(q) for _, _, q, _ in acquired) - sum(
        Decimal(q) for _, _, q, _ in disposed
    )

    holding = fifo_portugal.holding(ISIN("IE00B3WJKG14"))
    assert holding is not None
    assert holding.quantity == expected_quantity

    # The units sold up to 2024-12-02 consumed every acquisition made until
    # 2024-11-27, so only the December acquisitions remain:
    # (8986.35 + 435.16 + 578.49) + (8977.61 + 1022.39) + 5000.00.
    assert holding.cost == Decimal("25000.00")
    assert holding.quantity == Decimal("767.38604821")


def test_fifo_real_data_2024_total_cost_is_conserved(fifo_portugal):
    # Cost disposed + cost still held must equal the cost of everything
    # acquired: FIFO neither loses nor creates cost.
    capital_gains = fifo_portugal.capital_gains(2024)
    disposed_cost = sum(cg.cost for cg in capital_gains)
    held_cost = sum(h.cost for h in fifo_portugal.holdings)
    acquired_cost = sum(Decimal(total) for *_, total in FIFO_REAL_ACQUISITIONS)

    assert round(disposed_cost + held_cost, 6) == round(acquired_cost, 6)


def test_fifo_real_data_2024_report(fifo_portugal, capsys):
    taxyear_report = OutputGenerator(fifo_portugal._trhistory, fifo_portugal)
    config.log_level = logging.CRITICAL

    taxyear_report.show_capital_gains(
        OutputFormat.TEXT, TaxYear(2024), None, False, False
    )
    out = capsys.readouterr().out

    assert "1st January 2024 to 31st December 2024" in out
    assert "Identification" in out
    assert "Cost (EUR)" in out
    assert "Net gain or loss:" in out
    assert "€813.41" in out
    assert "€22718.53" in out
    assert "€21905.12" in out
    assert "Number of disposals:" in out

    rows = [
        line
        for line in out.splitlines()
        if re.match(r"\s+\d\d/12/2024|\s+\d\d/\d\d/2024", line)
    ]
    assert rows
    assert all(re.search(r"\sFIFO\s", row) for row in rows)
    assert not any(x in out for x in ["Section 104", "Same day", "Bed &"])


def test_fifo_real_data_2024_report_aggregates_same_day_entries(fifo_portugal, capsys):
    config.log_level = logging.CRITICAL
    outputter = OutputGenerator(fifo_portugal._trhistory, fifo_portugal)

    outputter.show_capital_gains(OutputFormat.TEXT, TaxYear(2024), None, False, False)
    aggregated = capsys.readouterr().out

    outputter.show_capital_gains(
        OutputFormat.TEXT, TaxYear(2024), None, False, False, aggregate=False
    )
    not_aggregated = capsys.readouterr().out

    # The first two gold disposals on 2024-12-02 were made from the same
    # acquisition date, so they are merged in a single row.
    assert "Number of disposals:                             6" in aggregated
    assert "Number of disposals:                             7" in not_aggregated

    # The result of the year is the same regardless of the aggregation.
    assert "€813.41" in aggregated
    assert "€813.41" in not_aggregated
