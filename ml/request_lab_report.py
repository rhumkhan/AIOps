"""Self-contained, printable charts from the collector's actual scrape timestamps."""

from html import escape


def chart(rows, key, unit, title, duration, detected, resolved, reference=None):
    # Keep the same time axis on both charts. Break the line across missed scrapes.
    left, right = (-300 if reference else -60), max(300, int(rows[-1][0]) + 1)
    ceiling = max(1, max(row[key] for row in rows) * 1.12)

    def x(t):
        return 62 + 810 * (t - left) / (right - left)

    plot = [f'<svg viewBox="0 0 900 200" role="img" aria-label="{title}">',
            f'<rect x="{x(0)}" y="26" width="{x(duration)-x(0)}" height="140" fill="#fff1d9"/>',
            f'<text x="{x(duration/2)}" y="18" text-anchor="middle">Fault active</text>']
    if reference:
        a, b = reference
        plot.extend([f'<rect x="{x(a)}" y="26" width="{x(b)-x(a)}" height="140" fill="#d8f1e9"/>',
                     f'<text x="{x((a+b)/2)}" y="18" text-anchor="middle">Reference</text>'])
    for step in range(5):
        y = 166 - 35 * step
        plot.append(f'<path d="M62 {y} H872" stroke="#dbe4ec"/>'
                    f'<text x="55" y="{y+4}" text-anchor="end">{ceiling*step/4:.1f}{unit}</text>')
    for tick in range(left, right + 1, 60):
        plot.append(f'<text x="{x(tick)}" y="187" text-anchor="middle">{tick}s</text>')
    for t, color in ((detected, "#b83952"), (resolved, "#246c47")):
        if t is not None and left <= t <= right:
            plot.append(f'<path d="M{x(t)} 26 v140" stroke="{color}" stroke-width="2" stroke-dasharray="5 3"/>')
    last = None
    for row in rows:
        t, value = row[0], row[key]
        px, py = x(t), 166 - 140 * value / ceiling
        if last and t - last[0] <= 8:
            plot.append(f'<path d="M{last[1]} {last[2]} L{px} {py}" stroke="#106a9b" stroke-width="2"/>')
        plot.append(f'<circle cx="{px}" cy="{py}" r="3" fill="#106a9b">'
                    f'<title>{t:+.1f}s · {value:.2f}{unit}</title></circle>')
        last = t, px, py
    return f'<h3>{title}</h3>' + "".join(plot) + "</svg>"


def comparison(result):
    candidate = result["baseline"]
    parts = ['<table><thead><tr><th>Model</th><th>First choice</th><th>Result</th></tr></thead><tbody>']
    models = [("Current V2", result), ("Baseline (48 inputs)", candidate)]
    if "without_response" in result:
        models.append(("Without response rate (42 inputs)", result["without_response"]))
    for label, model in models:
        output = model["model_output"]
        status = output["status"]
        reason = {"outside_training_range": "Outside training range", "inconclusive": "Score below 0.50",
                  "insufficient_evidence": "Insufficient evidence", "not_detected": "No incident"}.get(
                      status, model["outcome"].capitalize())
        parts.append(f'<tr><td>{label}</td><td>{escape(model["prediction"] or "No prediction")}</td>'
                     f'<td>{escape(reason)}</td></tr>')
    parts.append("</tbody></table>")
    if "features" in candidate:
        inputs = candidate["features"]
        parts.append(f'<p>Typical latency before detection was <b>{candidate["normal_latency_ms"]:.1f} ms</b>. '
                     f'The highest selected minute average was <b>{inputs["latency_seconds.max"]:.2f}×</b> '
                     f'that value. The largest change in the error rate was '
                     f'<b>{100*inputs["error_rate.max"]:+.2f} percentage points</b>.</p>')
    evidence = result.get("request_evidence", {})
    if evidence.get("status") == "insufficient_evidence":
        parts.append("<p>Comparison unavailable. " + escape(" ".join(evidence["reasons"])) + "</p>")
    for finding in evidence.get("findings", []):
        parts.append("<h3>Rule evidence</h3><p>" + escape(finding["observation"]) + " "
                     + escape(finding["possible_cause"]) + " " + escape(finding["impact_risk"])
                     + "</p><p>" + escape(finding["recommended_action"]) + "</p>")
    for label, model in models:
        unusual = model["model_output"].get("features", [])
        if model.get("outside_bounds"):
            parts.append(f'<details><summary>{label} · {len(unusual)} inputs outside training range</summary>'
                         '<table><tr><th>Input</th><th>Observed</th><th>Training range</th></tr>')
            for key, bounds in model["outside_bounds"].items():
                parts.append(f'<tr><td>{escape(key)}</td><td>{bounds["value"]:.5g}</td>'
                             f'<td>{bounds["min"]:.5g} to {bounds["max"]:.5g}</td></tr>')
            parts.append("</table></details>")
        elif unusual:
            parts.append(f'<details><summary>{label} · {len(unusual)} inputs outside training range</summary>'
                         f'<p>{escape(", ".join(unusual))}</p></details>')
    return "".join(parts)


