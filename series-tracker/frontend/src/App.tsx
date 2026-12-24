import { BookAudio } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api, type UsenetStatus, type Me, type ReviewBook, type AppHealth, type BackupStatus, type Profile, type ProviderHealth, type SearchHit, type Series, type Stats, type VmBackup, VM_JOBS } from "./api";
import { DateHistoryModal } from "./components/DateHistory";
import { UsenetModal } from "./components/Usenet";
import { HealthBar, ProfileSwitcher, ScanButton, SearchBox, SettingsButton } from "./components/Header";
import { SeriesDrawer } from "./components/SeriesDrawer";
import { SettingsDrawer } from "./components/SettingsDrawer";
import { PROFILE_KEY } from "./components/SignIn";
import { UserMenu } from "./components/UserMenu";
import { ThemePicker } from "./components/ThemePicker";
import { errorText, useToast } from "./components/ui";
import { AppCtx, type UsenetTarget } from "./context";
import { cls } from "./util";
import { HygieneView } from "./views/Hygiene";
import { MissingView } from "./views/Missing";
import { AuthorsView } from "./views/Authors";
import { AuthorDrawer } from "./components/AuthorDrawer";
import { NarratorsView } from "./views/Narrators";
import { RemovalsView } from "./views/Removals";
import { SeriesListView } from "./views/SeriesList";
import { UpNextView } from "./views/UpNext";
import { UpcomingView } from "./views/Upcoming";

type View = "missing" | "upcoming" | "up-next" | "series" | "authors" | "narrators" | "removals" | "hygiene";
const VIEWS: View[] = ["missing", "upcoming", "up-next", "series", "authors", "narrators", "removals", "hygiene"];

