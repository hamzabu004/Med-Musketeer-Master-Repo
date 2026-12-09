/** An error answer from the API, or no answer at all (status 0). */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    /** The response's `detail`, as sent: a string, an object, or FastAPI's validation list. */
    readonly detail?: unknown,
  ) {
    super(message);
    this.name = "ApiError";
  }
}

/** The message in a FastAPI error body. `detail` is a string (HTTPException), an object such as
 * {error, constraint} (a database rule), or a list of validation errors (422). */
export function detailMessage(detail: unknown): string | null {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    const messages = detail
      .map((item) => {
        if (!item || typeof item !== "object") return null;
        const { loc, msg } = item as { loc?: unknown[]; msg?: string };
        const field = Array.isArray(loc) ? loc.filter((part) => part !== "body").join(".") : "";
        return msg ? (field ? `${field}: ${msg}` : msg) : null;
      })
      .filter(Boolean);
    return messages.length ? messages.join("; ") : null;
  }
  if (detail && typeof detail === "object" && "error" in detail) return String((detail as { error: unknown }).error);
  return null;
}

export async function errorFromResponse(response: Response): Promise<ApiError> {
  let detail: unknown;
  try {
    detail = ((await response.json()) as { detail?: unknown }).detail;
  } catch {
    detail = undefined;
  }
  return new ApiError(response.status, detailMessage(detail) || response.statusText || `HTTP ${response.status}`, detail);
}

/** What a database rule the API reports as {error, constraint} means for the user
 * (constraint names from cloud/backend/migrations/versions/0001_initial_schema.py). */
const CONSTRAINTS: Record<string, string> = {
  devices_pkey: "A device with this id is already registered.",
  device_credentials_auth_method_credential_ref_key: "This certificate is already registered, possibly for another device.",
  device_grants_one_open: "The device is already granted to an organisation. End that grant first.",
  device_assignments_one_active_per_device: "This wearable is already issued to a patient.",
  device_assignments_one_active_per_patient: "This patient already has a wearable. Return it first.",
  patient_disorders_pkey: "This disorder is already recorded for the patient.",
  patients_org_id_pseudonym_key: "This pseudonym is already used in the organisation.",
  care_assignments_one_active: "The patient's doctor changed at the same time. Reload and try again.",
};

function constraintMessage(detail: unknown): string | null {
  if (detail && typeof detail === "object" && "constraint" in detail) {
    return CONSTRAINTS[String((detail as { constraint: unknown }).constraint)] ?? null;
  }
  return null;
}

const PAST: Record<string, string> = { activate: "activated", suspend: "suspended", revoke: "revoked" };

/** The API's refusals in plain words. The API's own text names internals (the identity provider,
 * database rules, field names), so it is never shown as it is: a message not listed here falls
 * back to a general sentence for its status. */