def render(cur, report):
    parts = ["""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>AIOps · Request lab</title>
    <style>
    body{font:16px/1.5 system-ui;color:#173447;background:#eff4f7;max-width:960px;margin:3em auto;padding:0 1em}
    article{padding:1.5em;background:white;border:1px solid #d9e2e9;border-radius:14px;margin:1.5em 0}
    h1,h2,h3{margin:0}h3{font-size:1em;margin-top:1em}
    table{width:100%;border-collapse:collapse;margin:1em 0;font-size:.94em}
    th,td{text-align:left;padding:.65em;border-bottom:1px solid #dbe4ec}
    th{background:#eff4f7}summary{cursor:pointer;color:#106a9b}details{overflow-wrap:anywhere}
    svg{width:100%;font:12px system-ui;fill:#41596c}circle:hover{r:6;fill:#173447}
    small{overflow-wrap:anywhere}@media print{article{break-inside:avoid}body{font-size:12px;margin:0}}
    </style><body><h1>AIOps · Request lab</h1>""",
    f"<small>Run {escape(report['run_id'])}</small>",
    f"<p><b>{report['injections']} injections · {report['detected']} detected · "
    f"{report['resolved']} resolved · {report['coverage']:.0%} V2 prediction coverage</b></p>",
    """<p>Time is relative to injection. The shaded interval marks the controlled fault.
    Dashed lines show <b style="color:#b83952">detection</b> and
    <b style="color:#246c47">resolution</b>. Each point covers the previous minute.
    Hover over a point to read the measurement.</p>"""]
    if "baseline" in report:
        parts.append(f'<p>The baseline experiment ranked a cause for {report["baseline"]["coverage"]:.0%} '
                     'of the injections. The green area marks the three reference minutes. '
                     'The model skips the next minute and compares the following five with the reference. '
                     'The headings show the injected faults.</p>')
    for result in report["results"]:
        cur.execute(
            """SELECT EXTRACT(EPOCH FROM m.collected_at-f.start_time)::float8,
                      MAX(value) FILTER (WHERE name='error_rate') * 100,
                      MAX(value) FILTER (WHERE name='latency_seconds') * 1000,
                      EXTRACT(EPOCH FROM f.end_time-f.start_time)::float8
               FROM fault_labels f JOIN metrics m ON m.service_id=f.service_id
               WHERE f.id=%s AND m.name IN ('latency_seconds','error_rate')
                 AND m.collected_at BETWEEN f.start_time-(%s * interval '1 second')
                                        AND f.end_time+interval '170 seconds'
               GROUP BY f.id, m.collected_at HAVING COUNT(DISTINCT m.name)=2 ORDER BY m.collected_at""",
            (result["label_id"], 270 if "baseline" in result else 60),
        )
        rows = cur.fetchall()
        ml = result["model_output"]
        parts.append(f'<article><h2>{escape(result["fault_type"])} · {escape(result["service"])}</h2>')
        reference = None
        if "baseline" in result:
            detected = result["detection_seconds"]
            if detected is not None:
                reference = (detected - 240, detected - 60)
                parts.append(f'<p>Incident {result["incident_id"]} · detected in {detected:.2f} s</p>')
            parts.append(comparison(result))
        else:
            parts.append(f'<p>Incident {result["incident_id"] or "absent"} · '
                         f'Prediction <b>{escape(result["prediction"] or "none")}</b> · '
                         f'{escape(result["outcome"])} ({escape(ml["status"])})</p>')
            if ml.get("features"):
                parts.append("<p>Outside training range — " + escape(", ".join(ml["features"])) + "</p>")
        if rows:
            duration = rows[0][3]
            lag = result["resolution_after_removal_seconds"]
            resolved = None if lag is None else duration + lag
            for key, unit, title in [(1, "%", "Failed requests"), (2, "ms", "Mean request latency")]:
                parts.append(chart(rows, key, unit, title, duration, result["detection_seconds"], resolved, reference))
        parts.append("</article>")
    parts.append("<p>Loopback HTTP traffic with simulated delivery delay. A single run cannot establish "
                 "model accuracy on other applications.</p></body></html>")
    return "\n".join(parts)
