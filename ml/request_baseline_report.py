"""Render an offline, self-contained comparison from paired held-out predictions."""

import csv
from collections import defaultdict
from html import escape
from pathlib import Path


def model_summary(rows, key, name):
    total = len(rows)
    correct = sum(row[key] == row["truth"] for row in rows)
    ranked = [r for r in rows if r[key + "_accepted"] == "True"]
    hits = sum(row[key] == row["truth"] for row in ranked)
    misses = len(ranked) - hits
    precision = f"{hits / len(ranked):.1%}" if ranked else "undefined"
    return f"""<article><h2>{name}</h2>
    <b class="score">{correct/total:.2%}</b>
    <p>{correct} of {total} first choices were correct before the checks.</p>
    <div class="bar" aria-hidden="true"><i style="width:{hits/total:.5%}"></i>
    <i style="width:{misses/total:.5%}"></i></div>
    <p><b class="good">{hits} correct</b> · <b class="bad">{misses} wrong</b> ·
    {total-len(ranked)} withheld</p>
    <p>The model suggested a cause in {len(ranked)} cases ({len(ranked)/total:.1%}).
    Of those suggestions, {precision} were correct.</p></article>"""


def breakdown(rows, key, label):
    groups = defaultdict(list)
    for row in rows:
        groups[row[key]].append(row)
    lines = [f"<details{' open' if key == 'truth' else ''}><summary>Correct first choices by {label}</summary>",
             f"<table><thead><tr><th>{label.capitalize()}</th><th>Cases</th><th>V2</th>"
             "<th>Baseline</th><th>Change</th></tr></thead><tbody>"]
    for item, group in sorted(groups.items()):
        old, new = [sum(r[k] == r["truth"] for r in group) for k in ("v2", "baseline")]
        color = "good" if new > old else "bad" if new < old else ""
        lines.append(f'<tr><td>{escape(item)}</td><td>{len(group)}</td><td>{old}</td><td>{new}</td>'
                     f'<td class="{color}">{new-old:+d}</td></tr>')
    return "".join(lines) + "</tbody></table></details>"


def render(output):
    with (output / "request_baseline_comparison.csv").open(encoding="utf8", newline="") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError("Missing paired predictions")
    path = output / "request_baseline_comparison.html"
    path.write_text(f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>AIOps · Before and during an incident</title>
    <style>
    body{{background:#f3f6f9;color:#19344b;font:16px/1.5 system-ui;max-width:940px;margin:3em auto;padding:0 1em}}
    h1,h2{{line-height:1.15;margin:0 0 .5em}}h2{{font-size:1.15em}}.score{{font-size:2.25em}}
    main{{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(320px,100%),1fr));gap:1em}}
    article,details{{background:white;border:1px solid #dce5ee;border-radius:12px;padding:1.25em}}
    .bar{{display:flex;height:18px;border-radius:6px;background:#dce5ee;overflow:hidden}}
    i:first-child{{background:#137868}}i:last-child{{background:#ba4733}}
    .good{{color:#086759}}.bad{{color:#a43826}}
    details{{margin-top:1em}}summary{{cursor:pointer;font-weight:700}}table{{width:100%;border-collapse:collapse}}
    th,td{{text-align:right;border-bottom:1px solid #e5ecf2;padding:.45em}}
    th:first-child,td:first-child{{text-align:left}}
    @media(max-width:560px){{table{{font-size:12px}}td,th{{padding:.2em}}}}
    </style><body><h1>Does an earlier baseline help identify the fault?</h1>
    <p>We compared the same {len(rows)} labeled incidents. Each prediction came from a model
    trained on other days. Both models use five minutes of incident data. The candidate also
    compares these observations with three earlier minutes, leaving a one-minute gap.</p>
    <main>{model_summary(rows, "v2", "Current V2")}{model_summary(rows, "baseline", "Baseline experiment")}</main>
    <p>Both models withhold a suggestion when an input falls outside its training range or
    the top score is below 0.50. The bars show what remains after those checks.
    The tables show counts before the checks.</p>
    {breakdown(rows, "truth", "fault type")}{breakdown(rows, "day", "held-out day")}
    <p><small>AgenticOpsEval · AIOps Challenge 2025 · CC BY-NC 4.0. These results describe
    the benchmark environment. Performance on a newly connected application may differ.</small></p>
    </body></html>""", encoding="utf8")
    print("Saved", path)


if __name__ == "__main__":
    render(Path("ml/outputs"))
