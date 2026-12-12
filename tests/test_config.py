from decimal import Decimal

import pytest
from pydantic import ValidationError

from arbiter.config import DEFAULT_CONFIG_PATH, Settings, load_settings


def test_project_config_matches_defaults():
    # config.yaml holds the spec's defaults plus the user's list URLs and slot-check item
    s = load_settings(DEFAULT_CONFIG_PATH)
    d = Settings()
    assert s.model_copy(update={"walmart": d.walmart, "amazon": d.amazon, "slots": d.slots}) == d
    assert s.slots.model_copy(update={"probe_asin": None}) == d.slots  # the user's slot-check item
    assert s.walmart.list_url.startswith("https://www.walmart.com/lists/")
    assert s.amazon.list_url.startswith("https://www.amazon.com/hz/wishlist/ls/")
    assert s.amazon.model_copy(update={"list_url": None}) == d.amazon


def test_values_are_exact_decimals():
    s = load_settings(DEFAULT_CONFIG_PATH)
    assert s.cashback.walmart == Decimal("0.02625")
    assert s.minimums.amazon == Decimal("25.00")
    assert s.web.host == "127.0.0.1"


def test_missing_file_gives_defaults(tmp_path):
    assert load_settings(tmp_path / "nope.yaml") == Settings()


def test_partial_file_fills_defaults(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("tiers:\n  strong_buy_edge: 0.15\n")
    s = load_settings(p)
    assert s.tiers.strong_buy_edge == Decimal("0.15") and s.tiers.buy_edge == Decimal("0.04")


@pytest.mark.parametrize(
    "yaml_text",
    [
        "tiers:\n  strong_buy_edge: 0.03\n  buy_edge: 0.04\n",
        "cashback:\n  amazon: 1.5\n",
        "history:\n  great_pct: 0.6\n  high_pct: 0.6\n",
        "schedule:\n  daily_at: '25:00'\n",
        "browser:\n  page_delay_sec: [15, 6]\n",
        "typo_section: {}\n",
    ],
)
def test_invalid_config_rejected(tmp_path, yaml_text):
    p = tmp_path / "c.yaml"
    p.write_text(yaml_text)
    with pytest.raises(ValidationError):
        load_settings(p)
