package com.anm.collector.paper;

import com.anm.paper.JsonHttp;
import com.anm.paper.KafkaWire;
import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.node.ObjectNode;
import com.sun.net.httpserver.HttpServer;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.apache.kafka.clients.consumer.KafkaConsumer;
import org.apache.kafka.common.errors.WakeupException;

import java.io.IOException;
import java.time.Duration;
import java.util.List;
import java.util.Map;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.ExecutorService;
import java.util.concurrent.Executors;
import java.util.concurrent.locks.ReentrantReadWriteLock;

/** One paper process per domain. Only this consumer sends writes to its resource. */
public final class PaperDomainManager {
    private static final class LocalRun {
        int tick = -1;
        double budget;
        String mode;
        String probe;
        ObjectNode advance;
        ObjectNode observation;
        ObjectNode submitted;
        ObjectNode receipt;
    }

    private final String domain;
    private final KafkaWire fabric;
    private final JsonHttp.Client resource;
    private final NetworkDomain network;
    private final Map<String, LocalRun> runs = new ConcurrentHashMap<>();
    private final ExecutorService work = Executors.newFixedThreadPool(8);
    private final ReentrantReadWriteLock registration = new ReentrantReadWriteLock();
    private final KafkaConsumer<String, String> commands;
    private volatile boolean listening;
    private volatile boolean registered;
    private volatile boolean closing;

    private PaperDomainManager(String domain, String url, int timeout) throws Exception {
        Wire.require(Wire.DOMAINS.contains(domain), "invalid_domain");
        this.domain = domain;
        this.fabric = new KafkaWire("paper-domain-" + domain, timeout);
        this.resource = new JsonHttp.Client(url, Math.max(100, timeout / 3));
        this.network = KafkaWire.NETWORK ? new NetworkDomain(domain, resource, timeout) : null;
        this.commands = fabric.consumer("paper.domain." + domain + "." + KafkaWire.VERSION, true);
    }

    private ObjectNode setRegistered(boolean active) throws Exception {
        registration.writeLock().lock();
        try {
            if (!listening) throw new JsonHttp.Problem(503, "consumer_starting");
            ObjectNode capability = Wire.capability(domain);
            capability.put("type", "registered").put("service_id", "svc");
            if (network != null) network.advertise(capability);
            // On withdrawal, stop local writes even when Kafka received a tombstone but its ACK was lost.
            if (!active) registered = false;
            fabric.send(KafkaWire.REGISTRY, domain, active ? capability : null);
            registered = active;
            return Wire.object().put("status", "ok").put("domain", domain).put("registered", active);
        } finally {
            registration.writeLock().unlock();
        }
    }

    private void listen() {
        try (commands) {
            commands.subscribe(List.of(KafkaWire.COMMANDS));
            while (!closing) {
                var records = commands.poll(Duration.ofMillis(100));
                if (!listening && !commands.assignment().isEmpty()) {
                    // Resolve the subscription's initial position before advertising this consumer.
                    for (var partition : commands.assignment()) commands.position(partition);
                    listening = true;
                    setRegistered(true);
                }
                for (var record : records) dispatch(record);
            }
        } catch (WakeupException e) {
            if (!closing) throw e;
        } catch (Exception e) {
            System.err.println("Paper domain consumer stopped: " + e);
        } finally {
            listening = false;
        }
    }

    private void dispatch(ConsumerRecord<String, String> record) {
        try {
            ObjectNode message = Wire.asObject(Wire.JSON.readTree(record.value()));
            String destination = Wire.text(message, "domain");
            if (destination.equals(domain) || destination.equals("all")) work.submit(() -> handle(message));
        } catch (Exception e) {
            System.err.println("Invalid paper domain request at offset " + record.offset() + ": " + e);
        }
    }

    private void handle(ObjectNode request) {
        String kind = request.path("type").asText();
        String replyType = network != null ? network.replyType(kind) : switch (kind) {
            case "advance" -> "tick_ready";
            case "observe" -> "observation";
            case "apply" -> "receipt";
            default -> null;
        };
        if (replyType == null) return;
        try {
            ObjectNode reply = Wire.fields(request, Wire.CORRELATION);
            reply.put("type", replyType).put("domain", domain).put("request_id", Wire.text(request, "request_id"));
            if (request.has("command_id")) reply.set("command_id", request.get("command_id"));
            registration.readLock().lock();
            try {
                Wire.require(registered, "capability_withdrawn");
                Wire.require("svc".equals(Wire.text(request, "service_id")), "unknown_service");
                if (network != null) {
                    reply.set("payload", network.handle(request));
                } else {
                    handleV1(kind, request, reply);
                }
                reply.put("ok", true);
            } catch (Exception e) {
                reply.put("ok", false).put("error", e.getMessage() == null ? e.getClass().getSimpleName() : e.getMessage());
            } finally {
                registration.readLock().unlock();
            }
            String topic = replyType.equals("observation") ? KafkaWire.OBSERVATIONS : KafkaWire.EVENTS;
            fabric.send(topic, Wire.text(request, "run_id"), reply);
        } catch (Exception e) {
            System.err.println("Paper " + domain + " reply failed: " + e);
        }
    }

