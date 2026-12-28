import { Download, KeyRound, Play, Plus, RefreshCw, RotateCcw, ShieldCheck, Trash2, UserCheck } from "lucide-react";
import { useState } from "react";
import { api, type BackupStatus, type MamError, type NotificationRow, type Profile, type SettingMeta, type Stats, type VmBackup, type VmJob, VM_JOBS } from "../api";
import { useApp } from "../context";
import { cls, fmtTimestamp, relativeAge } from "../util";
import { Drawer, Empty, ErrorBox, Field, Loading, Section, Spinner, Tabs, errorText, useAction, useLoad, useToast } from "./ui";

type Tab = "keys" | "profiles" | "notifications" | "system";

export function SettingsDrawer({ onClose, onProfilesChanged, initialTab = "keys" }: {
  onClose: () => void;
  onProfilesChanged: () => void;
  initialTab?: Tab;
}) {
  const [tab, setTab] = useState<Tab>(initialTab);
  return (
    <Drawer title="Settings" onClose={onClose} wide>
      <Tabs
        value={tab}
        onChange={setTab}
        tabs={[
          { id: "keys", label: "Keys" },
          { id: "profiles", label: "Profiles" },
          { id: "notifications", label: "Notifications" },
          { id: "system", label: "Jobs & backups" },
        ]}
      />
      {tab === "keys" && <KeysPanel />}
      {tab === "profiles" && <ProfilesPanel onChanged={onProfilesChanged} />}
      {tab === "notifications" && <NotificationsPanel />}
      {tab === "system" && <SystemPanel />}
    </Drawer>
  );
}

const SOURCE_LABEL = { db: "Saved here", env: "From .env", none: "Not set" } as const;

// -- keys -------------------------------------------------------------------------------------------

function KeysPanel() {
  const { data, error, loading, reload } = useLoad(() => api.get<SettingMeta[]>("/api/settings"), []);
  if (loading && !data) return <Loading />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const secrets = (data ?? []).filter((s) => s.secret);
  return (
    <div>
      <p className="px-5 pt-4 text-sm text-stone-400">
        Keys are write-only: the server never sends a saved key back. A key saved here wins over the .env value;
        clearing it goes back to .env.
      </p>
      <ul className="divide-y divide-stone-800/70">
        {secrets.map((s) => (
          <KeyRow key={s.key} meta={s} onSaved={reload} />
        ))}
      </ul>
      <ExportPanel />
    </div>
  );
}

function KeyRow({ meta, onSaved }: { meta: SettingMeta; onSaved: () => void }) {
  const [value, setValue] = useState("");
  const { busy, run } = useAction();
  const testable = meta.key !== "WEBHOOK_URL" || value.trim() !== "";

  async function save(test: boolean) {
    const ok = await run(test ? "test" : "save", () => api.put(`/api/settings/${meta.key}`, { value: value.trim(), test }),
      test ? `${meta.key} tested and saved` : `${meta.key} saved`);
    if (ok) {
      setValue("");
      onSaved();
    }
  }

  return (
    <li className="space-y-2 px-5 py-4">
      <div className="flex items-center justify-between gap-2">
        <div>
          <div className="font-mono text-sm text-stone-100">{meta.key}</div>
          <div className="text-xs text-stone-500">{meta.description}</div>
        </div>
        <div className="text-right text-xs">
          <span className={cls("badge", meta.configured ? "bg-emerald-900/60 text-emerald-200" : "bg-stone-800 text-stone-400")}>
            {meta.configured ? SOURCE_LABEL[meta.source] : "Not set"}
          </span>
          {meta.last_verified_at && <div className="mt-1 text-stone-500">tested {relativeAge(meta.last_verified_at)}</div>}
        </div>
      </div>
      <div className="flex gap-2">
        <input
          type="password"
          autoComplete="off"
          className="input flex-1 font-mono"
          placeholder={meta.configured ? "•••••••• (enter a new value to replace)" : "Enter value"}
          value={value}
          onChange={(e) => setValue(e.target.value)}
        />
        <button className="btn btn-primary" disabled={busy !== null || !value.trim() || !testable} onClick={() => save(true)}>
          {busy === "test" ? <Spinner /> : <ShieldCheck className="h-4 w-4" />} Test &amp; Save
        </button>
        {meta.source === "db" && (
          <button
            className="btn"
            title="Forget the value saved here; the .env value applies again"
            disabled={busy !== null}
            onClick={async () => {
              if (await run("clear", () => api.del(`/api/settings/${meta.key}`), `${meta.key} cleared`)) onSaved();
            }}
          >
            <RotateCcw className="h-4 w-4" />
          </button>
        )}
      </div>
    </li>
  );
}

