"""Paddle catalog IDs sold through RevenueCat Web Billing (Paddle as billing engine).

RevenueCat reports Paddle purchases with Paddle IDs (``pri_...`` prices, possibly
``pro_...`` products) instead of store names like ``gemzy_pro_monthly``, so the
name-based tier/credit matching can't be used for them. Paddle product IDs even start
with ``pro_``, which the name matcher would read as the Pro tier.

Sandbox and live IDs are both listed: they never collide, and one table keeps every
environment working without extra configuration. Add the live IDs when the catalog
is copied to the live Paddle account (done 2026-12-03).
"""
from __future__ import annotations

import re

_PADDLE_ID = re.compile(r"^(pri|pro)_[a-z0-9]{26}$")

# Paddle ID -> plan tier.
PADDLE_SUBSCRIPTION_TIERS: dict[str, str] = {
    # --- sandbox ---
    "pro_01m8wk3tcm9e07sbh572st840j": "Starter",
    "pri_01m8wk3tm9qa26tvq0e2edcp8x": "Starter",  # monthly
    "pri_01m8wk3tt9wdxxfm64hap0p20c": "Starter",  # yearly
    "pro_01m8wk3v2972zp2kp8qjyywbs9": "Pro",
    "pri_01m8wk3v7776ydwv6xdjnwqzzh": "Pro",  # monthly
    "pri_01m8wk3vcczg0vx52c6w1gq6zg": "Pro",  # yearly
    "pro_01m8wk3vjs62w4znyg25n0ey7t": "Designer",
    "pri_01m8wk3w4yq2ynk9qbe0t74nbz": "Designer",  # monthly
    "pri_01m8wk3wa26njjrkazhnay1fxz": "Designer",  # yearly
    # --- live ---
    "pro_01m8ybcb5xr6xpy88zn07sjdf3": "Starter",
    "pri_01m8ybcbbapf5tvp9gypkkvy65": "Starter",  # monthly
    "pri_01m8ybcbh8d5qzf08vpgn1b9p6": "Starter",  # yearly
    "pro_01m8ybcbsbx6jn0n9k2n05cz30": "Pro",
    "pri_01m8ybcc19t8ktw2f99f72m89n": "Pro",  # monthly
    "pri_01m8ybcc6ws71w0mspctr2tst2": "Pro",  # yearly
    "pro_01m8ybccek9jw1q6yxzsfecc5w": "Designer",
    "pri_01m8ybcckgea69rarm24krj2zn": "Designer",  # monthly
    "pri_01m8ybccsb0yq56g0pfzqkxw1k": "Designer",  # yearly
}

# Credit pack code (see credit_packs.py) -> Paddle IDs.
PADDLE_CREDIT_PACK_IDS: dict[str, list[str]] = {
    "small": [
        "pro_01m8wk3whg0rvbjy5wcrd5mqpe",  # sandbox
        "pri_01m8wk3wpfjz7tm3fsqgebqv7m",  # sandbox
        "pro_01m8ybcd24cc15kj22cyck01qg",  # live
        "pri_01m8ybce687vva94xve40kz7hn",  # live
    ],
    "medium": [
        "pro_01m8wk3xbzwcx8rbpcbvy5v74k",  # sandbox
        "pri_01m8wk3xh4jxfv3wfcgnhx8s0g",  # sandbox
        "pro_01m8ybcejz0cw66y69mrn4723e",  # live
        "pri_01m8ybcev5r1d1kjbbrze7x9ga",  # live
    ],
    "large": [
        "pro_01m8wk3y5z7j90f1dgqf3gm5ck",  # sandbox
        "pri_01m8wk3yavqxq931pje8wfs8qb",  # sandbox
        "pro_01m8ybcf1p7e30mnr112famrh4",  # live
        "pri_01m8ybcf6hvfyf43jfgspsrkmb",  # live
    ],
    "extra_large": [
        "pro_01m8wk3yj1g52akqx4w53q7m34",  # sandbox
        "pri_01m8wk3yprgy6c12ttkwc6dv9a",  # sandbox
        "pro_01m8ybcffr0ffczdhcwp2dmzkr",  # live
        "pri_01m8ybcfqyt5en43xx2bhbb83b",  # live
    ],
}


# (tier, cycle) -> Paddle price, per Paddle environment. Used for web plan changes.
PADDLE_PLAN_PRICES: dict[str, dict[tuple[str, str], str]] = {
    "sandbox": {
        ("Starter", "monthly"): "pri_01m8wk3tm9qa26tvq0e2edcp8x",
        ("Starter", "yearly"): "pri_01m8wk3tt9wdxxfm64hap0p20c",
        ("Pro", "monthly"): "pri_01m8wk3v7776ydwv6xdjnwqzzh",
        ("Pro", "yearly"): "pri_01m8wk3vcczg0vx52c6w1gq6zg",
        ("Designer", "monthly"): "pri_01m8wk3w4yq2ynk9qbe0t74nbz",
        ("Designer", "yearly"): "pri_01m8wk3wa26njjrkazhnay1fxz",
    },
    "live": {
        ("Starter", "monthly"): "pri_01m8ybcbbapf5tvp9gypkkvy65",
        ("Starter", "yearly"): "pri_01m8ybcbh8d5qzf08vpgn1b9p6",
        ("Pro", "monthly"): "pri_01m8ybcc19t8ktw2f99f72m89n",
        ("Pro", "yearly"): "pri_01m8ybcc6ws71w0mspctr2tst2",
        ("Designer", "monthly"): "pri_01m8ybcckgea69rarm24krj2zn",
        ("Designer", "yearly"): "pri_01m8ybccsb0yq56g0pfzqkxw1k",
    },
}


def plan_price_id(environment: str, tier: str, cycle: str) -> str | None:
    return PADDLE_PLAN_PRICES.get(environment, {}).get((tier, cycle))


def price_plan(price_id: str | None) -> tuple[str, str] | None:
    """(tier, cycle) for a Paddle plan price in any environment."""
    for prices in PADDLE_PLAN_PRICES.values():
        for key, value in prices.items():
            if value == price_id:
                return key
    return None


def is_paddle_id(product_id: str | None) -> bool:
    return bool(product_id) and bool(_PADDLE_ID.match(product_id.strip().lower()))


def paddle_tier(product_id: str | None) -> str | None:
    """Tier for a known Paddle subscription ID, else None."""
    if not product_id:
        return None
    return PADDLE_SUBSCRIPTION_TIERS.get(product_id.strip().lower())


__all__ = [
    "PADDLE_CREDIT_PACK_IDS",
    "PADDLE_PLAN_PRICES",
    "PADDLE_SUBSCRIPTION_TIERS",
    "is_paddle_id",
    "paddle_tier",
    "plan_price_id",
    "price_plan",
]
