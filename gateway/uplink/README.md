# Gateway uplink (`mm-uplink`)

The fixed gateway's own connection to the cloud (Iteration 4). It does four things:
- connects to the cloud's EMQX gateway listener with mutual TLS. It uses the gateway certificate deployed by `mmca deploy`, and verifies the cloud as `cloud.medmusketeer.local` with strict X.509 checks, whatever address it dials;
- reports the gateway's own status (`status-v1` on `mm/gateway/{id}/status`), with the revocation list version it enforces;
- keeps the wearable revocation list and enforces it on the gateway's Mosquitto (`docs/decisions/cloud-backend.md` D16; plan in `docs/iterations/iteration-4-revocation-sync.md`);
- forwards the wearables' alerts, statuses, telemetry and command acks to the cloud, and delivers the cloud's on-demand ECG commands to them (the bridge, `mm_uplink/bridge.py`; below).

The outage backlog and the gateway's classifier and IDS (Iteration 5) are not built yet.

## How wearable messages are forwarded

```
wearable ──mTLS──► Mosquitto ──127.0.0.1:1883, gw_uplink──► bridge ──► the uplink's EMQX session
          mm/fixed/{w}/alert|status|telemetry|command_ack            same topic, payload unchanged, QoS 1
          mm/fixed/{w}/command ◄─────────────────────────── bridge ◄── checked, then republished, QoS 1
```

- Up: `alert`, `status`, `telemetry` and `command_ack`, unchanged. EMQX attests which gateway sent them (`cloud-backend.md` D1), and the cloud checks them.
- A wearable on the revocation list is dropped here too (`RevocationStore.listed`): the broker's ACL cannot stop a retained status it published before it was listed.
- A message is acknowledged to Mosquitto only after the cloud has acknowledged it. During a cloud outage the messages wait (Mosquitto holds what is not yet acknowledged, paho what it has not yet delivered) and arrive when the cloud is back. The cloud discards duplicates.
- When the cloud connection comes back, each wearable's last status is sent again, so the cloud no longer shows them as `unknown`.
- **Limit:** the bridge's session on Mosquitto is clean, so what a wearable sends while the uplink is stopped or restarting is lost. A persistent session would keep it, but Mosquitto 2.0.21 (the Pi's version) crashes when a persistent session is offline during a configuration reload with `per_listener_settings true`, and the uplink reloads the broker whenever the revocation list changes. The reproduction is in `docs/decisions/gaps.md`. Keeping messages across restarts is part of the outage backlog design.
- Its login, `gw_uplink`, may only read those four topics and write `mm/fixed/+/command` (`/etc/mosquitto/acl/services.acl`); it cannot publish as a wearable or read commands. `setup_uplink.sh` creates it with a random password in `/etc/medmusketeer/uplink-local.secret`. Without that file the uplink still runs and enforces the list, but logs that it forwards nothing.

## How on-demand ECG commands are delivered (Iteration 5)

- The uplink subscribes on EMQX to `mm/fixed/{w}/command` for each wearable whose last local status is `online`, never to `mm/fixed/+/command`, so a gateway receives only its own wearables' commands (`docs/iterations/iteration-5-ecg-on-demand.md` D-11). It unsubscribes when the wearable goes offline or is revoked, and subscribes again for every online wearable when the cloud connection comes back.
- A command is republished on the gateway's broker (QoS 1, not retained) only if it is valid `command-v1` (`mm_uplink/schemas/`, copied from `shared/contracts/`), has not expired, and its wearable is online and not revoked. Otherwise it is dropped and logged; the cloud's sweeper expires it.
- The wearable's ack and its telemetry come back up like any other wearable message.
- **Updating a gateway set up before Iteration 5:** run `setup_uplink.sh` again. It rewrites `gw_uplink`'s block in `services.acl` with the new lines and reloads Mosquitto; the other blocks are left as they are.

## How the list is enforced

```
cloud ── retained revocation-list-v1 on mm/revocations/wearables ──► mm-uplink
mm-uplink: validate, keep only a newer version, store /var/lib/medmusketeer/revocations.json
        ──► regenerate /var/lib/medmusketeer/wearables.acl (patterns + "user <id> / topic deny #")
        ──► SIGHUP to Mosquitto ──► the wearable can neither publish nor receive
```

- At start, the stored list is applied before the cloud is contacted, so it stays enforced while the cloud is unreachable.
- On every connect, the retained list arrives at once. A newer one is stored, applied, then reported in the gateway's status (`revocation_version`). Older, equal and invalid lists are ignored.
- Device ids must be canonical UUIDs: they are written into the ACL file.
- **Limits:**
  - Mosquitto cannot drop a client identified by its certificate, so a listed wearable stays connected, but nothing it sends goes anywhere.
  - The broker sees the CN only, so the list's `certificates` entries are enforced by the cloud.
- **Runs as `mosquitto`.** Mosquitto 2.x wants its ACL file owned by it with mode 0600 (it warns that later versions refuse anything else). As the same user, the uplink may also signal the broker. The uplink needs the same gateway key the broker uses anyway.

## Install on the gateway Pi

After `setup_mosquitto.sh` and `mmca deploy`, run:

```bash
sudo tools/Fixed-Gateway-Setup/setup_uplink.sh mqtt.medmusketeer.site
journalctl -u medmusketeer-uplink -f
```

It installs the package into `/opt/medmusketeer/uplink`, creates the bridge's `gw_uplink` login, writes `/etc/medmusketeer/uplink.toml` (every key is documented in `deploy/uplink.toml.example`), and enables `medmusketeer-uplink.service`. An existing `uplink.toml` is left alone: to move a gateway to another cloud address, edit its `host` and `sudo systemctl restart medmusketeer-uplink`. The cloud refuses the gateway ("Not authorized") until the system admin has registered it, added its certificate's fingerprint and activated it (`cloud/README.md`, "EMQX gateway listener"). The cloud's certificate chain must verify strictly. A CA made by `mmca` before 2026-10-24 does not; replace it first (`iteration-4-revocation-sync.md`, Slice 0).

## Tests

```bash
cd gateway/uplink
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/python -m pytest -m "not interop"   # unit tests
./run_uplink_tests.sh                          # all, with TC-B05 to TC-B12; evidence in docs/testing/evidence/<date>/uplink/
```

TC-B05 to TC-B12 need podman and `eclipse-mosquitto:2.0.21`, the Pi's version. They run the uplink against a gateway broker configured as `setup_mosquitto.sh` does (except that its services listener is published to the host), and a Mosquitto stand-in for the cloud with the cloud certificate. The real EMQX side is covered by TC-C14, TC-C20, TC-C29 and TC-C30.
