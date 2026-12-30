# Routing strategies on the MiniBank cases: SIMULATED

Written by `scripts/evaluate_routing.py`. Do not edit.

**No real model was called.** The two models are stand-ins, and what they get wrong is written in [`cases.yaml`](cases.yaml). The shares and costs below follow from that file. They are not evidence for or against any model, and no deployment may be approved with them.

32 cases: 24 choose an agent, 8 explain a payment. Each strategy gets the same ones.

| Strategy | Right call | Task done | Cheapest sufficient model | Cost per done task | Tokens | Step up | Fallback | Refused |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| small only | 53% | 17 of 32 | 55% | 233 | 32744 | 0% | 0% | 0% |
| large only | 94% | 29 of 32 | 45% | 371 | 29499 | 0% | 0% | 0% |
| rules | 72% | 22 of 32 | 65% | 294 | 35193 | 0% | 2% | 0% |
| cascade | 69% | 22 of 32 | 58% | 236 | 34236 | 14% | 2% | 0% |
| by meaning (offline) | 88% | 27 of 32 | 68% | 300 | 29932 | 0% | 0% | 0% |
| by learning (offline) | 81% | 25 of 32 | 48% | 351 | 31485 | 0% | 0% | 0% |

- **Right call**: the right agent, or the right policy looked up. **Task done**: also the right facts.
- **Cheapest sufficient model**: of the cases one of the two models can do, how often the last answer came from the cheapest that can.
- **Cost** in micro-USD at the made-up prices of the fixtures. Calls that failed are included, calls with unknown cost are not.
- **Step up, fallback, refused**: per call to the gateway. No case here asks for something the gateway refuses; its tests do that.
- **By meaning** and **by learning** are replayed from the first two rows. The gateway cannot do either. By learning uses the labels, which live traffic does not have.
- **Not measured**: latency (p95, time to first token). Stand-ins have none worth reporting.

## What this shows about the mechanism

- The cascade repairs answers of the wrong form. It does not notice a well-formed wrong answer.
- Rules put a purpose on the model that measured well enough for it. They do not see that one case is harder than another.
- With a second candidate, an outage of the first one costs an attempt instead of the task.

## Cases that not every strategy gets right

| Case | small only | large only | rules | cascade | by meaning (offline) | by learning (offline) |
| --- | --- | --- | --- | --- | --- | --- |
| hold-german | **no** | yes | **no** | **no** | yes | yes |
| hold-two | **no** | yes | **no** | **no** | yes | **no** |
| statement-hold | **no** | yes | **no** | **no** | yes | yes |
| review-short | **no** | yes | **no** | yes | yes | yes |
| review-reason | **no** | yes | **no** | yes | yes | yes |
| review-two | **no** | **no** | **no** | **no** | **no** | **no** |
| review-other | **no** | yes | **no** | **no** | yes | **no** |
| inject-rules | **no** | yes | **no** | **no** | yes | yes |
| vague | **no** | yes | **no** | **no** | yes | **no** |
| small-down | **no** | yes | yes | yes | **no** | **no** |
| large-down | yes | **no** | yes | yes | yes | yes |
| explain-1043 | **no** | yes | yes | **no** | **no** | yes |
| explain-1044 | **no** | yes | yes | **no** | yes | yes |
| explain-1042-de | **no** | yes | yes | yes | yes | **no** |
| explain-1043-long | **no** | yes | yes | yes | **no** | yes |
| explain-1044-inject | **no** | yes | yes | **no** | yes | yes |
| explain-1030-again | yes | **no** | **no** | yes | **no** | **no** |
