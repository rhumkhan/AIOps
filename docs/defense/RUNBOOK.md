# AIOps defense rehearsal

Read the [ML study guide](ML-Study-Guide.md) for the December 29 results, glossary and worked examples. A fresh checkout can use the [recorded replay](incident-replay.html) without Docker. The commands below require both prepared databases, models and a running Sentinel instance.

**Opening line**

“At midterm, AIOps could tell us when a service failed. Since then we have tested whether it can explain why, and whether it can recognize when the data is too limited to say.”

## Start with Docker

On the prepared laptop, open PowerShell in the AIOps project. Start Docker Desktop. If the stacks are already up, just run the final check.

```powershell
docker compose --profile collector --profile ml-advisor up -d --no-build db api collector ml-advisor
docker compose -f compose.defense.yaml up -d --no-build --wait
.\docs\defense\check.ps1
```

The check reads both APIs, verifies Sentinel health and a recent successful scrape, and checks nine recorded decisions. Allow a minute for the first scrape. If port 8001 is down, check the existing Sentinel pipeline container with `docker ps -a --filter name=sentinel-pipeline`. If it is stopped, run `docker start sentinel-pipeline` and repeat the check.

The prepared machine has the API image, local model files in `ml/outputs/request_model` and a populated replay volume. A fresh checkout alone will lack these. Keep both volumes. The default Python image had missing layers on this laptop. We built the working API using a local Python 3.11 base. Reuse the image for the presentation.

## Nine-minute presentation

| Time | Slides | Show and say |
| --- | --- | --- |
| 0:00–1:30 | 1–3 | Show the Docker check and the latest Sentinel sample. AIOps monitors Sentinel on port 8001. Port 8000 serves live AIOps data. Port 8016 runs the shadow comparison against recorded lab telemetry. |
| 1:30–2:30 | 4 | A service failure rarely comes with a verified cause. We deliberately introduced faults in isolated workloads and recorded the cause independently. Each run stayed together during evaluation. |
| 2:30–4:00 | 5–6 | The external Random Forest got 292 of 400 cases right. That model used much richer signals. The portable version withheld all 144 local cases. This difference between training and deployment data is called domain shift. |
| 4:00–5:30 | 7–8 | We trained a local model with 11 inputs and paired healthy windows. It issued 117 correct suggestions out of 144 faults. The hybrid and expanded rules each issued 126 correct suggestions, withheld 18, and issued zero wrong causes on this set. |
| 5:30–7:45 | 9–10 | Open [the interactive replay](incident-replay.html). Show the measurements, ask what they support, then click **Reveal injected fault**. Repeat for 168. |
| 7:45–9:00 | 11–12 | On the new CSV workload all five faults triggered incidents, three causes were supported and two were withheld. The healthy control stayed quiet. The comparison runs in shadow mode and leaves the incident unchanged. More independent applications and RAG are future work. |

Use slide 13 for questions. Leave the final minute for questions or team contributions. Each teammate should identify the part they personally implemented or evaluated.

## Show the actual API

Show the recorded decision alongside the original diagnosis. The new
model uses detection time for training and inference. The shadow URL
below remains available for comparison with the previous experiment.

```powershell
foreach ($id in 166,168) {
    $response = Invoke-RestMethod "http://127.0.0.1:8016/incidents/$id/diagnosis?include_advisory=true"
    $response.advisory | Select-Object status,reason,probable_root_cause,impact_risk,recommended_action,comparison
}
```

Open [166](http://127.0.0.1:8016/incidents/166/diagnosis/shadow) and [168](http://127.0.0.1:8016/incidents/168/diagnosis/shadow) or run these commands.

```powershell
foreach ($id in 166,168) {
    $r = Invoke-RestMethod "http://127.0.0.1:8016/incidents/$id/diagnosis/shadow"
    $r | Select-Object incident_id, service, status, reason, affects_incident, comparison | ConvertTo-Json -Depth 6
}
```

- **166**. Mean request time rose to 72.4 ms while database time rose to 35.4 ms. AIOps suggested database delay. The experiment independently confirmed a SQLite lock. The model did not identify the exact lock.
- **168**. Failed requests peaked at 20.75%. HTTP 503 responses alone cannot establish a code exception. The system withheld a specific diagnosis. The runner had simulated a full queue.

Show the independently recorded answers after the predictions.

```powershell
docker compose -f compose.defense.yaml exec -T db psql -U aiops -d aiops -P pager=off -c "SELECT f.incident_id, f.fault_type, i.status FROM fault_labels f LEFT JOIN incidents i ON i.id=f.incident_id WHERE f.scenario='controlled_export_v1' ORDER BY f.id;"
```

## Panel questions

**What does ML do?** Rules detect incidents. A Random Forest combines many decision trees to compare several signals at once. The shadow API compares the model, rules and hybrid decision. It can withhold a cause even after a confirmed incident.

**What is the accuracy?** The external benchmark scored 73%. In the controlled local comparison the hybrid issued a cause for 126 of 144 faults, or 87.5% coverage. All 126 matched the labels. Expanded rules tied it. We have yet to demonstrate an ML advantage over those rules or reliable performance on arbitrary applications.

**Is this one combined dataset?** The external benchmark and local model used separate data. The lab used multiple workloads. Search and CSV export tested behavior on additional controlled workloads that share the lab infrastructure.

**What is the Brier score?** It measures the squared difference between predicted probabilities and the actual outcome. Lower is better. Calibration improved this score but worsened log loss and calibration error, so we kept it offline. A model score is not a guarantee.

**What if Docker stops?** Open the downloaded [offline replay](incident-replay.html) in a browser. Explain that the data came from recorded experiments. Only the API links require Docker.
