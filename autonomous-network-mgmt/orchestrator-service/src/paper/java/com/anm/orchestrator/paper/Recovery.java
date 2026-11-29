package com.anm.orchestrator.paper;

import com.anm.paper.Wire;
import com.fasterxml.jackson.databind.node.ObjectNode;

/** Counts distinct, adjacent service observations following the first violation. */
final class Recovery {
    private int lastTick = -1;
    private Integer firstViolation;
    private Integer recoveryTick;
    private boolean active;
    private int consecutive;
    private int unknown;
    private int recurrences;
    private String state = "healthy";

    ObjectNode record(int tick, Double elapsed, double target) {
        if (tick > lastTick) {
            if (tick != lastTick + 1) consecutive = 0;
            lastTick = tick;
            if (elapsed == null) {
                consecutive = 0;
                unknown++;
                state = "unknown";
            } else if (elapsed > target) {
                if (firstViolation == null) firstViolation = tick;
                else if (!active) recurrences++;
                active = true;
                consecutive = 0;
                state = "violated";
            } else if (active) {
                consecutive++;
                if (consecutive == 3) {
                    if (recoveryTick == null) recoveryTick = tick;
                    active = false;
                    state = "recovered";
                } else {
                    state = "recovering";
                }
            } else {
                state = "healthy";
            }
        }
        ObjectNode result = Wire.object().put("state", state).put("consecutive_good_ticks", consecutive)
                .put("unknown_ticks", unknown).put("reviolations", recurrences);
        result.put("first_violation_tick", firstViolation);
        result.put("recovery_tick", recoveryTick);
        result.put("ttr_ticks", recoveryTick == null ? null : Integer.valueOf(recoveryTick - firstViolation));
        return result;
    }
}
