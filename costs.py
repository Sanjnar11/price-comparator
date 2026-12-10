"""Rough landed-cost estimates. Check current rules before buying."""
import os
from decimal import Decimal

# India baggage rules 2026: INR 75,000 free allowance, about 38.5% on the excess.
ALLOWANCE = Decimal(os.getenv("IN_ALLOWANCE", "75000"))
RATE = Decimal(os.getenv("IN_DUTY_RATE", "0.385"))


def with_tax(amount, market, us_tax=0):
    return amount * (1 + Decimal(str(us_tax)) / 100) if market == "US" else amount


def after_duty(amount, market, home):
    """Duty only for an India-based traveller carrying the item home."""
    if home in ("IN", "India") and market != home:
        return amount + max(Decimal(0), amount - ALLOWANCE) * RATE
    return amount
