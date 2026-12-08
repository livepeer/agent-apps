"""Check that the managed FFmpeg catalog uses the exported prices."""

from decimal import Decimal
import json
from pathlib import Path
import subprocess
import sys

TOOL_APP = Path(__file__).resolve().parents[1]


def test_managed_tool_prices_match_snapshot(tmp_path):
    context = tmp_path / "context"
    subprocess.run([
        sys.executable, str(TOOL_APP.parent / "runtime-app/prepare.py"),
        "--output", str(context),
    ], check=True)
    tools = json.loads((context / "tools.json").read_text(), parse_float=Decimal)
    example = json.loads((TOOL_APP / "capabilities.example.json").read_text(), parse_float=Decimal)
    snapshot = json.loads((TOOL_APP / "catalogue-tool-prices.json").read_text(), parse_float=Decimal)
    prices = {name: row["per_call_usd"] for name, row in snapshot["prices"].items()}
    assert len(tools) == len(prices) == len({row["name"] for row in example}) == 18
    assert all(amount > 0 for amount in prices.values())
    assert tools == [{**row, "price_usd": prices[row["name"]]} for row in example]
