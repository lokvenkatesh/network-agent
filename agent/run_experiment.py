#!/usr/bin/env python3
"""Agent v0: protect a deadline transfer when two users compete for the data server's link.

Scenario
  user1 downloads GGZZ4E.root and must finish within the deadline.
  user2 downloads ZZTo4L.root as a bulk transfer at the same time.
  The data server's outgoing link is shaped to LINK_MBPS with tc HTB, one class per user.

Policies (who decides each user's share of the link)
  static  equal shares, never changed (today's "blind" network)
  rule    deadline math: rate needed = bytes left / time left, with a margin
  llm     Claude reads the status and calls set_rates; the controller enforces limits

Usage (from the repo root, with the lab deployed and setup.sh run):
  python3 agent/run_experiment.py --policy static
  python3 agent/run_experiment.py --policy all          # static, rule, llm in turn
  python3 agent/run_experiment.py --policy rule --simulate   # no lab needed, for testing logic
"""
import argparse, json, os, subprocess, sys, time

LAB = "clab-cms-pilot"
LINK_MBPS = 20.0          # shaped capacity of the data server's link
MAX_SUM = 19.0            # user1 + user2 guaranteed rates (1 Mb/s left for other traffic)
MIN_RATE = 1.0
DEADLINE_S = 45.0
WEIGHTS = {"user1": 3.0, "user2": 1.0}   # priority weights for the weighted Jain index
PAYLOAD = 0.94     # share of counted bytes that is file data (the rest is headers and resends)
FLOOR = 0.03       # never treat more than 97% of the file as done until curl reports it finished

def jain(xs):
    """Jain's fairness index: 1.0 when all values are equal."""
    return sum(xs) ** 2 / (len(xs) * sum(v * v for v in xs)) if any(xs) else 0.0
USERS = {
    "user1": {"ip": "192.168.13.10", "cls": "1:10", "file": "GGZZ4E.root"},   # deadline
    "user2": {"ip": "192.168.14.10", "cls": "1:20", "file": "ZZTo4L.root"},   # bulk
}
SERVER = "192.168.23.10"
HELPER = f"{LAB}-tchelper"

def sh(cmd, check=True):
    r = subprocess.run(cmd, shell=True, capture_output=True, text=True)
    if check and r.returncode:
        raise RuntimeError(f"{cmd}\n{r.stderr}")
    return r.stdout

# ---------------- the network: eyes and hands ----------------
class Lab:
    """Real lab: tc HTB on the data server's eth1, set from a helper container in its namespace."""
    def __init__(self):
        sh(f"docker rm -f {HELPER}", check=False)
        sh(f"docker run -d --name {HELPER} --net container:{LAB}-dataserver --cap-add NET_ADMIN "
           f"nicolaka/netshoot sleep infinity")
        self.tc("qdisc del dev eth1 root", check=False)
        self.tc("qdisc add dev eth1 root handle 1: htb default 30")
        self.tc(f"class add dev eth1 parent 1: classid 1:1 htb rate {LINK_MBPS}mbit ceil {LINK_MBPS}mbit")
        for u in USERS.values():
            self.tc(f"class add dev eth1 parent 1:1 classid {u['cls']} htb rate 9mbit ceil {LINK_MBPS}mbit")
            self.tc(f"filter add dev eth1 parent 1: protocol ip prio 1 u32 match ip dst {u['ip']}/32 flowid {u['cls']}")
        self.tc(f"class add dev eth1 parent 1:1 classid 1:30 htb rate 1mbit ceil {LINK_MBPS}mbit")

    def tc(self, args, check=True):
        return sh(f"docker exec {HELPER} tc {args}", check)

    def set_rates(self, r1, r2):
        self.tc(f"class change dev eth1 parent 1:1 classid 1:10 htb rate {r1:.2f}mbit ceil {LINK_MBPS}mbit")
        self.tc(f"class change dev eth1 parent 1:1 classid 1:20 htb rate {r2:.2f}mbit ceil {LINK_MBPS}mbit")

    def bytes_sent(self):
        """Bytes sent per class, from tc counters (telemetry)."""
        out, cur, res = self.tc("-s class show dev eth1"), None, {}
        for line in out.splitlines():
            parts = line.split()
            if line.startswith("class htb"):
                cur = parts[2]
            elif parts[:1] == ["Sent"] and cur:
                res[cur] = int(parts[1])
        return {name: res.get(u["cls"], 0) for name, u in USERS.items()}

    def start(self):
        for name, u in USERS.items():
            url = f"http://{SERVER}/data/{u['file']}"
            sh(f"docker exec {LAB}-{name} sh -c 'rm -f /tmp/res /tmp/curl.pid'")
            sh(f"docker exec -d {LAB}-{name} sh -c \"curl -s -o /dev/null -w '%{{time_total}}' {url} > /tmp/res & "
               f"echo $! > /tmp/curl.pid; wait\"")

    def done(self, name):
        return sh(f"docker exec {LAB}-{name} sh -c 'cat /tmp/res 2>/dev/null'", check=False).strip() != ""

    def finish_time(self, name):
        return float(sh(f"docker exec {LAB}-{name} cat /tmp/res").strip())

    def stop(self):
        sh(f"docker exec {LAB}-user2 sh -c 'kill $(cat /tmp/curl.pid) 2>/dev/null'", check=False)
        self.tc("qdisc del dev eth1 root", check=False)
        sh(f"docker rm -f {HELPER}", check=False)

