import { CalendarPlus, ChevronLeft, ChevronRight, Copy } from "lucide-react";
import { useMemo, useState } from "react";
import { getAll, type Book } from "../api";
import { Cover, EditionBadge, SlipBadge } from "../components/book";
import { Empty, ErrorBox, Field, Loading, Modal, useLoad, useToast } from "../components/ui";
import { useApp } from "../context";
import { bookContext, cls, copyText, fmtDate, monthGrid, parseDay, toDayKey } from "../util";

const MONTH_FMT = new Intl.DateTimeFormat(undefined, { month: "long", year: "numeric" });
const WEEKDAYS = ["Sun", "Mon", "Tue", "Wed", "Thu", "Fri", "Sat"];
const TOKEN_KEY = "series-tracker.calendar-token";

export function UpcomingView() {
  const app = useApp();
  const [month, setMonth] = useState(() => {
    const now = new Date();
    return new Date(now.getFullYear(), now.getMonth(), 1);
  });
  const [subscribe, setSubscribe] = useState(false);
  const { data, error, loading, reload } = useLoad(() => getAll<Book>("/api/books/upcoming", { bucket: "all" }), [app.version]);

  const { byDay, dated, tba } = useMemo(() => {
    const byDay = new Map<string, Book[]>();
    const dated: Book[] = [];
    const tba: Book[] = [];
    for (const b of data ?? []) {
      if (b.release_status === "tba" || !b.release_date) {
        tba.push(b);
        continue;
      }
      dated.push(b);
      const key = b.release_date.slice(0, 10);
      byDay.set(key, [...(byDay.get(key) ?? []), b]);
    }
    return { byDay, dated, tba };
  }, [data]);

  const days = monthGrid(month);
  const todayKey = toDayKey(new Date());
  const shift = (n: number) => setMonth((m) => new Date(m.getFullYear(), m.getMonth() + n, 1));

  if (loading && !data) return <Loading what="upcoming releases" />;
  if (error && !data) return <ErrorBox error={error} retry={reload} />;

  return (
    <div className="grid gap-4 p-4 xl:grid-cols-[1fr_360px]">
      {error && <div className="xl:col-span-2"><ErrorBox error={error} retry={reload} /></div>}
      <div className="card p-3">
        <div className="mb-3 flex items-center gap-2">
          <button className="btn btn-ghost btn-sm" onClick={() => shift(-1)} aria-label="Previous month">
            <ChevronLeft className="h-4 w-4" />
          </button>
          <h2 className="w-44 text-center font-semibold text-stone-100">{MONTH_FMT.format(month)}</h2>
          <button className="btn btn-ghost btn-sm" onClick={() => shift(1)} aria-label="Next month">
            <ChevronRight className="h-4 w-4" />
          </button>
          <button
            className="btn btn-ghost btn-sm"
            onClick={() => setMonth(new Date(new Date().getFullYear(), new Date().getMonth(), 1))}
          >
            Today
          </button>
          <button className="btn btn-sm ml-auto" onClick={() => setSubscribe(true)}>
            <CalendarPlus className="h-4 w-4" /> Add to Calendar
          </button>
        </div>
        <div className="grid grid-cols-7 gap-px overflow-hidden rounded-md border border-stone-800 bg-stone-800 text-xs">
          {WEEKDAYS.map((d) => (
            <div key={d} className="bg-stone-900 px-2 py-1 text-stone-500">
              {d}
            </div>
          ))}
          {days.map((d) => {
            const key = toDayKey(d);
            const books = byDay.get(key) ?? [];
            const inMonth = d.getMonth() === month.getMonth();
            return (
              <div key={key} className={cls("min-h-24 bg-stone-950 p-1", !inMonth && "bg-stone-950/40 text-stone-700")}>
                <div
                  className={cls(
                    "mb-1 inline-flex h-5 w-5 items-center justify-center rounded-full text-[11px]",
                    key === todayKey ? "accent-solid font-semibold" : inMonth ? "text-stone-400" : "",
                  )}
                >
                  {d.getDate()}
                </div>
                <div className="space-y-0.5">
                  {books.slice(0, 4).map((b) => (
                    <button
                      key={b.id}
                      onClick={() => (b.series_id ? app.openSeries(b.series_id) : app.openAuthor(b.author_id))}
                      title={`${b.title} (${bookContext(b)})`}
                      className={cls(
                        "block w-full truncate rounded px-1 py-0.5 text-left text-[11px]",
                        inMonth ? "bg-amber-900/50 text-amber-100 hover:bg-amber-800/60" : "bg-stone-900 text-stone-600",
                      )}
                    >
                      {b.title}
                    </button>
                  ))}
                  {books.length > 4 && <div className="px-1 text-[10px] text-stone-500">+{books.length - 4} more</div>}
                </div>
              </div>
            );
          })}
        </div>
      </div>

      <div className="space-y-4">
        <Pipeline books={dated} />
        <div className="card">
          <h3 className="border-b border-stone-800 px-3 py-2 text-sm font-semibold">
            Announced, no date yet <span className="font-normal text-stone-500">({tba.length})</span>
          </h3>
          {tba.length === 0 ? (
            <Empty>Nothing waiting on a date.</Empty>
          ) : (
            <ul className="max-h-80 divide-y divide-stone-800/70 overflow-y-auto">
              {tba.map((b) => (
                <li key={b.id}>
                  <button
                    className="flex w-full items-center gap-2 px-3 py-2 text-left hover:bg-stone-900"
                    onClick={() => (b.series_id ? app.openSeries(b.series_id) : app.openAuthor(b.author_id))}
                  >
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm">{b.title}</div>
                      <div className="truncate text-xs text-stone-500">
                        {bookContext(b)}
                      </div>
                    </div>
                    <EditionBadge book={b} />
                  </button>
                </li>
              ))}
            </ul>
          )}
        </div>
      </div>
      {subscribe && <SubscribeModal onClose={() => setSubscribe(false)} />}
    </div>
  );
}

