import { beforeEach, describe, expect, it, vi } from "vitest";
import type { ApiError } from "@/api/errors";
import { stitchChunks } from "@/lib/ecg";
import { createMockDataSource, principalOf } from "./mock-data-source";
import { createWorld, type World } from "./world";

/** Sample data must answer as the API does (D9, TC-C09): a screen tested in sample mode then
 * behaves the same against the cloud. */
let world: World;
const as = (email: string) => {
  const user = world.users.find((u) => u.email.startsWith(`${email}@`))!;
  return createMockDataSource(world, principalOf(world, user));
};
const statusOf = (promise: Promise<unknown>) => promise.then(() => 200, (error: ApiError) => error.status);
const patientId = (pseudonym: string) => world.patients.find((p) => p.pseudonym === pseudonym)!.patient_id;

beforeEach(() => {
  vi.useFakeTimers({ shouldAdvanceTime: true, advanceTimeDelta: 200 });
  world = createWorld(Date.parse("2026-10-25T12:00:00Z"));
});

describe("sample data, D9", () => {
  it("refuses each role the endpoint groups it may not call (403)", async () => {
    expect(await statusOf(as("orgadmin").care.alerts())).toBe(403); // no ECG, alerts for the org admin
    expect(await statusOf(as("orgadmin").registry.devices())).toBe(403);
    expect(await statusOf(as("sysadmin").patients())).toBe(403); // no patient data for the system admin
    expect(await statusOf(as("sysadmin").directory())).toBe(403);
    expect(await statusOf(as("doctor1").org.accounts())).toBe(403);
    expect(await statusOf(as("patient1").patients())).toBe(403);
    expect(await statusOf(as("patient1").care.acknowledge(world.alerts[0].alert_id))).toBe(403);
  });

  it("answers 404 for a patient out of reach, as for one that does not exist", async () => {
    expect(await statusOf(as("doctor2").care.patientAlerts(patientId("P-1001")))).toBe(404); // not their patient
    expect(await statusOf(as("orgadmin").disorders(patientId("N-2001")))).toBe(404); // another organisation
    expect(await statusOf(as("patient1").care.segments(patientId("P-1002")))).toBe(404); // someone else
    expect(await statusOf(as("doctor1").care.patientAlerts("00000000-0000-4000-8000-00000000dead"))).toBe(404);
  });

  it("scopes lists: a doctor sees their own patients, a patient their own alerts", async () => {
    expect((await as("doctor1").patients()).map((p) => p.pseudonym)).toEqual(["P-1001", "P-1002"]);
    expect((await as("orgadmin").patients()).map((p) => p.pseudonym)).toEqual(["P-1001", "P-1002", "P-1003"]);
    const own = await as("patient1").care.alerts();
    expect(own.length).toBe(3);
    expect(new Set(own.map((a) => a.patient_id))).toEqual(new Set([patientId("P-1001")]));
    expect((await as("doctor1").care.alerts({ unacknowledged: true })).map((a) => a.label)).toEqual(["V", "S", "F"]);
  });

  it("shows e-mail in the directory to the org admin only, and a patient their doctor", async () => {
    const forAdmin = await as("orgadmin").directory();
    expect(forAdmin.every((p) => p.email)).toBe(true);
    const forPatient = await as("patient1").directory();
    expect(forPatient.map((p) => `${p.given_name} ${p.role}`).sort()).toEqual(["Ali patient", "Sarah doctor"]);
    expect(forPatient.every((p) => p.email === null)).toBe(true);
  });
});

