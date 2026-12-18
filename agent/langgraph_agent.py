"""LangGraph version of the LLM policy: the network agent as a small graph.

    observe (status in) -> reason (Claude calls set_rates) -> guard (clamp to safe limits) -> decision out

The runner in run_experiment.py still does the observe/act loop on the lab every second;
this graph is called each time the agent should decide. The guard sits outside the model,
so a bad answer can never break the link.
"""
import json, os, time
from typing import TypedDict

from langgraph.graph import StateGraph, START, END


class AgentState(TypedDict, total=False):
    status: dict          # what the agent sees (from tc counters)
    proposed: tuple       # (user1_mbps, user2_mbps) from the model
    reason: str           # the model's one-sentence explanation
    decision: tuple       # after the guard
    latency_ms: float     # time spent in the model call


def build_agent(system_prompt, tool, clamp, model=None, max_total=19.0):
    """Return decide(status) -> (r1, r2, reason, latency_ms). `model` can be injected for tests."""
    if model is None:
        from langchain_anthropic import ChatAnthropic
        model = ChatAnthropic(model=os.environ.get("AGENT_MODEL", "claude-sonnet-5-5"), max_tokens=2048)
    llm = model.bind_tools([tool])   # tool use is not forced (some models reject forced tool_choice)

    def reason(state: AgentState) -> AgentState:
        t0 = time.perf_counter()
        msg = llm.invoke([("system", system_prompt),
                          ("human", "Status:\n" + json.dumps(state["status"], indent=1))])
        latency = round((time.perf_counter() - t0) * 1000, 1)
        calls = getattr(msg, "tool_calls", None) or []
        if not calls:   # the model answered without calling set_rates: keep the current rates
            cur = state["status"]
            return {"proposed": (cur["user1"]["assigned_mbps"], cur["user2"]["assigned_mbps"]),
                    "reason": "no tool call; kept current rates", "latency_ms": latency}
        call = calls[0]["args"]
        cur = state["status"]
        r1 = float(call.get("user1_mbps", cur["user1"]["assigned_mbps"]))
        r2 = float(call.get("user2_mbps", max_total - r1))      # missing field: give user2 the rest
        return {"proposed": (r1, r2), "reason": call.get("reason", "") or "(no reason given)",
                "latency_ms": latency}

    def guard(state: AgentState) -> AgentState:
        return {"decision": clamp(*state["proposed"])}

    g = StateGraph(AgentState)
    g.add_node("reason", reason)
    g.add_node("guard", guard)
    g.add_edge(START, "reason")
    g.add_edge("reason", "guard")
    g.add_edge("guard", END)
    graph = g.compile()

    def decide(status):
        out = graph.invoke({"status": status})
        return (*out["decision"], out["reason"], out["latency_ms"])
    return decide