class SimLab:
    """Simple simulation of HTB sharing, to test the policies without Docker."""
    def __init__(self, size1):
        self.size1, self.r = size1, {"user1": 9.0, "user2": 9.0}
        self.sent = {"user1": 0.0, "user2": 0.0}; self.t0 = None; self.last = None; self.t1 = None
    def set_rates(self, r1, r2): self._tick(); self.r = {"user1": r1, "user2": r2}
    def _tick(self):
        if self.last is None: return
        now = time.monotonic(); dt = now - self.last; self.last = now
        active = [u for u in self.r if not (u == "user1" and self.sent["user1"] >= self.size1)]
        spare = LINK_MBPS * 0.95 - sum(self.r[u] for u in active)   # 5% protocol overhead
        for u in active:
            share = self.r[u] + max(spare, 0) * self.r[u] / max(sum(self.r[v] for v in active), 1e-9)
            self.sent[u] += share * 1e6 / 8 * dt
        if self.t1 is None and self.sent["user1"] >= self.size1: self.t1 = now - self.t0
    def bytes_sent(self): self._tick(); return {u: int(b) for u, b in self.sent.items()}
    def start(self): self.t0 = self.last = time.monotonic()
    def done(self, name): self._tick(); return self.t1 is not None
    def finish_time(self, name): return self.t1
    def stop(self): pass

# ---------------- the deciders ----------------
def clamp(r1, r2):
    """Guard-rail outside the model: each rate >= MIN_RATE, total <= MAX_SUM."""
    r1 = max(MIN_RATE, min(r1, MAX_SUM - MIN_RATE)); r2 = max(MIN_RATE, min(r2, MAX_SUM - r1))
    return round(r1, 2), round(r2, 2)

def policy_static(status):
    return MAX_SUM / 2, MAX_SUM / 2, "equal shares"

def policy_rule(status):
    u1 = status["user1"]
    # aim to finish 15% of the deadline early, and allow ~8% for protocol overhead
    target_left = status["time_left_s"] - 0.15 * status["deadline_s"]
    need = u1["remaining_MB"] * 8 / max(target_left, 1) * 1.08
    return need, MAX_SUM - need, f"user1 needs {need:.1f} Mb/s to finish early"

SYSTEM = f"""You control bandwidth on a shared {LINK_MBPS:g} Mb/s link for a physics data testbed.
user1 is downloading a file for an analysis that must finish before its deadline.
user2 is a bulk transfer with no deadline.
Every few seconds you get the current status and must call set_rates once.
Goal: make sure user1 finishes before the deadline with a safe margin, and give user2 as much bandwidth as possible.
Constraints: each rate at least {MIN_RATE:g} Mb/s; user1_mbps + user2_mbps at most {MAX_SUM:g}.
Measured rates run about 5% below assigned rates because of protocol overhead.
Always respond by calling the set_rates tool exactly once."""

TOOL = {
    "name": "set_rates",
    "description": "Set the guaranteed bandwidth for each user on the shared link.",
    "input_schema": {"type": "object", "properties": {
        "user1_mbps": {"type": "number", "description": "Guaranteed rate for user1 (deadline transfer)"},
        "user2_mbps": {"type": "number", "description": "Guaranteed rate for user2 (bulk transfer)"},
        "reason": {"type": "string", "description": "One short sentence explaining the decision"}},
        "required": ["user1_mbps", "user2_mbps", "reason"]},
}

def make_policy_langgraph():
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Set your key first: export ANTHROPIC_API_KEY=...")
    from langgraph_agent import build_agent
    return build_agent(SYSTEM, TOOL, clamp, max_total=MAX_SUM)

def make_policy_llm():
    try:
        import anthropic
    except ImportError:
        sys.exit("Install the SDK first: pip install anthropic")
    if not os.environ.get("ANTHROPIC_API_KEY"):
        sys.exit("Set your key first: export ANTHROPIC_API_KEY=...")
    client = anthropic.Anthropic()
    model = os.environ.get("AGENT_MODEL", "claude-sonnet-5-5")
    def decide(status):
        msg = client.messages.create(
            model=model, max_tokens=2048, system=SYSTEM, tools=[TOOL],
            messages=[{"role": "user", "content": "Status:\n" + json.dumps(status, indent=1)}])
        call = next((b for b in msg.content if b.type == "tool_use"), None)
        if call is None:
            return status["user1"]["assigned_mbps"], status["user2"]["assigned_mbps"], "no tool call; kept current rates"
        r1 = call.input.get("user1_mbps", status["user1"]["assigned_mbps"])
        return r1, call.input.get("user2_mbps", MAX_SUM - r1), call.input.get("reason", "") or "(no reason given)"
    return decide

