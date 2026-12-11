"""Every published rate TollChat holds, with where and when it was read.

The factory's rate checkers update this file; no other file may restate these
figures, which v2/tests/test_rates.py enforces.
"""

from datetime import date
from decimal import Decimal

DULLES_TOLL_ROAD_SCHEDULE_ID = "dulles_toll_road_2023_rates"
DULLES_TOLL_ROAD_SOURCE_URL = (
    "https://www.dullestollroad.com/toll-rates-electronic-payment-and-pay-plate"
)
DULLES_TOLL_ROAD_RETRIEVED_AT = date(2026, 7, 26)
DULLES_TOLL_ROAD_RATES = {
    "ramp": Decimal("2.00"),
    "mainline_plaza": Decimal("4.00"),
}

DULLES_GREENWAY_SCHEDULE_ID = "dulles_greenway_toll_calculator_2026-08-04"
DULLES_GREENWAY_SOURCE_URL = "https://www.dullesgreenway.com/toll-calculator/"
DULLES_GREENWAY_RETRIEVED_AT = date(2026, 8, 4)
DULLES_GREENWAY_RATES = {
    ("secondary_plaza", "off_peak"): Decimal("4.55"),
    ("secondary_plaza", "peak"): Decimal("5.10"),
    ("mainline_plaza", "off_peak"): Decimal("5.25"),
    ("mainline_plaza", "peak"): Decimal("5.80"),
}

VEHICLE_COST_PER_MILE_USD = Decimal("0.858")
VEHICLE_COST_BASIS = (
    "AAA Your Driving Costs 2026 edition (published 2026-09-15): the 2026 "
    "Weighted Average, AAA's own all-vehicle average across its seven "
    "new-vehicle categories (weighted by AAA's sales weighting), total cost per "
    "mile at 15,000 miles a year, $0.8575, rounded to $0.858."
)
VEHICLE_COST_SOURCE_URL: str | None = (
    "https://newsroom.aaa.com/wp-content/uploads/2026/09/8-YDC-Brochure_2026-1.pdf"
)
VEHICLE_COST_RETRIEVED_AT: date | None = date(2026, 12, 11)

MEDIAN_HOUSEHOLD_INCOME_USD = Decimal("131346")
MEDIAN_HOUSEHOLD_INCOME_BASIS = (
    "ACS 1-year median household income (B19013), "
    "Washington-Arlington-Alexandria, DC-VA-MD-WV Metro Area"
)
MEDIAN_HOUSEHOLD_INCOME_VINTAGE = 2025
MEDIAN_HOUSEHOLD_INCOME_SOURCE_URL = (
    "https://www2.census.gov/library/publications/2026/demo/acsbr-028.pdf"
)
MEDIAN_HOUSEHOLD_INCOME_RETRIEVED_AT = date(2026, 12, 11)
