"""Restart validation recovery for an operator-owned, drained GPU receiver.

Called by the restart controller while it owns the operation registry lock.
Only checking and verification can be re-entered. The cloud lifecycle is
never replayed. The idle monitor owns the independent automatic request log.
"""

import json
from pathlib import Path
import re
import time
import uuid


RETRYABLE = frozenset({
    "isolated_validation_failed", "restart_health_check_failed",
    "validation_cleanup_pending", "validation_failed",
})
DELAYS = (30, 120, 600, 1800)


def automatic_request(controller, node, op, *, accepted=True):
    """Tie the original request to the independent monitor, not a client flag."""
    file = controller.root.parent / "gpu-idle-recovery" / "attempts.json"
    try:
        row = json.loads(file.read_text())[node["name"]]["dead_gpu_restart"]
        if (not node.get("instance_id") or not op.get("request_id")
                or row["instance_id"] != node["instance_id"]
                or row["request_id"] != op["request_id"]):
            return False
        if not accepted:
            return True
        return row["outcome"] == "accepted" and row["operation_id"] == op["id"]
    except (OSError, ValueError, TypeError, KeyError):
        return False


def owns_pause(node, op):
    """A manual pause, even another 'false' write, supersedes this operation."""
    path = Path(node["state_root"]) / "management.json"
    try:
        if path.stat().st_mtime_ns != op["pause_stamp"]:
            return False
        state = json.loads(path.read_text())
        return (state.get("accepting_new_jobs") is False and not state.get("pause_owner")
                and path.stat().st_mtime_ns == op["pause_stamp"])
    except (OSError, KeyError, ValueError, AttributeError):
        return False


NETWORK_CHECKS = ("controlled_https", "direct_public_blocked", "unavailable_proxy_blocked")


def validation_complete(evidence, gpu_count):
    if (not isinstance(evidence, dict) or type(gpu_count) is not int or gpu_count < 0
            or type(evidence.get("cuda_devices_passed")) is not int):
        return False
    network = evidence.get("network")
    return (evidence.get("passed") is True
            and evidence.get("cuda_devices_passed") == gpu_count
            and (gpu_count <= 1 or evidence.get("collective_backend") == "nccl")
            and evidence.get("hashes_verified") is True
            and evidence.get("resources_released") is True
            and isinstance(network, dict)
            and all(network.get(key) is True for key in NETWORK_CHECKS))


def validation_receipt(evidence, gpu_count):
    """Keep the proof needed after a controller restart, without private fields."""
    if not validation_complete(evidence, gpu_count):
        raise ValueError("validation_failed")
    receipt = {key: evidence[key] for key in
               ("passed", "cuda_devices_passed", "hashes_verified", "resources_released")}
    if gpu_count > 1:
        receipt["collective_backend"] = evidence["collective_backend"]
    receipt["network"] = {key: evidence["network"][key] for key in NETWORK_CHECKS}
    return receipt


def _closed_attempt(root, validation_id):
    if not re.fullmatch(r"[a-f0-9]{32}", str(validation_id)):
        return False
    folder = root / "validation" / validation_id
    try:
        state = json.loads((folder / "state.json").read_text())
        return (state["id"] == validation_id and state.get("status") in ("failed", "completed")
                and state.get("cleanup_finished") is True and state.get("allocation_released") is True)
    except (OSError, ValueError, TypeError, KeyError):
        return False


def requeue_validation(controller, operations, now=None):
    """Persist a new validation ID only after a prior execution was cleaned up."""
    now = time.time() if now is None else now
    latest = {}
    active = set()
    for op in operations:
        name = op["node"]
        if op["phase"] not in ("completed", "failed", "cancelled"):
            active.add(name)
        if name not in latest or op["created_at"] > latest[name]["created_at"]:
            latest[name] = op
    for name, op in latest.items():
        if (name in active or op["id"] in controller.running or op["phase"] != "failed"
                or op.get("error") not in RETRYABLE or op.get("resume") is not True
                or op.get("mode") != "drain" or not op.get("start_requested_at")
                or not op.get("configuration_hash") or not op.get("checking_at")):
            continue
        retries = op.get("validation_retries", 0)
        if now - op["updated_at"] < DELAYS[min(retries, len(DELAYS) - 1)]:
            continue
        node = controller.nodes.get(name)
        if not node or not node.get("dead_gpu_auto_restart", node.get("idle_auto_start", True)):
            continue
        if (not owns_pause(node, op) or not automatic_request(controller, node, op)
                or not op.get("gpus") or op["gpus"] != node.get("configured_gpus")):
            continue
        # A health-only failure did not launch another validation job. Reuse
        # its assigned ID until a terminal, released result has been observed.
        attempt = op.get("validation_id", op["id"])
        if op["error"] != "restart_health_check_failed":
            if not _closed_attempt(controller.root, attempt):
                continue
            attempt = uuid.uuid4().hex
        controller.store(op, phase="checking", checking_at=now,
                         validation_id=attempt, validation_retries=retries + 1,
                         last_validation_error=op["error"], error=None,
                         validation=None, transient_errors=0, accepting_new_jobs=False)
