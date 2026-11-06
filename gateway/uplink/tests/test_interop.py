"""TC-B05 to TC-B12 on a real Mosquitto 2.0.21: the uplink enforcing the wearable revocation list
(TC-B05 to B08), and its bridge forwarding wearable messages to the cloud (TC-B09 to B12).

The cases run in order on one gateway broker, one cloud stand-in and one set of wearables
(tests/brokers.py). Set MM_EVIDENCE_DIR to keep the broker logs, the client output and
tc_b05_b12_uplink.json. On the Pi itself these cases are procedures H-B06 and H-B07
(hardware_test_procedures.md).
"""
import json
import logging
import os
import re
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from mm_uplink.config import Config
from mm_uplink.service import Uplink
from tests.brokers import UPLINK_PASSWORD, CloudBroker, GatewayBroker, Material, podman_available
from tests.test_revocations import listing

pytestmark = [pytest.mark.interop,
              pytest.mark.skipif(not podman_available(), reason="podman with eclipse-mosquitto:2.0.21 not available")]

EVIDENCE = Path(os.environ["MM_EVIDENCE_DIR"]) if os.environ.get("MM_EVIDENCE_DIR") else None
DENIED = "RC:135"  # MQTT 5 PUBACK 0x87, Not authorized
RECORD: dict = {}


def wait(condition, timeout: float = 10, step: float = 0.1) -> float | None:
    """Seconds until `condition()` held, or None on timeout."""
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if condition():
            return time.monotonic() - started
        time.sleep(step)
    return None


class World:
    def __init__(self, workdir: Path):
        self.material = Material(workdir)
        self.ids = self.material.ids
        self.gateway = GatewayBroker(workdir, self.material)
        self.cloud = CloudBroker(workdir, self.material)
        self.workdir = workdir
        self.uplink: Uplink | None = None

    def config(self) -> Config:
        certs = self.material.certs
        secret = self.workdir / "uplink-local.secret"
        secret.write_text(UPLINK_PASSWORD + "\n")
        return Config(cloud_host="127.0.0.1", cloud_port=self.cloud.port, cloud_name="cloud.medmusketeer.local",
                      ca_file=certs / "ca.crt", cert_file=certs / "gateway.crt", key_file=certs / "gateway.key",
                      state_file=self.gateway.state / "revocations.json", acl_file=self.gateway.acl,
                      mosquitto_pid_file=self.workdir / "unused.pid",
                      reload_command=tuple(self.gateway.reload_command), retry_s=1,
                      local_host="127.0.0.1", local_port=self.gateway.services_port, local_password_file=secret)

    def start_uplink(self) -> Uplink:
        self.uplink = Uplink(self.config())
        self.uplink.start()
        return self.uplink

    def stop_uplink(self) -> None:
        if self.uplink:
            self.uplink.stop()
            self.uplink = None

    def reported(self, version: int) -> bool:
        return f'"revocation_version": {version}' in self.cloud.statuses()

    def delivered(self, text: str) -> bool:
        return text in self.gateway.output("monitor")


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    world = World(tmp_path_factory.mktemp("uplink"))
    world.cloud.start()
    world.gateway.start()
    world.gateway.monitor()
    yield world
    world.stop_uplink()
    for container in (world.gateway, world.cloud):
        container.remove(EVIDENCE)
    if EVIDENCE:
        (EVIDENCE / "tc_b05_b12_uplink.json").write_text(json.dumps(RECORD, indent=2) + "\n")
        for path in world.gateway.out.glob("*.txt"):
            (EVIDENCE / f"client-{path.name}").write_text(path.read_text())


def send(process, text: str) -> None:
    process.stdin.write(text + "\n")
    process.stdin.flush()


# --- TC-B05 ------------------------------------------------------------------------------------

