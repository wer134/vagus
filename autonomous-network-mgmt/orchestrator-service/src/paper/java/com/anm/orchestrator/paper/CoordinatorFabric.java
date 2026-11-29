package com.anm.orchestrator.paper;

import com.anm.paper.KafkaWire;
import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.node.ArrayNode;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.kafka.clients.consumer.ConsumerRecord;
import org.apache.kafka.clients.consumer.KafkaConsumer;
import org.apache.kafka.common.TopicPartition;
import org.apache.kafka.common.errors.WakeupException;

import java.time.Duration;
import java.util.ArrayList;
import java.util.Comparator;
import java.util.HashMap;
import java.util.List;
import java.util.Map;
import java.util.concurrent.CompletableFuture;
import java.util.concurrent.ConcurrentHashMap;
import java.util.concurrent.TimeUnit;
import java.util.concurrent.TimeoutException;

/** Registry replay and replies have a dedicated Kafka polling thread, independent of HTTP callers. */
final class CoordinatorFabric implements AutoCloseable {
    static final class Awaited {
        private final ObjectNode request;
        private final String type;
        private final Map<String, CompletableFuture<ObjectNode>> futures = new HashMap<>();

        Awaited(ObjectNode request, String type, List<String> domains) {
            this.request = request;
            this.type = type;
            for (String domain : domains) futures.put(domain, new CompletableFuture<>());
        }

        ObjectNode received(String domain) { return futures.get(domain).getNow(null); }

        void accept(ObjectNode record) {
            var future = futures.get(record.path("domain").asText());
            if (future == null || !type.equals(record.path("type").asText())) return;
            try {
                Wire.match(request, record, Wire.CORRELATION);
                Wire.match(request, record, "request_id");
                if (request.has("command_id")) Wire.match(request, record, "command_id");
                future.complete(record);
            } catch (IllegalArgumentException stale) {
                // A mismatched reply cannot complete this tick's wait.
            }
        }
    }

    private final KafkaWire kafka;
    private final KafkaConsumer<String, String> consumer;
    private final Map<String, Awaited> pending = new ConcurrentHashMap<>();
    private final ObjectNode capabilities = Wire.object();
    private final ObjectNode registrations = Wire.object();
    private final int timeoutMs;
    private final Thread listener;
    private volatile boolean restored;
    private volatile boolean closing;

    CoordinatorFabric(int timeoutMs) throws Exception {
        this.timeoutMs = timeoutMs;
        kafka = new KafkaWire("paper-coordinator", timeoutMs);
        consumer = kafka.consumer("paper.coordinator." + KafkaWire.VERSION, false);
        listener = new Thread(this::listen, "paper-registry-and-replies");
        listener.start();
    }

    synchronized ObjectNode directory() {
        ObjectNode snapshot = Wire.object().put("ready", restored && capabilities.has("transport") && capabilities.has("edge"));
        snapshot.set("capabilities", capabilities.deepCopy());
        snapshot.set("registrations", registrations.deepCopy());
        return snapshot;
    }

    private void listen() {
        try (consumer) {
            List<TopicPartition> all = new ArrayList<>();
            for (String topic : List.of(KafkaWire.REGISTRY, KafkaWire.OBSERVATIONS, KafkaWire.EVENTS)) {
                for (var p : consumer.partitionsFor(topic)) all.add(new TopicPartition(topic, p.partition()));
            }
            consumer.assign(all);
            var highWater = consumer.endOffsets(all);
            var registryPartitions = all.stream().filter(p -> p.topic().equals(KafkaWire.REGISTRY)).toList();
            consumer.seekToBeginning(registryPartitions);
            for (var p : all) if (!p.topic().equals(KafkaWire.REGISTRY)) consumer.seek(p, highWater.get(p));
            while (!closing) {
                for (var record : consumer.poll(Duration.ofMillis(100))) {
                    try { receive(record); }
                    catch (Exception e) { System.err.println("Invalid paper record at " + record.topic() + "/" + record.offset() + ": " + e); }
                }
                if (!restored) restored = registryPartitions.stream().allMatch(p -> consumer.position(p) >= highWater.get(p));
            }
        } catch (WakeupException e) {
            if (!closing) throw e;
        } catch (Exception e) {
            System.err.println("Paper coordinator consumer stopped: " + e);
        } finally {
            restored = false;
        }
    }

