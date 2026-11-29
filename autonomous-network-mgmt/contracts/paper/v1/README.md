# Paper experiment protocol v1

This profile runs two Java domain managers, a Java service coordinator, separate HTTP transport and edge resources, a recommendation service, and a real Kafka broker. The legacy control APIs have no role in this profile. Measurements use the model's logical clock in milliseconds. A Kafka receipt establishes an applied command; a later service probe establishes recovery.

| Interface | Producer → consumer | Identity and semantics |
|---|---|---|
| `paper.capabilities.v1` | Domain → coordinator | A compacted record keyed by domain advertises its resource and supported operation. A null value withdraws it. Restore current records before accepting an intent. |
| `paper.commands.v1` | Coordinator → domain | Absolute tick advancement, tagged service probe or absolute resource configuration. Each manager acts only on its own domain. |
| `paper.observations.v1` | Domain → coordinator | Native and normalized readings tied to a run, tick, domain and probe. Transport reports ms; the edge reports µs converted to ms by its manager. |
| `paper.events.v1` | Domain → coordinator | Correlated acknowledgements and application receipts. A repeated command ID must not produce a second resource change. |
| `POST /paper/intents` | Runner → coordinator | Input example `{"run_id":"demo","service_id":"svc","mode":"coordinated","max_latency_ms":100}`. Select the registered transport and edge and derive 60ms and 40ms budgets. |
| `POST /paper/step` | Runner → coordinator | Input example `{"run_id":"demo","tick":0}`. Evaluate at most one action after advancing both domains and observing the same request. End-to-end latency is the edge completion time minus transport ingress time. |
| `POST /paper/recommend` | Coordinator → ENI | Normalized domain observations and budgets. Return candidate (domain, operation, absolute target and value) or a reason for no candidate. Simulator workload, seed and fault label are excluded. |
| Resource HTTP | Domain → native resource | `/advance`, `/observe`, `/apply` manage a run. Workload setup is a separate evaluator-only interface. The edge receives the transport completion timestamp. |
| Failure examples | All | Negative or skipped ticks, unequal probe identities, missing telemetry, stale or conflicting command IDs, abandoned capabilities and broker/ENI loss are distinct conditions. Use local runner records when the broker cannot publish. |

The [experiment protocol](../../../experiments/paper_protocol.json) defines the service target, scenario roster, seeds and recovery confirmation window.
