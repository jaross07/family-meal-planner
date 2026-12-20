/** Appearance, kept per browser: light/dark (or follow the system) and an accent colour.
 * index.html applies the saved choice before the first paint, so there is no flash. */

export type Mode = "dark" | "light" | "system";
export type Accent = "amber" | "teal" | "blue" | "violet" | "rose" | "green";

export const ACCENTS: { id: Accent; label: string; swatch: string }[] = [
  { id: "amber", label: "Amber", swatch: "#f59e0b" },
  { id: "teal", label: "Teal", swatch: "#14b8a6" },
  { id: "blue", label: "Blue", swatch: "#3b82f6" },
  { id: "violet", label: "Violet", swatch: "#8b5cf6" },
  { id: "rose", label: "Rose", swatch: "#f43f5e" },
  { id: "green", label: "Green", swatch: "#10b981" },
];

const KEY = "series-tracker.theme";

export interface ThemePrefs {
  mode: Mode;
  accent: Accent;
}

export function loadTheme(): ThemePrefs {
  try {
    const raw = JSON.parse(localStorage.getItem(KEY) ?? "{}");
    const mode: Mode = ["dark", "light", "system"].includes(raw.mode) ? raw.mode : "dark";
    const accent: Accent = ACCENTS.some((a) => a.id === raw.accent) ? raw.accent : "amber";
    return { mode, accent };
  } catch {
    return { mode: "dark", accent: "amber" };
  }
}

export function resolvedMode(mode: Mode): "dark" | "light" {
  if (mode !== "system") return mode;
  return window.matchMedia("(prefers-color-scheme: light)").matches ? "light" : "dark";
}

export function applyTheme(prefs: ThemePrefs): void {
  const root = document.documentElement;
  root.dataset.theme = resolvedMode(prefs.mode);
  root.dataset.accent = prefs.accent;
}

export function saveTheme(prefs: ThemePrefs): void {
  localStorage.setItem(KEY, JSON.stringify(prefs));
  applyTheme(prefs);
}
