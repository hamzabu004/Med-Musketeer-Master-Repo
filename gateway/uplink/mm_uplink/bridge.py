"""The uplink bridge: forwards wearable messages between the gateway's Mosquitto and the cloud
(Iteration 4; commands and telemetry since Iteration 5).

```
wearable ──mTLS──► Mosquitto (gateway) ──loopback, gw_uplink──► Bridge ──► the uplink's EMQX session
          mm/fixed/{w}/alert|status|telemetry|command_ack        same topic, payload unchanged, QoS 1
          mm/fixed/{w}/command  ◄──────────────────────────────  checked, then republished, QoS 1
```

- **Up:** `alert`, `status`, `telemetry` and `command_ack`. Nothing is changed on the way: the cloud
  learns the forwarding gateway from its EMQX username (D1).
- **Down (on-demand ECG):** the uplink subscribes on EMQX to `mm/fixed/{w}/command` for each wearable
  whose last local status is `online`, and to no other (Iteration 5, D-11: with `mm/fixed/+/command`
  every gateway would receive every organisation's commands). It unsubscribes when the wearable goes
  offline, and subscribes again for every online wearable when the cloud connection comes back. A
  command is republished on the gateway's broker, QoS 1, not retained, only if it is valid
  command-v1, has not expired, and its wearable is online and not revoked; otherwise it is dropped
  and the cloud's sweeper expires it.
- **Revoked wearables:** a wearable on the revocation list is dropped here as well as refused by
  the broker's ACL. The broker cannot stop a retained status published before the wearable was
  listed, and the ACL file is reloaded a moment after the list changes (D16).
- **At least once while the uplink runs, without storage on the gateway:** a message is
  acknowledged to Mosquitto only once the cloud has acknowledged it, so during a cloud outage the
  unacknowledged messages stay with Mosquitto (bounded by the receive maximum, then its queue,
  `max_queued_messages`), and paho holds the forwarded publishes and sends them again on reconnect.
  The cloud discards duplicate alerts by `msg_id`, and a status applied twice changes nothing.
- **Not across a restart of the uplink:** the local session is clean. Mosquitto 2.0.21 (the Pi's,
  also 2.0.22 and 2.1.2 at times) segfaults when a persistent session is offline while the
  configuration is reloaded with `per_listener_settings true`, and the uplink itself reloads it
  when the revocation list changes (reproduction: gaps.md, decided 2026-11-05). So what a wearable
  sends while the uplink is stopped is lost; systemd restarts it within 5 s. Surviving restarts
  needs storage on the gateway: the outage backlog, which has its own design
  (iteration-4-revocation-sync.md).
- **Presence after a cloud outage:** the cloud turns the gateway's wearables `unknown` when the
  gateway drops, and back to `fixed` on their next status (D15), so each wearable's last status is
  sent again whenever the cloud connection is (re)established.

Threads: paho runs one network thread per connection. `on_message` runs on the local one,
`on_cloud_publish` on the cloud one. paho calls `on_publish` while holding its own outgoing-message
lock, so this class never holds its lock while publishing; a PUBACK that arrives before the
publish has been recorded waits in `_early` until it is picked up.
"""
import json
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import resources

from jsonschema import Draft202012Validator

import paho.mqtt.client as mqtt
from paho.mqtt.enums import CallbackAPIVersion
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.properties import Properties

from mm_uplink.revocations import RevocationStore, is_device_id

log = logging.getLogger(__name__)

FORWARDED = ("alert", "status", "telemetry", "command_ack")
SUBSCRIPTIONS = [(f"mm/fixed/+/{kind}", 1) for kind in FORWARDED]
_COMMAND_VALIDATOR = Draft202012Validator(
    json.loads(resources.files("mm_uplink").joinpath("schemas/command-v1.schema.json").read_text()))
CLIENT_ID = "mm-uplink-bridge"
RECEIVE_MAXIMUM = 20  # unacknowledged messages Mosquitto sends before it queues the rest
EARLY_TTL_S = 60.0


def parse_topic(topic: str) -> tuple[str, str] | None:
    """(wearable id, message type) of a forwardable topic, or None."""
    parts = topic.split("/")
    if len(parts) != 4 or parts[:2] != ["mm", "fixed"] or parts[3] not in FORWARDED:
        return None
    if not is_device_id(parts[2]):
        return None
    return parts[2], parts[3]


def command_topic(device_id: str) -> str:
    return f"mm/fixed/{device_id}/command"


def parse_command_topic(topic: str) -> str | None:
    """The wearable id of mm/fixed/{id}/command, or None."""
    parts = topic.split("/")
    if len(parts) != 4 or parts[:2] != ["mm", "fixed"] or parts[3] != "command" or not is_device_id(parts[2]):
        return None
    return parts[2]


