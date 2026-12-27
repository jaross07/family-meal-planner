import { Download, ExternalLink, RefreshCw, Search, Send } from "lucide-react";
import { useState } from "react";
import { api, type Availability, type AvailabilityHit, type Book } from "../api";
import { useApp, type UsenetTarget } from "../context";
import { cls, fmtBytes, fmtDate, relativeAge } from "../util";
import { Empty, ErrorBox, Loading, Modal, Spinner, errorText, useLoad, useToast } from "./ui";

/** What a Usenet panel changed, so a list can update its row without a reload. */
export interface UsenetChange {
  bookId: string;
  matches?: number;
  checkedAt?: string;
  mamMatches?: number;
  mamCheckedAt?: string;
  sent?: boolean;
}

/** "On Usenet" badge on a wanted book, or a small "Usenet" check button when nothing is known yet.
 * Hidden when Prowlarr isn't set up. */
export function UsenetBadge({
  book,
  onChange,
}: {
  book: Pick<Book, "id" | "title" | "author_name" | "usenet_matches" | "usenet_checked_at">;
  onChange?: (c: UsenetChange) => void;
}) {
  const app = useApp();
  if (!app.usenet) return null;
  const open = () => app.openUsenet({ id: book.id, title: book.title, author_name: book.author_name, onChange });
  if (book.usenet_matches) {
    return (
      <button
        className="badge bg-teal-900/70 text-teal-200 hover:bg-teal-800"
        onClick={open}
        title={`${book.usenet_matches} matching release${book.usenet_matches === 1 ? "" : "s"} on Usenet, checked ${relativeAge(book.usenet_checked_at)}`}
      >
        <Download className="h-3 w-3" /> On Usenet
      </button>
    );
  }
  return (
    <button
      className="badge bg-stone-800 text-stone-400 hover:bg-stone-700 hover:text-stone-200"
      onClick={open}
      title={book.usenet_checked_at ? `Not found on Usenet, checked ${relativeAge(book.usenet_checked_at)}` : "Not checked on Usenet yet"}
    >
      <Search className="h-3 w-3" /> {book.usenet_checked_at ? "Not on Usenet" : "Usenet?"}
    </button>
  );
}

/** The same for MyAnonamouse. Quiet until something is found, since the Usenet badge already opens the
 * panel; without Usenet it is the way in. */
export function MamBadge({
  book,
  onChange,
}: {
  book: Pick<Book, "id" | "title" | "author_name" | "mam_matches" | "mam_checked_at">;
  onChange?: (c: UsenetChange) => void;
}) {
  const app = useApp();
  if (!app.mam || (!book.mam_matches && app.usenet)) return null;
  const n = book.mam_matches ?? 0;
  return (
    <button
      className={cls("badge", n ? "bg-violet-900/70 text-violet-200 hover:bg-violet-800" : "bg-stone-800 text-stone-400 hover:bg-stone-700 hover:text-stone-200")}
      onClick={() => app.openUsenet({ id: book.id, title: book.title, author_name: book.author_name, onChange })}
      title={
        n
          ? `${n} matching upload${n === 1 ? "" : "s"} on MyAnonamouse, checked ${relativeAge(book.mam_checked_at)}`
          : book.mam_checked_at ? `Not found on MyAnonamouse, checked ${relativeAge(book.mam_checked_at)}` : "Not checked on MyAnonamouse yet"
      }
    >
      {n ? <ExternalLink className="h-3 w-3" /> : <Search className="h-3 w-3" />}{" "}
      {n ? "On MyAnonamouse" : book.mam_checked_at ? "Not on MyAnonamouse" : "MyAnonamouse?"}
    </button>
  );
}

function age(iso: string | null): string {
  if (!iso) return "";
  const days = Math.floor((Date.now() - new Date(iso).getTime()) / 86400000);
  if (Number.isNaN(days)) return "";
  if (days < 1) return "today";
  if (days < 60) return `${days}d old`;
  if (days < 730) return `${Math.round(days / 30)}mo old`;
  return `${Math.round(days / 365)}y old`;
}

function MamHit({ hit }: { hit: AvailabilityHit }) {
  return (
    <li className="px-3 py-2">
      <div className="break-words text-sm text-stone-100">{hit.title}</div>
      <div className="mt-0.5 flex flex-wrap gap-x-2 text-xs text-stone-500">
        {hit.size_bytes ? <span>{fmtBytes(hit.size_bytes)}</span> : null}
        {hit.publish_date && <span title={fmtDate(hit.publish_date.slice(0, 10))}>{age(hit.publish_date)}</span>}
        {hit.grabs ? <span>{hit.grabs} snatches</span> : null}
        {hit.info_url?.startsWith("https://") && (
          <a className="inline-flex items-center gap-0.5 text-violet-300 hover:text-violet-200" href={hit.info_url} target="_blank" rel="noreferrer noopener">
            Open on MyAnonamouse <ExternalLink className="h-3 w-3" />
          </a>
        )}
      </div>
    </li>
  );
}

