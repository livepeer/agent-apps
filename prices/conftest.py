"""The prices tests read dated rates (fal's limited-time offers, size_variants `offer`) at the list rate, as the build
does (build_rates.BUILD_CLOCK), so they do not depend on the day they run. A test of an offer passes `now`."""
import pytest

import build_rates
import size_variants


@pytest.fixture(autouse=True)
def _list_rates(monkeypatch):
    monkeypatch.setattr(size_variants, "CLOCK", build_rates.BUILD_CLOCK)
