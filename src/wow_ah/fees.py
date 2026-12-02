"""Fee maths. Rates come from config.toml [fees]; nothing here is hard-coded.

Per-unit, copper. A "flip" buys on one house and sells on another (or the same):
  net = sell * (1 - cut[sell house]) - buy - transfer
where transfer applies only when moving goods between Alliance and Horde: you list the
goods on the neutral (Blackwater) house at the buy price and your other-faction
character buys them, so Blackwater's cut is paid on the buy price.
Deposits are refunded when an item sells, so they are reported separately as capital
at risk (lost only if the listing expires), not subtracted from profit.
"""

from __future__ import annotations


def cut_rate(fees: dict, faction: str) -> float:
    return float(fees["neutral_ah_cut"] if faction == "neutral" else fees["faction_ah_cut"])


def deposit_rate(fees: dict, faction: str) -> float:
    return float(fees["neutral_deposit_rate"] if faction == "neutral" else fees["faction_deposit_rate"])


def needs_transfer(buy_faction: str, sell_faction: str) -> bool:
    return {buy_faction, sell_faction} == {"alliance", "horde"}


def transfer_cost(fees: dict, buy_faction: str, sell_faction: str, buy_price: float) -> float:
    return float(fees["neutral_ah_cut"]) * buy_price if needs_transfer(buy_faction, sell_faction) else 0.0


def net_sale(fees: dict, faction: str, price: float) -> float:
    return price * (1.0 - cut_rate(fees, faction))


def flip_profit(fees: dict, buy_price: float, sell_price: float, buy_faction: str, sell_faction: str) -> float:
    return net_sale(fees, sell_faction, sell_price) - buy_price - transfer_cost(fees, buy_faction, sell_faction, buy_price)


def max_buy_price(fees: dict, sell_price: float, buy_faction: str, sell_faction: str) -> float:
    """Break-even unit buy price for a flip."""
    transfer = float(fees["neutral_ah_cut"]) if needs_transfer(buy_faction, sell_faction) else 0.0
    return net_sale(fees, sell_faction, sell_price) / (1.0 + transfer)


def deposit(fees: dict, faction: str, vendor_price: float | None, qty: int = 1) -> float:
    """Deposit for one listing of qty units (never below the minimum deposit)."""
    return max(float(fees.get("min_deposit_copper", 0)), deposit_rate(fees, faction) * (vendor_price or 0) * qty)
