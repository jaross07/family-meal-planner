import { useCallback, useEffect, useState } from "react";
import options from "./theme-options.json";

/** The look is kept per browser, in localStorage; index.html applies it before the first paint. */
export type Mode = "system" | "light" | "dark";
export interface Theme {
  mode: Mode;
  accent: string;
  neutral: string;
}

export const ACCENTS: { id: string; label: string }[] = options.accents;
export const NEUTRALS: { id: string; label: string }[] = options.neutrals;
export const STORAGE_KEY = "series-tracker.theme";
export const DEFAULT_THEME: Theme = { mode: "dark", accent: ACCENTS[0].id, neutral: NEUTRALS[0].id };

/** Whatever is stored, a usable theme: unknown or missing parts fall back to the default. */
export function parseTheme(raw: string | null): Theme {
  let v: Partial<Record<keyof Theme, unknown>> = {};
  try {
    const parsed: unknown = raw ? JSON.parse(raw) : {};
    if (parsed && typeof parsed === "object") v = parsed as typeof v;
  } catch {
    /* not JSON: use the default */
  }
  const pick = (value: unknown, list: { id: string }[], fallback: string) =>
    typeof value === "string" && list.some((o) => o.id === value) ? value : fallback;
  return {
    mode: v.mode === "light" || v.mode === "dark" || v.mode === "system" ? v.mode : DEFAULT_THEME.mode,
    accent: pick(v.accent, ACCENTS, DEFAULT_THEME.accent),
    neutral: pick(v.neutral, NEUTRALS, DEFAULT_THEME.neutral),
  };
}

export const resolveMode = (mode: Mode, prefersDark: boolean): "light" | "dark" =>
  mode === "system" ? (prefersDark ? "dark" : "light") : mode;

const darkQuery = () => window.matchMedia("(prefers-color-scheme: dark)");

function apply(t: Theme) {
  const el = document.documentElement;
  el.dataset.mode = resolveMode(t.mode, darkQuery().matches);
  el.dataset.accent = t.accent;
  el.dataset.neutral = t.neutral;
}

function load(): Theme {
  try {
    return parseTheme(localStorage.getItem(STORAGE_KEY));
  } catch {
    return DEFAULT_THEME;
  }
}

export function useTheme() {
  const [theme, setTheme] = useState<Theme>(load);

  useEffect(() => {
    apply(theme);
    try {
      localStorage.setItem(STORAGE_KEY, JSON.stringify(theme));
    } catch {
      /* private window: the choice lasts until the tab closes */
    }
    if (theme.mode !== "system") return;
    const q = darkQuery();
    const follow = () => apply(theme);
    q.addEventListener("change", follow);
    return () => q.removeEventListener("change", follow);
  }, [theme]);

  // Another tab changed the look.
  useEffect(() => {
    const h = (e: StorageEvent) => e.key === STORAGE_KEY && setTheme(parseTheme(e.newValue));
    window.addEventListener("storage", h);
    return () => window.removeEventListener("storage", h);
  }, []);

  const update = useCallback((patch: Partial<Theme>) => setTheme((t) => ({ ...t, ...patch })), []);
  return { theme, update };
}
