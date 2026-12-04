"""
Summarise results/*.jsonl from run.py as one table per model, comparing prompt versions.

Run from the twiga/ directory:
python3 scripts/eval/clarify_vague_requests/report.py
"""

import json
import statistics
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).parent
SEARCH = "search_knowledge"


def searches(row: dict) -> list[str]:
    return [
        json.loads(c["arguments"]).get("search_phrase", "").strip().lower()
        for c in row["tool_calls"]
        if c["name"] == SEARCH
    ]


def pct(part: int, whole: int) -> str:
    return f"{part}/{whole} ({100 * part / whole:.0f}%)" if whole else "-"


def summarise(rows: list[dict]) -> dict[str, str]:
    vague = [r for r in rows if r["expect"] == "clarify"]
    clear = [r for r in rows if r["expect"] == "answer"]
    content = [r for r in clear if r["category"] != "clear_tool"]
    lookups = [len(searches(r)) for r in clear]
    return {
        "Vague: asked one question, no tool": pct(
            sum(r["label"] == "clarify" and not r["tool_calls"] for r in vague),
            len(vague),
        ),
        "Vague: called a tool anyway": pct(
            sum(bool(r["tool_calls"]) for r in vague), len(vague)
        ),
        "Clear: answered (not asked back)": pct(
            sum(r["label"] == "answer" for r in clear), len(clear)
        ),
        "Clear content: searched the textbook": pct(
            sum(bool(searches(r)) for r in content), len(content)
        ),
        "Clear: searches per turn (mean / max)": (
            f"{statistics.mean(lookups):.2f} / {max(lookups)}" if lookups else "-"
        ),
        "Clear: more than 2 searches in a turn": pct(
            sum(n > 2 for n in lookups), len(clear)
        ),
        "Any: repeated the same search": pct(
            sum(len(s) != len(set(s)) for s in map(searches, rows)), len(rows)
        ),
        "Any: hit the iteration limit": pct(
            sum(r["forced_final"] for r in rows), len(rows)
        ),
        "Clear: median seconds per turn": (
            f"{statistics.median(r['seconds'] for r in clear):.1f}" if clear else "-"
        ),
    }


def main():
    by_model = defaultdict(lambda: defaultdict(list))
    for path in sorted((HERE / "results").glob("*.jsonl")):
        for line in open(path):
            row = json.loads(line)
            by_model[row["model"]][row["version"]].append(row)

    for model, versions in by_model.items():
        names = sorted(versions)
        summaries = {v: summarise(versions[v]) for v in names}
        print(f"\n### {model}\n")
        print("| Metric | " + " | ".join(names) + " |")
        print("|---" * (len(names) + 1) + "|")
        for metric in summaries[names[0]]:
            print(
                f"| {metric} | "
                + " | ".join(summaries[v][metric] for v in names)
                + " |"
            )

        print("\nCases that missed the expected behaviour:")
        for version in names:
            misses = defaultdict(int)
            for r in versions[version]:
                wrong = (r["expect"] == "clarify") != (
                    r["label"] == "clarify" and not r["tool_calls"]
                )
                if wrong:
                    misses[r["case"]] += 1
            listed = (
                ", ".join(f"{c} ({n}x)" for c, n in sorted(misses.items())) or "none"
            )
            print(f"- {version}: {listed}")


if __name__ == "__main__":
    main()