    private static ObjectNode location(String topic, int partition, long offset) {
        return Wire.object().put("topic", topic).put("partition", partition).put("offset", offset);
    }

    private void receive(ConsumerRecord<String, String> record) throws Exception {
        ObjectNode source = location(record.topic(), record.partition(), record.offset());
        if (KafkaWire.REGISTRY.equals(record.topic())) {
            String domain = record.key();
            if (!Wire.DOMAINS.contains(domain)) return;
            synchronized (this) {
                if (record.value() == null) {
                    capabilities.remove(domain);
                } else {
                    ObjectNode capability = Wire.asObject(Wire.JSON.readTree(record.value()));
                    Wire.require(domain.equals(Wire.text(capability, "domain")), "wrong_registry_key");
                    capability.set("kafka", source.deepCopy());
                    capabilities.set(domain, capability);
                }
                registrations.set(domain, source.put("active", record.value() != null));
            }
        } else if (record.value() != null) {
            ObjectNode event = Wire.asObject(Wire.JSON.readTree(record.value()));
            if (!event.path("run_id").asText().equals(record.key())) return;
            String expectedTopic = event.path("type").asText().equals("observation") ? KafkaWire.OBSERVATIONS : KafkaWire.EVENTS;
            if (!expectedTopic.equals(record.topic())) return;
            var awaited = pending.get(event.path("request_id").asText());
            if (awaited != null) {
                event.set("kafka", source);
                awaited.accept(event);
            }
        }
    }

    /** Installs all expected replies before publishing. Each missing reply retains its own domain and reason. */
    ObjectNode exchange(ObjectNode request, String replyType, List<String> domains, ArrayNode audit) throws Exception {
        String id = request.path("run_id").asText() + "/" + request.path("tick").asInt()
                + "/" + request.path("type").asText() + "/" + request.path("domain").asText();
        if (request.has("event_key")) id += "/" + Wire.text(request, "event_key");
        request.put("request_id", id);
        Awaited awaited = new Awaited(request, replyType, domains);
        if (pending.putIfAbsent(id, awaited) != null) throw new IllegalStateException("concurrent_duplicate_request");
        var meta = Wire.fields(request, "type", "domain", "request_id");
        try {
            var sent = kafka.send(KafkaWire.COMMANDS, Wire.text(request, "run_id"), request);
            meta.set("kafka", location(sent.topic(), sent.partition(), sent.offset()));
            audit.add(meta);
            var all = CompletableFuture.allOf(awaited.futures.values().toArray(CompletableFuture<?>[]::new));
            try { all.get(timeoutMs, TimeUnit.MILLISECONDS); }
            catch (TimeoutException deadline) { /* Preserve received replies alongside missing peers. */ }
            var events = new ArrayList<ObjectNode>();
            ObjectNode result = Wire.object();
            for (String domain : domains) {
                ObjectNode message = awaited.received(domain);
                if (message == null) {
                    message = Wire.object().put("ok", false).put("domain", domain).put("type", replyType)
                            .put("request_id", id).put("error", "kafka_timeout");
                } else {
                    events.add(message);
                }
                result.set(domain, message);
            }
            events.sort(Comparator.comparingLong(e -> e.path("kafka").path("offset").asLong()));
            for (var event : events) {
                ObjectNode trace = Wire.fields(event, "type", "domain", "request_id", "ok", "kafka");
                if (event.has("error")) trace.set("error", event.get("error"));
                audit.add(trace);
            }
            return result;
        } catch (java.util.concurrent.ExecutionException | TimeoutException | org.apache.kafka.common.KafkaException e) {
            audit.add(meta.put("error", "kafka_unavailable"));
            throw new IllegalStateException("kafka_unavailable", e);
        } finally {
            pending.remove(id, awaited);
        }
    }

    @Override public void close() {
        closing = true;
        consumer.wakeup();
        try { listener.join(2000); } catch (InterruptedException e) { Thread.currentThread().interrupt(); }
        kafka.close();
    }
}
