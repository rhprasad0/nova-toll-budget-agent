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

VEHICLE_COST_PER_MILE_USD = Decimal("0.685")
VEHICLE_COST_BASIS = ""
VEHICLE_COST_SOURCE_URL: str | None = None
VEHICLE_COST_RETRIEVED_AT: date | None = None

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