describe("sample data, state rules", () => {
  it("lets a doctor acknowledge once", async () => {
    const doctor = as("doctor1");
    const [alert] = await doctor.care.alerts({ unacknowledged: true });
    const acknowledged = await doctor.care.acknowledge(alert.alert_id);
    expect(acknowledged.acknowledged_by).toBe(world.users.find((u) => u.email.startsWith("doctor1@"))!.user_id);
    expect(await statusOf(doctor.care.acknowledge(alert.alert_id))).toBe(409);
  });

  it("returns an invite code once and refuses a duplicate pseudonym", async () => {
    const admin = as("orgadmin");
    const created = await admin.org.createAccount({ role: "patient", email: "new@x.example", given_name: "N", family_name: "P", pseudonym: "P-1004" });
    expect(created.invite_code).toMatch(/^[A-Z2-9]{6}$/);
    expect((await admin.org.accounts()).find((a) => a.user_id === created.user_id)).not.toHaveProperty("invite_code");
    expect(await statusOf(admin.org.createAccount({ role: "patient", email: "b@x.example", given_name: "B", family_name: "P", pseudonym: "P-1004" }))).toBe(409);
  });

  it("ends a disabled doctor's care assignments and returns a disabled patient's wearable", async () => {
    const admin = as("orgadmin");
    const doctor1 = world.users.find((u) => u.email.startsWith("doctor1@"))!;
    await admin.org.disableAccount(doctor1.user_id);
    expect((await admin.patients()).filter((p) => p.doctor_id === doctor1.user_id)).toEqual([]);
    const patient1 = world.users.find((u) => u.email.startsWith("patient1@"))!;
    await admin.org.disableAccount(patient1.user_id);
    expect((await admin.patients()).find((p) => p.pseudonym === "P-1001")!.wearable_id).toBeNull();
    expect(await statusOf(admin.org.assignDoctor(patientId("P-1001"), world.users.find((u) => u.email.startsWith("doctor2@"))!.user_id))).toBe(409);
  });

  it("issues only an active, granted, unassigned wearable", async () => {
    const admin = as("orgadmin");
    const free = (await admin.devices()).find((d) => d.type === "wearable" && d.patient_id === null)!;
    const gateway = (await admin.devices()).find((d) => d.type === "fixed_gateway")!;
    expect(await statusOf(admin.org.issueWearable(patientId("P-1003"), gateway.device_id))).toBe(422);
    const elsewhere = world.devices.find((d) => d.type === "wearable" && world.grants.some((g) => g.device_id === d.device_id && g.org_id !== world.organisations[0].org_id))!;
    expect(await statusOf(admin.org.issueWearable(patientId("P-1003"), elsewhere.device_id))).toBe(404);
    await admin.org.issueWearable(patientId("P-1003"), free.device_id);
    expect(await statusOf(admin.org.issueWearable(patientId("P-1002"), free.device_id))).toBe(409);
  });

  it("follows the registry lifecycle: a credential before activation, revoke cascades", async () => {
    const sys = as("sysadmin");
    const deviceId = "11111111-2222-4333-8444-555555555555";
    await sys.registry.registerDevice({ device_id: deviceId, type: "wearable", is_testbed: true });
    expect(await statusOf(sys.registry.activateDevice(deviceId))).toBe(409);
    expect(await statusOf(sys.registry.addCredential(deviceId, { auth_method: "x509_mtls", credential_ref: "not-hex" }))).toBe(422);
    const credential = await sys.registry.addCredential(deviceId, { auth_method: "x509_mtls", credential_ref: "ab:".repeat(32).slice(0, -1) });
    expect(credential.credential_ref).toBe("AB".repeat(32));
    expect((await sys.registry.activateDevice(deviceId)).status).toBe("active");
    await sys.registry.grantDevice(deviceId, world.organisations[0].org_id);
    await sys.registry.revokeDevice(deviceId);
    expect((await sys.registry.credentials(deviceId)).every((c) => c.status === "revoked")).toBe(true);
    expect((await sys.registry.grants(deviceId)).every((g) => g.revoked_at !== null)).toBe(true);
  });

  it("serves a segment's ECG as int16le-base64 chunks at fs_hz", async () => {
    const doctor = as("doctor1");
    const [alert] = await doctor.care.alerts();
    const segment = await doctor.care.segment(alert.segment_id!);
    expect(segment.chunks).toHaveLength(10);
    const samples = stitchChunks(segment.chunks);
    expect(samples.length).toBe(10 * segment.fs_hz);
    expect(Math.max(...samples)).toBeGreaterThan(150); // R peaks, about 1 mV at 200 counts per mV
    expect(segment.classifications.map((c) => c.source).sort()).toEqual(["gateway", "wearable"]);
    expect(await statusOf(as("doctor2").care.segment(alert.segment_id!))).toBe(404);
  });
});

