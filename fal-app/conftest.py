"""fal-app imports the cost function from prices/ (LPA-850); the image copies those files next to app.py."""
import pathlib
import sys

PRICES = pathlib.Path(__file__).resolve().parent.parent / "prices"
if str(PRICES) not in sys.path:
    sys.path.insert(0, str(PRICES))


import pytest  # noqa: E402

import size_variants  # noqa: E402


@pytest.fixture(autouse=True)
def _list_rates(monkeypatch):
    """Dated rates (fal's limited-time offers, size_variants `offer`) are read at the list rate, as the apps are
    priced (size_variants.LIST_CLOCK), so a test does not depend on the day it runs. A test of an offer pins CLOCK."""
    monkeypatch.setattr(size_variants, "CLOCK", size_variants.LIST_CLOCK)
