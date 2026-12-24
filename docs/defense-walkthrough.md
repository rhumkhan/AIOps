# AIOps defense walkthrough

## A two-minute demonstration

Open the saved HTML replay in Edge or Chrome. Keep a copy and the two
screenshots on the presentation laptop. No network, running database or
monitored application is needed to show the recording.

**0–20 seconds · Introduce the problem**

“A service can still answer its health check while users experience
failures or slow responses. AIOps monitors applications through telemetry.
For this demonstration, our collector polled two isolated HTTP services
every five seconds. We recorded real requests under controlled faults.”

**20–50 seconds · Select the incident with rising errors**

Select **Errors**. Point to the green reference interval, then the rise in
failed requests. Explain that the server-error fraction also rose. Show
the recommended investigation and then select **Reveal the injected fault**.
The runner deliberately produced HTTP 500 responses on every tenth request.

**50–80 seconds · Select the incident with rising latency**

Switch between **Latency** and **Errors**. Point out that slow requests can
still succeed. The measurements alone cannot tell which part of a request
was slow. Reveal the simulated delivery delay after explaining the evidence.
The delay occurred at the receiver. We did not change a real network.

**80–105 seconds · Explain the decisions**

“A counter increase opens the incident. A separate rule looks for a
sustained change in the measurements. The classifier can suggest a fault
type when the data is in range and its score is high enough. We keep
the operator guidance available when the classifier withholds a ranking.”

Open **Detection rule and additional alerts**. Read the pre-injection alert
count for this run. A single slow request can trigger the request lab rule.
The two-minute symptom check is separate from the rule that opens incidents.
If the reference period overlaps an alert, explain why AIOps withheld
the comparison.

**105–120 seconds · Show ML evaluation**

“On the same 395 benchmark incidents, the model using earlier measurements
got 169 first choices right, compared with 151 for V2. We withheld a full
day from training in each fold. The baseline model issued 114 suggestions,
97 of which were correct. We still need independent application trials.”

## Likely panel questions

**Where does the correct answer come from?** The runner records the
injected cause separately in `fault_labels`. Benchmark labels come from
AgenticOpsEval. The classifiers receive numerical telemetry features.
The evaluator compares their decisions with the labels afterward.

**Why not say the model is 85% accurate?** It was right on 97 of the 114
suggestions it issued. That covers 28.86% of the 395 cases. Before the
checks, its first choice was correct in 42.78% of cases.

**Why is there also a 73% result?** That is a separate offline benchmark
using 780 inputs on 400 cases. The request models use fewer signals that a
connected service can expose. Their results must be reported separately.

**Can this monitor any cloud application?** The collector needs reachable,
configured endpoints or the application must export telemetry to AIOps.
The request comparison requires mapped, synchronized gauges. These local
experiments do not establish performance on arbitrary cloud deployments.

**Does it fix the problem?** AIOps provides evidence and an investigation
step. A human decides what to do. Automated remediation, RAG and LLM
recommendations are outside this demonstration.