def test_tc_b05_a_listed_wearable_is_cut_off_on_its_open_connection(world):
    gw, a, b = world.gateway, world.ids["a"], world.ids["b"]
    pub_a, pub_b = gw.open_publisher("a"), gw.open_publisher("b")
    sub_a = gw.open_subscriber("a")
    send(pub_a, "a-before")
    gw.command("a", "cmd-before")
    assert wait(lambda: world.delivered("a-before")) is not None
    assert wait(lambda: "cmd-before" in gw.output("sub-a")) is not None

    uplink = world.start_uplink()
    assert wait(lambda: world.reported(1) is False and "online" in world.cloud.statuses()) is not None  # no list yet
    reloads = gw.log().count("Reloading config")
    started = time.monotonic()
    world.cloud.publish_list(json.dumps(listing(2, a)))
    applied = wait(lambda: uplink.enforcer.enforced_version == 2)
    assert applied is not None and applied < 10
    assert f"user {a}\ntopic deny #" in gw.acl.read_text()
    assert wait(lambda: world.reported(2)) is not None  # the cloud learns the version enforced
    # The uplink counts the list as enforced once it has sent SIGHUP; Mosquitto reloads after that.
    assert gw.wait_log("Reloading config", reloads + 1)
    elapsed = time.monotonic() - started
    assert elapsed < 10

    send(pub_a, "a-after")
    send(pub_b, "b-after")
    gw.command("a", "cmd-after")
    assert wait(lambda: world.delivered("b-after")) is not None
    time.sleep(1)
    assert not world.delivered("a-after")
    assert "cmd-after" not in gw.output("sub-a")
    assert DENIED in gw.fresh_publish("a", "a-fresh")
    assert pub_a.poll() is None and sub_a.poll() is None  # the connection stays open (Slice 0)
    assert uplink.store.listed(a) and not uplink.store.listed(b)
    RECORD["tc_b05"] = {"list_to_enforced_and_reported_s": round(elapsed, 3), "open_connection_cut_off": True,
                        "fresh_connection_puback": DENIED, "other_wearable_unaffected": True}


# --- TC-B06 ------------------------------------------------------------------------------------

def test_tc_b06_older_equal_and_invalid_lists_are_ignored(world):
    uplink, a, b = world.uplink, world.ids["a"], world.ids["b"]
    acl_before = world.gateway.acl.read_text()
    for label, payload in (("older", json.dumps(listing(1, b))), ("equal", json.dumps(listing(2))),
                           ("invalid", "{not json"), ("injection", json.dumps(listing(9, f"{b}\ntopic readwrite #")))):
        world.cloud.publish_list(payload)
        time.sleep(1)
        assert uplink.store.version == 2, label
        assert world.gateway.acl.read_text() == acl_before, label
    assert uplink.store.listed(a) and not uplink.store.listed(b)
    send_ok = world.gateway.fresh_publish("b", "b-check")
    assert DENIED not in send_ok and wait(lambda: world.delivered("b-check")) is not None
    RECORD["tc_b06"] = {"ignored": ["older", "equal", "invalid", "injection"], "version_kept": 2}


# --- TC-B07 ------------------------------------------------------------------------------------

def test_tc_b07_the_stored_list_is_enforced_at_start_before_the_cloud_is_reached(world):
    world.stop_uplink()
    world.cloud.stop()  # the cloud is unreachable from here on
    # A broker that lost the generated file (e.g. setup_mosquitto.sh run again): patterns only.
    from mm_uplink.enforce import PATTERNS
    world.gateway.acl.write_text(PATTERNS)
    world.gateway.acl.chmod(0o600)
    reloads = world.gateway.log().count("Reloading config")
    subprocess.run(world.gateway.reload_command, check=True, capture_output=True)
    assert world.gateway.wait_log("Reloading config", reloads + 1)
    assert "RC:0" in world.gateway.fresh_publish("a", "a-unprotected")  # nothing refuses it now

    uplink = world.start_uplink()
    assert uplink.enforcer.enforced_version == 2  # applied in start(), before any connection
    assert f"user {world.ids['a']}" in world.gateway.acl.read_text()
    assert DENIED in world.gateway.fresh_publish("a", "a-after-restart")
    RECORD["tc_b07"] = {"enforced_version_at_start": 2, "cloud_reachable": False}


# --- TC-B08 ------------------------------------------------------------------------------------

