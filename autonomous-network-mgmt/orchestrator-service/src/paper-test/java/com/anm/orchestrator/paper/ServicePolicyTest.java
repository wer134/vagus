package com.anm.orchestrator.paper;

import com.fasterxml.jackson.databind.ObjectMapper;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;

import static org.junit.jupiter.api.Assertions.*;

class ServicePolicyTest {
    private static final ObjectMapper JSON = new ObjectMapper();

    @Test void budgetsFollowTheServiceIntent() {
        assertEquals(60, ServicePolicy.budgets(100, 0.6).required("transport").doubleValue());
        assertEquals(40, ServicePolicy.budgets(100, 0.6).required("edge").doubleValue());
        assertEquals(90, ServicePolicy.budgets(150, 0.6).required("transport").doubleValue());
        assertEquals(60, ServicePolicy.budgets(150, 0.6).required("edge").doubleValue());
        assertThrows(IllegalArgumentException.class, () -> ServicePolicy.budgets(0, 0.6));
    }

    private ObjectNode observed(String domain, double ingress, double exit) {
        ObjectNode sample = JSON.createObjectNode().put("domain", domain).put("run_id", "run").put("service_id", "svc").put("tick", 0)
                .put("probe_id", "probe").put("latency_ms", exit - ingress).put("policy_version", 1);
        sample.putObject("raw").put("ingress_ms", ingress).put("exit_ms", exit)
                .put("run_id", "run").put("tick", 0).put("probe_id", "probe");
        return sample;
    }

    @Test void elapsedTimeComesFromTheSameSerialRequest() {
        ObjectNode transport = observed("transport", 1000, 1055);
        ObjectNode edge = observed("edge", 1055, 1095);
        assertEquals(95, ServicePolicy.elapsed(transport, edge));
        assertEquals(100.0, ServicePolicy.elapsed(observed("transport", 28.002, 83.002),
                observed("edge", 83.002, 128.002)));
        assertThrows(IllegalArgumentException.class, () -> ServicePolicy.elapsed(transport, edge.deepCopy().put("tick", 1)));
        assertThrows(IllegalArgumentException.class, () -> ServicePolicy.elapsed(transport, edge.deepCopy().put("probe_id", "other")));
        assertThrows(IllegalArgumentException.class, () -> ServicePolicy.elapsed(transport, observed("edge", 1054, 1094)));
    }

    @Test void localAndCoordinatedUseTheSameCandidateAndDifferentServiceGate() {
        ObjectNode observations = JSON.createObjectNode();
        observations.set("transport", observed("transport", 0, 70).put("link", "r1-r4").put("cost", 10));
        observations.set("edge", observed("edge", 70, 90).put("workers", 1).put("max_workers", 4).put("pool", "pool"));
        ObjectNode caps = JSON.createObjectNode();
        caps.putObject("transport").putArray("operations").add("set_link_cost");
        caps.putObject("edge").putArray("operations").add("set_worker_count");
        ObjectNode candidate = JSON.createObjectNode().put("domain", "transport").put("operation", "set_link_cost")
                .put("target", "r1-r4").put("value", 100);
        assertTrue(ServicePolicy.approve("local", 90, 100, candidate, observations, caps).required("approved").booleanValue());
        assertFalse(ServicePolicy.approve("coordinated", 90, 100, candidate, observations, caps).required("approved").booleanValue());
        assertFalse(ServicePolicy.approve("observe", 120, 100, candidate, observations, caps).required("approved").booleanValue());
        assertFalse(ServicePolicy.approve("local", 120, 100, candidate.deepCopy().put("target", "r1-r2"), observations, caps).required("approved").booleanValue());
        assertFalse(ServicePolicy.approve("local", 120, 100, candidate.deepCopy().put("value", 9999), observations, caps).required("approved").booleanValue());
        assertFalse(ServicePolicy.approve("local", 120, 100, candidate.deepCopy().put("policy_version", 0), observations, caps).required("approved").booleanValue());
        caps.remove("transport");
        assertFalse(ServicePolicy.approve("local", 120, 100, candidate, observations, caps).required("approved").booleanValue());
    }

