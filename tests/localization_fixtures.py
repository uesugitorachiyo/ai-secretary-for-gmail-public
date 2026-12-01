"""Read fictional localization examples used in the offline tests."""

import json
from pathlib import Path


with (Path(__file__).resolve().parents[1] / "fixtures" / "locales" / "ja.json").open(encoding="utf-8") as source:
    JA_FIXTURE = json.load(source)["python"]
