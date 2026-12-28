import { AlertTriangle, Check, ChevronDown, ChevronRight, ExternalLink, Heart, Trash2, Undo2 } from "lucide-react";
import { useState } from "react";
import { api, type RemovalList, type RemovalListening, type RemovalRequest } from "../api";
import { Empty, ErrorBox, Loading, Modal, Spinner, useAction, useLoad } from "../components/ui";
import { useApp } from "../context";
import { cls, fmtBytes, fmtTimestamp, relativeAge, seqLabel } from "../util";

/** Safe link target: only http(s) URLs from the server's ABS_URL. */
function safeHref(url: string | null | undefined): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "https:" || u.protocol === "http:" ? u.toString() : null;
  } catch {
    return null;
  }
}

function listenLine(r: RemovalListening): string {
  const when = r.last_update ? ` · ${relativeAge(new Date(r.last_update).toISOString())}` : "";
  const what = r.title ?? "a book";
  if (r.is_finished) return `${r.username} finished ${what}${when}`;
  return `${r.username} is ${Math.round(r.progress * 100)}% through ${what}${when}`;
}

export function RemovalsView() {
  const app = useApp();
  const { data, error, loading, reload } = useLoad(() => api.get<RemovalList>("/api/removals"), [app.version]);
  const [deleting, setDeleting] = useState<RemovalRequest | null>(null);

  if (loading && !data) return <Loading what="the removal list" />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  if (!data) return null;
  const open = data.requests.filter((r) => r.status === "open");
  const decided = data.requests.filter((r) => r.status !== "open");

  return (
    <div className="space-y-4 p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-2">
        <p className="max-w-3xl text-sm text-stone-400">
          Books and series someone no longer wants on the server. Mark one from its series page. Anyone can say “I still
          want this”; {app.admin ? "you decide" : "an admin decides"} what gets deleted.
        </p>
        {open.length > 0 && (
          <div className="text-sm text-stone-300">
            {open.length} waiting{data.open_bytes > 0 && <> · <span className="font-medium text-stone-100">{fmtBytes(data.open_bytes)}</span> to free</>}
          </div>
        )}
      </div>
      {!data.listening_fresh && (
        <p className="text-xs text-yellow-300/90">Couldn't read listening activity from Audiobookshelf just now; what's shown may be out of date.</p>
      )}
      {open.length === 0 && <Empty>Nothing is waiting to be removed.</Empty>}
      <div className="space-y-3">
        {open.map((r) => (
          <RequestCard key={r.id} req={r} onDelete={() => setDeleting(r)} />
        ))}
      </div>
      {decided.length > 0 && (
        <section>
          <h3 className="mb-2 mt-6 text-sm font-semibold text-stone-300">Decided in the last 30 days</h3>
          <ul className="card divide-y divide-stone-800/70">
            {decided.map((r) => (
              <li key={r.id} className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-2 text-sm">
                <span className={cls("badge", r.status === "kept" ? "bg-emerald-900/60 text-emerald-200" : "bg-stone-800 text-stone-300")}>
                  {r.status === "kept" ? "Kept" : "Removed"}
                </span>
                <span className="min-w-0 truncate text-stone-200">
                  {r.title}
                  {r.kind === "series" && <span className="text-stone-500"> (series)</span>}
                </span>
                <span className="text-xs text-stone-500">
                  marked by {r.requested_by} · {r.status === "kept" ? "kept" : "removed"} by {r.decided_by === "system" ? "the ABS sync" : r.decided_by}{" "}
                  {fmtTimestamp(r.decided_at)}
                  {r.size_bytes > 0 && r.status === "removed" && <> · freed {fmtBytes(r.size_bytes)}</>}
                </span>
              </li>
            ))}
          </ul>
        </section>
      )}
      {deleting && (
        <DeleteModal
          req={deleting}
          onClose={() => setDeleting(null)}
          onDone={() => {
            setDeleting(null);
            app.changed();
          }}
        />
      )}
    </div>
  );
}

