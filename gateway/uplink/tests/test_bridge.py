"""Unit tests: the bridge's forwarding rules, without brokers (the brokers: test_interop.py, TC-B09 to B12)."""
import json
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from paho.mqtt.packettypes import PacketTypes
from paho.mqtt.reasoncodes import ReasonCode

from mm_uplink.bridge import Bridge, parse_topic
from mm_uplink.config import Config
from mm_uplink.revocations import RevocationStore
from tests.test_revocations import listing

A, B = str(uuid.uuid4()), str(uuid.uuid4())
OK = ReasonCode(PacketTypes.PUBACK, "Success")
DENIED = ReasonCode(PacketTypes.PUBACK, "Not authorized")


class FakeLocal:
    def __init__(self):
        self.acked: list[int] = []
        self.published: list[tuple[str, bytes, int, bool]] = []

    def publish(self, topic, payload, qos, retain):
        self.published.append((topic, payload, qos, retain))

    def ack(self, mid, qos):
        assert qos == 1
        self.acked.append(mid)


class FakeCloud:
    """Records publishes; `answer_first` makes the PUBACK arrive before publish() has returned."""

    def __init__(self):
        self.sent: list[tuple[int, str, bytes]] = []
        self.next_mid = 100
        self.bridge: Bridge | None = None
        self.answer_first: ReasonCode | None = None

    def publish(self, topic, payload):
        self.next_mid += 1
        self.sent.append((self.next_mid, topic, payload))
        if self.answer_first is not None:
            self.bridge.on_cloud_publish(None, None, self.next_mid, self.answer_first, None)
        return self.next_mid

    def puback(self, index=-1, code=OK):
        self.bridge.on_cloud_publish(None, None, self.sent[index][0], code, None)


NOW = datetime(2026, 12, 9, 10, 0, tzinfo=UTC)


@pytest.fixture
def world(tmp_path):
    store = RevocationStore(tmp_path / "revocations.json")
    cloud, local = FakeCloud(), FakeLocal()
    subscriptions: list[tuple[str, str]] = []
    bridge = Bridge(store, cloud.publish, local, cloud_subscribe=lambda t: subscriptions.append(("sub", t)),
                    cloud_unsubscribe=lambda t: subscriptions.append(("unsub", t)), now=lambda: NOW)
    cloud.bridge = bridge
    return SimpleNamespace(store=store, cloud=cloud, local=local, bridge=bridge, subscriptions=subscriptions)


def message(topic, payload=b"{}", mid=1, qos=1):
    return SimpleNamespace(topic=topic, payload=payload, mid=mid, qos=qos)


def deliver(world, *args, **kwargs):
    world.bridge.on_message(None, None, message(*args, **kwargs))


@pytest.mark.parametrize("topic, expected", [
    (f"mm/fixed/{A}/alert", (A, "alert")),
    (f"mm/fixed/{A}/status", (A, "status")),
    (f"mm/fixed/{A}/telemetry", (A, "telemetry")),  # on-demand ECG (Iteration 5)
    (f"mm/fixed/{A}/command_ack", (A, "command_ack")),
    (f"mm/fixed/{A}/command", None),  # comes down, never goes up
    (f"mm/fixed/{A}/result", None),
    (f"mm/fixed/{A.upper()}/alert", None),  # not canonical
    ("mm/fixed/not-a-uuid/alert", None),
    (f"mm/mobile/{A}/alert", None),
    (f"mm/fixed/{A}/alert/extra", None),
])
def test_only_wearable_messages_of_a_canonical_wearable_id_are_forwarded(topic, expected):
    assert parse_topic(topic) == expected


def test_a_message_is_forwarded_unchanged_and_acknowledged_only_after_the_cloud(world):
    payload = json.dumps({"v": 1, "msg_id": str(uuid.uuid4())}).encode()
    deliver(world, f"mm/fixed/{A}/alert", payload, mid=7)
    assert [(t, p) for _m, t, p in world.cloud.sent] == [(f"mm/fixed/{A}/alert", payload)]
    assert world.local.acked == []  # still queued in Mosquitto if the uplink stops now
    world.cloud.puback()
    assert world.local.acked == [7]


def test_a_puback_before_publish_returns_is_not_lost(world):
    world.cloud.answer_first = OK
    deliver(world, f"mm/fixed/{A}/alert", mid=8)
    assert world.local.acked == [8]


