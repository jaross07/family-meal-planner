import { createContext, useContext } from "react";

export interface AppActions {
  openSeries: (id: string) => void;
  openAuthor: (id: string) => void;
  openDateHistory: (bookId: string) => void;
  /** Something changed: refresh the header counts. */
  changed: () => void;
  profileId: string | null;
}

export const AppCtx = createContext<AppActions>({
  openSeries: () => {},
  openAuthor: () => {},
  openDateHistory: () => {},
  changed: () => {},
  profileId: null,
});

export const useApp = () => useContext(AppCtx);
