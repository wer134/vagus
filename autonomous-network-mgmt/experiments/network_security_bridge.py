"""Correlate observer evidence with a single, pre-authorized local device operation."""
import copy
import hashlib
import hmac
import secrets
import sys
import threading
from pathlib import Path

from paper_experiment import encode, request

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from simulation.paper_http import ApiError, make_server


def event_key(kind, operation, evidence):
    ids = [evidence.get(key) for key in ("runId", "observationId")]
    if not all(isinstance(value, str) and value.strip() for value in ids):
        raise ApiError("missing run or observation identity")
    return hashlib.sha256(encode([kind, operation, *ids])).hexdigest()


class SecurityBridge:
    def __init__(self, kind, coordinator_url="http://127.0.0.1:28082", port=None):
        if kind not in ("ospf", "ovs"):
            raise ValueError("unrecognized security adapter")
        self.kind = kind
        self.url = coordinator_url.rstrip("/") + "/v2/security"
        self.port = (25121 if kind == "ospf" else 25122) if port is None else port
        self.entries = {}
        self.lock = threading.RLock()

    def __enter__(self):
        self.server = make_server("127.0.0.1", self.port, {"kind": self.kind}, self.device)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        return self

    def __exit__(self, *args):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()

    def arm(self, evidence, operation):
        key = event_key(self.kind, "apply_fixed", evidence)
        with self.lock:
            previous = self.entries.get(key)
            if previous is not None:
                if previous["evidence"] != evidence:
                    raise ApiError("conflicting evidence for the approved operation", 409)
                return previous["ticket"]
            ticket = secrets.token_hex(24)
            self.entries[key] = {"evidence": copy.deepcopy(evidence), "ticket": ticket,
                                 "operation": operation, "result": None}
            return ticket

    def device(self, path, body):
        if path != "/apply" or body.get("kind") != self.kind or body.get("operation") != "apply_fixed":
            raise ApiError("unknown device operation", 404)
        key = event_key(self.kind, "apply_fixed", body["evidence"])
        with self.lock:
            entry = self.entries.get(key)
            if (entry is None or entry["evidence"] != body["evidence"]
                    or body.get("event_key") != key or body.get("run_id") != entry["evidence"]["runId"]
                    or body.get("command_id") != self.kind + "/" + key
                    or not hmac.compare_digest(entry["ticket"], str(body.get("ticket", "")))):
                raise ApiError("local operation not authorized", 403)
            if entry["result"] is None:
                # An ambiguous device error requires new readback before another write.
                operation = entry["operation"]
                if operation is None:
                    raise ApiError("device outcome is unknown", 409)
                entry["operation"] = None
                receipt = operation()
                if not isinstance(receipt, dict):
                    raise ApiError("device returned no receipt", 502)
                result = {k: body[k] for k in ("run_id", "kind", "operation", "event_key", "command_id")}
                entry["result"] = dict(result, applied=True, device_receipt=receipt)
            return entry["result"]

    def _publish(self, operation, evidence, **extra):
        key = event_key(self.kind, operation, evidence)
        body = dict(run_id=evidence["runId"], event_key=key, operation=operation,
                    kind=self.kind, evidence=evidence, **extra)
        result = request(self.url, body)
        if result.get("event_key") != key or not result.get("events") or not result.get("receipt"):
            raise RuntimeError("missing correlated Kafka evidence")
        return result

    def observe(self, observation):
        return self._publish("observe", observation)

    def apply(self, observation, fixed_restore):
        return self._publish("apply_fixed", observation, ticket=self.arm(observation, fixed_restore))
