import { describe, expect, it } from "vitest";
import { dayKey, formatDay } from "./date-time";

describe("days in Pakistan time", () => {
  const now = Date.parse("2026-12-09T10:00:00+05:00");

  it("put a time on its local calendar day", () => {
    expect(dayKey("2026-12-08T20:30:00Z")).toBe("2026-12-09"); // 01:30 the next day in Karachi
  });

  it("name today and yesterday, and date the days before", () => {
    expect(formatDay("2026-12-09T08:00:00+05:00", now)).toBe("Today");
    expect(formatDay("2026-12-08T23:59:00+05:00", now)).toBe("Yesterday");
    expect(formatDay("2026-12-07T12:00:00+05:00", now)).toBe("Monday, 7 Dec 2026");
  });
});
