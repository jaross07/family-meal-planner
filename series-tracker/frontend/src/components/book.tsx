import { BookOpen, CalendarClock, Check, Copy, Hourglass, Sparkles, Tag, Theater } from "lucide-react";
import { useState } from "react";
import type { Book } from "../api";
import { bookState, cls, copyLabel, copyText, money, type BookState } from "../util";
import { useToast } from "./ui";

export function Cover({ book, size = "md" }: { book: Pick<Book, "id" | "has_cover" | "title">; size?: "sm" | "md" }) {
  const [failed, setFailed] = useState(false);
  const dims = size === "sm" ? "h-12 w-12" : "h-16 w-16";
  if (!book.has_cover || failed) {
    return (
      <div className={cls(dims, "flex shrink-0 items-center justify-center rounded bg-stone-800 text-stone-600")}>
        <BookOpen className="h-5 w-5" />
      </div>
    );
  }
  return (
    <img
      src={`/api/covers/${book.id}`}
      alt=""
      loading="lazy"
      onError={() => setFailed(true)}
      className={cls(dims, "shrink-0 rounded bg-stone-800 object-cover")}
    />
  );
}

const STATE_STYLE: Record<BookState, [string, string]> = {
  owned: ["Owned", "bg-emerald-900/70 text-emerald-200"],
  owned_omnibus: ["Owned (omnibus)", "bg-emerald-900/70 text-emerald-200"],
  owned_edition: ["Owned (other edition)", "bg-emerald-900/40 text-emerald-300"],
  acquiring: ["Acquiring", "bg-sky-900/70 text-sky-200"],
  ignored: ["Ignored", "bg-stone-800 text-stone-400"],
  review: ["Needs review", "bg-fuchsia-900/60 text-fuchsia-200"],
  missing: ["Missing", "bg-red-900/60 text-red-200"],
  upcoming: ["Upcoming", "bg-amber-900/60 text-amber-200"],
  tba: ["TBA", "bg-amber-950 text-amber-300"],
  not_wanted: ["Not tracked", "bg-stone-800 text-stone-500"],
};

export function StateBadge({ book }: { book: Book }) {
  const [label, style] = STATE_STYLE[bookState(book)];
  return <span className={cls("badge", style)}>{label}</span>;
}

export function DealBadges({ book }: { book: Book }) {
  return (
    <>
      {book.audible_plus ? (
        <span className="badge bg-indigo-900/70 text-indigo-200" title="Included with Audible Plus">
          <Sparkles className="h-3 w-3" /> Plus
        </span>
      ) : null}
      {book.price_sale !== null && book.price_sale !== undefined ? (
        <span className="badge bg-lime-900/70 text-lime-200" title={`List ${money(book.price_list, book.price_currency)}`}>
          <Tag className="h-3 w-3" /> Sale {money(book.price_sale, book.price_currency)}
        </span>
      ) : null}
    </>
  );
}

export function EditionBadge({ book }: { book: Pick<Book, "edition_type"> }) {
  if (book.edition_type !== "dramatized") return null;
  return (
    <span className="badge bg-purple-900/60 text-purple-200" title="Dramatized edition">
      <Theater className="h-3 w-3" /> Dramatized
    </span>
  );
}

export function SlipBadge({ book, onOpen }: { book: Pick<Book, "slip_count">; onOpen: () => void }) {
  if (!book.slip_count) return null;
  return (
    <button
      className="badge bg-orange-900/70 text-orange-200 hover:bg-orange-800"
      onClick={onOpen}
      title="Release date changed; open the date history"
    >
      <CalendarClock className="h-3 w-3" /> Slipped {book.slip_count}×
    </button>
  );
}

export function PendingBadge() {
  return (
    <span className="badge bg-sky-900/70 text-sky-200">
      <Hourglass className="h-3 w-3" /> Acquiring
    </span>
  );
}

export function CopyButton({ book }: { book: Pick<Book, "title" | "author_name"> }) {
  const toast = useToast();
  const [done, setDone] = useState(false);
  return (
    <button
      className="btn btn-sm"
      title="Copy “Author - Title”"
      onClick={async () => {
        if (await copyText(copyLabel(book))) {
          setDone(true);
          setTimeout(() => setDone(false), 1500);
        } else {
          toast("Couldn't copy to the clipboard", "error");
        }
      }}
    >
      {done ? <Check className="h-3.5 w-3.5 text-emerald-400" /> : <Copy className="h-3.5 w-3.5" />}
      Copy
    </button>
  );
}
