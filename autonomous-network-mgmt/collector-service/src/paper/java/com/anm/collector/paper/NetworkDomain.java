package com.anm.collector.paper;

import com.anm.paper.JsonHttp;
import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.node.ObjectNode;

/** Fixed native operations for the two network-validation domains. */
final class NetworkDomain {
    private final String domain;
    private final JsonHttp.Client resource;
    private final JsonHttp.Client ospf;
    private final JsonHttp.Client ovs;

    NetworkDomain(String domain, JsonHttp.Client resource, int timeout) {
        this.domain = domain;
        this.resource = resource;
        ospf = new JsonHttp.Client("http://127.0.0.1:" + Wire.env("NETWORK_OSPF_PORT", "25121"), timeout);
        ovs = new JsonHttp.Client("http://127.0.0.1:" + Wire.env("NETWORK_OVS_PORT", "25122"), timeout);
    }

    void advertise(ObjectNode capability) {
        capability.put("schema_version", 2);
        capability.putArray("flows").add("A").add("B");
        capability.put("native_latency_unit", "ms");
        if (domain.equals("edge")) {
            capability.remove("min_workers");
            capability.putArray("operations").add("observe_completion");
        } else {
            capability.putArray("allowed_costs").add(100);
        }
    }

    String replyType(String kind) {
        return switch (kind) {
            case "net_register", "net_tick", "net_read" -> "observation";
            case "net_change", "net_security" -> "receipt";
            default -> null;
        };
    }

    ObjectNode handle(ObjectNode request) throws Exception {
        Wire.require(Wire.integer(request, "policy_version") == 2, "invalid_network_version");
        ObjectNode input = Wire.fields(request, "run_id", "tick");
        String type = Wire.text(request, "type");
        if (type.equals("net_tick")) {
            if (domain.equals("edge")) input.set("arrivals", request.required("arrivals"));
            return checked("/v2/advance", input);
        }
        Wire.require(domain.equals("transport"), "wrong_network_domain");
        return switch (type) {
            case "net_register" -> checked("/v2/capabilities", Wire.fields(input, "run_id"));
            case "net_read" -> checked("/v2/readback", input.set("link", request.required("link")));
            case "net_change" -> {
                Wire.mode(Wire.text(request, "mode"));
                Wire.require(request.path("approved").asBoolean(false) && !"observe".equals(Wire.text(request, "mode"))
                        && "A".equals(Wire.text(request, "flow_id")) && Wire.integer(request, "cost") == 100,
                        "unapproved_network_change");
                input.setAll(Wire.fields(request, "command_id", "expected_version", "link", "cost",
                        "observation_id", "recommendation_id"));
                ObjectNode receipt = checked("/v2/apply", input);
                Wire.match(input, receipt, "observation_id", "recommendation_id");
                yield receipt;
            }
            case "net_security" -> security(request);
            default -> throw new IllegalArgumentException("unknown_network_operation");
        };
    }

    private ObjectNode checked(String path, ObjectNode input) throws Exception {
        ObjectNode out = resource.post(path, input);
        Wire.match(input, out, "run_id");
        if (input.has("tick")) Wire.match(input, out, "tick");
        return out;
    }

    private ObjectNode security(ObjectNode r) throws Exception {
        String kind = Wire.text(r, "kind");
        Wire.require(kind.equals("ospf") || kind.equals("ovs"), "unknown_evidence_source");
        ObjectNode event = Wire.fields(r, "run_id", "kind", "operation", "event_key", "command_id", "evidence");
        if (Wire.text(r, "operation").equals("observe")) return event.put("recorded", true);
        Wire.require(r.path("approved").asBoolean(false) && Wire.text(r, "operation").equals("apply_fixed"),
                "unapproved_security_change");
        event.set("ticket", r.required("ticket"));
        ObjectNode response = (kind.equals("ospf") ? ospf : ovs).post("/apply", event);
        Wire.match(event, response, "run_id", "kind", "event_key", "command_id");
        Wire.require(response.path("applied").asBoolean(false) && response.path("device_receipt").isObject(),
                "unconfirmed_security_write");
        return response;
    }
}
