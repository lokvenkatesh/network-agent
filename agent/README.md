# Network agent: protect a deadline transfer

Two users download different files from the data server at the same time, through a link shaped to 20 Mb/s with tc HTB (one class per user). **user1** downloads `GGZZ4E.root` (about 72 MB) and must finish within **45 s**; **user2** downloads `ZZTo4L.root` as a bulk transfer.

## Policies

| Policy | How it decides |
|---|---|
| `static` | Equal shares, never changed (today's blind network) |
| `rule` | Deadline math: bytes left ÷ time left, aiming to finish early |
| `langgraph` | A LangGraph agent: Claude reads the status every 5 s and calls `set_rates`; a guard node clamps the answer |
| `llm` | The same, calling the Claude API directly (no LangGraph) |

```
observe (tc counters, every 1 s) ─► reason (Claude → set_rates) ─► guard (clamp) ─► act (tc HTB)
```

The guard sits outside the model (each rate at least 1 Mb/s, total at most 19 Mb/s), so a bad answer can't break the link. The same `set_rates` tool could later be given to FreeHand.

## Metrics per run

- **Deadline met** and user1's finish time
- **user2's average rate**
- **Jain's fairness index**, raw and priority-weighted (user1 weight 3, user2 weight 1)
- **Median decision time** (model call only), for the Gate 2 coordination-latency question

## Run

With the lab deployed and `./setup.sh` done:

```bash
cp <path>/GGZZ4E.root data/
pip install anthropic langgraph langchain-anthropic
export ANTHROPIC_API_KEY=...
python3 agent/run_experiment.py --policy all        # static, rule, langgraph
```

Other options: `--policy rule --simulate` (no Docker), `AGENT_MODEL=claude-haiku-5-5` (cheaper model). Results are saved to `results/agent-<time>.json`.

## Simulation check

| Policy | user1 time | Deadline | Jain raw | Jain weighted |
|---|---|---|---|---|
| static | 61 s | missed | 1.00 | 0.80 |
| rule | 39 s | met | 0.75 | 0.99 |

Equal shares look perfectly fair on raw throughput but miss the deadline; the deadline-aware policy looks less fair on raw throughput but is fair once priority is taken into account.
