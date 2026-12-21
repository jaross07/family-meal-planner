import type { Book, EditionPref } from "./api";

/** "Author - Title" for pasting into a search box. */
export function copyLabel(book: Pick<Book, "title" | "author_name">): string {
  return book.author_name ? `${book.author_name} - ${book.title}` : book.title;
}

/** Copy text; falls back to a hidden textarea where the Clipboard API is unavailable (http). */
export async function copyText(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    /* fall through */
  }
  const el = document.createElement("textarea");
  el.value = text;
  el.setAttribute("readonly", "");
  el.style.position = "fixed";
  el.style.opacity = "0";
  document.body.appendChild(el);
  el.select();
  let ok = false;
  try {
    ok = document.execCommand("copy");
  } catch {
    ok = false;
  }
  el.remove();
  return ok;
}

const DATE_FMT = new Intl.DateTimeFormat(undefined, { month: "short", day: "numeric", year: "numeric" });

/** "2027-03-04" -> "Mar 4, 2027" without a time-zone shift. Providers hold announced-but-undated
 * books at a placeholder in 2100 or later (backend/matcher.py is_tba); those read "TBA". */
export function fmtDate(iso: string | null | undefined): string {
  if (!iso) return "No date";
  const d = parseDay(iso);
  if (d && d.getFullYear() >= 2100) return "TBA";
  return d ? DATE_FMT.format(d) : iso;
}

/** A calendar day ("YYYY-MM-DD", or the date part of a timestamp) as local midnight. */
export function parseDay(iso: string): Date | null {
  const m = /^(\d{4})-(\d{2})-(\d{2})/.exec(iso);
  if (!m) return null;
  return new Date(Number(m[1]), Number(m[2]) - 1, Number(m[3]));
}

