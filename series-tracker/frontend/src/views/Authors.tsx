import { BellOff, BellRing, Link2, PenLine, Plus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { api, type Book, type FollowConfirm, type FollowResult, type FollowedAuthor } from "../api";
import { Cover, CopyButton, EditionBadge } from "../components/book";
import { Empty, ErrorBox, Loading, Spinner, useAction, useLoad, useToast } from "../components/ui";
import { WatchModal } from "../components/WatchModal";
import { useApp } from "../context";
import { fmtDate, seqLabel } from "../util";

/** Followed authors: discovery adds their new series and lists their books that are in no series yet. */
export function AuthorsView() {
  const app = useApp();
  const list = useLoad(() => api.get<FollowedAuthor[]>("/api/authors/followed"), []);
  const releases = useLoad(() => api.get<Book[]>("/api/authors/releases", { limit: 100 }), []);
  const [name, setName] = useState("");
  const [byLink, setByLink] = useState(false);
  const { busy, run } = useAction();
  const toast = useToast();

  const [confirm, setConfirm] = useState<FollowConfirm | null>(null);

  async function follow(n: string, asTyped = false) {
    if (!n) return;
    setConfirm(null);
    let result: FollowResult | null = null;
    const ok = await run("add", async () => {
      result = await api.post<FollowResult>("/api/watchlist/author", { name: n, watch_new_series: true, as_typed: asTyped });
    });
    const r = result as FollowResult | null;
    if (!ok || !r) return;
    if (r.kind === "confirm") {
      setConfirm(r);
    } else {
      toast(`Following ${r.name}. New books show up after the next nightly check.`);
      setName("");
      list.reload();
      app.changed();
    }
  }

  async function unfollow(a: FollowedAuthor) {
    const ok = await run(a.id, () => api.put("/api/authors/bulk", { ids: [a.id], changes: { watch_new_series: false } }),
      `Stopped following ${a.name}`);
    if (ok) {
      list.setData((d) => d?.filter((x) => x.id !== a.id) ?? d);
      releases.reload();
      app.changed();
    }
  }

  return (
    <div className="grid gap-4 p-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)]">
      <div className="card">
        <form className="flex items-center gap-2 border-b border-stone-800 p-3" onSubmit={(e: FormEvent) => { e.preventDefault(); follow(name.trim()); }}>
          <input className="input flex-1" placeholder="Follow an author by name" value={name} onChange={(e) => { setName(e.target.value); setConfirm(null); }}
            maxLength={200} aria-label="Author name" />
          <button className="btn btn-sm btn-primary" disabled={busy !== null || !name.trim()}>
            {busy === "add" ? <Spinner className="h-3.5 w-3.5" /> : <Plus className="h-3.5 w-3.5" />} Follow
          </button>
        </form>
        {confirm && (
          <div className="space-y-2 border-b border-stone-800 bg-stone-900/50 p-3 text-sm" role="status">
            <p>
              {confirm.checked ? <>Audible has no author called “{confirm.name}”.</> : <>Couldn't reach Audible to check the name “{confirm.name}”.</>}
              {confirm.suggestions.length > 0 && " Did you mean:"}
            </p>
            <div className="flex flex-wrap gap-2">
              {confirm.suggestions.map((s) => (
                <button key={s} className="btn btn-sm btn-primary" disabled={busy !== null} onClick={() => follow(s, true)}>
                  {s}
                </button>
              ))}
              <button className="btn btn-sm" disabled={busy !== null} onClick={() => follow(confirm.name, true)}>
                Follow “{confirm.name}” anyway
              </button>
              <button className="btn btn-ghost btn-sm" onClick={() => setConfirm(null)}>Cancel</button>
            </div>
          </div>
        )}
        <div className="flex justify-end border-b border-stone-800 px-3 py-2">
          <button className="btn btn-sm" onClick={() => setByLink(true)}>
            <Link2 className="h-3.5 w-3.5" /> Track a book by link
          </button>
        </div>
        <p className="border-b border-stone-800 px-3 py-2 text-xs text-stone-500">
          Every night the tracker checks Audible for each followed author. A new series is added to your series list, and a
          book that isn't in a series yet is listed here until Audible gives it one.
        </p>
        {list.loading && !list.data && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={list.reload} />}
        {list.data && list.data.length === 0 && <Empty>You aren't following any authors yet.</Empty>}
        <ul className="max-h-[65vh] divide-y divide-stone-800/70 overflow-y-auto">
          {list.data?.map((a) => (
            <li key={a.id} className="flex items-center gap-3 px-3 py-2">
              <PenLine className="h-4 w-4 shrink-0 text-stone-600" />
              <div className="min-w-0 flex-1">
                <button className="truncate text-left text-sm hover:underline" onClick={() => app.openAuthor(a.id)}>{a.name}</button>
                <div className="text-xs text-stone-500">
                  {a.empty ? <span className="text-amber-300">No books found yet. If this stays after a night, check the spelling.</span>
                    : <>{a.series_count} series · {a.owned_count} owned</>}
                </div>
              </div>
              <button className="btn btn-sm border-amber-700 text-amber-300" disabled={busy !== null} onClick={() => unfollow(a)}
                title="Stop adding this author's new books and series">
                {busy === a.id ? <Spinner className="h-3.5 w-3.5" /> : <BellOff className="h-3.5 w-3.5" />} Unfollow
              </button>
            </li>
          ))}
        </ul>
      </div>

      <div className="card">
        <h3 className="flex items-center gap-2 border-b border-stone-800 px-3 py-2.5 text-sm font-semibold">
          <BellRing className="h-4 w-4 text-amber-400" /> From Followed Authors
        </h3>
        {releases.loading && !releases.data && <Loading />}
        {releases.error && <ErrorBox error={releases.error} retry={releases.reload} />}
        {releases.data && releases.data.length === 0 && (
          <Empty>No unowned recent or upcoming books from followed authors.</Empty>
        )}
        <ul className="max-h-[70vh] divide-y divide-stone-800/70 overflow-y-auto">
          {releases.data?.map((b) => (
            <li key={b.id} className="flex items-center gap-3 px-3 py-2">
              <Cover book={b} size="sm" />
              <button className="min-w-0 flex-1 text-left" onClick={() => (b.series_id ? app.openSeries(b.series_id) : app.openAuthor(b.author_id))}>
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-sm">{b.title}</span>
                  <EditionBadge book={b} />
                </div>
                <div className="truncate text-xs text-stone-500">
                  {b.author_name} · {b.series_title ? <>{b.series_title} {seqLabel(b.sequence)}</> : "Not in a series yet"}
                  {b.narrators && <> · {b.narrators}</>}
                </div>
              </button>
              <span className="shrink-0 text-xs text-stone-400">{fmtDate(b.release_date)}</span>
              <CopyButton book={b} />
            </li>
          ))}
        </ul>
      </div>
      {byLink && <WatchModal onClose={() => setByLink(false)} onAdded={() => { list.reload(); releases.reload(); }} />}
    </div>
  );
}
