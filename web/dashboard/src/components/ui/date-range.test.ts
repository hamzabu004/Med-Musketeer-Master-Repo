import { describe, expect, it } from "vitest";
import { byDay } from "./table";
import { rangeLabel, rangePhrase, rangeQuery } from "./date-range";

const now = Date.parse("2026-12-09T10:00:00+05:00");

describe("periods", () => {
  it("count today as the last day of a preset, from midnight in Pakistan", () => {
    expect(rangeQuery({ preset: "7d" }, now)).toEqual({ since: "2026-12-03T00:00:00+05:00" });
    expect(rangeQuery({ preset: "30d" }, now)).toEqual({ since: "2026-11-10T00:00:00+05:00" });
  });

  it("run a custom range to the end of its last day", () => {
    expect(rangeQuery({ preset: "custom", from: "2026-12-01", to: "2026-12-05" }, now)).toEqual({
      since: "2026-12-01T00:00:00+05:00",
      until: "2026-12-05T19:00:00.000Z", // midnight starting 6 Dec in Karachi
    });
  });

  it("read as a label and inside a sentence", () => {
    expect(rangeLabel({ preset: "7d" })).toBe("Last 7 days");
    expect(rangePhrase({ preset: "30d" })).toBe("in the last 30 days");
    expect(rangePhrase({ preset: "custom", from: "2026-12-01", to: "2026-12-05" })).toBe("from 1 Dec 2026 to 5 Dec 2026");
    expect(rangePhrase({ preset: "custom", from: "2026-12-03", to: "2026-12-03" })).toBe("on 3 Dec 2026");
  });
});

describe("day groups", () => {
  it("split newest-first records at Pakistan's midnight, keeping their order", () => {
    const at = ["2026-12-09T03:00:00+05:00", "2026-12-09T00:10:00+05:00", "2026-12-08T23:50:00+05:00", "2026-12-07T12:00:00+05:00"];
    const groups = byDay(at, (x) => x);
    expect(groups.map((g) => [g.day, g.items.length])).toEqual([["2026-12-09", 2], ["2026-12-08", 1], ["2026-12-07", 1]]);
  });
});
