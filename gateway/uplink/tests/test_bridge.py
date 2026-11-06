"""Unit tests: the bridge's forwarding rules, without brokers (the brokers: test_interop.py, TC-B09 to B12)."""
import json
import uuid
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


@pytest.fixture
def world(tmp_path):
    store = RevocationStore(tmp_path / "revocations.json")
    cloud, local = FakeCloud(), FakeLocal()
    bridge = Bridge(store, cloud.publish, local)
    cloud.bridge = bridge
    return SimpleNamespace(store=store, cloud=cloud, local=local, bridge=bridge)


def message(topic, payload=b"{}", mid=1, qos=1):
    return SimpleNamespace(topic=topic, payload=payload, mid=mid, qos=qos)


def deliver(world, *args, **kwargs):
    world.bridge.on_message(None, None, message(*args, **kwargs))


@pytest.mark.parametrize("topic, expected", [
    (f"mm/fixed/{A}/alert", (A, "alert")),
    (f"mm/fixed/{A}/status", (A, "status")),
    (f"mm/fixed/{A}/telemetry", None),  # waits for the on-demand design
    (f"mm/fixed/{A}/command_ack", None),
    (f"mm/fixed/{A.upper()}/alert", None),  # not canonical
    ("mm/fixed/not-a-uuid/alert", None),
    (f"mm/mobile/{A}/alert", None),
    (f"mm/fixed/{A}/alert/extra", None),
])
def test_only_alert_and_status_of_a_canonical_wearable_id_are_forwarded(topic, expected):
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
    deliver(world, f"mm/fixed/{A}/telemetry", mid=3)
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
    assert subscribed == [[("mm/fixed/+/alert", 1), ("mm/fixed/+/status", 1)]] * 2


def test_an_uplink_toml_without_a_local_table_still_loads(tmp_path):
    path = tmp_path / "uplink.toml"
    path.write_text('[cloud]\nhost = "mqtt.example.org"\n[tls]\nca = "/c"\ncert = "/g"\nkey = "/k"\n[revocation]\n')
    config = Config.load(path)
    assert (config.local_host, config.local_port, config.local_username) == ("127.0.0.1", 1883, "gw_uplink")
    assert str(config.local_password_file) == "/etc/medmusketeer/uplink-local.secret"
