package com.anm.orchestrator.paper;

import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.node.ObjectNode;
import org.junit.jupiter.api.Test;
import static org.junit.jupiter.api.Assertions.*;

class NetworkCoordinatorTest {
    private ObjectNode sample(String flow, int issued, int version, double end) {
        return Wire.object().put("flow_id", flow).put("issue_tick", issued).put("version", version)
                .put("ingress_ms", issued * 100.0).put("transport_exit_ms", end - 10)
                .put("exit_ms", end).put("probe_id", "run/" + flow + "/" + issued)
                .put("link", "r1-r4").put("cost", 10);
    }

    @Test void selectsFreshestCompletedManagedRequestWithoutUsingWitnessOrOldConfiguration() {
        var completed = Wire.JSON.createArrayNode().add(sample("B", 4, 1, 470))
                .add(sample("A", 3, 0, 450)).add(sample("A", 2, 1, 455))
                .add(sample("A", 1, 1, 460));
        var chosen = NetworkCoordinator.controllingSample("run", completed, 4, 1, -1);
        assertEquals("run/A/2", chosen.required("probe_id").asText());
        assertNull(NetworkCoordinator.controllingSample("run", completed, 4, 1, 2));
    }

    @Test void rejectsFutureOrForeignProbeBeforeItCanReachThePolicy() {
        var future = Wire.JSON.createArrayNode().add(sample("A", 0, 0, 100.01));
        assertThrows(IllegalArgumentException.class,
                () -> NetworkCoordinator.controllingSample("run", future, 0, 0, -1));
        var foreign = Wire.JSON.createArrayNode().add(sample("A", 0, 0, 50).put("probe_id","other/A/0"));
        assertThrows(IllegalArgumentException.class,
                () -> NetworkCoordinator.controllingSample("run", foreign, 0, 0, -1));
    }
}