const MESSAGES: [RegExp, string | ((match: RegExpMatchArray) => string)][] = [
  // Account creation: ZITADEL's answer, e.g. "identity provider: User already exists (V3-DKcYh)".
  [/^identity provider: .*already exists/i, "An account with this email address already exists."],
  [/^identity provider/i, "The account could not be created. Check the email address and names, then try again."],
  [/^account already disabled$/, "This account is already disabled."],
  [/^a pseudonym is required for a patient/, "A pseudonym is needed for a patient account, and only for a patient account."],
  [/^pseudonym already used in this organisation$/, "This pseudonym is already used in the organisation."],
  [/^the organisation has no ZITADEL organisation$/, "This organisation is not set up for sign-in yet. Ask the system administrator."],
  [/^the organisation is suspended$/, "The organisation is suspended."],
  [/^the patient's account is disabled$/, "The patient's account is disabled."],
  [/^the patient has no wearable issued$/, "The patient has no wearable."],
  [/^alert already acknowledged$/, "This alert has already been acknowledged."],
  [/^a recording is already in progress for this patient$/, "A recording is already in progress for this patient."],
  // Devices.
  [/^a device needs an active credential to be activated$/, "Add a certificate to the device before activating it."],
  [/^a revoked device cannot be granted$/, "A revoked device cannot be granted to an organisation."],
  [/^a revoked device cannot get new credentials$/, "A revoked device cannot get a new certificate."],
  [/^devices can only be granted to an active organisation$/, "Devices can only be granted to an active organisation."],
  [/^cannot (\w+) a (\w+) device$/, (m) => `This device is ${m[2]}, so it cannot be ${PAST[m[1]] ?? "changed"}.`],
  [/^the (wearable|device) is (\w+)$/, (m) => `The ${m[1]} is ${m[2]}.`],
  [/^grant already revoked$/, "This grant has already ended."],
  [/^only a wearable can be issued to a patient$/, "Only a wearable can be issued to a patient."],
  [/credential_ref is the certificate's SHA-256 fingerprint/, "Enter the certificate's SHA-256 fingerprint: 64 characters, 0–9 and A–F."],
  // Attack tests.
  [/^an attack test is already running against this device$/, "An attack test is already running against this device."],
  [/^attack tests run only against testbed devices$/, "Attack tests run only against testbed devices."],
  [/^the attack test has already stopped$/, "The attack test has already stopped."],
  [/^since must be before until$/, "The start date must be on or before the end date."],
  // Database rules without a constraint listed above.
  [/^conflicts with an existing record$/, "This conflicts with an existing record. Reload the page and try again."],
  [/^refers to a record that does not exist$/, "Something this refers to no longer exists. Reload the page and try again."],
  [/^violates a data rule$/, "Some of the details are not allowed. Check them and try again."],
];

/** Form fields by the API's name for them. */
const FIELDS: Record<string, string> = {
  email: "Email",
  given_name: "First name",
  family_name: "Last name",
  pseudonym: "Pseudonym",
  name: "Name",
  credential_ref: "Certificate fingerprint",
  auth_method: "Credential type",
  key_type: "Key type",
  duration_s: "Length",
  disorder: "Disorder",
  destination: "Destination",
  device_id: "Device ID",
};

function knownMessage(text: string): string | null {
  const plain = text.replace(/^Value error, /, "");
  for (const [pattern, message] of MESSAGES) {
    const match = plain.match(pattern);
    if (match) return typeof message === "string" ? message : message(match);
  }
  return null;
}

/** The fields a validation error (422) names, as the form labels them. */
function invalidFields(error: ApiError): string[] {
  const names = Array.isArray(error.detail)
    ? error.detail.map((item) => {
        const loc = (item as { loc?: unknown[] })?.loc;
        return Array.isArray(loc) ? String(loc.filter((part) => part !== "body").at(-1) ?? "") : "";
      })
    : [error.message.match(/^(\w+): /)?.[1] ?? ""];
  return [...new Set(names.filter((name) => name in FIELDS).map((name) => FIELDS[name]))];
}

function refusal(error: ApiError): string {
  const constraint = constraintMessage(error.detail);
  if (constraint) return constraint;
  const known = knownMessage(error.message);
  if (known) return known;
  if (Array.isArray(error.detail)) {
    for (const item of error.detail) {
      const msg = (item as { msg?: unknown })?.msg;
      const message = typeof msg === "string" ? knownMessage(msg) : null;
      if (message) return message;
    }
  }
  const fields = invalidFields(error);
  if (fields.length) return `Check ${fields.length === 1 ? "this field" : "these fields"}: ${fields.join(", ")}.`;
  return error.status === 409
    ? "This could not be done in the current state. Reload the page and try again."
    : "Some of the details are not valid. Check them and try again.";
}

/** What to tell the user, in plain words. The API answers 404 both for something that does not
 * exist and for something outside the caller's reach (D9), so the message does not claim which. */
export function userMessage(error: unknown): string {
  if (!(error instanceof ApiError)) return "Something went wrong. Try again.";
  switch (error.status) {
    case 0:
      return "The server could not be reached. Check your connection and try again.";
    case 401:
      return "Your session has ended. Sign in again.";
    case 403:
      return "Your role does not allow this.";
    case 404:
      return "Not found, or not available to you.";
    case 400:
    case 409:
    case 422:
      return refusal(error);
    case 429:
      return "Too many attempts. Wait a moment and try again.";
    case 501:
      return "This is not available yet.";
    case 502:
    case 503:
      return "A service the server depends on is unavailable. Try again shortly.";
    default:
      return error.status >= 500 ? "The server had a problem. Try again shortly." : "This could not be done. Try again.";
  }
}
