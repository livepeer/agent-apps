"""fal-app imports the cost function from prices/ (LPA-850); the image copies those files next to app.py."""
import pathlib
import sys

PRICES = pathlib.Path(__file__).resolve().parent.parent / "prices"
if str(PRICES) not in sys.path:
    sys.path.insert(0, str(PRICES))