function Pipeline({ books }: { books: Book[] }) {
  const app = useApp();
  const soon = books.slice(0, 40);
  return (
    <div className="card">
      <h3 className="border-b border-stone-800 px-3 py-2 text-sm font-semibold">
        Coming up <span className="font-normal text-stone-500">({books.length})</span>
      </h3>
      {soon.length === 0 ? (
        <Empty>No dated releases ahead.</Empty>
      ) : (
        <ul className="max-h-[28rem] divide-y divide-stone-800/70 overflow-y-auto">
          {soon.map((b) => {
            const day = b.release_date ? parseDay(b.release_date) : null;
            const inDays = day ? Math.round((day.getTime() - new Date().setHours(0, 0, 0, 0)) / 86400000) : null;
            return (
              <li key={b.id} className="flex items-center gap-2 px-3 py-2">
                <Cover book={b} size="sm" />
                <button className="min-w-0 flex-1 text-left" onClick={() => (b.series_id ? app.openSeries(b.series_id) : app.openAuthor(b.author_id))}>
                  <div className="truncate text-sm hover:text-amber-400">{b.title}</div>
                  <div className="truncate text-xs text-stone-500">
                    {bookContext(b)}
                  </div>
                </button>
                <div className="flex shrink-0 flex-col items-end gap-1">
                  <span className="text-xs tabular-nums text-stone-300">{fmtDate(b.release_date)}</span>
                  <div className="flex gap-1">
                    {inDays !== null && inDays >= 0 && inDays <= 14 && (
                      <span className="badge bg-amber-900/60 text-amber-200">{inDays === 0 ? "today" : `${inDays}d`}</span>
                    )}
                    <SlipBadge book={b} onOpen={() => app.openDateHistory(b.id)} />
                  </div>
                </div>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

/** The feed URL needs CALENDAR_TOKEN, which the API never hands out; the person pastes it once
 * and it stays in this browser only. */
function SubscribeModal({ onClose }: { onClose: () => void }) {
  const toast = useToast();
  const [token, setToken] = useState(() => localStorage.getItem(TOKEN_KEY) ?? "");
  const clean = token.trim();
  const valid = /^[A-Za-z0-9_-]{8,}$/.test(clean);
  const https = `${window.location.origin}/calendar/${encodeURIComponent(clean)}.ics`;
  const webcal = https.replace(/^https?:/, "webcal:");
  const remember = () => valid && localStorage.setItem(TOKEN_KEY, clean);
  return (
    <Modal title="Add to Calendar" onClose={onClose}>
      <div className="space-y-4 text-sm">
        <p className="text-stone-400">
          Subscribe to upcoming releases in Google Calendar, Apple Calendar or Outlook. The feed is protected by the
          calendar token (<code className="text-stone-300">CALENDAR_TOKEN</code> in the server's .env).
        </p>
        <Field label="Calendar token" hint="Kept in this browser only.">
          <input className="input w-full font-mono" value={token} onChange={(e) => setToken(e.target.value)} placeholder="paste CALENDAR_TOKEN" />
        </Field>
        {valid && (
          <div className="space-y-2">
            <div className="flex gap-2">
              <a className="btn btn-primary" href={webcal} onClick={remember}>
                <CalendarPlus className="h-4 w-4" /> Open in calendar app
              </a>
              <button
                className="btn"
                onClick={async () => {
                  remember();
                  const ok = await copyText(https);
                  toast(ok ? "Feed URL copied" : "Couldn't copy the URL", ok ? "ok" : "error");
                }}
              >
                <Copy className="h-4 w-4" /> Copy feed URL
              </button>
            </div>
            <p className="text-xs text-stone-500">
              For Google Calendar, use “Other calendars → From URL” and paste the copied URL. The feed must be reachable
              without Cloudflare Access (the /calendar/ path has its own bypass rule).
            </p>
          </div>
        )}
      </div>
    </Modal>
  );
}
