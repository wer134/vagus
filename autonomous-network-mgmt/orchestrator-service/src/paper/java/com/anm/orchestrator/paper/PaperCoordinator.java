package com.anm.orchestrator.paper;

import com.anm.paper.JsonHttp;
import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.JsonNode;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;

import java.io.ByteArrayInputStream;
import java.io.ByteArrayOutputStream;
import java.io.IOException;
import java.util.ArrayList;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.zip.GZIPInputStream;
import java.util.zip.GZIPOutputStream;

/** Owns logical time, policy approval and service recovery; it has no native resource client. */
public final class PaperCoordinator {
    private static final class Run {
        final ObjectNode intent;
        final Recovery recovery = new Recovery();
        final List<byte[]> history = new ArrayList<>();
        ObjectNode unresolved;

        Run(ObjectNode intent) { this.intent = intent; }

        void remember(ObjectNode step) throws IOException {
            ByteArrayOutputStream bytes = new ByteArrayOutputStream();
            try (var gzip = new GZIPOutputStream(bytes)) { Wire.JSON.writeValue(gzip, step); }
            history.add(bytes.toByteArray());
        }

        ObjectNode replay(int tick) throws IOException {
            try (var gzip = new GZIPInputStream(new ByteArrayInputStream(history.get(tick)))) {
                return Wire.asObject(Wire.JSON.readTree(gzip));
            }
        }
    }

    private final CoordinatorFabric fabric;
    private final JsonHttp.Client eni;
    private final Map<String, Run> runs = new ConcurrentHashMap<>();
    private final double transportShare;

    private PaperCoordinator(CoordinatorFabric fabric, JsonHttp.Client eni, double transportShare) {
        this.fabric = fabric;
        this.eni = eni;
        this.transportShare = transportShare;
    }

    private ObjectNode acceptIntent(ObjectNode input) {
        String id = Wire.text(input, "run_id");
        Wire.require(id.length() <= 256, "run_id_too_long");
        Wire.require("svc".equals(Wire.text(input, "service_id")), "unknown_service");
        String mode = Wire.text(input, "mode");
        Wire.mode(mode);
        double target = Wire.number(input, "max_latency_ms");
        ObjectNode budgets = ServicePolicy.budgets(target, transportShare);
        Run run = runs.compute(id, (key, previous) -> {
            if (previous != null) {
                if (mode.equals(previous.intent.path("mode").asText())
                        && target == previous.intent.path("max_latency_ms").asDouble()) return previous;
                throw new JsonHttp.Problem(409, "run_already_has_another_intent");
            }
            ObjectNode discovered = fabric.directory();
            if (!discovered.required("ready").asBoolean()) throw new JsonHttp.Problem(409, "capability_missing");
            for (String domain : Wire.DOMAINS) {
                var capability = discovered.path("capabilities").path(domain);
                if (!"svc".equals(capability.path("service_id").asText()) || !capability.path("operations").isArray()
                        || capability.path("operations").isEmpty()) throw new JsonHttp.Problem(409, "capability_missing");
            }
            ObjectNode policy = Wire.fields(input, "run_id", "service_id", "mode");
            policy.put("max_latency_ms", target).put("policy_version", Wire.POLICY_VERSION).put("status", "ok");
            policy.set("budgets", budgets);
            policy.set("capabilities", discovered.required("capabilities"));
            policy.set("registrations", discovered.required("registrations"));
            return new Run(policy);
        });
        return run.intent;
    }

