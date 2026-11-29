package com.anm.collector.paper;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class DomainAdapterTest {
    private static final ObjectMapper JSON = new ObjectMapper();

    private ObjectNode request() {
        ObjectNode request = JSON.createObjectNode().put("run_id", "run").put("service_id", "svc")
                .put("tick", 7).put("probe_id", "p").put("policy_version", 1).put("arrival_ms", 7055.0);
        request.putObject("budgets").put("edge", 40).put("transport", 60);
        return request;
    }

    private ObjectNode edge() {
        return JSON.createObjectNode().put("run_id", "run").put("tick", 7).put("probe_id", "p")
                .put("domain", "edge").put("delay_us", 40000).put("ingress_ms", 7055.0)
                .put("exit_ms", 7095.0).put("workers", 2).put("max_workers", 4);
    }

    @Test void normalizesMicrosecondsAndKeepsTheUnmodifiedResourceSnapshot() {
        ObjectNode raw = edge();
        ObjectNode observation = DomainAdapter.observe("edge", request(), raw);
        assertEquals(40.0, observation.required("latency_ms").asDouble());
        assertTrue(observation.required("within_budget").booleanValue());
        assertEquals(raw, observation.required("raw"));
        assertFalse(raw.has("latency_ms"));
    }

    @Test void rejectsAnotherTickProbeOrDiscontinuousServiceArrival() {
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.observe("edge", request(), edge().put("tick", 6)));
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.observe("edge", request(), edge().put("probe_id", "q")));
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.observe("edge", request(), edge().put("ingress_ms", 7000.0)));
    }

    @Test void reportsMissingSampleWithoutInventingLatency() {
        ObjectNode raw = edge().removeAll().put("run_id", "run").put("tick", 7)
                .put("probe_id", "p").put("domain", "edge").put("missing", true);
        ObjectNode observation = DomainAdapter.observe("edge", request(), raw);
        assertTrue(observation.required("missing").booleanValue());
        assertTrue(observation.path("latency_ms").isNull());
        assertEquals(raw, observation.required("raw"));
    }

    @Test void rejoiningResourceAdvancesEveryMissingTickWithoutSynthesizingProbeMeasurements() throws Exception {
        var ticks = new java.util.concurrent.CopyOnWriteArrayList<Integer>();
        var nativeServer = com.sun.net.httpserver.HttpServer.create(new java.net.InetSocketAddress("127.0.0.1", 0), 0);
        com.anm.paper.JsonHttp.route(nativeServer, "/advance", "POST", body -> {
            ticks.add(body.required("tick").intValue());
            return body.put("domain", "edge");
        });
        nativeServer.start();
        try {
            var client = new com.anm.paper.JsonHttp.Client("http://127.0.0.1:" + nativeServer.getAddress().getPort(), 2000);
            ObjectNode request = request().put("tick", 5);
            ObjectNode ack = DomainAdapter.advance("edge", 2, request, client);
            assertEquals(java.util.List.of(3, 4, 5), ticks);
            assertEquals(5, ack.required("tick").intValue());
        } finally {
            nativeServer.stop(0);
        }
    }

    @Test void convertsOnlyApprovedOperationsForTheCurrentDomainTickAndCapacity() {
        ObjectNode observation = DomainAdapter.observe("edge", request(), edge());
        ObjectNode command = request().put("domain", "edge").put("operation", "set_worker_count")
                .put("target", "pool").put("value", 3).put("command_id", "single").put("approved", true);
        ObjectNode nativeCommand = DomainAdapter.command("edge", command, observation);
        assertEquals(3, nativeCommand.required("value").intValue());
        assertFalse(nativeCommand.has("approved"));
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.command("transport", command, observation));
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.command("edge", command.deepCopy().put("approved", false), observation));
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.command("edge", command.deepCopy().put("policy_version", 2), observation));
        assertThrows(IllegalArgumentException.class,
                () -> DomainAdapter.command("edge", command.deepCopy().put("value", 5), observation));
    }
}