# ---------------- one run ----------------
def run(policy_name, simulate):
    size1 = os.path.getsize(os.path.join("data", USERS["user1"]["file"]))
    decide = {"static": policy_static, "rule": policy_rule}.get(policy_name) or \
        (make_policy_langgraph() if policy_name == "langgraph" else make_policy_llm())
    every = {"static": 1e9, "rule": 2.0, "llm": 5.0, "langgraph": 5.0}[policy_name]
    lab = SimLab(size1) if simulate else Lab()
    log, latencies, assigned = [], [], clamp(MAX_SUM / 2, MAX_SUM / 2)
    lab.set_rates(*assigned)
    print(f"\n== {policy_name}: user1 needs {size1/1e6:.1f} MB within {DEADLINE_S:g} s, sharing {LINK_MBPS:g} Mb/s with user2")
    lab.start(); t0 = time.monotonic(); prev, prev_t, last_decision = lab.bytes_sent(), t0, -1e9
    try:
        while True:
            time.sleep(1.0)
            now = time.monotonic(); el = now - t0
            sent = lab.bytes_sent()
            rate = {u: (sent[u] - prev[u]) * 8 / 1e6 / (now - prev_t) for u in USERS}
            prev, prev_t = sent, now
            if lab.done("user1") or el > 3 * DEADLINE_S:
                break
            status = {"elapsed_s": round(el, 1), "deadline_s": DEADLINE_S, "time_left_s": round(DEADLINE_S - el, 1),
                      "link_capacity_mbps": LINK_MBPS,
                      "user1": {"remaining_MB": round(max(size1 - PAYLOAD * sent["user1"], FLOOR * size1) / 1e6, 2),
                                "measured_mbps": round(rate["user1"], 2), "assigned_mbps": assigned[0]},
                      "user2": {"measured_mbps": round(rate["user2"], 2), "assigned_mbps": assigned[1]}}
            line = f"t={el:5.1f}s  user1 {status['user1']['remaining_MB']:6.1f} MB left @ {rate['user1']:5.1f} Mb/s   user2 @ {rate['user2']:5.1f} Mb/s"
            if el - last_decision >= every:
                t_dec = time.perf_counter()
                out = decide(status)
                r1, r2, why = out[:3]
                lat = out[3] if len(out) > 3 else round((time.perf_counter() - t_dec) * 1000, 1)
                latencies.append(lat)
                assigned = clamp(r1, r2); lab.set_rates(*assigned); last_decision = el
                line += f"   -> set {assigned[0]}/{assigned[1]}  ({why})"
                log.append({"t": round(el, 1), "status": status, "set": assigned, "reason": why, "decision_ms": lat})
            print(line)
        t1 = lab.finish_time("user1") if lab.done("user1") else None
        el = time.monotonic() - t0
        final = lab.bytes_sent()
        user2_mbps = final["user2"] * 8 / 1e6 / el
        both = t1 or el
        x = [min(final["user1"], size1) * 8 / 1e6 / both, final["user2"] * 8 / 1e6 / el]
    finally:
        lab.stop()
    w = [WEIGHTS["user1"], WEIGHTS["user2"]]
    res = {"policy": policy_name,
           "jain_raw": round(jain(x), 3), "jain_weighted": round(jain([x[0] / w[0], x[1] / w[1]]), 3),
           "decision_ms_median": round(sorted(latencies)[len(latencies) // 2], 1) if latencies else None, "user1_time_s": round(t1, 1) if t1 else None, "deadline_s": DEADLINE_S,
           "deadline_met": bool(t1 and t1 <= DEADLINE_S), "user2_avg_mbps": round(user2_mbps, 2),
           "decisions": len(log), "simulated": simulate, "log": log}
    print(f"   user1 finished in {res['user1_time_s']} s (deadline {DEADLINE_S:g} s): "
          f"{'MET' if res['deadline_met'] else 'MISSED'};  user2 averaged {res['user2_avg_mbps']} Mb/s")
    return res

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--policy", choices=["static", "rule", "llm", "langgraph", "all"], default="static")
    ap.add_argument("--simulate", action="store_true", help="no Docker: simulate the shared link")
    a = ap.parse_args()
    names = ["static", "rule", "langgraph"] if a.policy == "all" else [a.policy]
    results = []
    for n in names:
        results.append(run(n, a.simulate))
        if not a.simulate and n != names[-1]:
            time.sleep(3)
    os.makedirs("results", exist_ok=True)
    out = f"results/agent-{time.strftime('%Y%m%d-%H%M%S')}{'-sim' if a.simulate else ''}.json"
    json.dump(results, open(out, "w"), indent=1)
    print("\n| Policy | user1 time | Deadline | user2 avg | Jain raw | Jain weighted | Decision time (median) |\n|---|---|---|---|---|---|---|")
    for r in results:
        dm = f"{r['decision_ms_median']} ms" if r['decision_ms_median'] is not None else "-"
        print(f"| {r['policy']} | {r['user1_time_s']} s | {'met' if r['deadline_met'] else 'missed'} | {r['user2_avg_mbps']} Mb/s | {r['jain_raw']} | {r['jain_weighted']} | {dm} |")
    print(f"\nSaved {out}")

if __name__ == "__main__":
    main()