function viewFromHash(): View {
  const v = window.location.hash.replace(/^#\/?/, "").split("?")[0] as View;
  return VIEWS.includes(v) ? v : "missing";
}

export default function App({ me, onSignOut }: { me: Me; onSignOut: () => void }) {
  // Hygiene and Settings are for Audiobookshelf root/admin accounts (the server enforces it too).
  const admin = me.is_admin;
  const toast = useToast();
  const [view, setView] = useState<View>(() => {
    const v = viewFromHash();
    return v === "hygiene" && !admin ? "missing" : v;
  });
  const [viewKey, setViewKey] = useState(0);
  const [initialQuery, setInitialQuery] = useState("");
  const [seriesId, setSeriesId] = useState<string | null>(null);
  const [authorId, setAuthorId] = useState<string | null>(null);
  const [version, setVersion] = useState(0);
  const [historyId, setHistoryId] = useState<string | null>(null);
  const [usenet, setUsenet] = useState<UsenetStatus | null>(null);
  const [usenetBook, setUsenetBook] = useState<UsenetTarget | null>(null);
  const [settingsTab, setSettingsTab] = useState<"keys" | "system" | null>(null);
  const [stats, setStats] = useState<Stats | null>(null);
  const [providers, setProviders] = useState<ProviderHealth[]>([]);
  const [backup, setBackup] = useState<BackupStatus | null>(null);
  const [vm, setVm] = useState<VmBackup | null>(null);
  const [health, setHealth] = useState<AppHealth | null>(null);
  const [profiles, setProfiles] = useState<Profile[]>([]);
  // Chosen once the profile list is loaded, so a stale saved id never reaches Up Next.
  const [profileId, setProfileId] = useState<string | null>(null);
  const [offline, setOffline] = useState<string | null>(null);
  const wasRunning = useRef<string[]>([]);
  const [reviewBooks, setReviewBooks] = useState<ReviewBook[]>([]);


  useEffect(() => {
    const onHash = () => {
      const v = viewFromHash();
      setView(v === "hygiene" && !admin ? "missing" : v);
    };
    window.addEventListener("hashchange", onHash);
    return () => window.removeEventListener("hashchange", onHash);
  }, [admin]);

  const go = (v: View, query = "") => {
    setInitialQuery(query);
    setViewKey((k) => k + 1);
    if (viewFromHash() !== v) window.location.hash = `/${v}`;
    setView(v);
  };

  const loadStats = useCallback(async () => {
    try {
      setStats(await api.get<Stats>("/api/dashboard/stats"));
      setOffline(null);
    } catch (e) {
      setOffline(errorText(e));
    }
  }, []);

  const loadHealth = useCallback(async () => {
    try {
      const [p, h] = await Promise.all([
        api.get<{ providers: ProviderHealth[]; backup: BackupStatus; vm_backup?: VmBackup }>("/api/providers/health"),
        api.get<AppHealth>("/api/health").catch(() => null),
      ]);
      setProviders(p.providers);
      setBackup(p.backup);
      setVm(p.vm_backup ?? null);
      setHealth(h);
      const now = h?.jobs.running ?? [];
      const finished = wasRunning.current.filter((j) => !now.includes(j));
      if (finished.length) {
        toast(`Finished: ${finished.join(", ").replace(/_/g, " ")}. Reload a view to see new data.`);
        loadStats();
      }
      wasRunning.current = now;
    } catch {
      /* the stats call reports connectivity */
    }
  }, [toast, loadStats]);

  const loadProfiles = useCallback(async () => {
    try {
      const list = await api.get<Profile[]>("/api/profiles");
      setProfiles(list);
      setProfileId((cur) => {
        const want = cur ?? localStorage.getItem(PROFILE_KEY);
        if (want && list.some((p) => p.id === want && p.active)) return want;
        const fallback = list.find((p) => p.is_default) ?? list[0];
        return fallback ? fallback.id : null;
      });
    } catch {
      /* shown elsewhere */
    }
  }, []);

  useEffect(() => {
    loadStats();
    loadHealth();
    loadProfiles();
  }, [loadStats, loadHealth, loadProfiles]);

  useEffect(() => {
    api.get<{ usenet: UsenetStatus }>("/api/availability/status").then(
      (r) => setUsenet(r.usenet.search_configured ? r.usenet : null),
      () => setUsenet(null),
    );
  }, [version]);

  const needsReview = stats?.needs_review ?? 0;
  useEffect(() => {
    if (needsReview === 0) {
      setReviewBooks([]);
      return;
    }
    api.get<ReviewBook[]>("/api/books/needs-review").then(setReviewBooks, () => setReviewBooks([]));
  }, [needsReview, version]);

  const jobsRunning = (health?.jobs.running.length ?? 0) > 0;
  useEffect(() => {
    const t = setInterval(loadHealth, jobsRunning ? 5000 : 60000);
    return () => clearInterval(t);
  }, [loadHealth, jobsRunning]);

  useEffect(() => {
    if (profileId) localStorage.setItem(PROFILE_KEY, profileId);
  }, [profileId]);

  const ctx = useMemo(
    () => ({
      openSeries: (id: string) => setSeriesId(id),
      openAuthor: (id: string) => {
        setSeriesId(null);
        setAuthorId(id);
      },
      openDateHistory: (id: string) => setHistoryId(id),
      usenet,
      openUsenet: (book: UsenetTarget) => setUsenetBook(book),
      changed: () => {
        setVersion((v) => v + 1);
        void loadStats();
      },
      version,
      profileId,
      username: me.username,
      admin,
    }),
    [loadStats, profileId, version, me.username, admin, usenet],
  );

  async function onSearchPick(hit: SearchHit) {
    if (hit.entity_type === "series") setSeriesId(hit.entity_id);
    else if (hit.entity_type === "author") {
      setSeriesId(null);
      setAuthorId(hit.entity_id);
    }
    else if (hit.entity_type === "narrator") go("narrators", hit.narrator ?? "");
    else if (hit.series_title) {
      // A book: open the series it belongs to.
      try {
        const rows = await api.get<Series[]>("/api/series", { q: hit.series_title, limit: 50 });
        const match = rows.find((s) => s.title === hit.series_title && s.author_name === hit.author_name) ?? rows.find((s) => s.title === hit.series_title);
        if (match) setSeriesId(match.id);
        else go("series", hit.series_title);
      } catch (e) {
        toast(errorText(e), "error");
      }
    } else toast("That book isn't in a series.", "error");
  }

  const tabs: { id: View; label: string; count?: number; tone?: string }[] = [
    { id: "missing", label: "Missing", count: stats?.missing, tone: "text-red-300" },
    { id: "upcoming", label: "Upcoming", count: stats ? stats.upcoming + stats.tba : undefined, tone: "text-amber-300" },
    { id: "up-next", label: "Up Next" },
    { id: "series", label: "Series", count: stats?.series_tracked },
    { id: "authors", label: "Authors", count: stats?.authors_followed },
    { id: "narrators", label: "Narrators", count: stats?.narrators_followed },
    { id: "removals", label: "Removal list", count: stats?.removals_open || undefined, tone: "text-rose-300" },
    ...(admin ? [{ id: "hygiene" as View, label: "Hygiene" }] : []),
  ];

  return (
    <AppCtx.Provider value={ctx}>
      <div className="flex h-screen flex-col">
        <header className="border-b border-stone-800 bg-stone-950">
          <div className="flex items-center gap-3 px-4 py-2.5">
            <a href="#/missing" className="flex shrink-0 items-center gap-2 font-semibold text-stone-50" onClick={() => go("missing")}>
              <BookAudio className="h-5 w-5 text-amber-500" />
              <span className="hidden sm:inline">Series Tracker</span>
            </a>
            <SearchBox onPick={onSearchPick} />
            <div className="ml-auto flex items-center gap-2">
              {/* Signed in, the profile choice lives in the user menu; without sign-in it stays here. */}
              {!me.login_required && <ProfileSwitcher profiles={profiles} value={profileId} onChange={setProfileId} />}
              <ScanButton running={health?.jobs.running.includes("abs_sync") ?? false} onStarted={loadHealth} />
              <ThemePicker />
              {admin && <SettingsButton onClick={() => setSettingsTab("keys")} alert={(stats?.notifications_failed ?? 0) > 0} />}
              {me.login_required && (
                <UserMenu username={me.username} admin={admin} onSignOut={onSignOut} profiles={profiles} profileId={profileId} onProfile={setProfileId} />
              )}
            </div>
          </div>
          <div className="flex flex-wrap items-center justify-between gap-2 px-4 pb-0">
            <nav className="flex gap-1" aria-label="Views">
              {tabs.map((t) => (
                <a
                  key={t.id}
                  href={`#/${t.id}`}
                  onClick={(e) => {
                    e.preventDefault();
                    go(t.id);
                  }}
                  className={cls(
                    "-mb-px flex items-center gap-1.5 border-b-2 px-3 py-2 text-sm",
                    view === t.id ? "border-amber-500 text-stone-50" : "border-transparent text-stone-400 hover:text-stone-200",
                  )}
                >
                  {t.label}
                  {t.count !== undefined && <span className={cls("text-xs tabular-nums", t.tone ?? "text-stone-500")}>{t.count}</span>}
                </a>
              ))}
            </nav>
            <div className="pb-2">
              <HealthBar providers={providers} backup={backup} vm={vm} app={health} onVmClick={() => admin && setSettingsTab("system")} />
            </div>
          </div>
        </header>

        {offline && (
          <div className="border-b border-red-900 bg-red-950/70 px-4 py-2 text-sm text-red-200">
            {offline}{" "}
            <button className="underline" onClick={loadStats}>
              Retry
            </button>
          </div>
        )}
        {vm?.configured && (vm.level === "red" || vm.level === "amber") && (
          <div
            className={cls(
              "flex flex-wrap items-center gap-x-3 gap-y-1 border-b px-4 py-2 text-sm",
              vm.level === "red" ? "border-red-900 bg-red-950/70 text-red-100" : "border-yellow-900 bg-yellow-950/60 text-yellow-100",
            )}
            role="alert"
          >
            <span className="font-medium">
              {!vm.error && VM_JOBS.every(([k]) => k === "deploy" || !vm[k] || (vm[k]!.level !== "red" && vm[k]!.level !== "amber"))
                ? "Auto-deploy needs attention."
                : vm.level === "red" ? "Backups need attention." : "Backup warning."}
            </span>
            <span>
              {vm.error ??
                VM_JOBS.map(([k]) => vm[k])
                  .filter((j) => j && (j.level === "red" || j.level === "amber"))
                  .map((j) => j!.alerts[0] ?? j!.message)
                  .join(" ")}
            </span>
            {admin && (
              <button className="underline" onClick={() => setSettingsTab("system")}>
                Details
              </button>
            )}
          </div>
        )}
        {stats && stats.needs_review > 0 && view === "missing" && (
          <div className="border-b border-fuchsia-900/60 bg-fuchsia-950/40 px-4 py-2 text-sm text-fuchsia-200">
            {stats.needs_review === 1 ? "1 book needs" : `${stats.needs_review} books need`} a decision before{" "}
            {stats.needs_review === 1 ? "it can" : "they can"} count as missing (the match was unsure). Open{" "}
            {stats.needs_review === 1 ? "its series" : "a series"} to review:{" "}
            {reviewBooks.map((b, i) => (
              <span key={b.id}>
                {i > 0 && ", "}
                {b.series_id ? (
                  <button className="font-medium underline" onClick={() => setSeriesId(b.series_id)}>
                    {b.title}
                    {b.series_title ? ` (${b.series_title}${b.sequence ? ` #${b.sequence}` : ""})` : ""}
                  </button>
                ) : (
                  <button className="font-medium underline" onClick={() => setAuthorId(b.author_id)}>
                    {b.title} ({b.author_name})
                  </button>
                )}
              </span>
            ))}
          </div>
        )}

        <main className="min-h-0 flex-1 overflow-y-auto" key={`${view}:${viewKey}`}>
          {view === "missing" && <MissingView />}
          {view === "upcoming" && <UpcomingView />}
          {view === "up-next" && <UpNextView />}
          {view === "series" && <SeriesListView initialQuery={initialQuery} />}
          {view === "authors" && <AuthorsView />}
          {view === "narrators" && <NarratorsView initialQuery={initialQuery} />}
          {view === "removals" && <RemovalsView />}
          {view === "hygiene" && admin && <HygieneView />}
        </main>
      </div>

      {authorId && <AuthorDrawer authorId={authorId} onClose={() => setAuthorId(null)} />}
      {seriesId && <SeriesDrawer seriesId={seriesId} onClose={() => setSeriesId(null)} />}
      {historyId && <DateHistoryModal bookId={historyId} onClose={() => setHistoryId(null)} />}
      {usenetBook && <UsenetModal book={usenetBook} onClose={() => setUsenetBook(null)} />}
      {settingsTab && admin && <SettingsDrawer initialTab={settingsTab} onClose={() => setSettingsTab(null)} onProfilesChanged={loadProfiles} />}
    </AppCtx.Provider>
  );
}
