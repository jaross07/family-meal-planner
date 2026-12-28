import { ExternalLink } from "lucide-react";
import { api, type OwnedHere, type ReviewBook } from "../api";
import { useApp } from "../context";
import { fmtDate } from "../util";
import { Cover, EditionBadge } from "./book";
import { Drawer, Empty, ErrorBox, Loading, useAction, useLoad } from "./ui";

const DECISIONS = [
  { id: "owned", label: "Same book, we own it", effect: "counts as owned", done: "Marked as owned" },
  { id: "wanted", label: "Different book, we need it", effect: "goes on Missing", done: "Added to Missing" },
  { id: "ignore", label: "Don't want it", effect: "is hidden", done: "Hidden" },
] as const;

/** Why the tracker couldn't decide, in terms of the two books shown. */
function reason(b: ReviewBook): string {
  const at = b.sequence ? `#${b.sequence}` : "this spot";
  if (b.owned_here.length === 0) return "It looked like a book in the library, but nothing is at that number now.";
  if (b.is_omnibus && !b.owned_here.some((o) => o.is_omnibus)) return `This looks like a box set, and the library has a single book at ${at}.`;
  if (!b.is_omnibus && b.owned_here.every((o) => o.is_omnibus)) return `This is a single book, and the library has a box set at ${at}.`;
  return `The library already has a book at ${at}, but the titles are different.`;
}

/** One side of the comparison: the unsure listing, or an owned book at the same number. */
function Side({ label, book, date }: { label: string; book: OwnedHere; date?: string | null }) {
  return (
    <div className="flex min-w-0 flex-1 gap-3">
      <Cover book={book} size="sm" />
      <div className="min-w-0">
        <div className="text-xs text-stone-500">{label}</div>
        <div className="break-words text-sm text-stone-100">{book.title}</div>
        <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-stone-400">
          {book.narrators && <span>{book.narrators}</span>}
          {date && <span>{fmtDate(date)}</span>}
          {book.is_omnibus ? <span className="badge bg-stone-800 text-stone-300">Box set</span> : null}
          <EditionBadge book={book as { edition_type: "standard" | "dramatized" }} />
          {book.asin && (
            <a
              className="inline-flex items-center gap-1 underline"
              href={`https://www.audible.com/pd/${encodeURIComponent(book.asin)}`}
              target="_blank"
              rel="noreferrer"
            >
              Audible <ExternalLink className="h-3 w-3" />
            </a>
          )}
        </div>
      </div>
    </div>
  );
}

/** Every book whose match was unsure, next to what the library already has at that number. */
export function ReviewDrawer({ onClose }: { onClose: () => void }) {
  const app = useApp();
  const { busy, run } = useAction();
  const { data, error, loading, reload, setData } = useLoad(() => api.get<ReviewBook[]>("/api/books/needs-review"), [app.version]);

  async function decide(book: ReviewBook, decision: (typeof DECISIONS)[number]) {
    if (await run(book.id, () => api.post(`/api/books/${book.id}/review`, { decision: decision.id }), decision.done)) {
      setData((cur) => cur && cur.filter((b) => b.id !== book.id));
      app.changed();
    } else {
      reload(); // a sync or someone else may have settled it already
    }
  }

  return (
    <Drawer wide title="Do we already own these?" subtitle="They stay off Missing until you decide." onClose={onClose}>
      {loading && !data && <Loading what="books" />}
      {error && <ErrorBox error={error} retry={reload} />}
      {data && data.length > 0 && (
        <div className="space-y-2 border-b border-stone-800 px-5 py-4 text-sm text-stone-300">
          <p>
            The tracker found each book below online, at a number in a series where the library already has something under a
            different title. Is it the same book, or another one?
          </p>
          <ul className="space-y-1 text-stone-400">
            {DECISIONS.map((d) => (
              <li key={d.id}>
                <span className="text-stone-200">{d.label}:</span> it {d.effect}.
              </li>
            ))}
          </ul>
        </div>
      )}
      {data?.length === 0 && <Empty>Nothing left to review.</Empty>}
      <ul className="divide-y divide-stone-800">
        {data?.map((b) => (
          <li key={b.id} className="space-y-3 px-5 py-4">
            <button
              className="text-left text-xs text-stone-400 underline"
              onClick={() => (b.series_id ? app.openSeries(b.series_id) : app.openAuthor(b.author_id))}
            >
              {b.author_name}
              {b.series_title && `, ${b.series_title}`}
              {b.sequence && ` #${b.sequence}`}
            </button>
            <p className="text-sm text-stone-300">{reason(b)}</p>
            <div className="flex flex-col gap-3 sm:flex-row">
              <Side label="Found online" book={b} date={b.release_date} />
              <div className="flex min-w-0 flex-1 flex-col gap-3">
                {b.owned_here.map((o) => (
                  <Side key={o.id} label="In the library" book={o} />
                ))}
                {b.owned_here.length === 0 && <div className="text-sm text-stone-500">Nothing in the library at this number now.</div>}
              </div>
            </div>
            <div className="flex flex-wrap gap-2">
              {DECISIONS.map((d) => (
                <button key={d.id} className="btn btn-sm" disabled={busy !== null} onClick={() => decide(b, d)}>
                  {d.label}
                </button>
              ))}
            </div>
          </li>
        ))}
      </ul>
    </Drawer>
  );
}