/** A UTC timestamp from SQLite ("YYYY-MM-DD HH:MM:SS") shown in the browser's time zone. */
export function fmtTimestamp(ts: string | null | undefined): string {
  if (!ts) return "never";
  const d = new Date(ts.includes("T") ? ts : `${ts.replace(" ", "T")}Z`);
  if (Number.isNaN(d.getTime())) return ts;
  return d.toLocaleString(undefined, { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
}

export function relativeAge(ts: string | null | undefined, now = Date.now()): string {
  if (!ts) return "never";
  const d = new Date(ts.includes("T") ? ts : `${ts.replace(" ", "T")}Z`);
  const mins = Math.round((now - d.getTime()) / 60000);
  if (Number.isNaN(mins)) return ts;
  if (mins < 1) return "just now";
  if (mins < 60) return `${mins}m ago`;
  const hours = Math.round(mins / 60);
  if (hours < 48) return `${hours}h ago`;
  return `${Math.round(hours / 24)}d ago`;
}

export function toDayKey(d: Date): string {
  const mm = String(d.getMonth() + 1).padStart(2, "0");
  const dd = String(d.getDate()).padStart(2, "0");
  return `${d.getFullYear()}-${mm}-${dd}`;
}

/** Six weeks of days (Sunday first) covering the month of ``month``. */
export function monthGrid(month: Date): Date[] {
  const first = new Date(month.getFullYear(), month.getMonth(), 1);
  const start = new Date(first);
  start.setDate(1 - first.getDay());
  return Array.from({ length: 42 }, (_, i) => new Date(start.getFullYear(), start.getMonth(), start.getDate() + i));
}

export function money(amount: number | null, currency: string | null): string {
  if (amount === null || amount === undefined) return "";
  try {
    return new Intl.NumberFormat(undefined, { style: "currency", currency: currency || "USD" }).format(amount);
  } catch {
    return amount.toFixed(2);
  }
}

/** Same rules as backend/edition_coverage.py part_info: "X (Part 2 of 3)" -> [2, 3]. */
const WORDS: Record<string, number> = { one: 1, two: 2, three: 3, four: 4, five: 5, six: 6, seven: 7, eight: 8 };
const ROMAN: Record<string, number> = { i: 1, ii: 2, iii: 3, iv: 4, v: 5, vi: 6, vii: 7, viii: 8 };
const NUM = "(\\d{1,2}|one|two|three|four|five|six|seven|eight|i{1,3}|iv|vi{0,3}|v)";
const PART_RE = new RegExp(
  `\\b(?:part|pt\\.?)\\s*${NUM}\\b(?:\\s*(?:of|/)\\s*${NUM}\\b)?|\\(\\s*${NUM}\\s+of\\s+${NUM}\\s*\\)`,
  "i",
);

function num(token: string | undefined): number | null {
  if (!token) return null;
  const t = token.toLowerCase();
  if (/^\d+$/.test(t)) return Number(t);
  return WORDS[t] ?? ROMAN[t] ?? null;
}

export function partInfo(title: string): [number | null, number | null] {
  const m = PART_RE.exec(title);
  if (!m) return [null, null];
  if (m[1] !== undefined) return [num(m[1]), num(m[2])];
  return [num(m[3]), num(m[4])];
}

export const OWNED = new Set(["owned", "owned_via_omnibus"]);

export type BookState =
  | "owned"
  | "owned_omnibus"
  | "owned_edition"
  | "acquiring"
  | "ignored"
  | "review"
  | "missing"
  | "upcoming"
  | "tba"
  | "not_wanted";

/** What a row in the series drawer means for the family, ownership rule included:
 * another edition owned in full counts as owned; a split dramatization counts only when every
 * part is owned (the backend decides that and sets covered_by_edition). */
export function bookState(book: Book): BookState {
  if (book.ownership_status === "owned") return "owned";
  if (book.ownership_status === "owned_via_omnibus") return "owned_omnibus";
  if (book.ownership_status === "pending_ingest") return "acquiring";
  if (book.ownership_status === "ignored") return "ignored";
  if (book.match_confidence === "needs_review") return "review";
  if (book.covered_by_edition) return "owned_edition";
  if (book.wanted === 0) return "not_wanted";
  if (book.release_status === "upcoming") return "upcoming";
  if (book.release_status === "tba") return "tba";
  return "missing";
}

/** Does this book's edition match what the series asks for? Non-matching editions are greyed. */
export function editionMatches(book: Pick<Book, "edition_type">, pref: EditionPref): boolean {
  return pref === "both" || book.edition_type === pref;
}

/** For a missing book whose other edition is split into parts: which parts are owned. Lets the
 * drawer explain why the book still shows as missing ("Parts owned: 1 of 2"). */
export function splitEditionProgress(book: Book, all: Book[]): { owned: number[]; needed: number } | null {
  if (book.ownership_status !== "missing" || book.covered_by_edition) return null;
  const pos = book.series_position;
  if (pos === null || pos === undefined || pos !== Math.trunc(pos)) return null;
  const others = all.filter(
    (b) => b.id !== book.id && b.edition_type !== book.edition_type && b.series_position === pos,
  );
  const parts = others.map((b) => ({ b, info: partInfo(b.title) })).filter((p) => p.info[0] !== null);
  if (!parts.length) return null;
  const known = parts.map((p) => p.info[0] as number);
  const totals = parts.map((p) => p.info[1]).filter((t): t is number => t !== null);
  const needed = Math.max(...known, ...totals);
  const owned = [...new Set(parts.filter((p) => OWNED.has(p.b.ownership_status)).map((p) => p.info[0] as number))].sort();
  return owned.length ? { owned, needed } : null;
}

export function cls(...parts: (string | false | null | undefined)[]): string {
  return parts.filter(Boolean).join(" ");
}

export function seqLabel(seq: string | null | undefined): string {
  return seq ? `#${seq}` : "";
}

/** "Series #3 · Author", or "Author · not in a series" for a followed author's standalone. */
export function bookContext(b: Pick<Book, "series_title" | "sequence" | "author_name">): string {
  if (b.series_title) return `${b.series_title} ${seqLabel(b.sequence)}`.trim() + (b.author_name ? ` · ${b.author_name}` : "");
  return `${b.author_name ?? "Unknown author"} · not in a series`;
}

/** "1.4 GB" / "620 MB" for a byte count; "" when unknown. */
export function fmtBytes(bytes: number | null | undefined): string {
  if (!bytes || bytes <= 0) return "";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let v = bytes;
  let i = 0;
  while (v >= 1000 && i < units.length - 1) {
    v /= 1000;
    i++;
  }
  return `${v >= 100 || i === 0 ? Math.round(v) : v.toFixed(1)} ${units[i]}`;
}
