package com.anm.orchestrator.paper;

import com.anm.paper.JsonHttp;
import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;

import java.io.IOException;
import java.nio.file.Files;
import java.nio.file.Path;
import java.nio.file.StandardCopyOption;
import java.util.HashSet;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.zip.GZIPInputStream;
import java.util.zip.GZIPOutputStream;

/** Two-flow profile. Only verified completed A probes are visible to its policy. */
final class NetworkCoordinator {
    private final CoordinatorFabric fabric;
    private final JsonHttp.Client eni;
    private final Path store;
    private final Map<String, Object> locks = new ConcurrentHashMap<>();

    NetworkCoordinator(CoordinatorFabric fabric, JsonHttp.Client eni) throws IOException {
        this.fabric = fabric;
        this.eni = eni;
        store = Path.of(Wire.env("NETWORK_COORD_STATE", "network-state"));
        Files.createDirectories(store);
    }

    void mount(HttpServer server) {
        JsonHttp.route(server, "/v2/intents", "POST", this::intent);
        JsonHttp.route(server, "/v2/step", "POST", this::step);
        JsonHttp.route(server, "/v2/security", "POST", this::security);
    }

    private static String runId(ObjectNode body) {
        String id = Wire.text(body, "run_id");
        Wire.require(id.matches("[A-Za-z0-9_-]{1,128}"), "invalid_network_run_id");
        return id;
    }

    private static ObjectNode envelope(String id, int tick, String type, String domain) {
        return Wire.object().put("run_id", id).put("tick", tick).put("service_id", "svc")
                .put("probe_id", id + "/boundary/" + tick).put("policy_version", 2)
                .put("domain", domain).put("type", type);
    }

    private ObjectNode exchange(ObjectNode command, String reply, ArrayNode audit) throws Exception {
        String domain = Wire.text(command, "domain");
        ObjectNode replies = fabric.exchange(command, reply, List.of(domain), audit);
        JsonNode record = replies.required(domain);
        if (!record.path("ok").asBoolean()) throw new IOException(record.path("error").asText("domain_error"));
        return Wire.asObject(record.required("payload"));
    }

    private static void save(Path target, ObjectNode value) throws IOException {
        Path temp = Files.createTempFile(target.getParent(), "record-", ".tmp");
        try {
            try (var out = new GZIPOutputStream(Files.newOutputStream(temp))) { Wire.JSON.writeValue(out, value); }
            Files.move(temp, target, StandardCopyOption.ATOMIC_MOVE);
        } finally { Files.deleteIfExists(temp); }
    }

    private static ObjectNode read(Path path) throws IOException {
        try (var in = new GZIPInputStream(Files.newInputStream(path))) { return Wire.asObject(Wire.JSON.readTree(in)); }
    }

    private ObjectNode intent(ObjectNode body) throws Exception {
        String id = runId(body);
        String mode = Wire.text(body, "mode");
        Wire.mode(mode);
        synchronized (locks.computeIfAbsent(id, ignored -> new Object())) {
            Path directory = Files.createDirectories(store.resolve(id));
            Path saved = directory.resolve("intent.gz");
            if (Files.exists(saved)) {
                ObjectNode previous = read(saved);
                Wire.match(body, previous, "mode");
                return previous;
            }
            var result = Wire.object().put("run_id", id).put("mode", mode).put("policy_version", 2)
                    .put("managed_flow", "A").put("witness_flow", "B").put("target_ms", 100);
            var directoryState = fabric.directory();
            Wire.require(directoryState.path("ready").asBoolean(), "missing_network_capabilities");
            for (String domain : Wire.DOMAINS) {
                Wire.require(directoryState.path("capabilities").path(domain).path("schema_version").asInt() == 2,
                        "wrong_capability_version");
            }
            var registration = exchange(envelope(id, -1, "net_register", "transport"), "observation", result.putArray("events"));
            Wire.match(result, registration, "run_id");
            Wire.require(registration.path("links").isArray() && !registration.path("links").isEmpty(), "missing_links");
            Wire.require(registration.path("target_costs").equals(Wire.JSON.createArrayNode().add(100))
                    && registration.path("target_costs").equals(directoryState.path("capabilities").path("transport").path("allowed_costs"))
                    && "ms".equals(directoryState.path("capabilities").path("edge").path("native_latency_unit").asText()),
                    "wrong_network_units_or_costs");
            result.set("links", registration.required("links"));
            result.set("target_costs", registration.required("target_costs"));
            result.set("registrations", directoryState.required("registrations"));
            save(saved, result);
            return result;
        }
    }

