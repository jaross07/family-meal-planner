import { BellRing, Check, EyeOff, Hourglass, Library, Lock, Pencil, RotateCcw, Unlock, X } from "lucide-react";
import { useState } from "react";
import { api, type AuditRow, type Book, type EditionPref, type RemovalTargets, type SeriesDetail, type TrackingMode } from "../api";
import { useApp } from "../context";
import { MODE_LABEL } from "../views/SeriesList";
import { OWNED, bookState, cls, editionMatches, fmtDate, fmtTimestamp, seqLabel, splitEditionProgress } from "../util";
import { Cover, CopyButton, DealBadges, EditionBadge, SlipBadge, StateBadge } from "./book";
import { NoLongerWantedButton } from "./Removal";
import { Drawer, Empty, ErrorBox, Field, Loading, Modal, Spinner, Tabs, Toggle, useAction, useLoad } from "./ui";
import { MamBadge, UsenetBadge } from "./Usenet";

type Tab = "books" | "settings" | "audit";

export function SeriesDrawer({ seriesId, onClose }: { seriesId: string; onClose: () => void }) {
  const app = useApp();
  const [tab, setTab] = useState<Tab>("books");
  const { data, error, loading, reload, setData } = useLoad(() => api.get<SeriesDetail>(`/api/series/${seriesId}`), [seriesId]);
  const removals = useLoad(() => api.get<RemovalTargets>("/api/removals/targets"), [seriesId, app.version]);
  const onServer = data?.books.some((b) => b.on_server && OWNED.has(b.ownership_status)) ?? false;

  return (
    <Drawer
      wide
      onClose={onClose}
      title={data?.title ?? "Series"}
      subtitle={
        data && (
          <span className="flex flex-wrap items-center gap-2">
            <button className="hover:text-stone-100 hover:underline" onClick={() => app.openAuthor(data.author_id)} title="Open author page">
              {data.author_name}
            </button>
            <span className="badge bg-stone-800 text-stone-300">{MODE_LABEL[data.tracking_mode]}</span>
            {data.edition_preference !== "standard" && (
              <span className="badge bg-purple-900/60 text-purple-200">{data.edition_preference} edition</span>
            )}
            <WatchAuthorButton
              series={data}
              onChange={(v) => setData({ ...data, author_watch_new_series: v ? 1 : 0 })}
            />
            {(onServer || removals.data?.series[data.id]) && (
              <NoLongerWantedButton
                kind="series"
                id={data.id}
                title={data.title}
                target={removals.data?.series[data.id]}
                label="Series no longer wanted"
                onChange={removals.reload}
              />
            )}
            {data.mapping_locked ? (
              <span className="badge bg-stone-800 text-stone-300">
                <Lock className="h-3 w-3" /> locked
              </span>
            ) : null}
          </span>
        )
      }
    >
      <Tabs
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "books", label: `Books${data ? ` (${data.books.length})` : ""}` },
          { id: "settings", label: "Settings" },
          ...(app.admin ? [{ id: "audit" as Tab, label: "History" }] : []), // the log is for admins only
        ]}
      />
      {loading && !data && <Loading />}
      {error && <ErrorBox error={error} retry={reload} />}
      {data && tab === "books" && (
        <BooksTab series={data} reload={reload} removals={removals.data} seriesMarked={!!removals.data?.series[data.id]} onRemovalChange={removals.reload} />
      )}
      {data && tab === "settings" && <SettingsTab series={data} reload={reload} setSeries={(s) => setData(s)} />}
      {data && tab === "audit" && <AuditTab series={data} />}
    </Drawer>
  );
}