function ExportPanel() {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  async function exportJson() {
    setBusy(true);
    try {
      const data = await api.get<unknown>("/api/export/overrides");
      const blob = new Blob([JSON.stringify(data, null, 2)], { type: "application/json" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `series-tracker-overrides-${new Date().toISOString().slice(0, 10)}.json`;
      a.click();
      setTimeout(() => URL.revokeObjectURL(url), 1000);
    } catch (e) {
      toast(errorText(e), "error");
    } finally {
      setBusy(false);
    }
  }
  return (
    <Section title="Export">
      <p className="mb-2 text-sm text-stone-400">Every choice made in the UI (tracking, editions, ignores, aliases, followed narrators), no secrets.</p>
      <button className="btn" onClick={exportJson} disabled={busy}>
        {busy ? <Spinner /> : <Download className="h-4 w-4" />} Export overrides JSON
      </button>
    </Section>
  );
}

// -- profiles ---------------------------------------------------------------------------------------

function ProfilesPanel({ onChanged }: { onChanged: () => void }) {
  const { data, error, loading, reload } = useLoad(() => api.get<Profile[]>("/api/profiles"), []);
  const { busy, run } = useAction();
  const toast = useToast();
  const [name, setName] = useState("");
  const [token, setToken] = useState("");
  const [confirmDelete, setConfirmDelete] = useState<string | null>(null);

  async function add() {
    const ok = await run("add", () => api.post("/api/profiles", { display_name: name.trim(), token: token.trim() }), `Added ${name.trim()}`);
    if (ok) {
      setName("");
      setToken("");
      reload();
      onChanged();
    }
  }

  async function test(p: Profile) {
    try {
      const r = await api.post<{ ok: boolean; error?: string; abs_username?: string }>(`/api/profiles/${p.id}/test`);
      toast(r.ok ? `${p.display_name}: token works (ABS user ${r.abs_username ?? "?"})` : `${p.display_name}: ${r.error}`, r.ok ? "ok" : "error");
      reload();
    } catch (e) {
      toast(errorText(e), "error");
    }
  }

  async function remove(p: Profile) {
    if (await run(`del:${p.id}`, () => api.del(`/api/profiles/${p.id}`), `Removed ${p.display_name}`)) {
      setConfirmDelete(null);
      reload();
      onChanged();
    }
  }

  return (
    <div>
      {loading && !data && <Loading />}
      {error && <ErrorBox error={error} retry={reload} />}
      {data && data.length === 0 && <Empty>No profiles yet. The default profile appears after the first ABS sync.</Empty>}
      <ul className="divide-y divide-stone-800/70">
        {data?.map((p) => (
          <li key={p.id} className="flex items-center gap-3 px-5 py-3">
            <div className="min-w-0 flex-1">
              <div className="flex items-center gap-2 text-sm text-stone-100">
                {p.display_name}
                {p.is_default ? <span className="badge bg-stone-800 text-stone-300">default</span> : null}
              </div>
              <div className="text-xs text-stone-500">
                {p.is_default ? "Uses ABS_API_TOKEN" : p.has_stored_token ? "Token stored (encrypted)" : "No token"}
                {p.last_verified_at && <> · tested {relativeAge(p.last_verified_at)}</>}
              </div>
            </div>
            <button className="btn btn-sm" onClick={() => test(p)}>
              <UserCheck className="h-3.5 w-3.5" /> Test
            </button>
            {!p.is_default &&
              (confirmDelete === p.id ? (
                <span className="flex gap-1">
                  <button className="btn btn-sm border-red-700 text-red-300" disabled={busy !== null} onClick={() => remove(p)}>
                    {busy === `del:${p.id}` && <Spinner className="h-3.5 w-3.5" />} Remove
                  </button>
                  <button className="btn btn-ghost btn-sm" onClick={() => setConfirmDelete(null)}>
                    Cancel
                  </button>
                </span>
              ) : (
                <button className="btn btn-sm" onClick={() => setConfirmDelete(p.id)} aria-label={`Remove ${p.display_name}`}>
                  <Trash2 className="h-3.5 w-3.5" />
                </button>
              ))}
          </li>
        ))}
      </ul>
      <Section title="Add a family member">
        <div className="space-y-2">
          <input className="input w-full" placeholder="Name shown in the profile switcher" value={name} onChange={(e) => setName(e.target.value)} />
          <input
            type="password"
            autoComplete="off"
            className="input w-full font-mono"
            placeholder="Their Audiobookshelf API token"
            value={token}
            onChange={(e) => setToken(e.target.value)}
          />
          <p className="text-xs text-stone-500">
            In Audiobookshelf: Settings → Users → their user → API token. The token is tested against ABS, then stored encrypted.
          </p>
          <button className="btn btn-primary" disabled={busy !== null || !name.trim() || token.trim().length < 8} onClick={add}>
            {busy === "add" ? <Spinner /> : <Plus className="h-4 w-4" />} Test &amp; add
          </button>
        </div>
      </Section>
    </div>
  );
}

// -- notifications ----------------------------------------------------------------------------------

function NotificationsPanel() {
  const settings = useLoad(() => api.get<SettingMeta[]>("/api/settings"), []);
  const [status, setStatus] = useState<"failed" | "queued" | "sent">("failed");
  const list = useLoad(() => api.get<NotificationRow[]>("/api/notifications", { status, limit: 100 }), [status]);
  const { busy, run } = useAction();
  const app = useApp();

  const byKey = Object.fromEntries((settings.data ?? []).map((s) => [s.key, s]));
  const webhook = byKey.WEBHOOK_URL;

  async function retry(n: NotificationRow) {
    if (await run(n.id, () => api.post(`/api/notifications/${n.id}/retry`), "Queued to send again")) {
      list.reload();
      app.changed();
    }
  }

  return (
    <div>
      {settings.error && <ErrorBox error={settings.error} retry={settings.reload} />}
      {settings.data && (
        <Section title="Delivery">
          <div className="space-y-4">
            <div className="text-sm text-stone-400">
              Webhook:{" "}
              <span className={webhook?.configured ? "text-emerald-300" : "text-orange-300"}>
                {webhook?.configured ? SOURCE_LABEL[webhook.source] : "not set (Keys tab)"}
              </span>
            </div>
            <PrefRow meta={byKey.NOTIFY_MODE} onSaved={settings.reload} kind="mode" />
            <PrefRow meta={byKey.QUIET_HOURS} onSaved={settings.reload} kind="text" placeholder="22:00-07:00" hint="Local time. Instant alerts wait until the end of quiet hours. Clear the box and save to switch quiet hours off." />
            <PrefRow meta={byKey.DIGEST_CRON} onSaved={settings.reload} kind="text" placeholder="0 8 * * SUN" hint="Cron in local time: minute hour day month weekday. Default is Sundays at 8 AM." />
          </div>
        </Section>
      )}
      <Section
        title="Notification log"
        action={
          <div className="flex gap-1">
            {(["failed", "queued", "sent"] as const).map((s) => (
              <button key={s} className={cls("btn btn-sm capitalize", status === s && "btn-primary")} onClick={() => setStatus(s)}>
                {s}
              </button>
            ))}
          </div>
        }
      >
        {list.loading && !list.data && <Loading />}
        {list.error && <ErrorBox error={list.error} retry={list.reload} />}
        {list.data && list.data.length === 0 && <Empty>No {status} notifications.</Empty>}
        <ul className="divide-y divide-stone-800/70">
          {list.data?.map((n) => (
            <li key={n.id} className="flex items-start gap-3 py-2">
              <div className="min-w-0 flex-1">
                <div className="text-sm text-stone-100">{n.title}</div>
                <div className="text-xs text-stone-400">{n.body}</div>
                <div className="text-xs text-stone-500">
                  {fmtTimestamp(n.created_at)} · {n.attempts} attempt{n.attempts === 1 ? "" : "s"}
                  {n.next_attempt_at && n.delivery_status !== "sent" && <> · next try {fmtTimestamp(n.next_attempt_at)}</>}
                </div>
                {n.last_error && <div className="mt-0.5 text-xs text-red-300">{n.last_error}</div>}
              </div>
              {(n.delivery_status === "failed" || n.delivery_status === "queued") && (
                <button className="btn btn-sm" disabled={busy !== null} onClick={() => retry(n)}>
                  {busy === n.id ? <Spinner className="h-3.5 w-3.5" /> : <RefreshCw className="h-3.5 w-3.5" />} Retry now
                </button>
              )}
            </li>
          ))}
        </ul>
      </Section>
    </div>
  );
}

function PrefRow({ meta, onSaved, kind, placeholder, hint }: {
  meta?: SettingMeta;
  onSaved: () => void;
  kind: "mode" | "text";
  placeholder?: string;
  hint?: string;
}) {
  const [value, setValue] = useState(meta?.value ?? "");
  const { busy, run } = useAction();
  if (!meta) return null;
  const dirty = value !== (meta.value ?? "");
  const save = async (v: string) => {
    if (await run("save", () => api.put(`/api/settings/${meta.key}`, { value: v, test: false }), `${meta.key} saved`)) onSaved();
    else if (kind === "mode") setValue(meta.value ?? "");
  };
  return (
    <Field label={meta.key.replace(/_/g, " ").toLowerCase()} hint={hint ?? meta.description}>
      {kind === "mode" ? (
        <div className="flex gap-1">
          {["instant", "digest", "hybrid"].map((m) => (
            <button key={m} className={cls("btn btn-sm capitalize", value === m && "btn-primary")} disabled={busy !== null}
              onClick={() => { setValue(m); if (m !== meta.value) save(m); }}>
              {m}
            </button>
          ))}
        </div>
      ) : (
        <div className="flex gap-2">
          <input className="input flex-1 font-mono" value={value} placeholder={placeholder} onChange={(e) => setValue(e.target.value)} />
          <button className="btn" disabled={busy !== null || !dirty} onClick={() => save(value.trim())}>
            {busy && <Spinner />} Save
          </button>
        </div>
      )}
    </Field>
  );
}

// -- jobs & backups ---------------------------------------------------------------------------------

const JOBS: { id: string; label: string; help: string }[] = [
  { id: "abs_sync", label: "ABS sync", help: "Read the library and listening progress from Audiobookshelf" },
  { id: "catalog_sync", label: "Catalog sync", help: "Look up every tracked series upstream (slow, about an hour)" },
  { id: "release_check", label: "Release check", help: "Move books whose date has come to Missing" },
  { id: "narrator_scan", label: "Narrator scan", help: "New titles from followed narrators" },
  { id: "health", label: "Provider health", help: "Probe every metadata provider" },
  { id: "flush", label: "Send queued alerts", help: "Deliver instant alerts that are due" },
  { id: "digest", label: "Send digest now", help: "Send the digest without waiting for its schedule" },
  { id: "backup", label: "Back up now", help: "Snapshot the database" },
  { id: "backup_verify", label: "Verify backup", help: "Restore the newest snapshot to a scratch file and check it" },
  { id: "usenet_sweep", label: "Usenet sweep", help: "Search Usenet for tonight's batch of missing books (runs at 03:05)" },
  { id: "mam_recent", label: "MyAnonamouse new uploads", help: "Match audiobooks uploaded since the last look against the missing books (runs at 06:25)" },
  { id: "mam_search", label: "MyAnonamouse slow search", help: "Search the next few missing books, if today's share isn't done yet (runs every half hour)" },
];

const VM_LEVEL = {
  green: ["OK", "bg-emerald-900/60 text-emerald-200"],
  amber: ["Warning", "bg-yellow-900/60 text-yellow-200"],
  red: ["Needs attention", "bg-red-900/60 text-red-200"],
  unknown: ["Not run yet", "bg-stone-800 text-stone-400"],
} as const;

function gb(bytes?: number | null): string {
  return bytes === null || bytes === undefined ? "?" : `${(bytes / 1e9).toFixed(bytes < 1e9 ? 2 : 1)} GB`;
}

function VmJobCard({ title, job }: { title: string; job: VmJob | null }) {
  if (!job) return null;
  const [label, style] = VM_LEVEL[job.level];
  return (
    <div className="rounded-md border border-stone-800 p-3">
      <div className="flex items-center gap-2">
        <span className="text-sm font-medium text-stone-100">{title}</span>
        <span className={cls("badge", style)}>{label}</span>
        {job.finished_at && <span className="ml-auto text-xs text-stone-500">ran {fmtTimestamp(job.finished_at)}</span>}
      </div>
      {job.message && <div className="mt-1 text-sm text-stone-300">{job.message}</div>}
      {job.alerts.length > 0 && (
        <ul className={cls("mt-1 list-disc pl-5 text-xs", job.level === "red" ? "text-red-200" : "text-yellow-200")}>
          {job.alerts.map((a, i) => (
            <li key={i}>{a}</li>
          ))}
        </ul>
      )}
      <div className="mt-1 text-xs text-stone-500">
        {job.last_success_at && <>Last success {fmtTimestamp(job.last_success_at)}</>}
        {job.stamp && <> · {job.kind === "deploy" ? "commit" : job.kind.endsWith("drill") || job.kind.endsWith("verify") ? "tested" : job.kind === "audiobooks" ? "run" : "folder"} {job.stamp}</>}
        {job.seedbox && (
          <>
            {" "}· {job.seedbox.databases ?? "?"} databases, {job.seedbox.media_files ?? "?"} media files ({gb(job.seedbox.media_bytes)}), {gb(job.seedbox.bucket_bytes)} in the bucket
          </>
        )}
        {job.audiobooks && (
          <>
            {" "}· {job.audiobooks.files ?? "?"} files ({gb(job.audiobooks.bytes)}) on the seedbox; {job.audiobooks.copied_files ?? 0} uploaded
            ({gb(job.audiobooks.copied_bytes)}), {job.audiobooks.deleted_files ?? 0} removed
            {job.audiobooks.complete === false && <>; not finished, continues next run</>}
          </>
        )}
        {job.verify && (
          <>
            {" "}· {job.verify.files ?? "?"} files ({gb(job.verify.bytes)}) compared
            {job.verify.differences ? <>, {job.verify.differences} different</> : null}
          </>
        )}
        {job.local_bytes !== undefined && job.local_bytes !== null && <> · {gb(job.local_bytes)} local</>}
        {job.offsite?.status && (
          <>
            {" "}· off-site {job.offsite.status}
            {job.offsite.total_bytes !== undefined && (
              <>
                , {gb(job.offsite.total_bytes)}
                {job.offsite.max_bytes !== undefined ? <> of {gb(job.offsite.max_bytes)} cap</> : " stored"}
              </>
            )}
          </>
        )}
      </div>
      {job.offsite && job.offsite.pruned_for_cap.length > 0 && (
        <div className="mt-1 text-xs text-amber-200">Removed to stay under the cap: {job.offsite.pruned_for_cap.join(", ")}</div>
      )}
    </div>
  );
}

function VmBackupSection() {
  const vm = useLoad(() => api.get<VmBackup>("/api/vm-backups/status"), []);
  if (vm.data && !vm.data.configured) return null;
  return (
    <Section title="Backups and deploys (VM, seedbox and audiobooks)" action={<button className="btn btn-ghost btn-sm" onClick={vm.reload}><RefreshCw className="h-4 w-4" /></button>}>
      {vm.loading && !vm.data && <Loading />}
      {vm.error && <ErrorBox error={vm.error} retry={vm.reload} />}
      {vm.data?.error && <ErrorBox error={vm.data.error} />}
      {vm.data && !vm.data.error && (
        <div className="space-y-2">
          {VM_JOBS.map(([k, title]) => (
            <VmJobCard key={k} title={title} job={vm.data![k] ?? null} />
          ))}
        </div>
      )}
    </Section>
  );
}

const MAM_KIND: Record<string, string> = { recent: "New uploads", rolling: "Slow search", manual: "Check from a book", test: "Key test" };

function MamErrorSection() {
  const app = useApp();
  const { busy, run } = useAction();
  const off = app.mam?.off;
  const errors = useLoad(() => api.get<MamError[]>("/api/mam/errors"), []);
  return (
    <Section title="MyAnonamouse errors" action={<button className="btn btn-ghost btn-sm" onClick={errors.reload} aria-label="Reload"><RefreshCw className="h-4 w-4" /></button>}>
      {off && (
        <div className="mb-3 space-y-2 rounded-md border border-red-900/60 bg-red-950/40 px-3 py-2 text-sm text-red-200">
          <div>
            Turned off {fmtTimestamp(off.since)}: {off.reason}. Nothing is sent to the site until you turn it back on. The error
            count then starts from zero.
          </div>
          <button className="btn btn-sm" disabled={busy !== null}
            onClick={async () => { if (await run("resume", () => api.post("/api/mam/resume"), "MyAnonamouse search is back on")) app.changed(); }}>
            {busy ? <Spinner className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />} Turn back on
          </button>
        </div>
      )}
      {errors.loading && !errors.data && <Loading />}
      {errors.error && <ErrorBox error={errors.error} retry={errors.reload} />}
      {errors.data?.length === 0 && <Empty>No errors in the last 90 days.</Empty>}
      <ul className="divide-y divide-stone-800/70">
        {errors.data?.map((e) => (
          <li key={e.id} className="py-1.5 text-xs">
            <div className="flex gap-2 text-stone-500">
              <span className="text-stone-300">{MAM_KIND[e.kind] ?? e.kind}</span>
              <span className="ml-auto">{fmtTimestamp(e.occurred_at)}</span>
            </div>
            <div className="break-words text-red-300">{e.message}</div>
          </li>
        ))}
      </ul>
    </Section>
  );
}

function SystemPanel() {
  const app = useApp();
  const backup = useLoad(() => api.get<BackupStatus & { recent_checks: { id: number; snapshot_file: string; checked_at: string; status: string; error_message: string | null }[] }>("/api/backups/status"), []);
  const stats = useLoad(() => api.get<Stats>("/api/dashboard/stats"), []);
  const failed = new Map((stats.data?.last_runs ?? []).filter((r) => r.status === "failed").map((r) => [r.job_type, r]));
  const { busy, run } = useAction();
  return (
    <div>
      <Section title="Run a job now">
        <ul className="space-y-2">
          {JOBS.map((j) => (
            <li key={j.id} className="flex items-center gap-3">
              <div className="min-w-0 flex-1">
                <div className="text-sm text-stone-100">{j.label}</div>
                <div className="text-xs text-stone-500">{j.help}</div>
                {failed.has(j.id) && (
                  <div className="line-clamp-3 break-words text-xs text-red-300">
                    Last run failed {fmtTimestamp(failed.get(j.id)!.finished_at)}{failed.get(j.id)!.error && <>: {failed.get(j.id)!.error}</>}
                  </div>
                )}
              </div>
              <button className="btn btn-sm" disabled={busy !== null}
                onClick={() => run(j.id, async () => {
                  await api.post("/api/sync/trigger", { job: j.id });
                  stats.setData((s) => s && { ...s, last_runs: s.last_runs.filter((r) => r.job_type !== j.id) });
                }, `${j.label} started`)}>
                {busy === j.id ? <Spinner className="h-3.5 w-3.5" /> : <Play className="h-3.5 w-3.5" />} Run
              </button>
            </li>
          ))}
        </ul>
      </Section>
      {app.mam && <MamErrorSection />}
      <VmBackupSection />
      <Section title="Tracker database backups" action={<button className="btn btn-ghost btn-sm" onClick={backup.reload}><RefreshCw className="h-4 w-4" /></button>}>
        {backup.loading && !backup.data && <Loading />}
        {backup.error && <ErrorBox error={backup.error} retry={backup.reload} />}
        {backup.data && (
          <div className="space-y-3 text-sm">
            <div className="flex items-center gap-2">
              <KeyRound className="h-4 w-4 text-stone-500" />
              Newest snapshot: <span className="text-stone-100">{backup.data.newest_snapshot ?? "none"}</span>
              {backup.data.snapshot_age_days !== null && <span className="text-stone-500">({backup.data.snapshot_age_days} days old)</span>}
            </div>
            {backup.data.recent_checks.length === 0 ? (
              <Empty>No restore checks yet. They run every Sunday.</Empty>
            ) : (
              <ul className="divide-y divide-stone-800/70">
                {backup.data.recent_checks.map((c) => (
                  <li key={c.id} className="flex items-center gap-2 py-1.5 text-xs">
                    <span className={cls("badge", c.status === "passed" ? "bg-emerald-900/60 text-emerald-200" : "bg-red-900/60 text-red-200")}>{c.status}</span>
                    <span className="text-stone-300">{c.snapshot_file}</span>
                    <span className="ml-auto text-stone-500">{fmtTimestamp(c.checked_at)}</span>
                    {c.error_message && <span className="text-red-300">{c.error_message}</span>}
                  </li>
                ))}
              </ul>
            )}
          </div>
        )}
      </Section>
    </div>
  );
}