def status_state(payload: bytes) -> str | None:
    try:
        state = json.loads(payload).get("state")
    except (ValueError, UnicodeDecodeError, AttributeError):
        return None
    return state if state in ("online", "offline") else None


@dataclass(frozen=True)
class Pending:
    local_mid: int | None  # None: a status sent again from memory, nothing to acknowledge locally
    generation: int  # the local connection it arrived on; an ack on a later one would be wrong
    topic: str


# Publishes to the cloud: (topic, payload) -> the paho message id.
CloudPublish = Callable[[str, bytes], int]
# Subscribes to or unsubscribes from a topic on the cloud session.
CloudTopic = Callable[[str], None]


def _nothing(_topic: str) -> None:
    pass


class Bridge:
    def __init__(self, store: RevocationStore, cloud_publish: CloudPublish, local: mqtt.Client | None = None,
                 cloud_subscribe: CloudTopic = _nothing, cloud_unsubscribe: CloudTopic = _nothing,
                 now: Callable[[], datetime] = lambda: datetime.now(UTC)):
        self.store = store
        self.cloud_publish = cloud_publish
        self.cloud_subscribe = cloud_subscribe
        self.cloud_unsubscribe = cloud_unsubscribe
        self.now = now
        self.local = local
        self._online: set[str] = set()  # wearables whose last status is online; their commands are subscribed
        self._lock = threading.Lock()
        self._generation = 0
        self._pending: dict[int, Pending] = {}  # cloud mid -> what to acknowledge when the cloud does
        self._early: dict[int, tuple[mqtt.ReasonCode, float]] = {}  # PUBACKs seen before the mid was recorded
        self._statuses: dict[str, bytes] = {}  # wearable id -> its last status payload

    # --- the local connection -------------------------------------------------------------------

    @classmethod
    def connect(cls, store: RevocationStore, cloud_publish: CloudPublish, host: str, port: int,
                username: str, password: str, cloud_subscribe: CloudTopic = _nothing,
                cloud_unsubscribe: CloudTopic = _nothing) -> "Bridge":
        """A bridge with its own client on the gateway's loopback listener, connecting in the background."""
        local = mqtt.Client(CallbackAPIVersion.VERSION2, client_id=CLIENT_ID, protocol=mqtt.MQTTv5,
                            manual_ack=True)
        local.username_pw_set(username, password)
        local.reconnect_delay_set(1, 30)
        bridge = cls(store, cloud_publish, local, cloud_subscribe, cloud_unsubscribe)
        local.on_connect = bridge._on_local_connect
        local.on_disconnect = bridge._on_local_disconnect
        local.on_message = bridge.on_message
        properties = Properties(PacketTypes.CONNECT)
        properties.ReceiveMaximum = RECEIVE_MAXIMUM  # session expiry 0: the session ends with the connection
        log.info("bridge connecting to the gateway broker at %s:%s as %s", host, port, username)
        # Clean session: a persistent one can crash the gateway's Mosquitto (module docstring).
        local.connect_async(host, port, keepalive=30, clean_start=True, properties=properties)
        local.loop_start()
        return bridge

    def stop(self) -> None:
        if self.local is not None:
            self.local.disconnect()
            self.local.loop_stop()

    def _on_local_connect(self, client, _userdata, _flags, code, _props):
        if code.is_failure:
            log.warning("gateway broker refused the bridge: %s", code)
            return
        with self._lock:
            self._generation += 1
        log.info("bridge connected to the gateway broker")
        # Every time, so that the retained statuses arrive again.
        client.subscribe(SUBSCRIPTIONS)

    def _on_local_disconnect(self, _client, _userdata, _flags, code, _props):
        log.warning("bridge disconnected from the gateway broker (%s); messages not yet forwarded are "
                    "delivered again only if the broker still holds them", code)

    def _ack(self, mid: int) -> None:
        if self.local is not None:
            self.local.ack(mid, 1)

    # --- forwarding ------------------------------------------------------------------------------

    def on_message(self, _client, _userdata, message) -> None:
        parsed = parse_topic(message.topic)
        if parsed is None:
            log.warning("not forwarded: unexpected topic %r", message.topic)
            self._ack(message.mid)
            return
        device_id, kind = parsed
        if self.store.listed(device_id):
            log.warning("not forwarded: %s from %s, a revoked wearable", kind, device_id)
            self._ack(message.mid)
            return
        payload = bytes(message.payload)
        if kind == "status":
            with self._lock:
                self._statuses[device_id] = payload
            self._presence(device_id, status_state(payload) == "online")
        with self._lock:
            generation = self._generation
        self._forward(message.topic, payload, Pending(message.mid if message.qos > 0 else None, generation,
                                                      message.topic))

    def _presence(self, device_id: str, online: bool) -> None:
        """Subscribes to a wearable's commands while it is online, and only then (D-11)."""
        with self._lock:
            changed = online != (device_id in self._online)
            if online:
                self._online.add(device_id)
            else:
                self._online.discard(device_id)
        if changed:
            (self.cloud_subscribe if online else self.cloud_unsubscribe)(command_topic(device_id))

    def revocations_changed(self) -> None:
        """A new revocation list was stored: a listed wearable gets no commands, so stop receiving them."""
        with self._lock:
            listed = sorted(d for d in self._online if self.store.listed(d))
            self._online.difference_update(listed)
        for device_id in listed:
            self.cloud_unsubscribe(command_topic(device_id))
            log.info("unsubscribed from the commands of %s, now a revoked wearable", device_id)

    def deliver_command(self, topic: str, payload: bytes) -> bool:
        """A command from the cloud: republished on the gateway's broker if it may be. True if it was."""
        device_id = parse_command_topic(topic)
        if device_id is None:
            log.warning("command dropped: unexpected topic %r", topic)
            return False
        try:
            command = json.loads(payload)
        except (ValueError, UnicodeDecodeError):
            log.warning("command for %s dropped: not JSON", device_id)
            return False
        errors = list(_COMMAND_VALIDATOR.iter_errors(command))
        if errors:
            log.warning("command for %s dropped: not command-v1 (%s)", device_id, errors[0].message)
            return False
        try:
            expires_at = datetime.fromisoformat(command["expires_at"])
        except ValueError:
            log.warning("command %s dropped: expires_at is not a time", command["command_id"])
            return False
        if expires_at.tzinfo is None or expires_at <= self.now():
            log.warning("command %s for %s dropped: expired", command["command_id"], device_id)
            return False
        if self.store.listed(device_id):
            log.warning("command %s dropped: %s is a revoked wearable", command["command_id"], device_id)
            return False
        with self._lock:
            online = device_id in self._online
        if not online or self.local is None:
            log.warning("command %s dropped: %s is not online here", command["command_id"], device_id)
            return False
        self.local.publish(topic, payload, qos=1, retain=False)
        log.info("delivered %s %s to %s", command["type"], command["command_id"], device_id)
        return True

    def cloud_connected(self) -> None:
        """Sends each wearable's last status again (the cloud turned them `unknown` meanwhile) and
        subscribes again to the commands of each online wearable."""
        with self._lock:
            online = sorted(self._online)
        for device_id in online:
            if not self.store.listed(device_id):
                self.cloud_subscribe(command_topic(device_id))
        with self._lock:
            statuses = list(self._statuses.items())
        for device_id, payload in statuses:
            if self.store.listed(device_id):
                continue
            topic = f"mm/fixed/{device_id}/status"
            self._forward(topic, payload, Pending(None, -1, topic))
        if statuses:
            log.info("sent the last status of %s wearables again", len(statuses))

    def _forward(self, topic: str, payload: bytes, pending: Pending) -> None:
        mid = self.cloud_publish(topic, payload)  # never under self._lock (see the module docstring)
        with self._lock:
            early = self._early.pop(mid, None)
            if early is None:
                self._pending[mid] = pending
                return
        self._finish(pending, early[0])

    def on_cloud_publish(self, _client, _userdata, mid, reason_code, _props) -> None:
        """The cloud's PUBACK; chained from the uplink's on_publish (also called for its own status)."""
        with self._lock:
            pending = self._pending.pop(mid, None)
            if pending is None:
                now = time.monotonic()
                self._early = {m: v for m, v in self._early.items() if now - v[1] < EARLY_TTL_S}
                self._early[mid] = (reason_code, now)
                return
        self._finish(pending, reason_code)

    def _finish(self, pending: Pending, reason_code) -> None:
        failed = reason_code is not None and getattr(reason_code, "is_failure", False)
        if failed:
            # Retrying cannot help (e.g. 0x87 Not authorized): acknowledge, so it is not redelivered forever.
            log.warning("cloud refused %s: %s", pending.topic, reason_code)
        else:
            log.info("forwarded %s", pending.topic)
        if pending.local_mid is None:
            return
        with self._lock:
            current = pending.generation == self._generation
        if current:
            self._ack(pending.local_mid)
        # Otherwise the bridge has reconnected to the gateway broker since: this packet id belongs to
        # the old connection and must not be acknowledged on the new one.
