"""Show what youtube_ask has cost, by kind of question, day and video. Free.

    uv run python scripts/costs.py

Reads the log in CACHE_DIR, or in .transcript_cache without it, and changes nothing.
"""

import os
import sys
from collections.abc import Callable, Iterable
from pathlib import Path
from statistics import mean, median
from typing import Any
from unicodedata import east_asian_width

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import gemini_ask  # noqa: E402

KINDS = {
    "clip": "範囲への質問",
    "whole": "動画全体への質問",
    "overview": "概略",
    None: "記録なし",
}
HEADER = ["件数", "費用", "平均", "入力", "答え", "思考", "内訳なし", "範囲", "時間"]


def main() -> None:
    # The same folder as in server.py.
    cache_dir = Path(os.environ.get("CACHE_DIR") or ROOT / ".transcript_cache")
    logged = gemini_ask.read_costs(cache_dir)
    costs = [cost for cost in logged if cost["usd"] > 0]
    if not costs:
        print(f"費用の記録がありません: {cache_dir / 'gemini_costs.jsonl'}")
        return

    print_table("種類", costs, lambda cost: KINDS[cost.get("kind")])
    print_table("日付", sorted(costs, key=lambda c: c["day"]), lambda c: str(c["day"]))
    print_table("動画", costs, lambda cost: cost["video_id"])
    print_row("合計", summarize(costs))

    print("\n費用の単位はドルです。計算上の目安で、請求額とは違うことがあります。")
    presumed = [cost["usd"] for cost in costs if not cost["settled"]]
    if presumed:
        print(
            f"費用が決まっていない {len(presumed)} 件は、仮の金額（計 "
            f"{sum(presumed):.4f} ドル）で「内訳なし」に入れています。"
        )
    if len(logged) > len(costs):
        print(f"料金がかからなかった {len(logged) - len(costs)} 件は除いています。")


def print_table(
    title: str, costs: list[dict[str, Any]], group_of: Callable[[dict[str, Any]], str]
) -> None:
    groups: dict[str, list[dict[str, Any]]] = {}
    for cost in costs:
        groups.setdefault(group_of(cost), []).append(cost)
    print_row(title, HEADER)
    for name, members in groups.items():
        print_row(name, summarize(members))
    print()


def summarize(costs: list[dict[str, Any]]) -> list[str]:
    """The cells under HEADER. The four after the average add up to the cost."""
    split = [parts for cost in costs if (parts := split_cost(cost))]
    unsplit = [cost["usd"] for cost in costs if not split_cost(cost)]
    portions = [sum(column) for column in zip(*split, strict=True)] or [None] * 3
    clips = [cost["clip_seconds"] for cost in costs if "clip_seconds" in cost]
    # A median, so that one answer that took minutes does not hide the usual time.
    times = [cost["seconds"] for cost in costs if "seconds" in cost]
    return [
        str(len(costs)),
        *map(usd, [sum(c["usd"] for c in costs), mean(c["usd"] for c in costs)]),
        *map(usd, [*portions, sum(unsplit) if unsplit else None]),
        f"{mean(clips):.0f}秒" if clips else "-",
        f"{median(times):.0f}秒" if times else "-",
    ]


def split_cost(cost: dict[str, Any]) -> list[float]:
    """The cost of input, answer and thinking, or nothing if it was not logged."""
    if "tokens_in" not in cost:
        return []
    weights = [
        cost["tokens_in"] * gemini_ask.INPUT_PRICE,
        cost["tokens_answer"] * gemini_ask.OUTPUT_PRICE,
        cost["tokens_thinking"] * gemini_ask.OUTPUT_PRICE,
    ]
    return [cost["usd"] * weight / sum(weights) for weight in weights]


def usd(amount: float | None) -> str:
    return "-" if amount is None else f"{amount:.4f}"


def print_row(name: str, cells: Iterable[str]) -> None:
    print(pad(name, 18, left=True) + "".join(pad(cell, 10) for cell in cells))


def pad(text: str, width: int, left: bool = False) -> str:
    """Fill up to the width on screen, where a Japanese character takes two columns."""
    spaces = " " * (width - sum(1 + (east_asian_width(c) in "WF") for c in text))
    return text + spaces if left else spaces + text


if __name__ == "__main__":
    main()