def test_a_refused_publish_is_acknowledged_so_it_is_not_redelivered_forever(world, caplog):
    deliver(world, f"mm/fixed/{A}/alert", mid=9)
    world.cloud.puback(code=DENIED)
    assert world.local.acked == [9]
    assert "cloud refused" in caplog.text


def test_unexpected_topics_are_acknowledged_and_dropped(world):
    deliver(world, f"mm/fixed/{A}/result", mid=3)
    assert world.cloud.sent == [] and world.local.acked == [3]


def test_a_listed_wearable_is_dropped_also_its_retained_status(world, caplog):
    world.store.offer(json.dumps(listing(2, A)))
    deliver(world, f"mm/fixed/{A}/status", b'{"v":1,"state":"online"}', mid=4)
    deliver(world, f"mm/fixed/{A}/alert", mid=5)
    deliver(world, f"mm/fixed/{B}/alert", mid=6)
    assert [t for _m, t, _p in world.cloud.sent] == [f"mm/fixed/{B}/alert"]
    assert world.local.acked == [4, 5]
    assert "revoked wearable" in caplog.text
    world.bridge.cloud_connected()  # its status is not remembered for replay either
    assert len(world.cloud.sent) == 1


def test_the_last_status_of_each_wearable_is_sent_again_when_the_cloud_reconnects(world):
    deliver(world, f"mm/fixed/{A}/status", b"a-online", mid=1)
    deliver(world, f"mm/fixed/{A}/status", b"a-offline", mid=2)
    deliver(world, f"mm/fixed/{B}/status", b"b-online", mid=3)
    deliver(world, f"mm/fixed/{B}/alert", b"alert", mid=4)
    for index in range(4):
        world.cloud.puback(index)
    world.cloud.sent.clear()
    world.bridge.cloud_connected()
    assert sorted((t, p) for _m, t, p in world.cloud.sent) == sorted(
        [(f"mm/fixed/{A}/status", b"a-offline"), (f"mm/fixed/{B}/status", b"b-online")])
    world.cloud.puback(0)
    world.cloud.puback(1)
    assert world.local.acked == [1, 2, 3, 4]  # replays acknowledge nothing locally


def test_a_status_revoked_after_it_was_remembered_is_not_sent_again(world):
    deliver(world, f"mm/fixed/{A}/status", b"a-online", mid=1)
    world.store.offer(json.dumps(listing(2, A)))
    world.cloud.sent.clear()
    world.bridge.cloud_connected()
    assert world.cloud.sent == []


def test_an_ack_for_a_previous_local_connection_is_not_sent(world):
    world.bridge._on_local_connect(SimpleNamespace(subscribe=lambda subs: None), None,
                                   SimpleNamespace(session_present=True), OK, None)
    deliver(world, f"mm/fixed/{A}/alert", mid=11)
    world.bridge._on_local_connect(SimpleNamespace(subscribe=lambda subs: None), None,
                                   SimpleNamespace(session_present=True), OK, None)
    world.cloud.puback()
    assert world.local.acked == []  # Mosquitto delivers it again on the new connection


def test_the_local_connection_subscribes_on_every_connect(world):
    subscribed = []
    client = SimpleNamespace(subscribe=subscribed.append)
    for _ in range(2):
        world.bridge._on_local_connect(client, None, SimpleNamespace(session_present=True), OK, None)
    assert subscribed == [[("mm/fixed/+/alert", 1), ("mm/fixed/+/status", 1), ("mm/fixed/+/telemetry", 1),
                           ("mm/fixed/+/command_ack", 1)]] * 2


def test_an_uplink_toml_without_a_local_table_still_loads(tmp_path):
    path = tmp_path / "uplink.toml"
    path.write_text('[cloud]\nhost = "mqtt.example.org"\n[tls]\nca = "/c"\ncert = "/g"\nkey = "/k"\n[revocation]\n')
    config = Config.load(path)
    assert (config.local_host, config.local_port, config.local_username) == ("127.0.0.1", 1883, "gw_uplink")
    assert str(config.local_password_file) == "/etc/medmusketeer/uplink-local.secret"


# --- on-demand ECG (Iteration 5): TC-B13 to TC-B15 at the unit level ------------------------------

ONLINE, OFFLINE = b'{"v":1,"state":"online"}', b'{"v":1,"state":"offline"}'