    private ObjectNode step(ObjectNode body) throws Exception {
        String id = Wire.text(body, "run_id");
        int tick = Wire.integer(body, "tick");
        Wire.require(tick >= 0, "invalid_tick");
        Run run = runs.get(id);
        if (run == null) throw new JsonHttp.Problem(404, "unknown_run");
        synchronized (run) {
            if (tick < run.history.size()) return run.replay(tick);
            if (tick != run.history.size()) throw new JsonHttp.Problem(409, "out_of_sequence_tick");
            long start = System.nanoTime();
            ObjectNode result = Wire.fields(run.intent, "run_id", "service_id", "mode", "max_latency_ms", "policy_version", "budgets");
            result.put("tick", tick).put("probe_id", id + "/probe/" + tick).put("status", "ok");
            result.putNull("e2e_ms").putNull("recommendation").putNull("action").putNull("receipt");
            result.putObject("advance");
            result.putObject("observations");
            ArrayNode audit = result.putArray("events");
            try {
                measureAndDecide(run, result, audit);
            } catch (Exception e) {
                String reason = e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage();
                result.put("status", "unknown").put("reason", reason);
                if (!result.has("decision")) result.putObject("decision").put("approved", false).put("reason", reason);
                audit.addObject().put("type", "step_unknown").put("reason", reason);
            }
            double target = run.intent.required("max_latency_ms").doubleValue();
            boolean measured = result.path("e2e_ms").isNumber();
            double elapsed = result.path("e2e_ms").asDouble();
            result.put("service_status", measured ? (elapsed <= target ? "met" : "violated") : "unknown");
            Double valid = measured && "ok".equals(result.required("status").asText()) ? elapsed : null;
            ObjectNode recovery = run.recovery.record(tick, valid, target);
            result.set("recovery", recovery);
            audit.addObject().put("type", "recovery_assessed").put("state", recovery.required("state").asText());
            result.put("wall_ms", TimeUnit.NANOSECONDS.toMicros(System.nanoTime() - start) / 1000.0);
            run.remember(result);
            return result;
        }
    }

    private static ObjectNode message(ObjectNode step, String type, String domain) {
        ObjectNode request = Wire.fields(step, Wire.CORRELATION);
        request.setAll(Wire.fields(step, "mode", "budgets"));
        return request.put("type", type).put("domain", domain);
    }

    private static ObjectNode payload(JsonNode response) {
        if (!response.path("ok").asBoolean()) {
            throw new IllegalStateException(response.path("error").asText("invalid_domain_reply"));
        }
        return Wire.asObject(response.required("payload"));
    }

    private void measureAndDecide(Run run, ObjectNode result, ArrayNode audit) throws Exception {
        ObjectNode directory = fabric.directory();
        if (!directory.path("ready").asBoolean()) throw new IllegalStateException("capability_missing");
        if (run.unresolved != null) {
            // A delayed write must finish at its original absolute tick before either resource advances.
            ObjectNode previousReceipt = apply(run.unresolved, audit);
            result.set("reconciled_receipt", previousReceipt);
            run.unresolved = null;
        }
        ObjectNode acknowledgements = fabric.exchange(message(result, "advance", "all"), "tick_ready", Wire.DOMAINS, audit);
        ObjectNode advances = Wire.asObject(result.required("advance"));
        for (String domain : Wire.DOMAINS) {
            JsonNode ack = acknowledgements.required(domain);
            if (ack.path("ok").asBoolean()) advances.set(domain, ack.required("payload"));
        }
        for (String domain : Wire.DOMAINS) payload(acknowledgements.required(domain));

        ObjectNode observations = Wire.asObject(result.required("observations"));
        ObjectNode transport = observe(result, "transport", null, audit);
        observations.set("transport", transport);
        if (transport.path("missing").asBoolean()) throw new IllegalStateException("missing_observation");
        double arrival = Wire.number(transport.required("raw"), "exit_ms");
        ObjectNode edge = observe(result, "edge", arrival, audit);
        observations.set("edge", edge);
        if (edge.path("missing").asBoolean()) throw new IllegalStateException("missing_observation");

        double elapsed = ServicePolicy.elapsed(transport, edge);
        result.put("e2e_ms", elapsed);
        ObjectNode probe = Wire.fields(result, "probe_id", "e2e_ms");
        probe.put("ingress_ms", Wire.number(transport.required("raw"), "ingress_ms"))
                .put("exit_ms", Wire.number(edge.required("raw"), "exit_ms"));
        result.set("service_probe", probe);
        audit.add(probe.deepCopy().put("type", "service_measured"));

        ObjectNode input = ServicePolicy.eniRequest(result);
        result.set("eni_request", input);
        ObjectNode advice;
        try {
            advice = eni.post("/paper/recommend", input);
        } catch (Exception unavailable) {
            result.put("detail", unavailable.toString());
            throw new IllegalStateException("eni_unavailable", unavailable);
        }
        result.set("recommendation", advice);
        if (!advice.has("candidate") || !advice.path("reason").isTextual())
            throw new IllegalStateException("invalid_eni_response");
        for (String field : Wire.CORRELATION) {
            if (advice.has(field)) Wire.match(result, advice, field);
        }
        JsonNode candidate = advice.required("candidate");
        audit.addObject().put("type", "recommendation_received").put("reason", advice.path("reason").asText());
        ObjectNode capabilities = Wire.asObject(fabric.directory().required("capabilities"));
        ObjectNode decision = ServicePolicy.approve(Wire.text(result, "mode"), elapsed,
                Wire.number(result, "max_latency_ms"), candidate, observations, capabilities);
        result.set("decision", decision);
        result.put("reason", Wire.text(decision, "reason"));
        audit.add(decision.deepCopy().put("type", "decision"));
        if (!decision.required("approved").asBoolean()) return;

        String domain = Wire.text(candidate, "domain");
        ObjectNode command = message(result, "apply", domain);
        command.setAll(Wire.fields(candidate, "operation", "target", "value"));
        command.put("approved", true).put("command_id", Wire.text(result, "run_id") + "/command/" + result.path("tick").intValue());
        result.set("action", command);
        run.unresolved = command;
        ObjectNode receipt = apply(command, audit);
        result.set("receipt", receipt);
        run.unresolved = null;
    }

