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
  /** Who is signed in (null with sign-in turned off) and whether they are an ABS admin. */
  username: string | null;
  admin: boolean;
}

export const AppCtx = createContext<AppActions>({
  openSeries: () => {},
  openAuthor: () => {},
  openDateHistory: () => {},
  changed: () => {},
  version: 0,
  profileId: null,
  username: null,
  admin: false,
});

export const useApp = () => useContext(AppCtx);