describe("sample data, review findings (Phase 3)", () => {
  it("refuses a duplicate disorder and a pseudonym for a doctor, as the API does", async () => {
    const admin = as("orgadmin");
    expect(await statusOf(admin.org.recordDisorder(patientId("P-1001"), "Premature ventricular contractions"))).toBe(409);
    expect(await statusOf(admin.org.createAccount({ role: "doctor", email: "d@x.example", given_name: "D", family_name: "R", pseudonym: "X-1" }))).toBe(422);
  });

  it("shows the org admin registry actions on their organisation in its audit log", async () => {
    const free = world.devices.find((d) => d.status === "pending")!;
    const sys = as("sysadmin");
    await sys.registry.addCredential(free.device_id, { auth_method: "x509_mtls", credential_ref: "CD".repeat(32) });
    await sys.registry.grantDevice(free.device_id, world.organisations[0].org_id);
    const actions = (await as("orgadmin").org.audit()).map((e) => e.action);
    expect(actions).toContain("grant.created");
  });
});

describe("sample data, org admin (Phase 5)", () => {
  it("returns a wearable so another patient can have it, and logs an export with its destination", async () => {
    const admin = as("orgadmin");
    const issued = (await admin.patients()).find((p) => p.pseudonym === "P-1001")!.wearable_id!;
    await admin.org.returnWearable(patientId("P-1001"));
    expect(await statusOf(admin.org.returnWearable(patientId("P-1001")))).toBe(404); // nothing left to return
    await admin.org.issueWearable(patientId("P-1003"), issued);
    expect((await admin.devices()).find((d) => d.device_id === issued)!.patient_id).toBe(patientId("P-1003"));

    const record = await admin.org.exportPatient(patientId("P-1003"), "City Hospital");
    expect(record.wearable_assignments.map((w) => w.device_id)).toEqual([issued]);
    const [logged] = await admin.org.audit(1);
    expect(logged).toMatchObject({ action: "patient.exported", target_id: patientId("P-1003"), details: { destination: "City Hospital" } });
  });

  it("gives a patient without an account a doctor and a wearable: only a disabled account blocks", async () => {
    world.patients.push({ patient_id: "00000000-0000-4000-8000-0000000005ae", user_id: null, org_id: world.organisations[0].org_id, pseudonym: "P-spare", created_at: world.patients[0].created_at });
    const admin = as("orgadmin");
    const spare = (await admin.patients()).find((p) => p.pseudonym === "P-spare")!;
    expect(spare.account_status).toBeNull();
    const doctor2 = world.users.find((u) => u.email.startsWith("doctor2@"))!.user_id;
    expect(await statusOf(admin.org.assignDoctor(spare.patient_id, doctor2))).toBe(200);
    const free = (await admin.devices()).find((d) => d.type === "wearable" && d.patient_id === null)!;
    expect(await statusOf(admin.org.issueWearable(spare.patient_id, free.device_id))).toBe(200);
  });

  it("refuses to disable an administrator, as the API does (404)", async () => {
    const admin = as("orgadmin");
    expect(await statusOf(admin.org.disableAccount(world.users.find((u) => u.email.startsWith("orgadmin@"))!.user_id))).toBe(404);
  });
});

