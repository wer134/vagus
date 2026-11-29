"""Stateless ENI budget recommendation service for normalized paper-profile observations."""

import os
import sys
from pathlib import Path

from topology import BYPASS_COST, LINKS, OSPF_COSTS

# These processes share the HTTP envelope but have independent control surfaces.
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from simulation.paper_http import ApiError, integer, make_server, mapping, number


def recommend(body):
    mapping(body, "request")
    budgets = mapping(body.get("budgets"), "budgets")
    observations = mapping(body.get("observations"), "observations")
    context = {key: body[key] for key in ("run_id", "service_id", "tick", "probe_id", "policy_version")
               if key in body}
    candidates = []
    evidence = {}
    for domain in ("transport", "edge"):
        budget = number(budgets.get(domain), f"{domain} budget")
        if budget == 0:
            raise ApiError("domain budgets must be positive")
        observation = observations.get(domain)
        if observation is None:
            continue
        mapping(observation, f"{domain} observation")
        if observation.get("domain", domain) != domain:
            raise ApiError("observation labeled with another domain")
        for key in ("run_id", "service_id", "tick", "probe_id", "policy_version"):
            if key in observation:
                if key in context and observation[key] != context[key]:
                    raise ApiError(f"mixed {key} in recommendation input")
                context[key] = observation[key]
        if observation.get("missing") is True:
            continue
        latency = number(observation.get("latency_ms"), f"{domain} latency_ms")
        if domain == "transport":
            target = observation.get("link")
            cost = integer(observation.get("cost"), "cost", 1)
            if target not in LINKS or cost not in OSPF_COSTS:
                raise ApiError("unknown observed link or cost")
            allowed = observation.get("allowed_costs", OSPF_COSTS)
            if not isinstance(allowed, (tuple, list)):
                raise ApiError("allowed_costs must be an array")
            actionable = cost < BYPASS_COST and BYPASS_COST in allowed
            operation, value = "set_link_cost", BYPASS_COST
        else:
            target = observation.get("pool", "pool")
            workers = integer(observation.get("workers"), "workers", 1)
            maximum = integer(observation.get("max_workers"), "max_workers", 1)
            if target != "pool" or workers > maximum:
                raise ApiError("unknown pool or inconsistent worker count")
            actionable = workers < maximum
            operation, value = "set_worker_count", workers + 1
        ratio = (latency - budget) / budget
        evidence[domain] = {"latency_ms": latency, "budget_ms": budget,
                            "relative_excess": ratio, "at_limit": not actionable}
        if latency > budget and actionable:
            candidates.append((ratio, {"domain": domain, "operation": operation,
                                       "target": target, "value": value}))
    if candidates:
        # Transport is inspected first. Python's max preserves the first equal score.
        _, candidate = max(candidates, key=lambda item: item[0])
        reason = candidate["domain"] + "_budget_exceeded"
    else:
        candidate = None
        if not evidence:
            reason = "no_observation"
        elif any(item["relative_excess"] > 0 for item in evidence.values()):
            reason = "resource_limit"
        else:
            reason = "within_budget"
    return {"candidate": candidate, "reason": reason, "evidence": evidence}


def network_recommend(body):
    required = {"run_id", "tick", "probe_id", "flow_id", "link", "cost", "links", "transport_ms", "budget_ms"}
    if set(body) != required or body["flow_id"] != "A":
        raise ApiError("request must contain only a managed flow observation")
    if not isinstance(body["links"], list) or body["link"] not in body["links"]:
        raise ApiError("observed link was not registered")
    cost = integer(body["cost"], "cost", 1)
    delay = number(body["transport_ms"], "transport_ms")
    budget = number(body["budget_ms"], "budget_ms")
    if cost not in OSPF_COSTS or not budget:
        raise ApiError("invalid link cost or budget")
    result = {key: body[key] for key in ("run_id", "tick", "probe_id", "flow_id")}
    candidate = None
    reason = "within_budget"
    if delay > budget:
        reason = "resource_limit"
        if cost < BYPASS_COST:
            reason = "transport_budget_exceeded"
            candidate = {"link": body["link"], "cost": BYPASS_COST}
    return dict(result, candidate=candidate, reason=reason,
                recommendation_id=f"{body['probe_id']}/advice/{body['tick']}")


def dispatch(path, body):
    if path == "/v2/recommend":
        return network_recommend(body)
    if path != "/paper/recommend":
        raise ApiError("unknown endpoint", 404)
    return recommend(body)


if __name__ == "__main__":
    host = os.environ.get("PAPER_HOST", "127.0.0.1")
    port = int(os.environ.get("PAPER_PORT", "18000"))
    with make_server(host, port, {"status": "ok", "service": "eni"}, dispatch) as server:
        server.serve_forever()