def test_tc_b08_offline_the_list_holds_and_on_reconnect_the_current_one_is_enforced(world):
    gw, a, b, c = world.gateway, world.ids["a"], world.ids["b"], world.ids["c"]
    time.sleep(3)  # well into the outage
    assert DENIED in gw.fresh_publish("a", "a-offline")
    assert DENIED not in gw.fresh_publish("b", "b-offline")
    assert wait(lambda: world.delivered("b-offline")) is not None

    world.cloud.restart()
    started = time.monotonic()
    world.cloud.publish_list(json.dumps(listing(3, c)))  # a lifted, c listed while the gateway was away
    reconnected = wait(lambda: world.uplink.enforcer.enforced_version == 3, timeout=90, step=0.5)
    assert reconnected is not None, "the uplink did not pick up the list after the cloud came back"
    assert wait(lambda: world.reported(3), timeout=10) is not None
    assert DENIED not in gw.fresh_publish("a", "a-lifted")
    assert DENIED in gw.fresh_publish("c", "c-listed")
    assert DENIED not in gw.fresh_publish("b", "b-still")
    RECORD["tc_b08"] = {"offline": {"a": "refused", "b": "accepted"},
                        "cloud_back_to_list_enforced_s": round(time.monotonic() - started, 3),
                        "after_reconnect": {"a": "accepted (lifted)", "c": "refused", "b": "accepted"}}


# --- TC-B09 to TC-B12: the bridge ----------------------------------------------------------------
# From here on the list is version 3 (c listed), and the uplink started in TC-B07 runs.

def alert(marker: str) -> str:
    return json.dumps({"v": 1, "msg_id": str(uuid.uuid4()), "marker": marker})


def forwarded(world, who: str, kind: str, payload: str) -> int:
    """How often the cloud received this payload on the wearable's topic."""
    return world.cloud.forwarded().count(f"mm/fixed/{world.ids[who]}/{kind} {payload}\n")


def test_tc_b09_a_wearables_alert_and_status_reach_the_cloud_unchanged(world):
    gw, cloud, b = world.gateway, world.cloud, world.ids["b"]
    assert gw.wait_log("as mm-uplink-bridge"), "the bridge never connected to the gateway broker"
    payload, status = alert("b09"), '{"v":1,"state":"online","marker":"b09"}'
    started = time.monotonic()
    assert "RC:0" in gw.publish("b", "alert", payload)
    assert wait(lambda: forwarded(world, "b", "alert", payload) >= 1) is not None, cloud.forwarded()[-2000:]
    arrived = time.monotonic() - started  # includes starting mosquitto_pub in the container
    assert "RC:0" in gw.publish("b", "status", status, retain=True)
    assert wait(lambda: forwarded(world, "b", "status", status) >= 1) is not None
    # Published by the gateway's own mTLS session (client id = its CN), which is what EMQX attests (D1).
    gateway_id = world.material.ids["gateway"]
    assert re.search(rf"Received PUBLISH from {gateway_id} \(d\d, q1, r0, m\d+, 'mm/fixed/{b}/alert'", cloud.log())
    RECORD["tc_b09"] = {"publish_to_cloud_s": round(arrived, 3), "topic": f"mm/fixed/{b}/alert",
                        "payload_unchanged": True, "cloud_retain": False, "publisher": gateway_id}
    world.b09_status = status


def test_tc_b10_a_listed_wearables_messages_are_not_forwarded_not_even_its_retained_status(world, caplog):
    gw, uplink = world.gateway, world.uplink
    caplog.set_level(logging.WARNING, logger="mm_uplink.bridge")
    world.cloud.publish_list(json.dumps(listing(4)))  # nobody listed: c may publish
    assert wait(lambda: uplink.enforcer.enforced_version == 4) is not None
    assert gw.wait_log("Reloading config", gw.log().count("Reloading config"))
    c_status = '{"v":1,"state":"online","marker":"b10-c"}'
    assert "RC:0" in gw.publish("c", "status", c_status, retain=True)
    assert wait(lambda: forwarded(world, "c", "status", c_status) == 1) is not None

    world.cloud.publish_list(json.dumps(listing(5, world.ids["c"])))  # c listed; its status stays retained
    assert wait(lambda: uplink.enforcer.enforced_version == 5) is not None
    assert wait(lambda: DENIED in gw.fresh_publish("c", "c-after"), timeout=10) is not None
    b_before = forwarded(world, "b", "status", world.b09_status)

    world.stop_uplink()  # a new bridge session: Mosquitto hands it every retained status again
    world.start_uplink()
    assert wait(lambda: forwarded(world, "b", "status", world.b09_status) > b_before, timeout=30) is not None
    time.sleep(1)
    assert forwarded(world, "c", "status", c_status) == 1  # only the one sent before it was listed
    assert f"status from {world.ids['c']}, a revoked wearable" in caplog.text
    RECORD["tc_b10"] = {"listed": "c", "retained_status_of_listed_forwarded": False,
                        "fresh_publish_of_listed": DENIED, "unlisted_retained_status_forwarded": True}