def command(**overrides) -> bytes:
    body = {"v": 1, "command_id": str(uuid.uuid4()), "type": "ecg_start", "duration_s": 60,
            "issued_at": NOW.isoformat(), "expires_at": (NOW + timedelta(seconds=15)).isoformat(), **overrides}
    return json.dumps(body).encode()


def test_tc_b13_telemetry_and_acks_go_up_unchanged(world):
    deliver(world, f"mm/fixed/{A}/telemetry", b"chunk", mid=21)
    deliver(world, f"mm/fixed/{A}/command_ack", b"ack", mid=22)
    assert [(t, p) for _m, t, p in world.cloud.sent] == [(f"mm/fixed/{A}/telemetry", b"chunk"),
                                                          (f"mm/fixed/{A}/command_ack", b"ack")]
    world.cloud.puback(0)
    world.cloud.puback(1)
    assert world.local.acked == [21, 22]


def test_tc_b13_a_listed_wearables_telemetry_is_dropped(world):
    world.store.offer(json.dumps(listing(2, A)))
    deliver(world, f"mm/fixed/{A}/telemetry", b"chunk", mid=23)
    assert world.cloud.sent == [] and world.local.acked == [23]


def test_tc_b15_commands_are_subscribed_only_while_the_wearable_is_online(world):
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=1)
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=2)  # no change, no second subscription
    deliver(world, f"mm/fixed/{B}/status", OFFLINE, mid=3)  # never online: nothing
    deliver(world, f"mm/fixed/{A}/status", OFFLINE, mid=4)
    assert world.subscriptions == [("sub", f"mm/fixed/{A}/command"), ("unsub", f"mm/fixed/{A}/command")]


def test_tc_b15_a_cloud_reconnect_subscribes_again_for_each_online_wearable(world):
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=1)
    deliver(world, f"mm/fixed/{B}/status", ONLINE, mid=2)
    deliver(world, f"mm/fixed/{B}/status", b"not json", mid=3)  # unreadable: not online
    world.subscriptions.clear()
    world.bridge.cloud_connected()
    assert world.subscriptions == [("sub", f"mm/fixed/{A}/command")]


def test_tc_b14_a_command_reaches_its_online_wearable(world):
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=1)
    body = command()
    assert world.bridge.deliver_command(f"mm/fixed/{A}/command", body)
    assert world.local.published == [(f"mm/fixed/{A}/command", body, 1, False)]


def test_tc_b14_a_stop_reaches_its_wearable(world):
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=1)
    stop = command(type="ecg_stop", recording_id=str(uuid.uuid4()))
    stop = json.loads(stop)
    del stop["duration_s"]
    assert world.bridge.deliver_command(f"mm/fixed/{A}/command", json.dumps(stop).encode())


@pytest.mark.parametrize("case", ["offline", "listed", "expired", "invalid", "not json", "bad topic", "no zone"])
def test_tc_b14_commands_that_must_not_reach_a_wearable_are_dropped(world, case):
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=1)
    topic, body = f"mm/fixed/{A}/command", command()
    if case == "offline":
        topic = f"mm/fixed/{B}/command"
    elif case == "listed":
        world.store.offer(json.dumps(listing(2, A)))
    elif case == "expired":
        body = command(expires_at=NOW.isoformat())
    elif case == "invalid":
        body = command(duration_s=5)
    elif case == "not json":
        body = b"start please"
    elif case == "bad topic":
        topic = f"mm/fixed/{A.upper()}/command"
    elif case == "no zone":
        body = command(expires_at="2026-12-09T10:00:15")
    assert not world.bridge.deliver_command(topic, body)
    assert world.local.published == []


def test_tc_b15_a_wearable_listed_while_online_is_unsubscribed(world):
    deliver(world, f"mm/fixed/{A}/status", ONLINE, mid=1)
    deliver(world, f"mm/fixed/{B}/status", ONLINE, mid=2)
    world.store.offer(json.dumps(listing(2, A)))
    world.bridge.revocations_changed()
    world.bridge.revocations_changed()  # once only
    assert world.subscriptions[2:] == [("unsub", f"mm/fixed/{A}/command")]
    world.subscriptions.clear()
    world.bridge.cloud_connected()
    assert world.subscriptions == [("sub", f"mm/fixed/{B}/command")]