    static ObjectNode controllingSample(String id, JsonNode done, int tick, int version, int previous) {
        Wire.require(done.isArray(), "invalid_completed_list");
        ObjectNode latest = null;
        var seen = new HashSet<String>();
        for (var p : done) {
            String flow = Wire.text(p, "flow_id");
            Wire.require(flow.equals("A") || flow.equals("B"), "unknown_flow");
            int issued = Wire.integer(p, "issue_tick");
            String probe = Wire.text(p, "probe_id");
            Wire.require(issued >= 0 && issued <= tick && probe.equals(id + "/" + flow + "/" + issued)
                    && seen.add(probe), "invalid_probe_identity");
            double start = Wire.number(p, "ingress_ms");
            double mid = Wire.number(p, "transport_exit_ms");
            double end = Wire.number(p, "exit_ms");
            Wire.require(start == 100.0 * issued && mid >= start && end >= mid
                    && end <= (tick + 1) * 100.0 + 1e-7, "invalid_completion_clock");
            int observedVersion = Wire.integer(p, "version");
            Wire.require(observedVersion >= 0 && observedVersion <= version, "invalid_probe_version");
            if (flow.equals("A") && observedVersion == version && issued > previous
                    && (latest == null || issued > latest.path("issue_tick").asInt())) latest = Wire.asObject(p);
        }
        return latest;
    }

    private ObjectNode step(ObjectNode body) throws Exception {
        String id = runId(body);
        int tick = Wire.integer(body, "tick");
        Wire.require(tick >= 0 && tick < 45, "invalid_network_tick");
        synchronized (locks.computeIfAbsent(id, ignored -> new Object())) {
            Path dir = store.resolve(id);
            Path previous = dir.resolve((tick - 1) + ".gz");
            Path saved = dir.resolve(tick + ".gz");
            if (Files.exists(saved)) return read(saved);
            if (!Files.exists(dir.resolve("intent.gz")) || (tick > 0 && !Files.exists(previous)))
                throw new JsonHttp.Problem(409, "previous_step_required");
            ObjectNode intent = read(dir.resolve("intent.gz"));
            int lastUsed = tick == 0 ? -1 : read(previous).required("last_used").intValue();
            var result = Wire.fields(intent, "run_id", "mode", "policy_version");
            result.put("tick", tick).put("last_used", lastUsed).putNull("receipt").putNull("readback");
            var audit = result.putArray("events");
            var transport = exchange(envelope(id, tick, "net_tick", "transport"), "observation", audit);
            var edgeRequest = envelope(id, tick, "net_tick", "edge");
            edgeRequest.set("arrivals", transport.required("completed"));
            var edge = exchange(edgeRequest, "observation", audit);
            Wire.match(body, transport, "run_id", "tick");
            Wire.match(body, edge, "run_id", "tick");
            int version = Wire.integer(transport, "version");
            result.put("version", version);
            result.set("transport", transport);
            result.set("completed", edge.required("completed"));
            ArrayNode outstanding = result.putArray("outstanding");
            outstanding.addAll((ArrayNode) transport.required("outstanding"));
            outstanding.addAll((ArrayNode) edge.required("outstanding"));
            var sample = controllingSample(id, edge.required("completed"), tick, version, lastUsed);
            if (sample == null) result.put("reason", "no_fresh_managed_completion");
            else decide(intent, result, sample);
            save(saved, result);
            return result;
        }
    }