    private ObjectNode observe(ObjectNode step, String domain, Double arrival, ArrayNode audit) throws Exception {
        ObjectNode probe = message(step, "observe", domain);
        if (arrival != null) probe.put("arrival_ms", arrival);
        ObjectNode reply = fabric.exchange(probe, "observation", List.of(domain), audit);
        ObjectNode sample = payload(reply.required(domain));
        Wire.match(step, sample, Wire.CORRELATION);
        Wire.require(domain.equals(Wire.text(sample, "domain")), "wrong_observation_domain");
        return sample;
    }

    private ObjectNode apply(ObjectNode command, ArrayNode audit) throws Exception {
        String domain = Wire.text(command, "domain");
        ObjectNode replies = fabric.exchange(command, "receipt", List.of(domain), audit);
        ObjectNode receipt = payload(replies.required(domain));
        Wire.match(command, receipt, "run_id", "tick", "command_id", "domain", "operation", "target", "value");
        Wire.require(receipt.path("applied").isBoolean() && receipt.get("applied").booleanValue(), "unconfirmed_write");
        return receipt;
    }

    public static void main(String[] args) throws Exception {
        int timeout = Wire.timeout();
        double share = Double.parseDouble(Wire.env("PAPER_TRANSPORT_SHARE", "0.6"));
        ServicePolicy.budgets(100.0, share);
        CoordinatorFabric fabric = new CoordinatorFabric(timeout);
        JsonHttp.Client eni = new JsonHttp.Client(Wire.env("PAPER_ENI_URL", "http://localhost:18000"), timeout);
        PaperCoordinator controller = new PaperCoordinator(fabric, eni, share);
        HttpServer server = JsonHttp.server(Integer.parseInt(Wire.env("PAPER_PORT", "18082")));
        JsonHttp.route(server, "/health", "GET", unused -> {
            var directory = fabric.directory();
            if (!directory.path("ready").asBoolean()) throw new JsonHttp.Problem(503, "waiting_for_registered_domains");
            return Wire.object().put("status", "ok").put("ready", true);
        });
        JsonHttp.route(server, "/paper/capabilities", "GET", unused -> fabric.directory());
        if (com.anm.paper.KafkaWire.NETWORK) {
            new NetworkCoordinator(fabric, eni).mount(server);
        } else {
            JsonHttp.route(server, "/paper/intents", "POST", controller::acceptIntent);
            JsonHttp.route(server, "/paper/step", "POST", controller::step);
        }
        server.start();
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            server.stop(0);
            fabric.close();
        }, "paper-coordinator-shutdown"));
    }
}
