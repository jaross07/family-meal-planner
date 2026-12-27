import { BellOff, BellRing, ChevronDown, ChevronRight, ExternalLink, Eye, EyeOff } from "lucide-react";
import { useMemo, useState } from "react";
import { api, type AuthorDetail, type AuthorSeries, type Book, type RemovalTargets, type TrackingMode } from "../api";
import { useApp } from "../context";
import { MODE_LABEL } from "../views/SeriesList";
import { OWNED, cls, fmtDate, seqLabel } from "../util";
import { CopyButton, EditionBadge, StateBadge } from "./book";
import { NoLongerWantedButton } from "./Removal";
import { Drawer, Empty, ErrorBox, Loading, Spinner, useAction, useLoad } from "./ui";

/** Author page: every series by the author with its tracking switch, and every book, series or not. */
export function AuthorDrawer({ authorId, onClose }: { authorId: string; onClose: () => void }) {
  const app = useApp();
  const { data, error, loading, reload } = useLoad(() => api.get<AuthorDetail>(`/api/authors/${authorId}`), [authorId, app.version]);
  const removals = useLoad(() => api.get<RemovalTargets>("/api/removals/targets"), [authorId, app.version]);
  const { busy, run } = useAction();
  const [open, setOpen] = useState<Set<string>>(new Set());

  const bySeries = useMemo(() => {
    const map = new Map<string | null, Book[]>();
    for (const b of data?.books ?? []) {
      const key = b.series_id;
      map.set(key, [...(map.get(key) ?? []), b]);
    }
    return map;
  }, [data]);

  if (!data) {
    return (
      <Drawer wide onClose={onClose} title="Author">
        {loading && <Loading />}
        {error && <ErrorBox error={error} retry={reload} />}
      </Drawer>
    );
  }

  const following = !!data.watch_new_series;
  const standalone = bySeries.get(null) ?? [];
  const allOpen = data.series.length > 0 && data.series.every((s) => open.has(s.id));

  async function toggleFollow() {
    const ok = await run("follow", () => api.put("/api/authors/bulk", { ids: [data!.id], changes: { watch_new_series: !following } }),
      following ? `Stopped following ${data!.name}` : `Following ${data!.name}`);
    if (ok) app.changed();
  }

  async function setMode(s: AuthorSeries, mode: TrackingMode) {
    if (s.tracking_mode === mode) return;
    const ok = await run(s.id, () => api.put("/api/series/bulk", { ids: [s.id], changes: { tracking_mode: mode } }),
      `${s.title}: ${MODE_LABEL[mode].toLowerCase()}`);
    if (ok) app.changed(); // reloads this page too: missing and upcoming counts depend on the mode
  }

  async function watchBook(b: Book) {
    const ok = await run(b.id, () => api.put(`/api/books/${b.id}/watch`, { watched: !b.watched }),
      b.watched ? `Stopped watching ${b.title}` : `Watching ${b.title}`);
    if (ok) app.changed();
  }

  function toggle(id: string) {
    setOpen((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  }

  return (
    <Drawer
      wide
      onClose={onClose}
      title={data.name}
      subtitle={
        <span className="flex flex-wrap items-center gap-2">
          {data.series.length} series · {data.books.filter((b) => b.ownership_status === "owned" || b.ownership_status === "owned_via_omnibus").length} owned
          <button
            className={cls("badge", following ? "bg-amber-900/60 text-amber-200" : "bg-stone-800 text-stone-300 hover:bg-stone-700")}
            disabled={busy !== null}
            onClick={toggleFollow}
            title={following ? "New books and series by this author are picked up automatically. Click to stop." : "Pick up new books and series by this author automatically"}
          >
            {busy === "follow" ? <Spinner className="h-3 w-3" /> : following ? <BellRing className="h-3 w-3" /> : <BellOff className="h-3 w-3" />}
            {following ? "Following author" : "Follow author"}
          </button>
        </span>
      }
    >
      <div className="flex items-center justify-between border-b border-stone-800 px-5 py-2 text-xs text-stone-500">
        <span>Switch a series to Ignored to stop tracking it. Future only tracks books released after it was added.</span>
        {data.series.length > 0 && (
          <button className="btn btn-ghost btn-sm shrink-0" onClick={() => setOpen(allOpen ? new Set() : new Set(data.series.map((s) => s.id)))}>
            {allOpen ? "Collapse all" : "Expand all"}
          </button>
        )}
      </div>

      {data.series.length === 0 && standalone.length === 0 && <Empty>No books by this author yet.</Empty>}

      <ul className="divide-y divide-stone-800/70">
        {data.series.map((s) => {
          const books = bySeries.get(s.id) ?? [];
          const expanded = open.has(s.id);
          const ignored = s.tracking_mode === "ignored";
          return (
            <li key={s.id}>
              <div className="flex flex-wrap items-center gap-2 px-5 py-2.5">
                <button className="flex min-w-0 flex-1 items-center gap-2 text-left" onClick={() => toggle(s.id)} aria-expanded={expanded}>
                  {expanded ? <ChevronDown className="h-4 w-4 shrink-0 text-stone-500" /> : <ChevronRight className="h-4 w-4 shrink-0 text-stone-500" />}
                  <span className="min-w-0">
                    <span className={cls("block truncate text-sm font-medium", ignored && "text-stone-500")}>{s.title}</span>
                    <span className="block text-xs text-stone-500">
                      {s.owned_count} owned
                      {s.missing_count > 0 && <> · <span className="text-red-300">{s.missing_count} missing</span></>}
                      {s.upcoming_count > 0 && <> · <span className="text-amber-300">{s.upcoming_count} upcoming</span></>}
                      {!s.last_synced_at && " · not checked against Audible yet"}
                    </span>
                  </span>
                </button>
                <div className="flex shrink-0 items-center gap-1" role="group" aria-label={`Tracking for ${s.title}`}>
                  {(Object.keys(MODE_LABEL) as TrackingMode[]).map((mode) => (
                    <button
                      key={mode}
                      className={cls("btn btn-sm", s.tracking_mode === mode && (mode === "ignored" ? "border-stone-500 bg-stone-800" : "btn-primary"))}
                      disabled={busy !== null}
                      aria-pressed={s.tracking_mode === mode}
                      onClick={() => setMode(s, mode)}
                    >
                      {MODE_LABEL[mode]}
                    </button>
                  ))}
                  <button className="btn btn-ghost btn-sm" title="Open series" aria-label={`Open ${s.title}`} onClick={() => app.openSeries(s.id)}>
                    <ExternalLink className="h-3.5 w-3.5" />
                  </button>
                </div>
              </div>
              {expanded && <BookRows books={books} removals={removals.data} onRemovalChange={removals.reload} />}
            </li>
          );
        })}
        {standalone.length > 0 && (
          <li>
            <div className="px-5 pb-1 pt-3 text-sm font-medium">Not in a series</div>
            <p className="px-5 pb-1 text-xs text-stone-500">
              Standalones, and announced books Audible hasn't put in a series yet.{" "}
              {following ? "Unowned ones are tracked while you follow the author." : "Watch one to track it without following the author."}
            </p>
            <BookRows books={standalone} removals={removals.data} onRemovalChange={removals.reload} onWatch={following ? undefined : watchBook} busy={busy} />
          </li>
        )}
      </ul>
    </Drawer>
  );
}

function BookRows({ books, removals, onRemovalChange, onWatch, busy }: {
  books: Book[];
  removals: RemovalTargets | null;
  onRemovalChange: () => void;
  onWatch?: (b: Book) => void;
  busy?: string | null;
}) {
  if (books.length === 0) return <p className="px-11 pb-3 text-xs text-stone-500">No books stored yet. The nightly sync fills them in.</p>;
  return (
    <ul className="pb-2">
      {books.map((b) => (
        <li key={b.id} className="flex items-center gap-3 py-1.5 pl-11 pr-5">
          <span className="w-8 shrink-0 text-right text-xs text-stone-500">{b.sequence ? seqLabel(b.sequence) : ""}</span>
          <span className="min-w-0 flex-1">
            <span className="flex items-center gap-1.5">
              <span className="truncate text-sm">{b.title}</span>
              <EditionBadge book={b} />
            </span>
            {b.narrators && <span className="block truncate text-xs text-stone-500">{b.narrators}</span>}
          </span>
          <StateBadge book={b} />
          {onWatch && b.ownership_status === "missing" && (
            <button className="btn btn-ghost btn-sm" disabled={!!busy} onClick={() => onWatch(b)}
              title={b.watched ? "Stop tracking this book" : "Track this book"} aria-pressed={!!b.watched}>
              {busy === b.id ? <Spinner className="h-3.5 w-3.5" /> : b.watched ? <Eye className="h-3.5 w-3.5 text-amber-400" /> : <EyeOff className="h-3.5 w-3.5" />}
            </button>
          )}
          {removals && !(b.series_id && removals.series[b.series_id]) && ((b.on_server && OWNED.has(b.ownership_status)) || removals.books[b.id]) ? (
            <NoLongerWantedButton compact kind="book" id={b.id} title={b.title} target={removals.books[b.id]} onChange={onRemovalChange} />
          ) : null}
          <span className="w-24 shrink-0 text-right text-xs text-stone-400">{fmtDate(b.release_date)}</span>
          <CopyButton book={b} />
        </li>
      ))}
    </ul>
  );
}