def test_tc_b11_alerts_survive_a_cloud_outage_and_the_broker_survives_an_uplink_restart(world):
    gw, cloud = world.gateway, world.cloud
    # 1. The cloud is down, the uplink runs: paho holds the publishes, Mosquitto the unacknowledged originals.
    cloud.stop()
    during = [alert(f"b11-outage-{n}") for n in range(3)]
    for payload in during:
        assert "RC:0" in gw.publish("b", "alert", payload)
    time.sleep(2)
    cloud.restart()
    back = wait(lambda: all(forwarded(world, "b", "alert", p) >= 1 for p in during), timeout=90, step=0.5)
    assert back is not None, "alerts sent during the outage did not arrive"

    # 2. The uplink stops while it holds unacknowledged alerts, and the broker reloads its
    # configuration meanwhile (logrotate does, and the uplink at start). With a persistent bridge
    # session this sequence crashes Mosquitto 2.0.21 (gaps.md); with the clean session it must not.
    cloud.stop()
    held = [alert(f"b11-restart-{n}") for n in range(2)]
    for payload in held:
        assert "RC:0" in gw.publish("b", "alert", payload)
    time.sleep(1)
    world.stop_uplink()
    reloads = gw.log().count("Reloading config")
    subprocess.run(gw.reload_command, check=True, capture_output=True)
    assert gw.wait_log("Reloading config", reloads + 1)
    while_down = alert("b11-while-down")
    assert "RC:0" in gw.publish("b", "alert", while_down)  # nobody subscribed: Mosquitto drops it
    sessions = gw.log().count("as mm-uplink-bridge")
    cloud.restart()
    world.start_uplink()
    assert gw.wait_log("as mm-uplink-bridge", sessions + 1), "the bridge did not reconnect"
    after = alert("b11-after-restart")
    started = time.monotonic()
    assert "RC:0" in gw.publish("b", "alert", after)
    arrived = wait(lambda: forwarded(world, "b", "alert", after) >= 1, timeout=90, step=0.5)
    arrived = None if arrived is None else time.monotonic() - started
    running = subprocess.run(["podman", "inspect", "-f", "{{.State.Running}}", gw.name], capture_output=True, text=True)
    assert running.stdout.strip() == "true", "the gateway broker died"
    assert arrived is not None, "an alert sent after the uplink restarted did not arrive"
    time.sleep(2)
    counts = {p: forwarded(world, "b", "alert", p) for p in during}
    RECORD["tc_b11"] = {"cloud_outage": {"sent": len(during), "arrived": sum(1 for c in counts.values() if c),
                                         "deliveries_per_alert": sorted(counts.values()),
                                         "cloud_back_to_arrived_s": round(back, 3)},
                        "uplink_restart": {"held_when_stopped": len(held),
                                           "held_delivered": sum(1 for p in held if forwarded(world, "b", "alert", p)),
                                           "sent_while_stopped_delivered": forwarded(world, "b", "alert", while_down),
                                           "gateway_broker_survived_reload": True,
                                           "after_restart_publish_to_cloud_s": round(arrived, 3)}}


def test_tc_b12_each_wearables_last_status_is_sent_again_when_the_cloud_reconnects(world):
    gw, cloud = world.gateway, world.cloud
    bridge_sessions = gw.log().count("as mm-uplink-bridge")
    before = forwarded(world, "b", "status", world.b09_status)
    cloud.stop()
    cloud.restart()
    replayed = wait(lambda: forwarded(world, "b", "status", world.b09_status) > before, timeout=90, step=0.5)
    assert replayed is not None, "the wearable's status was not sent again"
    assert gw.log().count("as mm-uplink-bridge") == bridge_sessions  # from memory, not a new local session
    assert forwarded(world, "c", "status", '{"v":1,"state":"online","marker":"b10-c"}') == 1  # still listed
    RECORD["tc_b12"] = {"status_sent_again_after_cloud_reconnect": True, "new_local_session": False,
                        "listed_wearable_replayed": False, "cloud_back_to_status_s": round(replayed, 3)}
