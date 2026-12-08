"""Check that the bundled model prices match the exported snapshot."""

import json
from pathlib import Path

HERE = Path(__file__).resolve().parent


def test_model_prices_match_snapshot():
    models = json.loads((HERE / "models.json").read_text())["models"]
    snapshot = json.loads((HERE / "catalogue-prices.json").read_text())
    prices = {name: row["per_call_usd"] for name, row in snapshot["prices"].items()}
    assert prices
    assert all(amount > 0 for amount in prices.values())
    assert {name: model["price"] for name, model in models.items() if "price" in model} == prices
