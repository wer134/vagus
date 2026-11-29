package com.anm.paper;

import com.fasterxml.jackson.databind.node.ObjectNode;
import org.apache.kafka.clients.admin.Admin;
import org.apache.kafka.clients.admin.AlterConfigOp;
import org.apache.kafka.clients.admin.ConfigEntry;
import org.apache.kafka.clients.admin.NewTopic;
import org.apache.kafka.clients.consumer.KafkaConsumer;
import org.apache.kafka.clients.producer.KafkaProducer;
import org.apache.kafka.clients.producer.ProducerRecord;
import org.apache.kafka.clients.producer.RecordMetadata;
import org.apache.kafka.common.config.ConfigResource;
import org.apache.kafka.common.errors.TopicExistsException;
import org.apache.kafka.common.serialization.StringDeserializer;
import org.apache.kafka.common.serialization.StringSerializer;

import java.util.Arrays;
import java.util.List;
import java.util.Map;
import java.util.Properties;
import java.util.concurrent.ExecutionException;
import java.util.concurrent.TimeUnit;

/** UTF-8 JSON on the paper topics. Kafka's null value is the registry tombstone. */
public final class KafkaWire implements AutoCloseable {
    public static final boolean NETWORK = "network-v2".equals(Wire.env("PAPER_PROFILE", "v1"));
    public static final String VERSION = NETWORK ? "v2" : "v1";
    public static final String REGISTRY = "paper.capabilities." + VERSION;
    public static final String COMMANDS = "paper.commands." + VERSION;
    public static final String OBSERVATIONS = "paper.observations." + VERSION;
    public static final String EVENTS = "paper.events." + VERSION;
    private final Properties base = new Properties();
    private final KafkaProducer<String, String> producer;
    private final int timeout;

    public KafkaWire(String client, int timeout) throws Exception {
        this.timeout = timeout;
        base.put("bootstrap.servers", Wire.env("PAPER_BROKER", Wire.env("KAFKA_BOOTSTRAP_SERVERS", "localhost:19092")));
        base.put("client.id", client);
        try (Admin admin = Admin.create(base)) {
            List<NewTopic> topics = List.of(
                    new NewTopic(REGISTRY, 1, (short) 1).configs(Map.of("cleanup.policy", "compact")),
                    new NewTopic(COMMANDS, 1, (short) 1), new NewTopic(OBSERVATIONS, 1, (short) 1),
                    new NewTopic(EVENTS, 1, (short) 1));
            for (var future : admin.createTopics(topics).values().values()) {
                try {
                    future.get(60, TimeUnit.SECONDS);
                } catch (ExecutionException e) {
                    if (!(e.getCause() instanceof TopicExistsException)) throw e;
                }
            }
            var resource = new ConfigResource(ConfigResource.Type.TOPIC, REGISTRY);
            String cleanup = admin.describeConfigs(List.of(resource)).all().get().get(resource).get("cleanup.policy").value();
            if (!Arrays.asList(cleanup.split(",")).contains("compact")) {
                var compact = new AlterConfigOp(new ConfigEntry("cleanup.policy", "compact"), AlterConfigOp.OpType.SET);
                admin.incrementalAlterConfigs(Map.of(resource, List.of(compact))).all().get();
            }
        }
        var config = properties();
        config.put("acks", "all");
        config.put("enable.idempotence", true);
        config.put("linger.ms", 0);
        config.put("max.block.ms", timeout);
        config.put("request.timeout.ms", timeout);
        config.put("delivery.timeout.ms", timeout);
        producer = new KafkaProducer<>(config, new StringSerializer(), new StringSerializer());
    }

    private Properties properties() {
        Properties result = new Properties();
        result.putAll(base);
        return result;
    }

    public KafkaConsumer<String, String> consumer(String group, boolean autoCommit) {
        var config = properties();
        config.put("group.id", group);
        config.put("enable.auto.commit", autoCommit);
        config.put("auto.offset.reset", "latest");
        config.put("fetch.min.bytes", 1);
        config.put("fetch.max.wait.ms", 10);
        return new KafkaConsumer<>(config, new StringDeserializer(), new StringDeserializer());
    }

    public RecordMetadata send(String topic, String key, ObjectNode value) throws Exception {
        var record = new ProducerRecord<String, String>(topic, key, value == null ? null : Wire.JSON.writeValueAsString(value));
        return producer.send(record).get(timeout, TimeUnit.MILLISECONDS);
    }

    @Override public void close() { producer.close(java.time.Duration.ofMillis(timeout)); }
}