/** MyAnonamouse part of the panel: links only, admins only. */
function MamSection({ book, data, onData }: { book: UsenetTarget; data: Availability; onData: (d: Availability) => void }) {
  const app = useApp();
  const [checking, setChecking] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const check = data.checks.mam;
  const hits = data.hits.filter((h) => h.source === "mam");

  async function checkNow() {
    setChecking(true);
    setError(null);
    try {
      const r = await api.post<Availability>(`/api/books/${book.id}/mam/search`);
      onData(r);
      book.onChange?.({ bookId: book.id, mamMatches: r.checks.mam?.match_count ?? 0, mamCheckedAt: r.checks.mam?.checked_at });
      app.changed();
    } catch (e) {
      setError(errorText(e));
    } finally {
      setChecking(false);
    }
  }

  return (
    <section className="space-y-3">
      <h3 className="text-sm font-medium text-stone-200">MyAnonamouse</h3>
      <div className="flex flex-wrap items-center gap-2 text-sm text-stone-400">
        <span className="min-w-0 flex-1">
          {!check
            ? "Not checked yet. The slow search will get to it."
            : check.query
              ? `Checked ${relativeAge(check.checked_at)}: ${hits.length} matching`
              : `${hits.length} matching among new uploads. The book itself hasn't been searched yet.`}
        </span>
        <button className="btn btn-sm" onClick={checkNow} disabled={checking || !!app.mam?.off}>
          {checking ? <Spinner className="h-3.5 w-3.5" /> : <RefreshCw className="h-3.5 w-3.5" />}
          {check?.query ? "Check again" : "Check now"}
        </button>
      </div>
      {(error || app.mam?.off || app.mam?.paused) && (
        <div className="rounded-md border border-red-900/60 bg-red-950/40 px-3 py-2 text-sm text-red-200">
          {error ?? (app.mam?.off ? `Searches are off: ${app.mam.off.reason}. ` : `Searches are paused: ${app.mam?.paused}`)}
          {!error && app.mam?.off && (
            <button className="underline" onClick={app.openJobs}>
              Review the errors
            </button>
          )}
        </div>
      )}
      {check?.status === "error" && !error && <div className="text-xs text-red-300">The last search failed: {check.error}</div>}
      {check && check.status !== "error" && hits.length === 0 && <Empty>No matching audiobook on MyAnonamouse.</Empty>}
      {hits.length > 0 && (
        <ul className="divide-y divide-stone-800 rounded-md border border-stone-800">
          {hits.map((h) => <MamHit key={h.guid} hit={h} />)}
        </ul>
      )}
    </section>
  );
}

/** Where one book can be found. Usenet: the last check's matching releases, check again, and (admins) send
 * one to SABnzbd. */