    @Test void eniOnlySeesCommonMeasurementsAndCurrentActuatorValues() {
        ObjectNode step = JSON.createObjectNode().put("run_id", "run").put("service_id", "svc").put("tick", 0)
                .put("probe_id", "probe").put("policy_version", 1).put("mode", "coordinated");
        step.putObject("budgets").put("transport", 60).put("edge", 40);
        ObjectNode observations = step.putObject("observations");
        ObjectNode transport = observed("transport", 1000, 1055).put("cost", 10).put("link", "r1-r4");
        transport.putArray("allowed_costs").add(10).add(100);
        observations.set("transport", transport);
        ObjectNode edge = observed("edge", 1055, 1095).put("workers", 2).put("max_workers", 4).put("pool", "pool");
        ((ObjectNode) edge.required("raw")).put("arrivals", 21);
        edge.put("future_workload", 30);
        observations.set("edge", edge);
        ObjectNode input = ServicePolicy.eniRequest(step);
        assertFalse(input.has("mode"));
        assertEquals(40, input.at("/observations/edge/latency_ms").asInt());
        assertEquals(2, input.at("/observations/edge/workers").asInt());
        assertFalse(input.at("/observations/edge").has("raw"));
        assertFalse(input.at("/observations/edge").has("future_workload"));
        assertTrue(step.at("/observations/edge/raw").has("arrivals"));
    }

    @Test void lateAndDuplicateKafkaRepliesCannotReplaceTheExpectedDomainMeasurement() {
        ObjectNode request = observed("edge", 1055, 1095).put("request_id", "current");
        var awaited = new CoordinatorFabric.Awaited(request, "observation", java.util.List.of("edge"));
        ObjectNode good = request.deepCopy().put("type", "observation");
        awaited.accept(good.deepCopy().put("tick", 9));
        awaited.accept(good.deepCopy().put("probe_id", "old"));
        awaited.accept(good.deepCopy().put("domain", "transport"));
        awaited.accept(good.deepCopy().put("policy_version", 2));
        awaited.accept(good.deepCopy().put("type", "receipt"));
        assertNull(awaited.received("edge"));
        awaited.accept(good);
        awaited.accept(good.deepCopy().put("latency_ms", 999));
        assertEquals(40, awaited.received("edge").path("latency_ms").intValue());
    }

    @Test void sharedVersionOneExamplesExerciseTheServiceApprovalGate() throws Exception {
        var fixture = java.nio.file.Path.of(System.getProperty("basedir"), "..", "contracts", "paper", "v1", "examples.json");
        var cases = JSON.readTree(fixture.toFile()).required("cases");
        assertTrue(cases.isArray() && !cases.isEmpty());
        ObjectNode directory = JSON.createObjectNode();
        for (String domain : com.anm.paper.Wire.DOMAINS)
            directory.set(domain, com.anm.paper.Wire.capability(domain));
        for (var example : cases) {
            var input = example.required("input");
            var budgets = input.required("budgets");
            double target = budgets.required("transport").doubleValue() + budgets.required("edge").doubleValue();
            var decision = ServicePolicy.approve("coordinated", example.required("e2e_ms").doubleValue(), target,
                    example.required("candidate"), input.required("observations"), directory);
            assertEquals(example.required("coordinated_approval").booleanValue(), decision.required("approved").booleanValue(),
                    example.toString());
        }
    }

    @Test void onlyThreeConsecutiveDistinctHealthyTicksAfterViolationConfirmRecovery() {
        Recovery recovery = new Recovery();
        recovery.record(0, 110.0, 100);
        recovery.record(1, 90.0, 100);
        recovery.record(1, 90.0, 100);
        recovery.record(2, null, 100);
        recovery.record(3, 90.0, 100);
        assertTrue(recovery.record(4, 90.0, 100).required("recovery_tick").isNull());
        ObjectNode result = recovery.record(5, 90.0, 100);
        assertEquals(0, result.required("first_violation_tick").intValue());
        assertEquals(5, result.required("recovery_tick").intValue());
        assertEquals(5, result.required("ttr_ticks").intValue());
        assertEquals(1, result.required("unknown_ticks").intValue());
        assertEquals(1, recovery.record(6, 101.0, 100).required("reviolations").intValue());
    }
}
