import { describe, expect, it } from "vitest";
import { DEFAULT_THEME, parseTheme, resolveMode } from "./theme";

describe("parseTheme", () => {
  it("defaults when nothing is saved or the value is not JSON", () => {
    expect(parseTheme(null)).toEqual(DEFAULT_THEME);
    expect(parseTheme("not json")).toEqual(DEFAULT_THEME);
    expect(parseTheme("null")).toEqual(DEFAULT_THEME);
  });

  it("keeps known choices", () => {
    expect(parseTheme('{"mode":"light","accent":"violet","neutral":"slate"}')).toEqual({ mode: "light", accent: "violet", neutral: "slate" });
  });

  it("replaces unknown parts with the default and keeps the rest", () => {
    expect(parseTheme('{"mode":"sepia","accent":"rose","neutral":42}')).toEqual({ ...DEFAULT_THEME, accent: "rose" });
  });
});

describe("resolveMode", () => {
  it("follows the system only for system", () => {
    expect(resolveMode("system", true)).toBe("dark");
    expect(resolveMode("system", false)).toBe("light");
    expect(resolveMode("light", true)).toBe("light");
    expect(resolveMode("dark", false)).toBe("dark");
  });
});
