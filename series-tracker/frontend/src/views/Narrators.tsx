import { Mic, Search, Star } from "lucide-react";
import { useEffect, useState } from "react";
import { api, type Book, type Narrator } from "../api";
import { Cover, CopyButton, EditionBadge } from "../components/book";
import { Empty, ErrorBox, Loading, Spinner, useAction, useLoad } from "../components/ui";
import { useApp } from "../context";
import { cls, fmtDate, seqLabel } from "../util";

function useDebounced<T>(value: T, ms = 300): T {
  const [v, setV] = useState(value);
  useEffect(() => {
    const t = setTimeout(() => setV(value), ms);
    return () => clearTimeout(t);
  }, [value, ms]);
  return v;
}

export function NarratorsView({ initialQuery = "" }: { initialQuery?: string }) {
  const app = useApp();
  const [q, setQ] = useState(initialQuery);
  const [followedOnly, setFollowedOnly] = useState(false);
  const query = useDebounced(q.trim());
  const list = useLoad(
    () => api.get<Narrator[]>("/api/narrators", { q: query || undefined, followed: followedOnly || undefined, limit: 100 }),
    [query, followedOnly],
  );
  const releases = useLoad(() => api.get<Book[]>("/api/narrators/releases", { limit: 100 }), []);
  const { busy, run } = useAction();

  async function follow(n: Narrator) {
    const ok = await run(n.id, () => api.post(`/api/narrators/${n.id}/follow`, { followed: !n.followed }),
      n.followed ? `Stopped following ${n.name}` : `Following ${n.name}`);
    if (ok) {
      list.setData((d) => d?.map((x) => (x.id === n.id ? { ...x, followed: n.followed ? 0 : 1 } : x)) ?? d);
      releases.reload();
      app.changed();
    }
  }

  return (
    <div className="grid gap-4 p-4 lg:grid-cols-[minmax(0,1fr)_minmax(0,1.2fr)]">
      <div className="card">
        <div className="flex flex-wrap items-center gap-2 border-b border-stone-800 p-3">
          <div className="relative flex-1">
            <Search className="pointer-events-none absolute left-2 top-2 h-4 w-4 text-stone-500" />
            <input className="input w-full pl-8" placeholder="Search narrators" value={q} onChange={(e) => setQ(e.target.value)} />
          </div>
          <label className="flex items-center gap-2 text-sm">
            <input type="checkbox" className="h-4 w-4 accent-amber-500" checked={followedOnly} onChange={(e) => setFollowedOnly(e.target.checked)} />
            Followed
          </label>
        </div>
        {list.loading && !list.data && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={list.reload} />}
        {list.data && list.data.length === 0 && <Empty>No narrators match.</Empty>}
        <ul className="max-h-[70vh] divide-y divide-stone-800/70 overflow-y-auto">
          {list.data?.map((n) => (
            <li key={n.id} className="flex items-center gap-3 px-3 py-2">
              <Mic className="h-4 w-4 shrink-0 text-stone-600" />
              <div className="min-w-0 flex-1">
                <div className="truncate text-sm">{n.name}</div>
                <div className="text-xs text-stone-500">
                  {n.owned_count} owned · {n.book_count} known
                </div>
              </div>
              <button
                className={cls("btn btn-sm", n.followed ? "border-amber-700 text-amber-300" : "")}
                disabled={busy !== null}
                onClick={() => follow(n)}
                aria-pressed={!!n.followed}
              >
                {busy === n.id ? <Spinner className="h-3.5 w-3.5" /> : <Star className={cls("h-3.5 w-3.5", n.followed ? "fill-amber-400" : "")} />}
                {n.followed ? "Following" : "Follow"}
              </button>
            </li>
          ))}
        </ul>
      </div>

      <div className="card">
        <h3 className="border-b border-stone-800 px-3 py-2.5 text-sm font-semibold">From Followed Narrators</h3>
        {releases.loading && !releases.data && <Loading />}
        {releases.error && <ErrorBox error={releases.error} retry={releases.reload} />}
        {releases.data && releases.data.length === 0 && (
          <Empty>No unowned recent or upcoming titles from followed narrators. The narrator scan runs weekly.</Empty>
        )}
        <ul className="max-h-[70vh] divide-y divide-stone-800/70 overflow-y-auto">
          {releases.data?.map((b) => (
            <li key={b.id} className="flex items-center gap-3 px-3 py-2">
              <Cover book={b} size="sm" />
              <button className="min-w-0 flex-1 text-left" onClick={() => b.series_id && app.openSeries(b.series_id)}>
                <div className="flex items-center gap-1.5">
                  <span className="truncate text-sm">{b.title}</span>
                  <EditionBadge book={b} />
                </div>
                <div className="truncate text-xs text-stone-500">
                  {b.author_name}
                  {b.series_title && <> · {b.series_title} {seqLabel(b.sequence)}</>} · {b.narrators}
                </div>
              </button>
              <span className="shrink-0 text-xs text-stone-400">{fmtDate(b.release_date)}</span>
              <CopyButton book={b} />
            </li>
          ))}
        </ul>
      </div>
    </div>
  );
}
