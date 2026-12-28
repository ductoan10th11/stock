"""Compare take-profit and stop-loss rules on the paper-trading account, chosen on dev and checked on confirm."""

from __future__ import annotations

import argparse
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "apps" / "api"))

from app.services.engine import Params, select_step, size_weights  # noqa: E402
from app.services.market import PRICE_UNIT, Prices, adv_shares, limit_band, model_scores_from_oof, wide_prices  # noqa: E402
from app.services.paper import LOT_SIZE, advance, lot_cap, new_account  # noqa: E402
from final_backtest import max_drawdown  # noqa: E402
from panel_data import load_universe  # noqa: E402
from panel_experiments import (  # noqa: E402
    BUY_FEE, CONFIRM_START, SELL_FEE, TRADING_DAYS, block_bootstrap_index,
)

ACCOUNT_PARAMS = Params(top_fraction=0.1, buffer=2.0, min_hold=2, min_score=0.06, sell_score=-0.1)
CAPITAL = 1e9
SLIPPAGE = 10.0 / 1e4
STARTS = 10
START_STEP = 5
COOLDOWN = 5
MARKET_WINDOW = 50


@dataclass(frozen=True)
class Rule:
    """Exits are decided on closes and filled at the next open. Levels are fractions of the entry cost or the peak close."""

    name: str
    take_profit: float | None = None
    stop_loss: float | None = None
    trailing: float | None = None
    max_hold: int | None = None
    sell_score: float = -0.1
    market_filter: bool = False
    top_fraction: float = 0.1
    market_window: int = MARKET_WINDOW


BASELINE = Rule("baseline")
RULES = (
    BASELINE,
    *(Rule(f"stop_{x}", stop_loss=x / 100) for x in (5, 7, 10)),
    *(Rule(f"trailing_{x}", trailing=x / 100) for x in (5, 7, 10, 15)),
    *(Rule(f"take_{x}", take_profit=x / 100) for x in (5, 10, 15, 20)),
    *(Rule(f"take_{t}_stop_{s}", take_profit=t / 100, stop_loss=s / 100) for t, s in ((10, 5), (15, 7), (20, 10))),
    Rule("take_15_trailing_7", take_profit=0.15, trailing=0.07),
    *(Rule(f"max_hold_{x}", max_hold=x) for x in (5, 10)),
    Rule("sell_score_0", sell_score=0.0),
    Rule("market_filter", market_filter=True),
    *(Rule(f"names_{n}", top_fraction=f) for n, f in ((4, 0.2), (6, 0.3))),
    *(Rule(f"names_{n}_stop_10", top_fraction=f, stop_loss=0.10) for n, f in ((4, 0.2), (6, 0.3))),
    *(Rule(f"market_filter_{w}_stop_10", market_filter=True, stop_loss=0.10, market_window=w) for w in (20, 50, 100, 200)),
    Rule("market_filter_trailing_10", market_filter=True, trailing=0.10),
)


def should_exit(rule: Rule, close: float, cost: float, peak: float, age: int) -> bool:
    return bool(
        (rule.take_profit is not None and close >= cost * (1 + rule.take_profit))
        or (rule.stop_loss is not None and close <= cost * (1 - rule.stop_loss))
        or (rule.trailing is not None and close <= peak * (1 - rule.trailing))
        or (rule.max_hold is not None and age >= rule.max_hold)
    )


