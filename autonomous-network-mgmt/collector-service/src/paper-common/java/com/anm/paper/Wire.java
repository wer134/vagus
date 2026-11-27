package com.anm.paper;

import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;

import java.util.List;
import java.util.Set;

/** JSON fields shared by the isolated paper applications. */
public final class Wire {
    public static final ObjectMapper JSON = new ObjectMapper();
    public static final List<String> DOMAINS = List.of("transport", "edge");
    public static final int POLICY_VERSION = 1;
    public static final List<Integer> COSTS = List.of(10, 20, 50, 100, 200);
    public static final String[] CORRELATION = {"run_id", "service_id", "tick", "probe_id", "policy_version"};
    private static final Set<String> MODES = Set.of("observe", "local", "coordinated");

    private Wire() {}

    public static ObjectNode object() { return JSON.createObjectNode(); }

    public static ObjectNode fields(JsonNode source, String... names) {
        ObjectNode result = object();
        for (String name : names) {
            result.set(name, source.required(name));
        }
        return result;
    }

    public static ObjectNode asObject(JsonNode node) {
        require(node instanceof ObjectNode, "expected_json_object");
        return (ObjectNode) node;
    }

    public static String text(JsonNode node, String key) {
        JsonNode value = node.path(key);
        require(value.isTextual() && !value.textValue().isBlank(), "invalid_" + key);
        return value.textValue();
    }

    public static int integer(JsonNode node, String key) {
        JsonNode value = node.path(key);
        require(value.isIntegralNumber() && value.canConvertToInt(), "invalid_" + key);
        return value.intValue();
    }

    public static double number(JsonNode node, String key) {
        JsonNode value = node.path(key);
        require(value.isNumber() && Double.isFinite(value.doubleValue()), "invalid_" + key);
        return value.doubleValue();
    }

    public static void require(boolean condition, String message) {
        if (!condition) throw new IllegalArgumentException(message);
    }

    public static void match(JsonNode expected, JsonNode actual, String... names) {
        for (String key : names) {
            require(expected.hasNonNull(key) && expected.get(key).equals(actual.path(key)), "mismatched_" + key);
        }
    }

    public static void mode(String mode) {
        require(MODES.contains(mode), "invalid_mode");
    }

    public static ObjectNode capability(String domain) {
        require(DOMAINS.contains(domain), "invalid_domain");
        ObjectNode capability = object().put("domain", domain).put("schema_version", 1);
        capability.putArray("operations").add(domain.equals("edge") ? "set_worker_count" : "set_link_cost");
        if (domain.equals("transport")) {
            capability.set("allowed_costs", JSON.valueToTree(COSTS));
            capability.put("native_latency_unit", "ms");
        } else {
            capability.put("min_workers", 1).put("native_latency_unit", "us");
        }
        return capability;
    }

    public static void validateAction(JsonNode candidate, JsonNode observation, JsonNode capability) {
        String domain = text(candidate, "domain");
        require(DOMAINS.contains(domain) && capability.isObject() && observation.isObject(), "capability_missing");
        require(domain.equals(observation.path("domain").asText()), "wrong_domain");
        String operation = text(candidate, "operation");
        boolean advertised = false;
        for (JsonNode supported : capability.path("operations")) {
            if (operation.equals(supported.asText())) advertised = true;
        }
        require(advertised, "operation_unavailable");
        int value = integer(candidate, "value");
        String target = text(candidate, "target");
        if (domain.equals("transport")) {
            require(operation.equals("set_link_cost") && target.equals(text(observation, "link")), "invalid_link_target");
            require(COSTS.contains(value) && value != integer(observation, "cost"), "invalid_link_cost");
        } else {
            require(operation.equals("set_worker_count") && target.equals(text(observation, "pool")), "invalid_pool_target");
            require(value >= 1 && value <= integer(observation, "max_workers") && value != integer(observation, "workers"),
                    "invalid_worker_count");
        }
    }

    public static String env(String key, String fallback) { return System.getenv().getOrDefault(key, fallback); }

    public static int timeout() {
        int timeout = Integer.parseInt(env("PAPER_TIMEOUT_MS", "5000"));
        require(timeout >= 200, "PAPER_TIMEOUT_MS must be at least 200");
        return timeout;
    }
}
