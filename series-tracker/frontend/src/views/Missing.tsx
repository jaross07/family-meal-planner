import { EyeOff, Hourglass, RefreshCw, Search } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { api, getAll, type Book } from "../api";
import { Cover, CopyButton, DealBadges, EditionBadge, SlipBadge } from "../components/book";
import { MamBadge, UsenetBadge, type UsenetChange } from "../components/Usenet";
import { Empty, ErrorBox, Loading, Spinner, Toggle, errorText, useLoad, useToast } from "../components/ui";
import { useApp } from "../context";
import { cls, fmtDate, relativeAge, seqLabel } from "../util";

const PAGE = 150;

type Group = { key: string; author: string; series: string; seriesId: string | null; books: Book[] };

function groupBooks(books: Book[]): Group[] {
  const groups: Group[] = [];
  let last: Group | null = null;
  for (const b of books) {
    const key = `${b.author_id}|${b.series_id ?? ""}`;
    if (!last || last.key !== key) {
      last = { key, author: b.author_name ?? "", series: b.series_title ?? "", seriesId: b.series_id, books: [] };
      groups.push(last);
    }
    last.books.push(b);
  }
  return groups;
}

export function MissingView() {
  const app = useApp();
  const toast = useToast();
  const [dealsOnly, setDealsOnly] = useState(false);
  const [usenetOnly, setUsenetOnly] = useState(false);
  const [mamOnly, setMamOnly] = useState(false);
  const [filter, setFilter] = useState("");
  const [shown, setShown] = useState(PAGE);
  const [selected, setSelected] = useState<Set<string>>(new Set());
  const [busy, setBusy] = useState<string | null>(null);
  const { data, error, loading, reload, setData } = useLoad(
    () => getAll<Book>("/api/books/missing", { deals_only: dealsOnly || undefined, usenet_only: usenetOnly || undefined, mam_only: mamOnly || undefined }),
    [dealsOnly, usenetOnly, mamOnly, app.version],
  );

  // A selected book can leave the list through a panel; the bulk buttons must not act on it then.
  useEffect(() => {
    if (!data) return;
    const ids = new Set(data.map((b) => b.id));
    setSelected((s) => ([...s].every((id) => ids.has(id)) ? s : new Set([...s].filter((id) => ids.has(id)))));
  }, [data]);

  // Plus and sale data come from Audible price checks, which are shelved for now; until any
  // wanted book has a deal, the filter would always be empty, so it stays hidden.
  const deals = useLoad(() => api.get<Book[]>("/api/books/deals", { limit: 1 }), []);
  const hasDeals = (deals.data?.length ?? 0) > 0;

  const visible = useMemo(() => {
    const q = filter.trim().toLowerCase();
    if (!data) return [];
    if (!q) return data;
    return data.filter((b) =>
      [b.title, b.author_name, b.series_title, b.narrators].some((v) => v && v.toLowerCase().includes(q)),
    );
  }, [data, filter]);
  const groups = useMemo(() => groupBooks(visible.slice(0, shown)), [visible, shown]);

  const drop = (ids: string[]) => {
    const gone = new Set(ids);
    setData((d) => (d ? d.filter((b) => !gone.has(b.id)) : d));
    setSelected((s) => new Set([...s].filter((id) => !gone.has(id))));
    app.changed();
  };

  const onUsenet = (c: UsenetChange) => {
    if (c.sent) {
      drop([c.bookId]);
      return;
    }
    setData((d) =>
      d
        ? d
            .map((b) => (b.id === c.bookId ? { ...b, usenet_matches: c.matches ?? b.usenet_matches, usenet_checked_at: c.checkedAt ?? b.usenet_checked_at, mam_matches: c.mamMatches ?? b.mam_matches, mam_checked_at: c.mamCheckedAt ?? b.mam_checked_at } : b))
            .filter((b) => (!usenetOnly || b.usenet_matches) && (!mamOnly || b.mam_matches))
        : d,
    );
  };

  async function act(kind: "acquire" | "ignore", ids: string[]) {
    const done: string[] = [];
    const failed: string[] = [];
    setBusy(ids.length === 1 ? `${kind}:${ids[0]}` : kind);
    for (const id of ids) {
      try {
        if (kind === "acquire") await api.post(`/api/books/${id}/pending-ingest`);
        else await api.post(`/api/books/${id}/ignore`, { ignored: true });
        done.push(id);
      } catch (e) {
        failed.push(errorText(e));
        if (failed.length === 1 && ids.length > 1 && /sign|configured/i.test(failed[0])) break;
      }
    }
    setBusy(null);
    drop(done);
    const verb = kind === "acquire" ? "Marked acquiring for 24 hours" : "Ignored";
    if (done.length) toast(ids.length === 1 ? verb : `${verb}: ${done.length} book${done.length === 1 ? "" : "s"}`);
    if (failed.length) toast(failed[0] + (failed.length > 1 ? ` (+${failed.length - 1} more)` : ""), "error");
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
          <input
            className="input w-64 pl-8"
            placeholder="Filter by title, author, series…"
            value={filter}
            onChange={(e) => {
              setFilter(e.target.value);
              setShown(PAGE);
            }}
          />
        </div>
        {(hasDeals || dealsOnly) && (
          <Toggle
            checked={dealsOnly}
            onChange={(v) => { setDealsOnly(v); setSelected(new Set()); }}
            label={<span title="Only books included with Audible Plus or on sale">Deals only</span>}
          />
        )}
        {app.usenet && (
          <Toggle
            checked={usenetOnly}
            onChange={(v) => { setUsenetOnly(v); setSelected(new Set()); }}
            label={
              <span title={`The nightly sweep checks up to ${app.usenet.sweep_per_night} books a night. ${app.usenet.checked} of ${app.usenet.wanted} released missing books checked so far; ${app.usenet.found} found.`}>
                On Usenet only
              </span>
            }
          />
        )}
        {app.mam && (
          <Toggle
            checked={mamOnly}
            onChange={(v) => { setMamOnly(v); setSelected(new Set()); }}
            label={
              <span title={`Every missing book is searched about once in ${app.mam.pass_days} days, and new uploads are matched daily. ${app.mam.checked} of ${app.mam.wanted} released missing books checked so far; ${app.mam.found} found.${app.mam.paused ? ` Paused: ${app.mam.paused}` : ""}`}>
                On MyAnonamouse only
              </span>
            }
          />
        )}
        <span className="text-sm text-stone-500">
          {data ? `${visible.length} book${visible.length === 1 ? "" : "s"}` : ""}
        </span>
        <button className="btn btn-ghost btn-sm ml-auto" onClick={reload} title="Reload">
          <RefreshCw className="h-4 w-4" />
        </button>
      </div>

      {app.mam?.off && (
        <div className="flex flex-wrap items-center gap-2 border-b border-red-900/60 bg-red-950/90 px-4 py-2 text-sm text-red-100">
          <span className="min-w-0 flex-1">
            MyAnonamouse search turned itself off {relativeAge(app.mam.off.since)}: {app.mam.off.reason}.
          </span>
          <button className="btn btn-sm" onClick={app.openJobs}>
            Review the errors
          </button>
        </div>
      )}

      {selected.size > 0 && (
        <div className="flex items-center gap-2 border-b border-amber-900/60 bg-amber-950/90 px-4 py-2 text-sm">
          <span className="text-amber-100">{selected.size} selected</span>
          <button className="btn btn-sm" disabled={!!busy} onClick={() => act("acquire", [...selected])}>
            {busy === "acquire" ? <Spinner className="h-3.5 w-3.5" /> : <Hourglass className="h-3.5 w-3.5" />} Mark acquiring
          </button>
          <button className="btn btn-sm" disabled={!!busy} onClick={() => act("ignore", [...selected])}>
            {busy === "ignore" ? <Spinner className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />} Ignore
          </button>
          <button className="btn btn-ghost btn-sm" onClick={() => setSelected(new Set(visible.map((b) => b.id)))}>
            Select all {visible.length}
          </button>
          <button className="btn btn-ghost btn-sm" onClick={() => setSelected(new Set())}>
            Clear
          </button>
        </div>
      )}

      </div>

      {loading && !data && <Loading what="missing books" />}
      {error && <ErrorBox error={error} retry={reload} />}
      {data && visible.length === 0 && (
        <Empty>
          {dealsOnly
            ? "No wanted books are in Plus or on sale right now."
            : usenetOnly
              ? "No missing book has been found on Usenet yet. The nightly sweep keeps checking."
              : mamOnly
                ? "No missing book has been found on MyAnonamouse yet. The slow search keeps checking."
                : "Nothing missing. Every tracked series is complete."}
        </Empty>
      )}

      <div className="divide-y divide-stone-800/70">
        {groups.map((g) => (
          <div key={g.key} className="px-4 py-3">
            <div className="mb-2 flex items-baseline gap-2">
              <button
                className="truncate text-left font-medium text-stone-100 hover:text-amber-400"
                onClick={() => (g.seriesId ? app.openSeries(g.seriesId) : app.openAuthor(g.books[0].author_id))}
              >
                {g.series || "Not in a series"}
              </button>
              <button className="truncate text-sm text-stone-500 hover:text-stone-300 hover:underline" onClick={() => app.openAuthor(g.books[0].author_id)}>
                {g.author}
              </button>
            </div>
            <ul className="space-y-1.5">
              {g.books.map((b) => (
                <li
                  key={b.id}
                  className={cls(
                    "flex items-center gap-3 rounded-md px-2 py-1.5",
                    selected.has(b.id) ? "bg-amber-950/40" : "hover:bg-stone-900",
                  )}
                >
                  <input
                    type="checkbox"
                    className="h-4 w-4 shrink-0 accent-amber-500"
                    checked={selected.has(b.id)}
                    onChange={() => toggle(b.id)}
                    aria-label={`Select ${b.title}`}
                  />
                  <Cover book={b} size="sm" />
                  <div className="min-w-0 flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
                      <span className="text-xs tabular-nums text-stone-500">{seqLabel(b.sequence)}</span>
                      <span className="truncate text-sm text-stone-100">{b.title}</span>
                      <EditionBadge book={b} />
                      <DealBadges book={b} />
                      <SlipBadge book={b} onOpen={() => app.openDateHistory(b.id)} />
                      <UsenetBadge book={b} onChange={onUsenet} />
                      <MamBadge book={b} onChange={onUsenet} />
                    </div>
                    <div className="truncate text-xs text-stone-500">
                      {fmtDate(b.release_date)}
                      {b.narrators && <> · {b.narrators}</>}
                      {b.all_series && b.all_series.includes(" | ") && <> · also in {b.all_series.split(" | ").filter((s) => s !== b.series_title).join(", ")}</>}
                    </div>
                  </div>
                  <div className="flex shrink-0 items-center gap-1.5">
                    <CopyButton book={b} />
                    <button
                      className="btn btn-sm"
                      disabled={!!busy}
                      onClick={() => act("acquire", [b.id])}
                      title="Hide from Missing for 24 hours while the download reaches Audiobookshelf"
                    >
                      {busy === `acquire:${b.id}` ? <Spinner className="h-3.5 w-3.5" /> : <Hourglass className="h-3.5 w-3.5" />}
                      <span className="hidden sm:inline">Acquiring</span>
                    </button>
                    <button className="btn btn-sm" disabled={!!busy} onClick={() => act("ignore", [b.id])} title="Don't want this book">
                      {busy === `ignore:${b.id}` ? <Spinner className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />}
                      <span className="hidden sm:inline">Ignore</span>
                    </button>
                  </div>
                </li>
              ))}
            </ul>
          </div>
        ))}
      </div>
      {visible.length > shown && (
        <div className="p-4 text-center">
          <button className="btn" onClick={() => setShown((n) => n + PAGE)}>
            Show more ({visible.length - shown} left)
          </button>
        </div>
      )}
    </div>
  );
}