describe("sample data, on-demand recordings (Iteration 5)", () => {
  it("streams for the requested time, chunk by chunk, then ends; one at a time", async () => {
    vi.setSystemTime(Date.parse("2026-10-25T13:00:00Z")); // an hour into the session: a wearable that reported answers
    const doctor = as("doctor1");
    const started = await doctor.recordings.start(patientId("P-1001"), 10);
    expect(started.state).toBe("requested");
    expect(await statusOf(doctor.recordings.start(patientId("P-1001"), 10))).toBe(409); // already open
    await vi.advanceTimersByTimeAsync(5_500); // 2 s requested, then 3.5 s of ECG
    const live = await doctor.recordings.get(started.recording_id, -1);
    expect(live).toMatchObject({ state: "streaming", last_seq: 2, counts_per_mv: 200 });
    expect(live.chunks.map((c) => c.seq)).toEqual([0, 1, 2]);
    expect((await doctor.recordings.get(started.recording_id, 1)).chunks[0].seq).toBe(2); // only chunks after seq 1
    await vi.advanceTimersByTimeAsync(8_000);
    const done = await doctor.recordings.get(started.recording_id, -1);
    expect(done).toMatchObject({ state: "ended", end_reason: "duration", last_seq: 9 });
    expect(stitchChunks(done.chunks).length).toBe(10 * done.fs_hz!);
    const segment = await doctor.care.segment(done.segment_id!);
    expect(segment.kind).toBe("recording");
  });

  it("stops early on the doctor's stop, and the patient watches the same recording", async () => {
    vi.setSystemTime(Date.parse("2026-10-25T13:00:00Z"));
    const doctor = as("doctor1");
    const started = await doctor.recordings.start(patientId("P-1001"), 60);
    await vi.advanceTimersByTimeAsync(4_000);
    const patient = as("patient1");
    expect((await patient.recordings.get(started.recording_id, -1)).chunks.length).toBe(2);
    expect((await doctor.recordings.stop(started.recording_id)).state).toBe("ended");
    expect((await patient.recordings.list(patientId("P-1001")))[0]).toMatchObject({ state: "ended", end_reason: "stop_command" });
    expect(await statusOf(doctor.recordings.stop(started.recording_id))).toBe(409);
  });

  it("refuses a patient without a wearable, another doctor's patient, and starts by the patient", async () => {
    expect(await statusOf(as("doctor2").recordings.start(patientId("P-1003"), 30))).toBe(409); // P-1003 has no wearable
    expect(await statusOf(as("doctor2").recordings.start(patientId("P-1001"), 30))).toBe(404);
    expect(await statusOf(as("patient1").recordings.start(patientId("P-1001"), 30))).toBe(403);
    expect(await statusOf(as("orgadmin").recordings.list(patientId("P-1001")))).toBe(403);
  });
});

describe("sample data, suspension", () => {
  it("refuses every member of a suspended organisation, as auth.get_principal does", async () => {
    await as("sysadmin").registry.setOrganisationStatus(world.organisations[0].org_id, "suspended");
    expect(await statusOf(as("doctor1").me())).toBe(403);
    expect(await statusOf(as("orgadmin").patients())).toBe(403);
    expect(await statusOf(as("northside-doctor").patients())).toBe(200); // other organisations are unaffected
    expect(await statusOf(as("sysadmin").registry.organisations())).toBe(200);
  });
});

describe("sample data, attack tests", () => {
  it("refuses a production device and a second run against the same device", async () => {
    const sys = as("sysadmin");
    const production = "22222222-3333-4444-8555-666666666666";
    await sys.registry.registerDevice({ device_id: production, type: "wearable", is_testbed: false });
    expect(await statusOf(sys.attackTests.start({ attack_type: "syn_flood", target_device_id: production, params: {} }))).toBe(409);
    const testbed = world.devices.find((d) => d.is_testbed && d.status === "active")!.device_id;
    const run = await sys.attackTests.start({ attack_type: "syn_flood", target_device_id: testbed, params: { rate_pps: 100 } });
    expect(await statusOf(sys.attackTests.start({ attack_type: "port_scan", target_device_id: testbed, params: {} }))).toBe(409);
    expect((await sys.attackTests.stop(run.test_id)).ended_at).not.toBeNull();
    expect(await statusOf(as("orgadmin").attackTests.list())).toBe(403);
  });
});

