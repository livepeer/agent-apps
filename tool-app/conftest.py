"""pytest config — enable asyncio mode globally for adapter tests."""

import pytest


def pytest_collection_modifyitems(config, items):
    # All async tests in this package need asyncio runner.
    for item in items:
        if asyncio_marker_needed(item):
            item.add_marker(pytest.mark.asyncio)


def asyncio_marker_needed(item):
    import inspect
    return inspect.iscoroutinefunction(getattr(item, "function", None))
