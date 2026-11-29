package com.anm.collector.paper;

import com.anm.paper.JsonHttp;
import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;

/** Translates one resource's native observation and approved absolute write. */
final class DomainAdapter {
    private DomainAdapter() {}

    static ObjectNode advance(String domain, int previousTick, ObjectNode request, JsonHttp.Client resource) throws Exception {
        int target = Wire.integer(request, "tick");
        Wire.require(target > previousTick, "tick_did_not_advance");
        ObjectNode body = Wire.fields(request, "run_id", "tick");
        ObjectNode response;
        // A withdrawn or unavailable domain can rejoin. Its resource consumes each skipped tick's
        // offered workload. No observation, action or retrospective service verdict is synthesized.
        int next = previousTick;
        do {
            body.put("tick", ++next);
            response = resource.post("/advance", body);
            Wire.match(body, response, "run_id", "tick");
            Wire.require(domain.equals(Wire.text(response, "domain")), "wrong_resource_domain");
        } while (next < target);
        return response;
    }

    static ObjectNode observe(String domain, ObjectNode request, ObjectNode raw) {
        Wire.match(request, raw, "run_id", "tick", "probe_id");
        Wire.require(domain.equals(raw.path("domain").asText(domain)), "wrong_resource_domain");
        ObjectNode result = Wire.fields(request, Wire.CORRELATION);
        result.put("domain", domain).set("raw", raw);
        double budget = Wire.number(request.required("budgets"), domain);
        result.put("budget_ms", budget);
        if (raw.path("missing").asBoolean(false)) {
            return result.put("missing", true).putNull("latency_ms").putNull("within_budget");
        }
        double latency;
        if (domain.equals("edge")) {
            latency = Wire.number(raw, "delay_us") / 1000.0;
            Wire.require(Math.abs(Wire.number(raw, "ingress_ms") - Wire.number(request, "arrival_ms")) < 0.000002,
                    "discontinuous_probe_arrival");
            int workers = Wire.integer(raw, "workers");
            int maximum = Wire.integer(raw, "max_workers");
            Wire.require(workers >= 1 && maximum >= workers, "invalid_worker_observation");
            result.put("workers", workers).put("max_workers", maximum).put("pool", raw.path("pool").asText("pool"));
        } else {
            latency = Wire.number(raw, "delay_ms");
            result.put("link", Wire.text(raw, "link")).put("cost", Wire.integer(raw, "cost"));
            result.set("allowed_costs", Wire.JSON.valueToTree(Wire.COSTS));
        }
        double interval = Wire.number(raw, "exit_ms") - Wire.number(raw, "ingress_ms");
        Wire.require(latency >= 0 && Math.abs(interval - latency) < 0.002, "invalid_probe_duration");
        return result.put("missing", false).put("latency_ms", latency).put("within_budget", latency <= budget);
    }

    static ObjectNode command(String domain, ObjectNode request, JsonNode observation) {
        Wire.require(request.path("approved").isBoolean() && request.get("approved").booleanValue(), "approval_required");
        Wire.require(domain.equals(request.path("domain").asText()), "wrong_domain");
        Wire.match(observation, request, Wire.CORRELATION);
        Wire.validateAction(request, observation, Wire.capability(domain));
        Wire.text(request, "command_id");
        return Wire.fields(request, "run_id", "tick", "command_id", "operation", "target", "value");
    }
}