def run_account(score: pd.DataFrame, prices: Prices, rule: Rule, start: int, stop: int) -> tuple[pd.Series, int, int]:
    """Same fills as `paper.advance`, plus the exit rule. Trades sessions start+1..stop; returns equity, trades, rule exits."""
    params = replace(ACCOUNT_PARAMS, sell_score=rule.sell_score, top_fraction=rule.top_fraction)
    filled = prices.close.ffill()
    close, open_, scores = filled.to_numpy(), prices.open.to_numpy(), score.to_numpy(dtype=float)
    adv = adv_shares(prices).to_numpy()
    ceilings, floors = limit_band(filled.to_numpy())
    market = (1 + filled.pct_change().mean(axis=1)).cumprod()
    market_down = (market < market.rolling(rule.market_window).mean()).to_numpy()
    cash, book, barred, trades, exits, equity = CAPITAL, {}, {}, 0, 0, []
    for t in range(start + 1, stop + 1):
        prev, day = t - 1, open_[t]
        if not np.isnan(scores[prev]).all():
            buy_blocked, sell_blocked = day >= ceilings[prev] - 1e-6, day <= floors[prev] + 1e-6
            exiting = {s for s, p in book.items()
                       if p["held"] >= params.min_hold and not sell_blocked[s] and not np.isnan(day[s])
                       and should_exit(rule, close[prev, s], p["cost"], p["peak"], p["held"])}
            exits += len(exiting)
            barred = {s: until for s, until in barred.items() if until > t} | {s: t + COOLDOWN for s in exiting}
            no_buy = buy_blocked.copy()
            no_buy[list(barred)] = True
            if rule.market_filter and market_down[prev]:
                no_buy[:] = True
            held = {s: p["held"] for s, p in book.items() if s not in exiting}
            selected, target = select_step(scores[prev], held, params, no_buy, sell_blocked)
            weights = dict(zip(selected, size_weights(scores[prev][selected], target, params.sizing)))
            marked = np.where(np.isnan(day), close[prev], day)
            equity_open = cash + sum(p["shares"] * marked[s] * PRICE_UNIT for s, p in book.items())
            for s in [s for s in book if s not in selected and not np.isnan(day[s])]:
                cash += book.pop(s)["shares"] * day[s] * (1 - SLIPPAGE) * PRICE_UNIT * (1 - SELL_FEE)
                trades += 1
            for s in (s for s in selected if s not in book):
                price = day[s] * (1 + SLIPPAGE)
                if np.isnan(price):
                    continue
                spend = min(equity_open * weights[s], cash) / (1 + BUY_FEE)
                shares = min(int(spend // (price * PRICE_UNIT) // LOT_SIZE * LOT_SIZE), lot_cap(adv[prev, s]))
                if shares > 0:
                    cash -= shares * price * PRICE_UNIT * (1 + BUY_FEE)
                    book[s] = {"shares": shares, "held": 0, "cost": price, "peak": price}
                    trades += 1
            for p in book.values():
                p["held"] += 1
        for s, p in book.items():
            p["peak"] = max(p["peak"], close[t, s])
        equity.append(cash + sum(p["shares"] * close[t, s] * PRICE_UNIT for s, p in book.items()))
    return pd.Series(equity, index=score.index[start + 1 : stop + 1]), trades, exits


@lru_cache(maxsize=1)
def backtest_data() -> tuple[pd.DataFrame, Prices]:
    prices = wide_prices(load_universe())
    return model_scores_from_oof().reindex(index=prices.close.index, columns=prices.close.columns), prices


def period_bounds(score: pd.DataFrame) -> dict[str, tuple[int, int]]:
    scored = np.flatnonzero(score.notna().any(axis=1).to_numpy())
    split = int(score.index.searchsorted(CONFIRM_START))
    return {"dev": (int(scored[0]), split - 1), "confirm": (split, int(scored[-1]))}


def metrics(equity: pd.Series) -> dict:
    daily = np.diff(np.r_[CAPITAL, equity]) / np.r_[CAPITAL, equity[:-1]]
    years = len(daily) / TRADING_DAYS
    return {"cagr": (equity.iloc[-1] / CAPITAL) ** (1 / years) - 1, "sharpe": daily.mean() / daily.std() * np.sqrt(TRADING_DAYS),
            "max_drawdown": max_drawdown(daily)}


def evaluate_rule(job: tuple[Rule, str]) -> tuple[dict, pd.Series]:
    rule, period = job
    score, prices = backtest_data()
    first, last = period_bounds(score)[period]
    rows, daily = [], []
    for offset in range(0, STARTS * START_STEP, START_STEP):
        equity, trades, exits = run_account(score, prices, rule, first + offset, last)
        years = len(equity) / TRADING_DAYS
        rows.append({**metrics(equity), "trades_per_year": trades / years, "rule_exits_per_year": exits / years})
        daily.append(equity.pct_change())
    table = pd.DataFrame(rows)
    summary = {"rule": rule.name, "period": period, **table.mean().to_dict(), "sharpe_min": table["sharpe"].min(),
               "sharpe_max": table["sharpe"].max()}
    return summary, pd.concat(daily, axis=1).dropna().mean(axis=1)


def difference_interval(rule: pd.Series, baseline: pd.Series, level: float) -> tuple[float, float]:
    gap = (rule - baseline).to_numpy()
    draws = gap[block_bootstrap_index(len(gap))].mean(axis=1) * TRADING_DAYS
    return tuple(np.percentile(draws, [50 * (1 - level), 50 * (1 + level)]))


def verify_against_paper(rule: Rule) -> float:
    """The simulation must reproduce the production account code exactly."""
    score, prices = backtest_data()
    first, last = period_bounds(score)["confirm"]
    ours, _, _ = run_account(score, prices, rule, first, last)
    account = new_account({"model": 1.0}, ACCOUNT_PARAMS, CAPITAL, str(score.index[first].date()),
                          stop_loss=rule.stop_loss)
    clipped = Prices(*(frame.iloc[: last + 1] for frame in (prices.open, prices.close, prices.volume)))
    advance(account, score, clipped)
    production = np.array([row["equity"] for row in account["equity"]])
    return float(np.abs(production / ours.to_numpy() - 1).max())


def benchmark_rows() -> list[dict]:
    score, prices = backtest_data()
    daily = prices.close.ffill().pct_change().mean(axis=1)
    return [{"rule": "equal_weight_19", "period": period, **metrics(CAPITAL * (1 + daily.iloc[a + 1 : b + 1]).cumprod())}
            for period, (a, b) in period_bounds(score).items()]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, default=ROOT / "results" / "research" / "exit_rules")
    parser.add_argument("--workers", type=int, default=2)
    args = parser.parse_args()
    for rule in (BASELINE, Rule("stop_10", stop_loss=0.10), Rule("stop_5", stop_loss=0.05)):
        print(f"{rule.name}: max gap to paper.advance {verify_against_paper(rule):.2e}")
    jobs = [(rule, period) for rule in RULES for period in ("dev", "confirm")]
    with ProcessPoolExecutor(args.workers) as pool:
        results = list(pool.map(evaluate_rule, jobs))
    baseline = {summary["period"]: daily for summary, daily in results if summary["rule"] == BASELINE.name}
    for summary, daily in results:
        summary["return_diff"] = (daily - baseline[summary["period"]]).mean() * TRADING_DAYS
        summary["diff_low"], summary["diff_high"] = difference_interval(daily, baseline[summary["period"]], 0.95)
        adjusted = difference_interval(daily, baseline[summary["period"]], 1 - 0.05 / (len(RULES) - 1))
        summary["diff_adj_low"], summary["diff_adj_high"] = adjusted
    table = pd.DataFrame([summary for summary, _ in results] + benchmark_rows())
    args.output_dir.mkdir(parents=True, exist_ok=True)
    table.to_csv(args.output_dir / "summary.csv", index=False)
    pd.set_option("display.width", 250)
    pd.set_option("display.max_columns", None)
    for period, frame in table.groupby("period", sort=False):
        print(f"\n{period}\n{frame.drop(columns='period').sort_values('sharpe', ascending=False).round(3).to_string(index=False)}")
    dev = table[(table["period"] == "dev") & table["rule"].isin([rule.name for rule in RULES])]
    print(f"\nchosen on dev by Sharpe: {dev.loc[dev['sharpe'].idxmax(), 'rule']}")


if __name__ == "__main__":
    main()
