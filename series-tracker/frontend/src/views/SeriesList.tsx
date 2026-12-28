import { BellRing, CheckCircle2, Link2Off, Lock, Plus, Search } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api, getFirst, type Series, type TrackingMode } from "../api";
import { WatchModal } from "../components/WatchModal";
import { Empty, ErrorBox, Loading, Spinner, useAction, useToast } from "../components/ui";
import { useApp } from "../context";
import { cls } from "../util";

const PAGE = 100;
export const MODE_LABEL: Record<TrackingMode, string> = {
  full_series: "Full series",
  future_only: "Future only",
  ignored: "Ignored",
};

export function SeriesListView({ initialQuery = "" }: { initialQuery?: string }) {
  const app = useApp();
  const toast = useToast();
  const [q, setQ] = useState(initialQuery);
  const [mode, setMode] = useState<TrackingMode | "">("");
  const [missingOnly, setMissingOnly] = useState(false);
  const [unlinked, setUnlinked] = useState(false);
  const [rows, setRows] = useState<Series[] | null>(null);
  const [more, setMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const [tick, setTick] = useState(0);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [watch, setWatch] = useState(false);
  const { busy, run } = useAction();

  const params = { q: q.trim() || undefined, tracking_mode: mode || undefined, has_missing: missingOnly || undefined, unlinked: unlinked || undefined };

  // The list on screen: which filters it was loaded with, and a number that goes up when it's replaced.
  const loaded = useRef({ filters: "", generation: 0 });
  const filters = JSON.stringify(params);

  useEffect(() => {
    let live = true;
    // After a change the list reloads as far as it was open; new filters start at the first page.
    const count = loaded.current.filters === filters ? Math.max(PAGE, rows?.length ?? 0) : PAGE;
    const t = setTimeout(async () => {
      setLoading(true);
      try {
        const first = await getFirst<Series>("/api/series", params, count);
        if (!live) return;
        loaded.current = { filters, generation: loaded.current.generation + 1 };
        setRows(first.rows);
        setMore(first.more);
        setError(null);
      } catch (e) {
        if (live) setError(e instanceof Error ? e.message : String(e));
      } finally {
        if (live) setLoading(false);
      }
    }, 250);
    return () => {
      live = false;
      clearTimeout(t);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [filters, tick, app.version]);

  async function loadMore() {
    const generation = loaded.current.generation;
    try {
      const page = await api.get<Series[]>("/api/series", { ...params, limit: PAGE, offset: rows?.length ?? 0 });
      if (loaded.current.generation !== generation) return; // the list was replaced meanwhile
      setRows((r) => [...(r ?? []), ...page]);
      setMore(page.length === PAGE);
    } catch (e) {
      toast(e instanceof Error ? e.message : String(e), "error");
    }
  }

  async function bulk(changes: Record<string, unknown>, label: string) {
    const ids = [...selected];
    const ok = await run("bulk", () => api.put("/api/series/bulk", { ids, changes }), `${label}: ${ids.length} series`);
    if (ok) {
      setSelected(new Set());
      app.changed();
    }
  }

  async function watchAuthors() {
    const authorIds = [...new Set((rows ?? []).filter((s) => selected.has(s.id)).map((s) => s.author_id))];
    const ok = await run("bulk", () => api.put("/api/authors/bulk", { ids: authorIds, changes: { watch_new_series: true } }),
      `Following ${authorIds.length} author${authorIds.length === 1 ? "" : "s"}`);
    if (ok) {
      setSelected(new Set());
      app.changed();
    }
  }

  async function ignoreAuthors() {
    const authorIds = [...new Set((rows ?? []).filter((s) => selected.has(s.id)).map((s) => s.author_id))];
    const ok = await run("bulk", () => api.put("/api/authors/bulk", { ids: authorIds, changes: { ignored: true } }),
      `Ignored ${authorIds.length} author${authorIds.length === 1 ? "" : "s"}`);
    if (ok) {
      setSelected(new Set());
      app.changed();
    }
  }

  const toggle = (id: string) =>
    setSelected((s) => {
      const n = new Set(s);
      if (n.has(id)) n.delete(id);
      else n.add(id);
      return n;
    });

  return (
    <div>
      <div className="sticky top-0 z-10">
      <div className="flex flex-wrap items-center gap-3 border-b border-stone-800 bg-stone-950/95 px-4 py-2.5 backdrop-blur">
        <div className="relative">
          <Search className="pointer-events-none absolute left-2 top-2 h-4 w-4 text-stone-500" />
          <input className="input w-64 pl-8" placeholder="Series or author" value={q} onChange={(e) => setQ(e.target.value)} />
        </div>
        <select className="input" value={mode} onChange={(e) => setMode(e.target.value as TrackingMode | "")}>
          <option value="">Any tracking</option>
          {Object.entries(MODE_LABEL).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
        <label className="flex items-center gap-2 text-sm">
          <input type="checkbox" className="h-4 w-4 accent-amber-500" checked={missingOnly} onChange={(e) => setMissingOnly(e.target.checked)} />
          Has missing
        </label>
        <label className="flex items-center gap-2 text-sm" title="No Audible or Hardcover series id yet">
          <input type="checkbox" className="h-4 w-4 accent-amber-500" checked={unlinked} onChange={(e) => setUnlinked(e.target.checked)} />
          Unlinked upstream
        </label>
        {loading && <Spinner />}
        <button className="btn btn-sm ml-auto" onClick={() => setWatch(true)}>
          <Plus className="h-4 w-4" /> Track book, series or author
        </button>
      </div>

      {selected.size > 0 && (
        <div className="flex flex-wrap items-center gap-2 border-b border-amber-900/60 bg-amber-950/90 px-4 py-2 text-sm">
          <span className="text-amber-100">{selected.size} selected</span>
          <select
            className="input py-1 text-xs"
            disabled={busy !== null}
            value=""
            onChange={(e) => e.target.value && bulk({ tracking_mode: e.target.value }, `Tracking set to ${MODE_LABEL[e.target.value as TrackingMode]}`)}
          >
            <option value="">Set tracking…</option>
            {Object.entries(MODE_LABEL).map(([k, v]) => (
              <option key={k} value={k}>
                {v}
              </option>
            ))}
          </select>
          <select
            className="input py-1 text-xs"
            disabled={busy !== null}
            value=""
            onChange={(e) => e.target.value && bulk({ edition_preference: e.target.value }, `Edition set to ${e.target.value}`)}
          >
            <option value="">Set edition…</option>
            <option value="standard">Standard</option>
            <option value="dramatized">Dramatized</option>
            <option value="both">Both</option>
          </select>
          <button className="btn btn-sm" disabled={busy !== null} onClick={() => bulk({ include_novellas: true }, "Novellas on")}>
            Novellas on
          </button>
          <button className="btn btn-sm" disabled={busy !== null} onClick={() => bulk({ include_novellas: false }, "Novellas off")}>
            Novellas off
          </button>
          <button className="btn btn-sm" disabled={busy !== null} onClick={() => bulk({ is_completed: true }, "Marked completed")}>
            Mark completed
          </button>
          <button className="btn btn-sm" disabled={busy !== null} onClick={watchAuthors} title="Pick up new books and series by these authors automatically">
            Follow authors
          </button>
          <button className="btn btn-sm" disabled={busy !== null} onClick={ignoreAuthors} title="Ignore every series by these authors">
            Ignore authors
          </button>
          <button className="btn btn-ghost btn-sm" onClick={() => setSelected(new Set())}>
            Clear
          </button>
          {busy && <Spinner />}
        </div>
      )}

      </div>

      {!rows && loading && <Loading what="series" />}
      {error && <ErrorBox error={error} retry={() => setTick((t) => t + 1)} />}
      {rows && rows.length === 0 && <Empty>No series match these filters.</Empty>}
      {rows && rows.length > 0 && (
        <table className="w-full text-sm">
          <thead className="text-left text-xs uppercase tracking-wide text-stone-500">
            <tr className="border-b border-stone-800">
              <th className="w-10 px-4 py-2">
                <input
                  type="checkbox"
                  className="h-4 w-4 accent-amber-500"
                  aria-label="Select all"
                  checked={rows.length > 0 && rows.every((r) => selected.has(r.id))}
                  onChange={(e) => setSelected(e.target.checked ? new Set(rows.map((r) => r.id)) : new Set())}
                />
              </th>
              <th className="py-2 pr-3">Series</th>
              <th className="py-2 pr-3">Author</th>
              <th className="py-2 pr-3">Tracking</th>
              <th className="py-2 pr-3 text-right">Owned</th>
              <th className="py-2 pr-3 text-right">Missing</th>
              <th className="py-2 pr-4 text-right">Upcoming</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-stone-800/70">
            {rows.map((s) => (
              <tr key={s.id} className={cls("hover:bg-stone-900", selected.has(s.id) && "bg-amber-950/30")}>
                <td className="px-4 py-2">
                  <input type="checkbox" className="h-4 w-4 accent-amber-500" checked={selected.has(s.id)} onChange={() => toggle(s.id)} aria-label={`Select ${s.title}`} />
                </td>
                <td className="py-2 pr-3">
                  <button className="text-left text-stone-100 hover:text-amber-400" onClick={() => app.openSeries(s.id)}>
                    {s.title}
                  </button>
                  <span className="ml-2 inline-flex gap-1 align-middle">
                    {s.edition_preference !== "standard" && <span className="badge bg-purple-900/60 text-purple-200">{s.edition_preference}</span>}
                    {s.is_completed ? <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" aria-label="Completed" /> : null}
                    {s.mapping_locked ? <Lock className="h-3.5 w-3.5 text-stone-500" aria-label="Mapping locked" /> : null}
                    {!s.audible_series_asin && !s.hardcover_series_id ? <Link2Off className="h-3.5 w-3.5 text-orange-400" aria-label="Unlinked upstream" /> : null}
                  </span>
                </td>
                <td className="py-2 pr-3 text-stone-400">
                  <button className="text-left hover:text-stone-200 hover:underline" onClick={() => app.openAuthor(s.author_id)}>
                    {s.author_name}
                  </button>
                  {s.author_watch_new_series ? (
                    <BellRing className="ml-1.5 inline h-3.5 w-3.5 align-[-2px] text-amber-400" aria-label="Following this author" />
                  ) : null}
                </td>
                <td className={cls("py-2 pr-3", s.tracking_mode === "ignored" ? "text-stone-600" : "text-stone-300")}>{MODE_LABEL[s.tracking_mode]}</td>
                <td className="py-2 pr-3 text-right tabular-nums">{s.owned_count}</td>
                <td className={cls("py-2 pr-3 text-right tabular-nums", s.missing_count ? "text-red-300" : "text-stone-600")}>{s.missing_count}</td>
                <td className={cls("py-2 pr-4 text-right tabular-nums", s.upcoming_count ? "text-amber-300" : "text-stone-600")}>{s.upcoming_count}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {more && (
        <div className="p-4 text-center">
          <button className="btn" onClick={loadMore}>
            Load more
          </button>
        </div>
      )}
      {watch && <WatchModal onClose={() => setWatch(false)} />}
    </div>
  );
}
