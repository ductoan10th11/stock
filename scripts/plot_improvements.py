"""Plot F1 macro and ROC-AUC of ensemble3 before and after pooling symbols and adding features."""

from __future__ import annotations

import argparse
from pathlib import Path

import matplotlib.pyplot as plt
import pandas as pd


ROOT = Path(__file__).resolve().parent.parent
CONFIGS = {
    "persym_abs_base": "Từng mã\n25 đặc trưng",
    "persym_abs_full": "Từng mã\n53 đặc trưng",
    "pooled_abs_base": "Gộp 19 mã\n25 đặc trưng",
    "pooled_abs_full": "Gộp 19 mã\n53 đặc trưng",
}
PERIODS = {"dev": ("Dev (20 fold)", "#4C72B0"), "confirm": ("Xác nhận (6 fold)", "#DD8452")}
METRICS = {"f1": ("F1 macro", "f1_random", (0.30, 0.42)), "auc": ("ROC-AUC (OvR macro)", None, (0.48, 0.61))}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--summary", type=Path, default=ROOT / "results" / "research" / "summary.csv")
    parser.add_argument(
        "--output", type=Path, default=ROOT / "docs" / "project-report" / "bao-cao" / "images" / "model_comparison.png"
    )
    args = parser.parse_args()

    summary = pd.read_csv(args.summary)
    table = summary[(summary["model"] == "ensemble3") & summary["name"].isin(CONFIGS)].set_index(["name", "period"])
    positions = range(len(CONFIGS))
    width = 0.38

    fig, axes = plt.subplots(1, 2, figsize=(11, 4))
    for ax, (metric, (label, baseline, ylim)) in zip(axes, METRICS.items()):
        for offset, (period, (period_label, color)) in zip((-width / 2, width / 2), PERIODS.items()):
            values = [table.loc[(name, period), metric] for name in CONFIGS]
            bars = ax.bar([p + offset for p in positions], values, width, color=color, label=period_label)
            ax.bar_label(bars, fmt="%.3f", fontsize=8, padding=2)
        reference = table[baseline].mean() if baseline else 0.5
        ax.axhline(reference, color="grey", linestyle="--", linewidth=1.2,
                   label="Ngẫu nhiên" if baseline else "Không có tín hiệu (0,5)")
        ax.set_xticks(list(positions), list(CONFIGS.values()), fontsize=9)
        ax.set_ylabel(label)
        ax.set_ylim(*ylim)
        ax.legend(frameon=False, fontsize=8, loc="upper left")
    fig.tight_layout()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(args.output, dpi=200)
    print(table.loc[:, ["f1", "f1_random", "auc"]].round(3).to_string())


if __name__ == "__main__":
    main()
