# Load test: gateway overhead (NFR-PERF-001)

Target: the gateway adds less than 20 ms at p95 to a non-streaming call, agent time excluded, **in the lab**. The numbers below are from a developer PC and a CI runner. The lab has not been measured.

```bash
uv run python scripts/load_test.py                                          # in-memory stores
uv run python scripts/load_test.py --database-url postgresql+asyncpg://…    # an empty database
```

The script starts the echo agent and the gateway and sends `SendMessage` at fixed rates. Token check, allow-list, admission, DLP, ownership and audit are all on. `overhead` is the gateway's request span minus its downstream span. CI runs it with PostgreSQL in the `load` job and writes the table to the job summary. The numbers do not fail the build, because shared runners are noisy.

## Results, 2026-12-22

CI runner, Linux, 4 CPUs, PostgreSQL 18 and audit hash chain:

| Calls per second | Overhead p50 | Overhead p95 | Overhead p99 |
| ---: | ---: | ---: | ---: |
| 10 | 9.6 ms | 10.4 ms | 45.3 ms |
| 40 | 8.1 ms | 9.1 ms | 24.1 ms |
| 80 | 12.9 ms | 63.5 ms | 118.8 ms |

Windows PC, 4 CPUs, in-memory stores:

| Calls per second | Overhead p50 | Overhead p95 | Overhead p99 |
| ---: | ---: | ---: | ---: |
| 10 | 2.0 ms | 4.8 ms | 10.8 ms |
| 40 | 2.0 ms | 4.2 ms | 8.7 ms |

## Reading them

- With PostgreSQL the target is met at 10 and 40 calls per second and missed at 80. There the machine was at its limit: the most it reached in this run was 82 calls per second.
- The load generator, agent, gateway and database shared the 4 CPUs, so the gateway alone would go further.
- The default limits allow 10 calls per second to one agent (`A2AGW_AGENT_RATE`), well inside the range that meets the target.
- Each rate was measured for 8 seconds, so p99 at 10 calls per second is one call out of 80.

## In the lab

The lab gateway has half a CPU, and its database is a network hop away, so its numbers will be higher. A load run there costs container time and needs the owner's approval first. The script has no option to call a deployment.