describe("sample data, the wearable revocation list (D16)", () => {
  const LIVE = ["current_mode", "current_gateway_id", "last_seen", "revocation_version"];
  const behind = async (email: string) =>
    (await as(email).gateways.list()).filter((g) => !g.revocation.current).map((g) => g.device_id);

  it("raises the version as the API does; each org admin sees whether their gateways are behind", async () => {
    const admin = as("sysadmin").registry;
    const devices = await admin.devices();
    expect(await admin.revocation()).toEqual({ version: 2, published_version: 2, published_at: expect.any(String) });
    expect(await behind("orgadmin")).toEqual([]); // Dev Hospital's gateway reports v2
    expect(await behind("northside-admin")).toHaveLength(1); // Northside's reports v1

    const wearable = devices.find((d) => d.type === "wearable" && d.status === "active")!;
    await admin.suspendDevice(wearable.device_id);
    expect((await admin.device(wearable.device_id)).status_changed_at).not.toBe(wearable.created_at);
    expect((await admin.revocation()).version).toBe(3);
    expect(await behind("orgadmin")).toHaveLength(1); // neither gateway has v3 yet

    await admin.activateDevice(wearable.device_id); // off the list: a new version
    expect((await admin.revocation()).version).toBe(4);
    const [credential] = await admin.credentials(wearable.device_id);
    await admin.revokeCredential(credential.credential_id); // an active wearable's certificate
    await admin.revokeCredential(credential.credential_id); // again: no change
    expect((await admin.revocation()).version).toBe(5);

    const [gateway] = await as("orgadmin").gateways.list();
    await admin.suspendDevice(gateway.device_id); // gateways are not on the list
    expect((await admin.revocation()).version).toBe(5);
    expect(await behind("orgadmin")).toEqual([]); // only active gateways count
  });

  it("gives the system admin no live status of devices (D9)", async () => {
    const admin = as("sysadmin").registry;
    const devices = await admin.devices();
    for (const d of [...devices, await admin.device(devices[0].device_id)]) {
      for (const key of LIVE) expect(d).not.toHaveProperty(key);
    }
    expect(await admin.revocation()).not.toHaveProperty("stale_gateways");
  });

  it("is for the system admin only", async () => {
    expect(await statusOf(as("orgadmin").registry.revocation())).toBe(403);
  });
});


describe("sample data, gateways (D17)", () => {
  const gatewayOf = (org: string) => world.devices.find((d) => d.type === "fixed_gateway" && world.grants.some((g) => g.device_id === d.device_id && g.org_id === org))!.device_id;
  const devHospital = () => world.organisations.find((o) => o.name === "Dev Hospital")!.org_id;
  const northside = () => world.organisations.find((o) => o.name === "Northside Clinic")!.org_id;

  it("is for the org admin only, and only for their own gateways", async () => {
    for (const user of ["sysadmin", "doctor1", "patient1"]) expect(await statusOf(as(user).gateways.list())).toBe(403);
    const admin = as("orgadmin");
    expect((await admin.gateways.list()).map((g) => g.device_id)).toEqual([gatewayOf(devHospital())]);
    for (const call of [admin.gateways.detail, admin.gateways.connectivity, admin.gateways.alerts]) {
      expect(await statusOf(call(gatewayOf(northside())))).toBe(404);
    }
    expect(await statusOf(admin.gateways.detail(world.devices.find((d) => d.type === "wearable")!.device_id))).toBe(404);
  });

  it("dates the connection from the newest log row, and lists the wearables on it", async () => {
    const admin = as("orgadmin");
    const gateway = gatewayOf(devHospital());
    const detail = await admin.gateways.detail(gateway);
    expect(detail.connectivity).toEqual({ state: "online", since: new Date(Date.parse("2026-10-25T12:00:00Z") - 200 * 60_000).toISOString() });
    expect(detail.wearables.map((w) => w.patient_id)).toEqual([patientId("P-1001")]);
    const log = await admin.gateways.connectivity(gateway);
    expect(log.map((e) => `${e.device_type} ${e.state}`)).toEqual([
      "wearable online", "fixed_gateway online", "fixed_gateway offline", "wearable offline", "wearable online", "fixed_gateway online",
    ]);
  });

  it("gives alert times, wearables and patients only: never what the alert said (D9)", async () => {
    const alerts = await as("orgadmin").gateways.alerts(gatewayOf(devHospital()));
    expect(alerts).toHaveLength(3); // P-1001's, on the fixed path; P-1002's came over the mobile path
    for (const alert of alerts) expect(Object.keys(alert).sort()).toEqual(["at", "device_id", "patient_id"]);
  });
});
