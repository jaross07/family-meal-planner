import { createContext, useContext } from "react";

import type { MamStatus, UsenetStatus } from "./api";

/** The book a Usenet panel is open for. */
export interface UsenetTarget {
  id: string;
  title: string;
  author_name?: string | null;
  /** Called after a check or a send, so the list that opened the panel can update its row. */
  onChange?: (change: { bookId: string; matches?: number; checkedAt?: string; mamMatches?: number; mamCheckedAt?: string; sent?: boolean }) => void;
}

export interface AppActions {
  openSeries: (id: string) => void;
  openAuthor: (id: string) => void;
  openDateHistory: (bookId: string) => void;
  /** Usenet availability for a book; null when Prowlarr isn't set up (the buttons hide). */
  usenet: UsenetStatus | null;
  /** MyAnonamouse search; null for people who aren't admins or when it isn't set up. */
  mam: MamStatus | null;
  openUsenet: (book: UsenetTarget) => void;
  /** Open Settings on the jobs tab, where the MyAnonamouse errors are. */
  openJobs: () => void;
  /** Something changed: refresh the header counts and everything on screen. */
  changed: () => void;
  /** Bumped by changed(): the open view and drawers reload their data. */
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
  usenet: null,
  mam: null,
  openUsenet: () => {},
  openJobs: () => {},
  changed: () => {},
  version: 0,
  profileId: null,
  username: null,
  admin: false,
});

export const useApp = () => useContext(AppCtx);
