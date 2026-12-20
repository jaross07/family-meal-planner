import { createContext, useContext } from "react";
import type { ThemePrefs } from "./theme";

export interface AppActions {
  openSeries: (id: string) => void;
  openDateHistory: (bookId: string) => void;
  /** Something changed: refresh the header counts. */
  changed: () => void;
  profileId: string | null;
  theme: ThemePrefs;
  setTheme: (t: ThemePrefs) => void;
}

export const AppCtx = createContext<AppActions>({
  openSeries: () => {},
  openDateHistory: () => {},
  changed: () => {},
  profileId: null,
  theme: { mode: "dark", accent: "amber" },
  setTheme: () => {},
});

export const useApp = () => useContext(AppCtx);
