import { describe, expect, it } from "vitest";
import type { Book } from "./api";
import { bookState, copyLabel, fmtBytes, fmtDate, editionMatches, monthGrid, partInfo, splitEditionProgress, toDayKey } from "./util";

function book(over: Partial<Book>): Book {
  return {
    id: "x", title: "T", sequence: "1", series_id: "s", author_id: "a", asin: null, isbn: null, edition_type: "standard",
    is_omnibus: 0, release_date: "2024-01-01", release_status: "released", ownership_status: "missing", match_confidence: "exact",
    narrator_mismatch: 0, audible_plus: null, price_list: null, price_sale: null, price_currency: null, has_cover: 0,
    slip_count: 0, narrators: null, covered_by_edition: 0, wanted: 1, series_position: 1, ...over,
  };
}

describe("partInfo matches backend/edition_coverage.py", () => {
  it.each([
    ["A Court (Part 2 of 3)", [2, 3]],
    ["A Court, Part One", [1, null]],
    ["A Court (2 of 5)", [2, 5]],
    ["A Court Pt. II", [2, null]],
    ["A Court", [null, null]],
  ])("%s", (title, want) => expect(partInfo(title)).toEqual(want));
});

describe("bookState applies the ownership rule", () => {
  it("other edition fully owned counts as owned", () => {
    expect(bookState(book({ covered_by_edition: 1, wanted: 0 }))).toBe("owned_edition");
  });
  it("missing stays missing", () => expect(bookState(book({}))).toBe("missing"));
  it("needs review wins over missing", () => expect(bookState(book({ match_confidence: "needs_review", wanted: 0 }))).toBe("review"));
  it("not wanted (edition or novella filter)", () => expect(bookState(book({ wanted: 0 }))).toBe("not_wanted"));
  it("upcoming and tba", () => {
    expect(bookState(book({ release_status: "upcoming" }))).toBe("upcoming");
    expect(bookState(book({ release_status: "tba" }))).toBe("tba");
  });
});

describe("split dramatized editions", () => {
  const std = book({ id: "std", title: "A Throne of Ash" });
  const p1 = book({ id: "p1", title: "A Throne of Ash (Part 1 of 2)", edition_type: "dramatized", ownership_status: "owned" });
  const p2 = book({ id: "p2", title: "A Throne of Ash (Part 2 of 2)", edition_type: "dramatized" });
  it("explains a partly owned split edition", () => {
    expect(splitEditionProgress(std, [std, p1, p2])).toEqual({ owned: [1], needed: 2 });
  });
  it("nothing to explain once the backend says it's covered", () => {
    expect(splitEditionProgress({ ...std, covered_by_edition: 1 }, [std, p1, p2])).toBeNull();
  });
  it("nothing owned, nothing to explain", () => {
    expect(splitEditionProgress(std, [std, { ...p1, ownership_status: "missing" }, p2])).toBeNull();
  });
});

describe("helpers", () => {
  it("dates", () => {
    expect(fmtDate(null)).toBe("No date");
    expect(fmtDate("2100-01-01")).toBe("TBA");
    expect(fmtDate("2027-01-14")).toMatch(/2027/);
  });
  it("copy label", () => expect(copyLabel({ title: "Saltwind", author_name: "Mara Quill" })).toBe("Mara Quill - Saltwind"));
  it("edition matching", () => {
    expect(editionMatches({ edition_type: "dramatized" }, "standard")).toBe(false);
    expect(editionMatches({ edition_type: "dramatized" }, "both")).toBe(true);
  });
  it("month grid starts on Sunday and has six weeks", () => {
    const days = monthGrid(new Date(2026, 11, 1));
    expect(days).toHaveLength(42);
    expect(days[0].getDay()).toBe(0);
    expect(toDayKey(days[0])).toBe("2026-11-29");
  });
});

describe("fmtBytes", () => {
  it("formats sizes for the removal list", () => {
    expect(fmtBytes(null)).toBe("");
    expect(fmtBytes(0)).toBe("");
    expect(fmtBytes(512)).toBe("512 B");
    expect(fmtBytes(620_000_000)).toBe("620 MB");
    expect(fmtBytes(1_460_000_000)).toBe("1.5 GB");
  });
});