    private void handleV1(String kind, ObjectNode request, ObjectNode reply) throws Exception {
        Wire.require(Wire.integer(request, "policy_version") == Wire.POLICY_VERSION, "stale_policy");
        LocalRun run = runs.computeIfAbsent(Wire.text(request, "run_id"), ignored -> new LocalRun());
        synchronized (run) {
            ObjectNode payload = switch (kind) {
                case "advance" -> advance(run, request);
                case "observe" -> observe(run, request);
                default -> apply(run, request);
            };
            reply.set("payload", payload);
        }
    }

    private ObjectNode advance(LocalRun run, ObjectNode request) throws Exception {
        int tick = Wire.integer(request, "tick");
        String mode = Wire.text(request, "mode");
        Wire.mode(mode);
        double budget = Wire.number(request.required("budgets"), domain);
        Wire.require(tick >= 0 && tick >= run.tick && budget > 0, "invalid_tick_or_budget");
        Wire.require(run.mode == null || (run.mode.equals(mode) && run.budget == budget), "conflicting_policy");
        String probe = Wire.text(request, "probe_id");
        if (tick == run.tick) {
            Wire.require(probe.equals(run.probe), "conflicting_probe");
            return run.advance;
        }
        ObjectNode result = DomainAdapter.advance(domain, run.tick, request, resource);
        run.tick = tick;
        run.probe = probe;
        run.budget = budget;
        run.mode = mode;
        run.observation = null;
        run.receipt = null;
        run.submitted = null;
        run.advance = result;
        return result;
    }

    private void requireCurrent(LocalRun run, ObjectNode request) {
        Wire.require(run.tick == Wire.integer(request, "tick") && Wire.text(request, "probe_id").equals(run.probe),
                "advance_required_or_stale_tick");
        Wire.require(run.mode.equals(Wire.text(request, "mode"))
                && run.budget == Wire.number(request.required("budgets"), domain), "conflicting_policy");
    }

    private ObjectNode observe(LocalRun run, ObjectNode request) throws Exception {
        requireCurrent(run, request);
        ObjectNode nativeRequest = Wire.fields(request, "run_id", "tick", "probe_id");
        if (domain.equals("edge")) nativeRequest.put("arrival_ms", Wire.number(request, "arrival_ms"));
        ObjectNode raw = resource.post("/observe", nativeRequest);
        run.observation = DomainAdapter.observe(domain, request, raw);
        return run.observation;
    }

    private ObjectNode apply(LocalRun run, ObjectNode request) throws Exception {
        requireCurrent(run, request);
        Wire.require(!"observe".equals(run.mode), "observation_only");
        Wire.require(run.observation != null && !run.observation.path("missing").asBoolean(), "observation_required");
        ObjectNode body = DomainAdapter.command(domain, request, run.observation);
        Wire.require(run.submitted == null || run.submitted.equals(body), "one_command_per_domain_tick");
        if (run.receipt != null) return run.receipt;
        run.submitted = body;
        ObjectNode receipt;
        try {
            receipt = resource.post("/apply", body);
        } catch (IOException lostResponse) {
            // The resource atomically persists its absolute write and receipt; redeliver the same bytes.
            receipt = resource.post("/apply", body);
        }
        Wire.match(body, receipt, "run_id", "tick", "command_id", "operation", "target", "value");
        Wire.require(domain.equals(Wire.text(receipt, "domain")) && receipt.path("applied").isBoolean()
                && receipt.get("applied").booleanValue() && receipt.path("changed").isBoolean(), "invalid_receipt");
        run.receipt = receipt;
        return receipt;
    }

    public static void main(String[] args) throws Exception {
        String domain = Wire.env("PAPER_DOMAIN", "transport");
        boolean edge = domain.equals("edge");
        int port = Integer.parseInt(Wire.env("PAPER_PORT", edge ? "18084" : "18083"));
        String url = Wire.env("PAPER_RESOURCE_URL", edge ? "http://localhost:15012" : "http://localhost:15011");
        PaperDomainManager manager = new PaperDomainManager(domain, url, Wire.timeout());
        HttpServer server = JsonHttp.server(port);
        JsonHttp.route(server, "/health", "GET", unused -> {
            if (!manager.listening) throw new JsonHttp.Problem(503, "consumer_starting");
            return Wire.object().put("status", "ok").put("domain", domain).put("registered", manager.registered);
        });
        JsonHttp.route(server, "/paper/register", "POST", unused -> manager.setRegistered(true));
        JsonHttp.route(server, "/paper/unregister", "POST", unused -> manager.setRegistered(false));
        server.start();
        Runtime.getRuntime().addShutdownHook(new Thread(() -> {
            manager.closing = true;
            if (manager.listening && manager.registered) {
                try { manager.setRegistered(false); } catch (Exception ignored) { /* Broker already stopped. */ }
            }
            manager.commands.wakeup();
            server.stop(0);
            manager.work.shutdownNow();
            manager.fabric.close();
        }, "paper-domain-shutdown"));
        manager.listen();
    }
}