/** Follow the author: the nightly check adds their new series and lists their books outside a series. */
function WatchAuthorButton({ series, onChange }: { series: SeriesDetail; onChange: (v: boolean) => void }) {
  const app = useApp();
  const { busy, run } = useAction();
  const on = !!series.author_watch_new_series;
  return (
    <button
      className={cls("badge", on ? "bg-amber-900/60 text-amber-200" : "bg-stone-800 text-stone-300 hover:bg-stone-700")}
      disabled={busy !== null}
      title={on ? "New books and series by this author are picked up automatically. Click to stop." : "Pick up new books and series by this author automatically"}
      onClick={async () => {
        const ok = await run("watch", () => api.put("/api/authors/bulk", { ids: [series.author_id], changes: { watch_new_series: !on } }),
          on ? `Stopped following ${series.author_name}` : `Following ${series.author_name}`);
        if (ok) {
          onChange(!on);
          app.changed();
        }
      }}
    >
      {busy ? <Spinner className="h-3 w-3" /> : <BellRing className="h-3 w-3" />}
      {on ? "Following author" : "Follow author"}
    </button>
  );
}

// -- books ------------------------------------------------------------------------------------------

function BooksTab({
  series,
  reload,
  removals,
  seriesMarked,
  onRemovalChange,
}: {
  series: SeriesDetail;
  reload: () => void;
  removals: RemovalTargets | null;
  seriesMarked: boolean;
  onRemovalChange: () => void;
}) {
  const app = useApp();
  const { busy, run } = useAction();
  const [editSeq, setEditSeq] = useState<string | null>(null);
  const [seqValue, setSeqValue] = useState("");
  const pref = series.edition_preference;

  async function act(key: string, fn: () => Promise<unknown>, msg: string) {
    if (await run(key, fn, msg)) {
      reload();
      app.changed();
    }
  }

  async function saveSeq(book: Book) {
    const v = seqValue.trim();
    const n = v === "" ? null : Number(v);
    if (n !== null && (!Number.isFinite(n) || n < 0 || n > 10000)) return;
    await act(`seq:${book.id}`, () => api.put(`/api/books/${book.id}/sequence`, { manual_sequence: n }),
      n === null ? "Position lock removed" : `Position locked at ${n}`);
    setEditSeq(null);
  }

  const hasCoverage = series.books.some((b) => b.covered_by_edition);
  const hasDramatized = series.books.some((b) => b.edition_type === "dramatized");

  return (
    <div>
      {(hasCoverage || hasDramatized) && (
        <p className="border-b border-stone-800 bg-stone-900/50 px-5 py-2 text-xs text-stone-400">
          Owning the other edition counts as owning the book. A dramatization split into parts (Part 1 of 2…) counts only
          once every part is owned. {pref !== "both" && <>Editions this series doesn't track are greyed out.</>}
        </p>
      )}
      {series.books.length === 0 && <Empty>No books known yet. The catalog sync fills this in.</Empty>}
      <ul className="divide-y divide-stone-800/70">
        {series.books.map((b) => {
          const state = bookState(b);
          const dim = !editionMatches(b, pref) && state !== "owned" && state !== "owned_omnibus";
          const split = splitEditionProgress(b, series.books);
          const seq = b.series_sequence ?? b.sequence;
          return (
            <li key={b.id} className={cls("flex gap-3 px-5 py-3", dim && "opacity-45")}>
              <Cover book={b} />
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-1.5">
                  {editSeq === b.id ? (
                    <span className="inline-flex items-center gap-1">
                      <input
                        className="input w-16 px-1.5 py-0.5 text-xs"
                        value={seqValue}
                        inputMode="decimal"
                        autoFocus
                        placeholder="auto"
                        onChange={(e) => setSeqValue(e.target.value)}
                        onKeyDown={(e) => e.key === "Enter" && saveSeq(b)}
                        aria-label="Series position"
                      />
                      <button className="btn btn-ghost btn-sm" onClick={() => saveSeq(b)} aria-label="Save position">
                        <Check className="h-3.5 w-3.5" />
                      </button>
                      <button className="btn btn-ghost btn-sm" onClick={() => setEditSeq(null)} aria-label="Cancel">
                        <X className="h-3.5 w-3.5" />
                      </button>
                    </span>
                  ) : (
                    <button
                      className="group inline-flex items-center gap-0.5 text-xs tabular-nums text-stone-500 hover:text-stone-300"
                      title="Lock this book's position"
                      onClick={() => {
                        setEditSeq(b.id);
                        setSeqValue(b.series_position?.toString() ?? "");
                      }}
                    >
                      {seqLabel(seq) || "#?"}
                      <Pencil className="h-2.5 w-2.5 opacity-0 group-hover:opacity-100" />
                    </button>
                  )}
                  <span className="text-sm text-stone-100">{b.title}</span>
                </div>
                <div className="mt-1 flex flex-wrap items-center gap-1.5">
                  <StateBadge book={b} />
                  <EditionBadge book={b} />
                  {b.is_primary && (b.is_omnibus || (b.on_server && OWNED.has(b.ownership_status))) ? (
                    <BoxSetButton book={b} onSaved={() => { reload(); app.changed(); }} />
                  ) : b.is_omnibus ? (
                    <span className="badge bg-stone-800 text-stone-300">Box set</span>
                  ) : null}
                  {b.narrator_mismatch ? <span className="badge bg-orange-950 text-orange-300">Narrator changed</span> : null}
                  {b.match_confidence === "fuzzy" && <span className="badge bg-stone-800 text-stone-400">fuzzy match</span>}
                  <DealBadges book={b} />
                  <SlipBadge book={b} onOpen={() => app.openDateHistory(b.id)} />
                  {state === "missing" && <UsenetBadge book={{ ...b, author_name: series.author_name }} />}
                  {state === "missing" && <MamBadge book={{ ...b, author_name: series.author_name }} />}
                </div>
                <div className="mt-1 truncate text-xs text-stone-500">
                  {b.release_status === "released" ? (b.release_date ? `Released ${fmtDate(b.release_date)}` : "Release date unknown") : fmtDate(b.release_date)}
                  {b.narrators && <> · {b.narrators}</>}
                  {b.asin && <> · {b.asin}</>}
                </div>
                {split && (
                  <div className="mt-1 text-xs text-amber-300/90">
                    Parts owned of the other edition: {split.owned.join(", ")} of {split.needed}. Still wanted until every part is owned.
                  </div>
                )}
              </div>
              <div className="flex shrink-0 flex-col items-end gap-1.5">
                {!seriesMarked && ((b.on_server && OWNED.has(b.ownership_status)) || removals?.books[b.id]) ? (
                  <NoLongerWantedButton kind="book" id={b.id} title={b.title} target={removals?.books[b.id]} label="Not wanted" onChange={onRemovalChange} />
                ) : null}
                {state === "missing" && (
                  <div className="flex gap-1.5">
                    <CopyButton book={{ title: b.title, author_name: series.author_name }} />
                    <button className="btn btn-sm" disabled={busy !== null} title="Hide from Missing for 24 hours"
                      onClick={() => act(b.id, () => api.post(`/api/books/${b.id}/pending-ingest`), "Marked acquiring for 24 hours")}>
                      {busy === b.id ? <Spinner className="h-3.5 w-3.5" /> : <Hourglass className="h-3.5 w-3.5" />}
                    </button>
                    <button className="btn btn-sm" disabled={busy !== null} title="Ignore"
                      onClick={() => act(b.id, () => api.post(`/api/books/${b.id}/ignore`, { ignored: true }), "Ignored")}>
                      <EyeOff className="h-3.5 w-3.5" />
                    </button>
                  </div>
                )}
                {(state === "upcoming" || state === "tba") && (
                  <button className="btn btn-sm" disabled={busy !== null} title="Ignore"
                    onClick={() => act(b.id, () => api.post(`/api/books/${b.id}/ignore`, { ignored: true }), "Ignored")}>
                    <EyeOff className="h-3.5 w-3.5" /> Ignore
                  </button>
                )}
                {state === "acquiring" && (
                  <button className="btn btn-sm" disabled={busy !== null}
                    onClick={() => act(b.id, () => api.del(`/api/books/${b.id}/pending-ingest`), "Back on Missing")}>
                    <RotateCcw className="h-3.5 w-3.5" /> Not acquiring
                  </button>
                )}
                {state === "ignored" && (
                  <button className="btn btn-sm" disabled={busy !== null}
                    onClick={() => act(b.id, () => api.post(`/api/books/${b.id}/ignore`, { ignored: false }), "No longer ignored")}>
                    <RotateCcw className="h-3.5 w-3.5" /> Unignore
                  </button>
                )}
                {state === "review" && (
                  <div className="flex flex-wrap justify-end gap-1">
                    {(["wanted", "owned", "ignore"] as const).map((d) => (
                      <button key={d} className="btn btn-sm" disabled={busy !== null}
                        onClick={() => act(b.id, () => api.post(`/api/books/${b.id}/review`, { decision: d }),
                          d === "wanted" ? "Marked as a real missing book" : d === "owned" ? "Marked as owned" : "Ignored")}>
                        {d === "wanted" ? "Different book, we need it" : d === "owned" ? "Same book, we own it" : "Don't want it"}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            </li>
          );
        })}
      </ul>
    </div>
  );
}

/** Which books a box set holds. Shows the range on a box set; on another owned book, a small button
 * to say it is one. The books in it count as owned while the set is. */
function BoxSetButton({ book, onSaved }: { book: Book; onSaved: () => void }) {
  const [open, setOpen] = useState(false);
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const { busy, run } = useAction();
  const known = !!book.is_omnibus && book.omnibus_start != null && book.omnibus_end != null;
  const start = Number(from);
  const end = Number(to);
  const valid = from.trim() !== "" && to.trim() !== "" && start >= 0 && end >= start && end <= 10000;

  async function save(body: { start: number | null; end: number | null }) {
    const msg = body.start === null ? "Cleared. Checking Audible for the range now; reload in a minute." : `Holds books ${body.start} to ${body.end}`;
    if (await run("box", () => api.put(`/api/books/${book.id}/box-range`, body), msg)) {
      setOpen(false);
      onSaved();
    }
  }

  return (
    <>
      <button
        className={cls("badge hover:bg-stone-700", book.is_omnibus ? "bg-stone-800 text-stone-300" : "text-stone-500")}
        title={book.is_omnibus ? "Box set: change which books it holds" : "This is a box set: say which books it holds"}
        aria-label={book.is_omnibus ? undefined : `Say which books ${book.title} holds`}
        onClick={() => {
          setFrom(known ? String(book.omnibus_start) : (book.series_position?.toString() ?? ""));
          setTo(known ? String(book.omnibus_end) : "");
          setOpen(true);
        }}
      >
        <Library className="h-3 w-3" />
        {book.is_omnibus ? (known && book.omnibus_start !== book.omnibus_end ? `Box set: ${book.omnibus_start}–${book.omnibus_end}` : "Box set") : null}
      </button>
      {open && (
        <Modal title="Which books does it hold?" onClose={() => setOpen(false)}>
          <form className="space-y-3 text-sm" onSubmit={(e) => { e.preventDefault(); if (valid) save({ start, end }); }}>
            <p>
              <span className="font-medium text-stone-100">{book.title}</span> counts as owning every book in this range.
            </p>
            <div className="flex items-center gap-2">
              Books
              <input className="input w-20" inputMode="decimal" autoFocus value={from} onChange={(e) => setFrom(e.target.value)} aria-label="First book" />
              to
              <input className="input w-20" inputMode="decimal" value={to} onChange={(e) => setTo(e.target.value)} aria-label="Last book" />
            </div>
            <div className="flex justify-end gap-2">
              {book.omnibus_locked ? (
                <button type="button" className="btn" disabled={busy !== null} onClick={() => save({ start: null, end: null })}
                  title="Forget this and use what the title and Audible say">
                  Clear
                </button>
              ) : null}
              <button type="button" className="btn" onClick={() => setOpen(false)}>Cancel</button>
              <button className="btn btn-primary" disabled={busy !== null || !valid}>
                {busy && <Spinner className="h-3.5 w-3.5" />} Save
              </button>
            </div>
          </form>
        </Modal>
      )}
    </>
  );
}

// -- settings ---------------------------------------------------------------------------------------

function SettingsTab({ series, reload, setSeries }: { series: SeriesDetail; reload: () => void; setSeries: (s: SeriesDetail) => void }) {
  const app = useApp();
  const { busy, run } = useAction();
  const [aliases, setAliases] = useState(series.aliases.join("\n"));
  const [asin, setAsin] = useState(series.audible_series_asin ?? "");
  const [hcId, setHcId] = useState(series.hardcover_series_id?.toString() ?? "");

  async function change(key: string, changes: Partial<SeriesDetail>, msg: string) {
    const body = Object.fromEntries(Object.entries(changes).map(([k, v]) => [k, typeof v === "number" ? !!v : v]));
    if (await run(key, () => api.put("/api/series/bulk", { ids: [series.id], changes: body }), msg)) {
      setSeries({ ...series, ...changes });
      app.changed();
      reload();
    }
  }

  async function setEdition(pref: EditionPref) {
    if (await run("edition", () => api.put(`/api/series/${series.id}/edition-preference`, { edition_preference: pref }), `Edition preference: ${pref}`)) {
      setSeries({ ...series, edition_preference: pref });
      app.changed();
      reload();
    }
  }

  async function saveAliases() {
    const list = aliases.split("\n").map((a) => a.trim()).filter(Boolean);
    if (await run("aliases", () => api.put(`/api/series/${series.id}/aliases`, { aliases: list }), "Aliases saved")) reload();
  }

  const asinClean = asin.trim().toUpperCase();
  const asinValid = asinClean === "" || /^[A-Z0-9]{10}$/.test(asinClean);
  const hcValid = hcId.trim() === "" || /^[1-9]\d*$/.test(hcId.trim());

  async function saveIds() {
    const ok = await run("ids", () =>
      api.put(`/api/series/${series.id}/provider-ids`, {
        audible_series_asin: asinClean || null,
        hardcover_series_id: hcId.trim() ? Number(hcId.trim()) : null,
      }), "Provider ids saved; mapping locked");
    if (ok) reload();
  }

  return (
    <div className="space-y-5 p-5">
      <Field label="Tracking" hint="Future only tracks books released after the series was added.">
        <div className="flex gap-1">
          {(Object.keys(MODE_LABEL) as TrackingMode[]).map((m) => (
            <button key={m} className={cls("btn btn-sm", series.tracking_mode === m && "btn-primary")} disabled={busy !== null}
              onClick={() => series.tracking_mode !== m && change("mode", { tracking_mode: m }, `Tracking: ${MODE_LABEL[m]}`)}>
              {MODE_LABEL[m]}
            </button>
          ))}
        </div>
      </Field>

      <Field
        label="Edition"
        hint="Which edition this series wants. Owning the other edition still counts as owning the book; a split dramatization counts only when every part is owned. “Both” wants every edition."
      >
        <div className="flex gap-1">
          {(["standard", "dramatized", "both"] as EditionPref[]).map((p) => (
            <button key={p} className={cls("btn btn-sm capitalize", series.edition_preference === p && "btn-primary")} disabled={busy !== null}
              onClick={() => series.edition_preference !== p && setEdition(p)}>
              {p}
            </button>
          ))}
        </div>
      </Field>

      <div className="flex flex-wrap gap-x-6 gap-y-3">
        <Toggle checked={!!series.include_novellas} disabled={busy !== null} label="Include novellas (x.5 entries)"
          onChange={(v) => change("nov", { include_novellas: v ? 1 : 0 }, v ? "Novellas included" : "Novellas hidden")} />
        <Toggle checked={!!series.is_completed} disabled={busy !== null} label="Series is completed"
          onChange={(v) => change("done", { is_completed: v ? 1 : 0 }, v ? "Marked completed" : "Marked ongoing")} />
      </div>

      <Field label="Provider mapping" hint="Locked mappings aren't changed by syncs. Saving ids locks the mapping.">
        <div className="space-y-2">
          <button className="btn btn-sm" disabled={busy !== null}
            onClick={() => change("lock", { mapping_locked: series.mapping_locked ? 0 : 1 }, series.mapping_locked ? "Mapping unlocked" : "Mapping locked")}>
            {series.mapping_locked ? <Unlock className="h-3.5 w-3.5" /> : <Lock className="h-3.5 w-3.5" />}
            {series.mapping_locked ? "Unlock mapping" : "Lock mapping"}
          </button>
          <div className="grid grid-cols-2 gap-2">
            <label className="space-y-1 text-xs text-stone-400">
              Audible series ASIN
              <input className={cls("input w-full font-mono", !asinValid && "border-red-600")} value={asin} onChange={(e) => setAsin(e.target.value)} placeholder="B0XXXXXXXX" />
            </label>
            <label className="space-y-1 text-xs text-stone-400">
              Hardcover series id
              <input className={cls("input w-full font-mono", !hcValid && "border-red-600")} value={hcId} onChange={(e) => setHcId(e.target.value)} inputMode="numeric" />
            </label>
          </div>
          <button className="btn btn-sm" disabled={busy !== null || !asinValid || !hcValid} onClick={saveIds}>
            {busy === "ids" && <Spinner className="h-3.5 w-3.5" />} Save ids
          </button>
          <div className="text-xs text-stone-500">Provider mode: {series.provider_mode} · last synced {fmtTimestamp(series.last_synced_at)}</div>
        </div>
      </Field>

      <Field label="Aliases" hint="Other names this series goes by, one per line. Helps match ABS and providers.">
        <textarea className="input h-24 w-full font-mono text-xs" value={aliases} onChange={(e) => setAliases(e.target.value)} />
        <button className="btn btn-sm mt-2" disabled={busy !== null} onClick={saveAliases}>
          {busy === "aliases" && <Spinner className="h-3.5 w-3.5" />} Save aliases
        </button>
      </Field>
    </div>
  );
}

// -- audit ------------------------------------------------------------------------------------------

function AuditTab({ series }: { series: SeriesDetail }) {
  const bookIds = new Set(series.books.map((b) => b.id));
  const titles = new Map(series.books.map((b) => [b.id, b.title]));
  const { data, error, loading, reload } = useLoad(async () => {
    const own = await api.get<AuditRow[]>("/api/audit", { entity_type: "series", entity_id: series.id, limit: 200 });
    // Book changes in this series: the audit API filters by one entity, so read recent book rows.
    const books = await api.get<AuditRow[]>("/api/audit", { entity_type: "book", limit: 200 });
    return [...own, ...books.filter((r) => bookIds.has(r.entity_id))].sort((a, b) => b.id - a.id);
  }, [series.id]);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  if (!data?.length) return <Empty>No changes recorded for this series yet.</Empty>;
  return (
    <>
    <p className="px-5 pt-3 text-xs text-stone-500">Series changes, plus changes to its books among the 200 most recent book changes.</p>
    <table className="w-full text-sm">
      <thead className="text-left text-xs uppercase tracking-wide text-stone-500">
        <tr className="border-b border-stone-800">
          <th className="px-5 py-2">When</th>
          <th className="py-2 pr-3">What</th>
          <th className="py-2 pr-3">Change</th>
          <th className="py-2 pr-5">Who</th>
        </tr>
      </thead>
      <tbody className="divide-y divide-stone-800/70">
        {data.map((r) => (
          <tr key={r.id}>
            <td className="whitespace-nowrap px-5 py-2 text-xs text-stone-400">{fmtTimestamp(r.changed_at)}</td>
            <td className="py-2 pr-3">
              <div className="text-stone-200">{r.field.replace(/_/g, " ")}</div>
              {r.entity_type === "book" && <div className="text-xs text-stone-500">{titles.get(r.entity_id)}</div>}
            </td>
            <td className="py-2 pr-3 text-xs">
              <span className="text-stone-500">{r.old_value ?? "—"}</span> → <span className="text-stone-200">{r.new_value ?? "—"}</span>
            </td>
            <td className="py-2 pr-5 text-xs text-stone-400">{r.actor}</td>
          </tr>
        ))}
      </tbody>
    </table>
    </>
  );
}