    private void decide(ObjectNode intent, ObjectNode result, ObjectNode sample) throws Exception {
        String id = Wire.text(result, "run_id");
        int tick = Wire.integer(result, "tick");
        String mode = Wire.text(intent, "mode");
        double transportMs = Wire.number(sample, "transport_exit_ms") - Wire.number(sample, "ingress_ms");
        double elapsed = Wire.number(sample, "exit_ms") - Wire.number(sample, "ingress_ms");
        var input = Wire.fields(sample, "probe_id", "flow_id", "link", "cost");
        input.put("run_id", id).put("tick", tick).put("transport_ms", transportMs).put("budget_ms", 60);
        input.set("links", intent.required("links"));
        result.set("policy_input", input);
        var advice = eni.post("/v2/recommend", input);
        Wire.match(input, advice, "run_id", "tick", "probe_id", "flow_id");
        Wire.require(Wire.text(advice, "recommendation_id").equals(sample.path("probe_id").asText() + "/advice/" + tick),
                "uncorrelated_recommendation");
        result.set("recommendation", advice);
        result.put("last_used", Wire.integer(sample, "issue_tick"));
        var candidate = advice.required("candidate");
        if (candidate.isNull()) { result.put("reason", Wire.text(advice,"reason")); return; }
        String target = Wire.text(candidate, "link");
        Wire.require(target.equals(Wire.text(sample, "link"))
                && Wire.integer(candidate, "cost") == 100 && Wire.integer(sample, "cost") < 100,
                "invalid_candidate");
        boolean supported = false;
        for (var link : intent.required("links")) if (target.equals(link.asText())) supported = true;
        Wire.require(supported, "link_not_registered");
        if (mode.equals("observe")) { result.put("reason", "observation_only"); return; }
        if (mode.equals("coordinated") && elapsed <= 100) { result.put("reason", "service_goal_met"); return; }
        var change = envelope(id, tick, "net_change", "transport");
        change.put("flow_id", "A").put("mode", mode).put("approved", true).put("link", target).put("cost", 100)
                .put("expected_version", Wire.integer(result, "version")).put("command_id", id + "/cost/" + tick);
        change.put("observation_id", Wire.text(sample, "probe_id"))
                .put("recommendation_id", Wire.text(advice, "recommendation_id"));
        result.set("action", change);
        ArrayNode audit = (ArrayNode) result.required("events");
        var receipt = exchange(change, "receipt", audit);
        Wire.match(change, receipt, "run_id", "tick", "command_id", "link", "cost", "observation_id", "recommendation_id");
        Wire.require(receipt.path("changed").isBoolean() && Wire.integer(receipt, "version") == Wire.integer(result, "version") + 1
                        && receipt.path("changed").asBoolean(), "unconfirmed_change");
        var report = exchange(envelope(id, tick, "net_read", "transport").put("link", target), "observation", audit);
        Wire.match(receipt, report, "run_id", "tick", "link", "cost", "version");
        result.set("receipt", receipt);
        result.set("readback", report);
        result.put("reason", "approved");
    }

    private ObjectNode security(ObjectNode body) throws Exception {
        String id = Wire.text(body, "run_id");
        String key = Wire.text(body, "event_key");
        String operation = Wire.text(body, "operation");
        String kind = Wire.text(body, "kind");
        Wire.require(id.length() <= 200 && key.matches("[0-9a-f]{64}")
                && (kind.equals("ospf") || kind.equals("ovs")), "invalid_security_event");
        var evidence = body.required("evidence");
        Wire.require(id.equals(Wire.text(evidence, "runId")) && !Wire.text(evidence, "observationId").isEmpty(),
                "invalid_evidence_identity");
        var command = envelope(id, 0, "net_security", "transport");
        command.setAll(Wire.fields(body, "kind", "operation", "evidence"));
        command.put("event_key", key).put("command_id", kind + "/" + key);
        if (operation.equals("apply_fixed")) {
            Wire.require(Wire.text(body,"ticket").length() >= 32, "approval_ticket_required");
            command.put("approved", true).set("ticket", body.required("ticket"));
        } else Wire.require(operation.equals("observe"), "unknown_security_operation");
        var result = Wire.fields(command, "run_id", "kind", "operation", "event_key", "command_id");
        var receipt = exchange(command, "receipt", result.putArray("events"));
        Wire.match(command, receipt, "run_id", "kind", "operation", "event_key", "command_id");
        result.set("receipt", receipt);
        return result;
    }
}
