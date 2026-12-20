import { createContext, useContext } from "react";

export interface AppActions {
  openSeries: (id: string) => void;
  openAuthor: (id: string) => void;
  openDateHistory: (bookId: string) => void;
  /** Something changed: refresh the header counts. */
  changed: () => void;
  /** Bumped by changed(): open drawers reload when something else edited the data. */
  version: number;
  profileId: string | null;
}

export const AppCtx = createContext<AppActions>({
  openSeries: () => {},
  openAuthor: () => {},
  openDateHistory: () => {},
  changed: () => {},
  version: 0,
  profileId: null,
});

export const useApp = () => useContext(AppCtx);