export function UsenetModal({ book, onClose }: { book: UsenetTarget; onClose: () => void }) {
  const app = useApp();
  const toast = useToast();
  const { data, error, loading, reload, setData } = useLoad(
    () => api.get<Availability>(`/api/books/${book.id}/availability`),
    [book.id],
  );
  const [checking, setChecking] = useState(false);
  const [checkError, setCheckError] = useState<string | null>(null);
  const [sending, setSending] = useState<string | null>(null);
  const [confirming, setConfirming] = useState<string | null>(null);
  const [sentGuid, setSentGuid] = useState<string | null>(null);
  const status = app.usenet;
  const check = data?.checks.usenet;
  const hits = (data?.hits ?? []).filter((h) => h.source === "usenet");

  async function checkNow() {
    setChecking(true);
    setCheckError(null);
    try {
      const r = await api.post<Availability>(`/api/books/${book.id}/usenet/search`);
      setData(r);
      const c = r.checks.usenet;
      if (c?.status === "error") setCheckError(c.error ?? "The search failed.");
      book.onChange?.({ bookId: book.id, matches: c?.match_count ?? 0, checkedAt: c?.checked_at });
      app.changed(); // an open series drawer reloads its badge; the sweep counts update
    } catch (e) {
      setCheckError(errorText(e));
    } finally {
      setChecking(false);
    }
  }

  async function send(guid: string, incomplete = false) {
    if (incomplete && confirming !== guid) {
      setConfirming(guid); // a cut-short release: a second press sends it
      return;
    }
    setConfirming(null);
    setSending(guid);
    try {
      const res = await api.post<{ warning?: string | null }>(`/api/books/${book.id}/usenet/send`, { guid });
      setSentGuid(guid);
      if (res?.warning) toast(`Sent, but ${res.warning}.`, "error");
      else toast(`Sent to SABnzbd (${status?.category ?? "audiobooks"}). The book is marked Acquiring.`);
      book.onChange?.({ bookId: book.id, sent: true });
      app.changed();
      reload();
    } catch (e) {
      toast(errorText(e), "error");
      reload();
    } finally {
      setSending(null);
    }
  }

  return (
    <Modal title={`Find: ${book.title}`} onClose={onClose}>
      {loading && !data && <Loading what="results" />}
      {error && <ErrorBox error={error} retry={reload} />}
      {data && status && (
        <div className="space-y-3">
          {app.mam && <h3 className="text-sm font-medium text-stone-200">Usenet</h3>}
          <div className="flex flex-wrap items-center gap-2 text-sm text-stone-400">
            <span className="min-w-0 flex-1">
              {check ? (
                <>
                  Checked {relativeAge(check.checked_at)}
                  {check.query && <> for “{check.query}”</>}
                  {check.status !== "error" && <>: {check.result_count} result{check.result_count === 1 ? "" : "s"}, {hits.length} matching</>}
                </>
              ) : (
                "Not checked yet."
              )}
            </span>
            <button className="btn btn-sm" onClick={checkNow} disabled={checking}>
              {checking ? <Spinner className="h-3.5 w-3.5" /> : <RefreshCw className="h-3.5 w-3.5" />}
              {check ? "Check again" : "Check now"}
            </button>
          </div>
          {checking && <p className="text-xs text-stone-500">Searching every Usenet indexer in Prowlarr; this can take up to a minute.</p>}
          {(checkError || (check?.status === "error" && !checking)) && (
            <div className="rounded-md border border-red-900/60 bg-red-950/40 px-3 py-2 text-sm text-red-200">
              {checkError ?? check?.error}
              {hits.length > 0 && <div className="mt-1 text-xs text-red-300/80">The releases below are from the last check that worked.</div>}
            </div>
          )}
          {check && hits.length === 0 && check.status !== "error" && (
            <Empty>No matching audiobook release on Usenet{check.result_count ? ` (${check.result_count} result${check.result_count === 1 ? "" : "s"} didn't match this book)` : ""}.</Empty>
          )}
          {hits.length > 0 && (
            <ul className="divide-y divide-stone-800 rounded-md border border-stone-800">
              {hits.map((h) => (
                <li key={h.guid} className={cls("flex items-start gap-3 px-3 py-2", sentGuid === h.guid && "bg-teal-950/40")}>
                  <div className="min-w-0 flex-1">
                    <div className="break-words text-sm text-stone-100">{h.title}</div>
                    <div className="mt-0.5 flex flex-wrap gap-x-2 text-xs text-stone-500">
                      {h.indexer && <span>{h.indexer}</span>}
                      {h.size_bytes ? <span>{fmtBytes(h.size_bytes)}</span> : null}
                      {h.looks_incomplete && (
                        <span className="text-amber-400" title="Far too small for this book's length: probably one part, a sample or an ebook">
                          Looks incomplete
                        </span>
                      )}
                      {h.publish_date && <span title={fmtDate(h.publish_date.slice(0, 10))}>{age(h.publish_date)}</span>}
                      {h.grabs ? <span>{h.grabs} grabs</span> : null}
                      {h.info_url && h.info_url.startsWith("https://") && (
                        <a className="inline-flex items-center gap-0.5 hover:text-stone-300" href={h.info_url} target="_blank" rel="noreferrer noopener">
                          details <ExternalLink className="h-3 w-3" />
                        </a>
                      )}
                    </div>
                  </div>
                  {status?.can_send && (
                    <button
                      className={cls("btn btn-sm shrink-0", confirming === h.guid && "text-amber-300")}
                      disabled={sending !== null || sentGuid !== null}
                      onClick={() => send(h.guid, h.looks_incomplete)}
                      title={`Send to SABnzbd, category ${status.category}`}
                    >
                      {sending === h.guid ? <Spinner className="h-3.5 w-3.5" /> : <Send className="h-3.5 w-3.5" />}
                      {sentGuid === h.guid ? "Sent" : confirming === h.guid ? "Send anyway?" : "Send"}
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
          {hits.length > 0 && status && !status.can_send && (
            <p className="text-xs text-stone-500">
              {status.send_configured ? "Only Audiobookshelf admins can send a release to SABnzbd." : "Sending to SABnzbd isn't set up yet."}
            </p>
          )}
          {data.sends.length > 0 && (
            <div className="text-xs text-stone-500">
              <div className="mb-1 font-medium text-stone-400">Sent before</div>
              <ul className="space-y-0.5">
                {data.sends.map((s) => (
                  <li key={s.id}>
                    {relativeAge(s.sent_at)} by {s.sent_by}:{" "}
                    {s.status === "sent" ? <span className="text-teal-300">sent</span> : <span className="text-red-300">failed ({s.error})</span>}{" "}
                    · <span className="break-words">{s.title}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
      {data && app.mam && (
        <div className={cls(status && "mt-5 border-t border-stone-800 pt-4")}>
          <MamSection book={book} data={data} onData={setData} />
        </div>
      )}
    </Modal>
  );
}
