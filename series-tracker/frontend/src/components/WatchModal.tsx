import { Eye, Link2, Search, UserPlus } from "lucide-react";
import { useState, type FormEvent } from "react";
import { api, type UpstreamHit, type WatchLinkConfirm, type WatchLinkResult } from "../api";
import { useApp } from "../context";
import { fmtDate } from "../util";
import { Empty, ErrorBox, Field, Modal, Spinner, Toggle, errorText, useAction, useToast } from "./ui";

/** Watchlist: search Audible, then watch a series it shows, or follow an author for new books and series. */
export function WatchModal({ onClose, onAdded }: { onClose: () => void; onAdded: () => void }) {
  const app = useApp();
  const [q, setQ] = useState("");
  const [author, setAuthor] = useState("");
  const [hits, setHits] = useState<UpstreamHit[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [searching, setSearching] = useState(false);
  const [newSeries, setNewSeries] = useState(true);
  const { busy, run } = useAction();
  const toast = useToast();
  const [link, setLink] = useState("");
  const [linkError, setLinkError] = useState<string | null>(null);
  const [adding, setAdding] = useState(false);
  const [confirm, setConfirm] = useState<WatchLinkConfirm | null>(null);

  async function addLink(e: FormEvent | null, value = link.trim()) {
    e?.preventDefault();
    if (!value) return;
    setAdding(true);
    setLinkError(null);
    setConfirm(null);
    try {
      const r = await api.post<WatchLinkResult | WatchLinkConfirm>("/api/watchlist/link", { link: value });
      if (r.kind === "confirm") {
        setConfirm(r);
        return;
      }
      onAdded();
      app.changed();
      if (r.owned) toast(`You already own ${r.title}.`);
      else if (r.kind === "series") toast(`Found ${r.title}. Tracking ${r.series_title}${r.audible_series ? ` (Audible calls it ${r.audible_series})` : ""}; its books are being filled in now.`);
      else toast(`Watching ${r.title}. It isn't in a series, so it's tracked on its own.`);
      if (r.kind === "series" && r.series_id) app.openSeries(r.series_id);
      else if (r.author_id) app.openAuthor(r.author_id);
      onClose();
    } catch (err) {
      setLinkError(errorText(err));
    } finally {
      setAdding(false);
    }
  }

  async function search(e?: FormEvent) {
    e?.preventDefault();
    if (q.trim().length < 2) return;
    setSearching(true);
    setError(null);
    try {
      setHits(await api.get<UpstreamHit[]>("/api/upstream/search", { q: q.trim(), author: author.trim() || undefined }));
    } catch (err) {
      setError(errorText(err));
    } finally {
      setSearching(false);
    }
  }

  async function watchSeries(name: string, authorName: string, asin: string | null) {
    let id = "";
    const ok = await run(`s:${name}`, async () => {
      const r = await api.post<{ series_id: string }>("/api/watchlist/series", {
        title: name,
        author: authorName,
        audible_series_asin: asin && /^[A-Z0-9]{10}$/.test(asin) ? asin : null,
      });
      id = r.series_id;
    }, `Watching ${name}. Its books appear after the next catalog sync.`);
    if (ok) {
      onAdded();
      app.changed();
      app.openSeries(id);
      onClose();
    }
  }

  async function watchAuthor(name: string) {
    const ok = await run(`a:${name}`, () => api.post("/api/watchlist/author", { name, watch_new_series: newSeries, as_typed: true }),
      newSeries ? `Following ${name}` : `Added ${name}`);
    if (ok) {
      onAdded();
      app.changed();
    }
  }

  // One row per series the results mention, plus the authors behind them.
  const seriesSeen = new Map<string, { name: string; author: string; asin: string | null; example: string }>();
  const authors = new Set<string>();
  for (const h of hits ?? []) {
    const a = h.authors[0] ?? "";
    if (a) authors.add(a);
    for (const s of h.series) {
      const key = `${s.asin ?? s.name}|${a}`;
      if (!seriesSeen.has(key)) seriesSeen.set(key, { name: s.name, author: a, asin: s.asin, example: h.title });
    }
  }

  return (
    <Modal title="Track a book, series or author" onClose={onClose}>
      <form className="mb-4 space-y-2 border-b border-stone-800 pb-4" onSubmit={addLink}>
        <Field label="Paste a link" hint="An Audible, Amazon, Hardcover or Goodreads book page, or an Audible ID. A book in a series tracks the whole series; otherwise the book is tracked on its own.">
          <div className="flex gap-2">
            <input className="input flex-1" value={link} onChange={(e) => setLink(e.target.value)} maxLength={2000}
              placeholder="https://www.audible.com/pd/..." autoFocus aria-label="Book link" />
            <button className="btn btn-primary" disabled={adding || !link.trim()}>
              {adding ? <Spinner /> : <Link2 className="h-4 w-4" />} Track
            </button>
          </div>
        </Field>
        {linkError && <ErrorBox error={linkError} />}
        {confirm && (
          <div className="flex items-center gap-2 rounded-md border border-stone-700 bg-stone-900 px-3 py-2 text-sm">
            <span className="min-w-0 flex-1">
              Is this the book? <b>{confirm.title}</b> by {confirm.authors.join(", ") || "unknown author"}
              {confirm.series_title && <> ({confirm.series_title})</>}
            </span>
            <button type="button" className="btn btn-sm btn-primary" disabled={adding} onClick={() => addLink(null, confirm.asin)}>
              Track it
            </button>
            <button type="button" className="btn btn-sm" onClick={() => setConfirm(null)}>No</button>
          </div>
        )}
      </form>
      <form className="mb-4 space-y-3" onSubmit={search}>
        <Field label="Search Audible">
          <div className="flex gap-2">
            <input className="input flex-1" value={q} onChange={(e) => setQ(e.target.value)} placeholder="Title or series" />
            <button className="btn btn-primary" disabled={searching || q.trim().length < 2}>
              {searching ? <Spinner /> : <Search className="h-4 w-4" />} Search
            </button>
          </div>
        </Field>
        <input className="input w-full" value={author} onChange={(e) => setAuthor(e.target.value)} placeholder="Author (optional)" />
      </form>
      {error && <ErrorBox error={error} />}
      {hits && hits.length === 0 && <Empty>Audible found nothing for that search.</Empty>}
      {hits && hits.length > 0 && (
        <div className="space-y-4">
          {seriesSeen.size > 0 && (
            <div>
              <div className="mb-1 text-xs font-medium uppercase tracking-wide text-stone-400">Series</div>
              <ul className="divide-y divide-stone-800 rounded-md border border-stone-800">
                {[...seriesSeen.values()].map((s) => (
                  <li key={`${s.asin}|${s.name}|${s.author}`} className="flex items-center gap-2 px-3 py-2">
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm">{s.name}</div>
                      <div className="truncate text-xs text-stone-500">
                        {s.author} · e.g. {s.example}
                      </div>
                    </div>
                    <button className="btn btn-sm" disabled={busy !== null || !s.author} onClick={() => watchSeries(s.name, s.author, s.asin)}>
                      {busy === `s:${s.name}` ? <Spinner className="h-3.5 w-3.5" /> : <Eye className="h-3.5 w-3.5" />} Watch
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}
          {authors.size > 0 && (
            <div>
              <div className="mb-1 flex items-center justify-between">
                <span className="text-xs font-medium uppercase tracking-wide text-stone-400">Authors</span>
                <Toggle checked={newSeries} onChange={setNewSeries} label={<span className="text-xs">Follow (new books and series)</span>} />
              </div>
              <ul className="divide-y divide-stone-800 rounded-md border border-stone-800">
                {[...authors].map((a) => (
                  <li key={a} className="flex items-center gap-2 px-3 py-2">
                    <span className="flex-1 truncate text-sm">{a}</span>
                    <button className="btn btn-sm" disabled={busy !== null} onClick={() => watchAuthor(a)}>
                      {busy === `a:${a}` ? <Spinner className="h-3.5 w-3.5" /> : <UserPlus className="h-3.5 w-3.5" />} Watch author
                    </button>
                  </li>
                ))}
              </ul>
            </div>
          )}
          <div>
            <div className="mb-1 text-xs font-medium uppercase tracking-wide text-stone-400">Books found</div>
            <ul className="space-y-1 text-xs text-stone-400">
              {hits.slice(0, 10).map((h) => (
                <li key={h.asin} className="truncate">
                  {h.owned && <span className="badge mr-1 bg-emerald-900/70 text-emerald-200">Owned</span>}
                  {h.title} · {h.authors.join(", ")} · {fmtDate(h.release_date)}
                </li>
              ))}
            </ul>
          </div>
        </div>
      )}
    </Modal>
  );
}