function RequestCard({ req, onDelete }: { req: RemovalRequest; onDelete: () => void }) {
  const app = useApp();
  const { busy, run } = useAction();
  const [showItems, setShowItems] = useState(false);

  async function act(key: string, fn: () => Promise<unknown>, msg: string) {
    // changed() bumps the version the list loads on, so this reloads it too.
    if (await run(key, fn, msg)) app.changed();
  }

  const others = req.listening.filter((l) => l.username !== req.requested_by && (l.in_progress || l.recent));
  const rest = req.listening.filter((l) => !others.includes(l));

  return (
    <article className={cls("card p-4", req.warning && "border-yellow-800/70")}>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="flex flex-wrap items-center gap-2">
            <span className={cls("badge", req.kind === "series" ? "bg-rose-950 text-rose-200" : "bg-stone-800 text-stone-300")}>
              {req.kind === "series" ? "Whole series" : "Book"}
            </span>
            {req.series_id ? (
              <button className="truncate font-medium text-stone-100 hover:underline" onClick={() => app.openSeries(req.series_id!)}>
                {req.title}
              </button>
            ) : (
              <span className="truncate font-medium text-stone-100">{req.title}</span>
            )}
          </div>
          <div className="mt-0.5 text-sm text-stone-500">
            {req.author_name}
            {req.kind === "book" && req.series_title && (
              <>
                {" "}· {req.series_title} {seqLabel(req.sequence)}
              </>
            )}
          </div>
          <div className="mt-1 text-xs text-stone-400">
            Marked by <span className="text-stone-200">{req.mine ? "you" : req.requested_by}</span> {relativeAge(req.created_at)}
          </div>
          {req.note && <p className="mt-1 text-sm italic text-stone-300">“{req.note}”</p>}
        </div>
        <div className="text-right text-sm">
          <button className="inline-flex items-center gap-1 text-stone-300 hover:text-stone-100" onClick={() => setShowItems((v) => !v)}>
            {showItems ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
            {req.items.length === 1 ? "1 item" : `${req.items.length} items`} on the server
          </button>
          {req.size_bytes > 0 && <div className="font-medium text-stone-100">{fmtBytes(req.size_bytes)}</div>}
        </div>
      </div>

      {showItems && (
        <ul className="mt-2 divide-y divide-stone-800/70 rounded border border-stone-800 text-sm">
          {req.items.map((i) => {
            const href = safeHref(i.abs_link);
            return (
              <li key={i.abs_item_id} className="flex items-center gap-3 px-3 py-1.5">
                <div className="min-w-0 flex-1">
                  <div className="truncate">{i.title}</div>
                  {i.rel_path && <div className="truncate font-mono text-xs text-stone-500">{i.rel_path}</div>}
                </div>
                <span className="shrink-0 text-xs tabular-nums text-stone-400">{fmtBytes(i.size_bytes)}</span>
                {href && (
                  <a className="btn btn-ghost btn-sm" href={href} target="_blank" rel="noopener noreferrer" title="Open in Audiobookshelf">
                    <ExternalLink className="h-3.5 w-3.5" />
                  </a>
                )}
              </li>
            );
          })}
        </ul>
      )}

      {(others.length > 0 || req.still_wanted_by.length > 0) && (
        <div className="mt-3 space-y-1 rounded border border-yellow-900/60 bg-yellow-950/40 px-3 py-2 text-sm text-yellow-100">
          {req.still_wanted_by.map((o) => (
            <div key={o.username} className="flex items-center gap-1.5">
              <Heart className="h-3.5 w-3.5 shrink-0" /> {o.username} still wants this
            </div>
          ))}
          {others.map((l) => (
            <div key={l.username + l.title} className="flex items-center gap-1.5">
              <AlertTriangle className="h-3.5 w-3.5 shrink-0" /> {listenLine(l)}
              {!l.on_request && <span className="text-yellow-300/70">(same series)</span>}
            </div>
          ))}
        </div>
      )}
      {rest.length > 0 && (
        <div className="mt-2 space-y-0.5 text-xs text-stone-500">
          {rest.slice(0, 6).map((l) => (
            <div key={l.username + l.title}>{listenLine(l)}</div>
          ))}
        </div>
      )}

      <div className="mt-3 flex flex-wrap items-center justify-end gap-2">
        {req.mine ? (
          <button className="btn btn-sm" disabled={busy !== null} onClick={() => act("undo", () => api.del(`/api/removals/${req.id}`), "Taken off the removal list")}>
            {busy === "undo" ? <Spinner className="h-3.5 w-3.5" /> : <Undo2 className="h-3.5 w-3.5" />} Take back
          </button>
        ) : (
          <button
            className={cls("btn btn-sm", req.i_still_want && "border-yellow-700 text-yellow-200")}
            disabled={busy !== null}
            onClick={() =>
              act("want", () => api.put(`/api/removals/${req.id}/still-want`, { wanted: !req.i_still_want }),
                req.i_still_want ? "Removed your “still want”" : "Noted that you still want it")
            }
          >
            {busy === "want" ? <Spinner className="h-3.5 w-3.5" /> : <Heart className={cls("h-3.5 w-3.5", req.i_still_want && "fill-current")} />}
            {req.i_still_want ? "You still want this" : "I still want this"}
          </button>
        )}
        {app.admin && (
          <>
            <button className="btn btn-sm" disabled={busy !== null} title="Keep it on the server"
              onClick={() => act("keep", () => api.post(`/api/removals/${req.id}/decide`, { decision: "kept" }), "Kept")}>
              {busy === "keep" ? <Spinner className="h-3.5 w-3.5" /> : <Check className="h-3.5 w-3.5" />} Keep
            </button>
            <button className="btn btn-sm" disabled={busy !== null} title="You deleted it yourself, in Audiobookshelf or on the seedbox"
              onClick={() => act("removed", () => api.post(`/api/removals/${req.id}/decide`, { decision: "removed" }), "Marked as removed")}>
              {busy === "removed" ? <Spinner className="h-3.5 w-3.5" /> : <Check className="h-3.5 w-3.5" />} I removed it
            </button>
            <button className="btn btn-sm border-red-800 text-red-200 hover:bg-red-950" disabled={busy !== null || req.items.length === 0} onClick={onDelete}>
              <Trash2 className="h-3.5 w-3.5" /> Delete from server
            </button>
          </>
        )}
      </div>
    </article>
  );
}

function DeleteModal({ req, onClose, onDone }: { req: RemovalRequest; onClose: () => void; onDone: () => void }) {
  const { busy, run } = useAction();
  const [sure, setSure] = useState(false);
  const [failed, setFailed] = useState<{ title: string; error: string }[]>([]);
  const others = req.listening.filter((l) => l.username !== req.requested_by && (l.in_progress || l.recent));

  async function remove() {
    let result: { failed: { title: string; error: string }[] } | null = null;
    const ok = await run("delete", async () => {
      result = await api.post(`/api/removals/${req.id}/delete`, { abs_item_ids: req.items.map((i) => i.abs_item_id) });
    });
    if (!ok || !result) return;
    const res = result as { failed: { title: string; error: string }[] };
    if (res.failed.length) setFailed(res.failed);
    else onDone();
  }

  return (
    <Modal title="Delete from the server?" onClose={failed.length ? onDone : onClose}>
      <div className="space-y-3 text-sm">
        <p>
          This deletes {req.items.length === 1 ? "this item and its files" : `these ${req.items.length} items and their files`} in Audiobookshelf
          {req.size_bytes > 0 && <> ({fmtBytes(req.size_bytes)})</>}.
          {req.kind === "series" && " The series stops being tracked."}
        </p>
        <p>
          The nightly audiobook backup keeps deleted files for 30 days, so until then they can be put back from it by hand
          (docs/AUDIOBOOK_BACKUP.md). A book added since last night's backup isn't in it.
        </p>
        <ul className="max-h-48 divide-y divide-stone-800/70 overflow-y-auto rounded border border-stone-800">
          {req.items.map((i) => (
            <li key={i.abs_item_id} className="flex justify-between gap-3 px-3 py-1.5">
              <span className="min-w-0 truncate">{i.title}</span>
              <span className="shrink-0 text-xs tabular-nums text-stone-400">{fmtBytes(i.size_bytes)}</span>
            </li>
          ))}
        </ul>
        {(others.length > 0 || req.still_wanted_by.length > 0) && (
          <div className="space-y-1 rounded border border-yellow-900/60 bg-yellow-950/40 px-3 py-2 text-yellow-100">
            {req.still_wanted_by.map((o) => (
              <div key={o.username}>{o.username} still wants this.</div>
            ))}
            {others.map((l) => (
              <div key={l.username + l.title}>{listenLine(l)}.</div>
            ))}
          </div>
        )}
        {failed.length > 0 ? (
          <div className="space-y-1 rounded border border-red-900 bg-red-950/60 px-3 py-2 text-red-100">
            <div className="font-medium">Some items weren't deleted; the request stays open:</div>
            {failed.map((f) => (
              <div key={f.title}>
                {f.title}: {f.error}
              </div>
            ))}
          </div>
        ) : (
          <>
            <label className="flex items-start gap-2">
              <input type="checkbox" className="mt-0.5" checked={sure} onChange={(e) => setSure(e.target.checked)} />
              <span>I understand the files are deleted from the server.</span>
            </label>
            <div className="flex justify-end gap-2">
              <button className="btn" onClick={onClose}>
                Cancel
              </button>
              <button className="btn border-red-700 bg-red-900 text-red-50 hover:bg-red-800" disabled={!sure || busy !== null} onClick={remove}>
                {busy ? <Spinner className="h-3.5 w-3.5" /> : <Trash2 className="h-3.5 w-3.5" />} Delete {fmtBytes(req.size_bytes) || "it"}
              </button>
            </div>
          </>
        )}
      </div>
    </Modal>
  );
}
