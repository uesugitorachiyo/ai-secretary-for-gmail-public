"""Load localized language data separately from the implementation."""

import json
from pathlib import Path


with Path(__file__).with_name("locales").joinpath("ja.json").open(encoding="utf-8") as source:
    JA_TRANSLATIONS = json.load(source)
