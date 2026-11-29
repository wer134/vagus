package com.anm.orchestrator.paper;

import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ObjectNode;

final class ServicePolicy {
    private ServicePolicy() {}

    static ObjectNode budgets(double target, double transportShare) {
        Wire.require(Double.isFinite(target) && target > 0, "invalid_max_latency_ms");
        Wire.require(transportShare > 0 && transportShare < 1, "invalid_transport_share");
        double transport = target * transportShare;
        Wire.require(transport > 0 && target - transport > 0, "invalid_domain_budgets");
        return Wire.object().put("transport", transport).put("edge", target - transport);
    }

    static double elapsed(ObjectNode transport, ObjectNode edge) {
        Wire.match(transport, edge, Wire.CORRELATION);
        JsonNode first = transport.required("raw");
        JsonNode last = edge.required("raw");
        Wire.match(transport, first, "run_id", "tick", "probe_id");
        Wire.match(edge, last, "run_id", "tick", "probe_id");
        Wire.require(Math.abs(Wire.number(first, "exit_ms") - Wire.number(last, "ingress_ms")) < 0.000002,
                "discontinuous_service_probe");
        Wire.number(last, "exit_ms");
        Wire.number(first, "ingress_ms");
        // Native logical timestamps have microsecond resolution. Decimal subtraction keeps an
        // exactly-on-budget request on the boundary even when its binary double is inexact.
        double elapsed = last.required("exit_ms").decimalValue()
                .subtract(first.required("ingress_ms").decimalValue()).doubleValue();
        Wire.require(elapsed >= 0 && Double.isFinite(elapsed), "invalid_service_duration");
        return elapsed;
    }

    static ObjectNode eniRequest(ObjectNode step) {
        ObjectNode input = Wire.fields(step, Wire.CORRELATION);
        input.set("budgets", step.required("budgets"));
        ObjectNode normalized = input.putObject("observations");
        for (String domain : Wire.DOMAINS) {
            JsonNode observation = step.required("observations").required(domain);
            ObjectNode sample = Wire.fields(observation, Wire.CORRELATION);
            sample.setAll(Wire.fields(observation, "domain", "latency_ms"));
            if (domain.equals("transport")) sample.setAll(Wire.fields(observation, "link", "cost", "allowed_costs"));
            else sample.setAll(Wire.fields(observation, "pool", "workers", "max_workers"));
            normalized.set(domain, sample);
        }
        return input;
    }

    static ObjectNode approve(String mode, double elapsed, double target, JsonNode candidate,
                              JsonNode observations, JsonNode capabilities) {
        String reason = "approved";
        if (candidate == null || candidate.isNull()) {
            reason = "no_candidate";
        } else if ("observe".equals(mode)) {
            reason = "observation_only";
        } else if ("coordinated".equals(mode) && elapsed <= target) {
            reason = "service_goal_met";
        } else {
            try {
                Wire.mode(mode);
                String domain = Wire.text(candidate, "domain");
                JsonNode observation = observations.path(domain);
                for (String field : Wire.CORRELATION) {
                    if (candidate.has(field)) Wire.match(observation, candidate, field);
                }
                Wire.validateAction(candidate, observation, capabilities.path(domain));
            } catch (IllegalArgumentException e) {
                reason = e.getMessage();
            }
        }
        return Wire.object().put("approved", "approved".equals(reason)).put("reason", reason);
    }
}
