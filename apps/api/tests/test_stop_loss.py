import numpy as np
import pandas as pd

from app.services.account_store import load_account, save_account, set_stop_loss
from app.services.engine import Params
from app.services.market import Prices
from app.services.paper import advance, new_account, next_orders

DATES = pd.bdate_range("2026-01-01", periods=40)
SYMBOLS = [f"S{i:02d}" for i in range(10)]
START = 25


def market(drop: float) -> tuple[pd.DataFrame, Prices]:
    """Only S00 to S02 are ever worth buying; S00 loses `drop` over the three sessions after it can be sold."""
    close = pd.DataFrame(20.0, index=DATES, columns=SYMBOLS)
    close.iloc[START + 3 :, 0] = 20.0 * (1 - drop / 2)
    close.iloc[START + 4 :, 0] = 20.0 * (1 - drop)
    score = pd.DataFrame(np.tile([0.3, 0.2, 0.1] + [0.0] * 7, (40, 1)), index=DATES, columns=SYMBOLS)
    return score, Prices(close.copy(), close, pd.DataFrame(1e8, index=DATES, columns=SYMBOLS))


def account(stop_loss: float | None) -> dict:
    return new_account({"model": 1.0}, Params(top_fraction=0.3, min_hold=2, min_score=0.06, sell_score=-0.1), 1e9,
                       str(DATES[START].date()), 0.0, stop_loss)


def test_stop_loss_sells_next_open_and_waits_before_buying_back():
    score, prices = market(0.12)
    state = account(0.10)
    advance(state, score, prices)
    trades = [t for t in state["trades"] if t["symbol"] == "S00"]
    sell = trades[1]
    assert sell["side"] == "sell" and sell["reason"] == "stop_loss"
    assert sell["date"] == str(DATES[START + 5].date())
    assert trades[2]["side"] == "buy" and trades[2]["date"] == str(DATES[START + 10].date())


def test_small_drop_or_no_stop_keeps_the_position():
    for drop, stop in ((0.08, 0.10), (0.12, None)):
        score, prices = market(drop)
        state = account(stop)
        advance(state, score, prices)
        assert all(t["side"] == "buy" for t in state["trades"])


def test_next_orders_announce_the_stop():
    score, prices = market(0.12)
    cut = START + 5
    clipped = Prices(prices.open.iloc[:cut], prices.close.iloc[:cut], prices.volume.iloc[:cut])
    state = account(0.10)
    advance(state, score, clipped)
    orders = next_orders(state, score, clipped).set_index("symbol")["action"]
    assert orders["S00"] == "sell" and "buy" not in set(orders)


def test_enabling_the_stop_later_leaves_history_untouched():
    score, prices = market(0.12)
    state = account(None)
    advance(state, score, prices)
    save_account(state)
    before = load_account()
    set_stop_loss(before["id"], 0.10)
    after = load_account()
    assert after["stop_loss"] == 0.10 and after["stop_loss_from"] == before["last_date"]
    assert after["trades"] == before["trades"] and after["equity"] == before["equity"]
