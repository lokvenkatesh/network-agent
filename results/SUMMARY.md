# Results: December 18, 2026 (Containerlab testbed, 20 Mb/s shaped link)

user1 must download 72.5 MB within 45 s; user2 runs a bulk download at the same time.

| Policy | user1 time | Deadline | user2 avg | Jain raw | Jain weighted | Decision time (median) |
|---|---|---|---|---|---|---|
| static | 61.1 s | missed | 10.14 Mb/s | 0.999 | 0.784 | - |
| rule | 37.5 s | met | 4.33 Mb/s | 0.76 | 0.993 | ~0 ms |
| langgraph (Claude) | 41.7 s | met | 6.87 Mb/s | 0.897 | 0.963 | 3.2 s |

- Equal shares are almost perfectly fair on raw throughput but miss the deadline by 16 s.
- Both deadline-aware policies meet it. The Claude agent finishes closer to the deadline and gives the bulk user 59% more bandwidth than the rule, with a reason logged for every decision.
- The LLM takes about 3.2 s per decision, far above a 200 ms coordination target, so it suits a slower planning loop, with fast rules and guards handling immediate reactions.
