import { describe, expect, it } from "vitest";
import { ApiError, detailMessage, errorFromResponse, userMessage } from "./errors";

const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("API errors", () => {
  it("read every shape of FastAPI's detail", () => {
    expect(detailMessage("alert already acknowledged")).toBe("alert already acknowledged");
    expect(detailMessage({ error: "conflicts with an existing record", constraint: "devices_pkey" })).toBe("conflicts with an existing record");
    expect(detailMessage([{ loc: ["body", "credential_ref"], msg: "Value error, 64 hex digits" }])).toBe("credential_ref: Value error, 64 hex digits");
    expect(detailMessage(undefined)).toBeNull();
  });

  it("keep the status and the raw detail", async () => {
    const error = await errorFromResponse(json(409, { detail: { error: "conflicts with an existing record", constraint: "x" } }));
    expect(error).toMatchObject({ status: 409, message: "conflicts with an existing record", detail: { constraint: "x" } });
  });

  it("survive a body that is not JSON", async () => {
    const error = await errorFromResponse(new Response("<html>bad gateway</html>", { status: 502, statusText: "Bad Gateway" }));
    expect(error).toMatchObject({ status: 502, message: "Bad Gateway" });
  });

  it("do not tell the user whether a 404 exists or is out of reach", () => {
    expect(userMessage(new ApiError(404, "patient not found"))).toBe("Not found, or not available to you.");
    expect(userMessage(new ApiError(409, "the wearable is suspended"))).toBe("The wearable is suspended.");
    expect(userMessage(new ApiError(409, "conflicts with an existing record", { error: "x", constraint: "device_credentials_auth_method_credential_ref_key" }))).toMatch(/certificate is already registered/);
    expect(userMessage(new ApiError(409, "conflicts with an existing record", { error: "x", constraint: "something_new" }))).toMatch(/^This conflicts with an existing record/);
    expect(userMessage(new ApiError(0, "unreachable"))).toMatch(/could not be reached/);
  });
});

describe("API errors, review findings (Phase 3)", () => {
  it("fall back to the status when HTTP/2 sends no status text", async () => {
    const error = await errorFromResponse(new Response("", { status: 429 }));
    expect(error.message).toBe("HTTP 429");
  });
});

describe("API errors, in plain words", () => {
  const technical = /identity provider|V3-|ZITADEL|constraint|credential_ref|x509|_id\b|_s\b|Value error|String should/i;

  it("say an email address is taken, without the identity provider's code", () => {
    const message = userMessage(new ApiError(409, "identity provider: User already exists (V3-DKcYh)"));
    expect(message).toBe("An account with this email address already exists.");
  });

  it("name the form field a validation error is about", () => {
    const detail = [{ loc: ["body", "email"], msg: "String should match pattern '^[^@\\s]+@'" }];
    expect(userMessage(new ApiError(422, detailMessage(detail)!, detail))).toBe("Check this field: Email.");
    expect(userMessage(new ApiError(422, "duration_s: between 10 and 300 seconds"))).toBe("Check this field: Length.");
  });

  it("read a model validator's message", () => {
    const detail = [{ loc: ["body"], msg: "Value error, a pseudonym is required for a patient and not allowed otherwise" }];
    expect(userMessage(new ApiError(422, detailMessage(detail)!, detail))).toMatch(/^A pseudonym is needed/);
  });

  it("turn device transitions into a sentence", () => {
    expect(userMessage(new ApiError(409, "cannot activate a revoked device"))).toBe("This device is revoked, so it cannot be activated.");
  });

  it("never show the API's own words", () => {
    const answers = [
      new ApiError(409, "identity provider: Organisation not found (V2-xyz)"),
      new ApiError(422, "identity provider: Errors.User.Email.Invalid (COMMAND-1x)"),
      new ApiError(409, "the organisation has no ZITADEL organisation"),
      new ApiError(422, "violates a data rule", { error: "violates a data rule", constraint: "users_org_matches_role" }),
      new ApiError(422, "an x509_mtls credential_ref is the certificate's SHA-256 fingerprint (64 hex digits)"),
      new ApiError(409, "some new refusal_with internals"),
      new ApiError(418, "teapot_state"),
      new ApiError(501, "not served by the cloud yet"),
    ];
    for (const error of answers) expect(userMessage(error)).not.toMatch(technical);
  });
});
