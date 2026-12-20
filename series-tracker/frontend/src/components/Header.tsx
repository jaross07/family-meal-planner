import { BookAudio, BookOpen, Library, Loader2, Mic, Moon, ScanLine, Search, Settings, Sun, User } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { api, type AppHealth, type BackupStatus, type Profile, type ProviderHealth, type SearchHit, type VmBackup } from "../api";
import { cls, relativeAge } from "../util";
import { errorText, useToast } from "./ui";

const PROVIDER_LABEL: Record<string, string> = {
  abs: "ABS",
  audible: "Audible",
  audnexus: "Audnexus",
  hardcover: "Hardcover",
  apple_books: "Apple",
  abs_community: "Community",
  google_books: "Google",
};

const DOT = {
  healthy: "bg-emerald-500",
  ok: "bg-emerald-500",
  degraded: "bg-amber-500",
  broken: "bg-red-500",
  red: "bg-red-500",
  unknown: "bg-stone-500",
  green: "bg-emerald-500",
  amber: "bg-amber-500",
} as const;

function vmTitle(vm: VmBackup): string {
  if (vm.error) return vm.error;
  return (["backup", "drill"] as const)
    .map((k) => {
      const j = vm[k];
      if (!j) return "";
      const name = k === "backup" ? "Nightly backup" : "Restore drill";
      return `${name}: ${j.message ?? j.level}${j.finished_at ? ` (${relativeAge(j.finished_at)})` : ""}`;
    })
    .filter(Boolean)
    .join("\n");
}

export function HealthBar({ providers, backup, vm, app, onVmClick }: {
  providers: ProviderHealth[];
  backup: BackupStatus | null;
  vm: VmBackup | null;
  app: AppHealth | null;
  onVmClick: () => void;
}) {
  const running = app?.jobs.running ?? [];
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-stone-400">
      {providers.map((p) => (
        <span
          key={p.provider_name}
          className="inline-flex items-center gap-1"
          title={`${p.status}${p.error_message ? `: ${p.error_message}` : ""} · checked ${relativeAge(p.last_checked_at)}`}
        >
          <span className={cls("h-2 w-2 rounded-full", DOT[p.status])} />
          {PROVIDER_LABEL[p.provider_name] ?? p.provider_name}
        </span>
      ))}
      {providers.length === 0 && <span className="text-stone-500">No provider checks yet</span>}
      <span className="h-3 w-px bg-stone-700" />
      {backup && (
        <span
          className="inline-flex items-center gap-1"
          title={
            backup.status === "ok"
              ? `Restore check passed ${relativeAge(backup.last_check)}; newest snapshot ${backup.newest_snapshot}`
              : backup.status === "unknown"
                ? "No restore check has run yet"
                : `Backup needs attention: ${backup.error ?? (backup.snapshot_age_days !== null ? `newest snapshot is ${backup.snapshot_age_days} days old` : "last restore check failed or is old")}`
          }
        >
          <span className={cls("h-2 w-2 rounded-full", DOT[backup.status])} /> Tracker DB
        </span>
      )}
      {vm?.configured && (
        <button className="inline-flex items-center gap-1 hover:text-stone-200" title={vmTitle(vm)} onClick={onVmClick}>
          <span className={cls("h-2 w-2 rounded-full", DOT[vm.level])} /> VM backup
        </button>
      )}
      {app && !app.database.ok && (
        <span className="inline-flex items-center gap-1 text-red-300">
          <span className="h-2 w-2 rounded-full bg-red-500" /> Database: {app.database.error}
        </span>
      )}
      {app && app.scheduler.enabled && !app.scheduler.running && (
        <span className="inline-flex items-center gap-1 text-red-300">
          <span className="h-2 w-2 rounded-full bg-red-500" /> Scheduler stopped
        </span>
      )}
      {running.length > 0 && (
        <span className="inline-flex items-center gap-1 text-sky-300">
          <Loader2 className="h-3 w-3 animate-spin" /> {running.join(", ").replace(/_/g, " ")}
        </span>
      )}
    </div>
  );
}

const HIT_ICON = { author: User, series: Library, book: BookOpen, narrator: Mic } as const;

export function SearchBox({ onPick }: { onPick: (hit: SearchHit) => void }) {
  const [q, setQ] = useState("");
  const [hits, setHits] = useState<SearchHit[]>([]);
  const [open, setOpen] = useState(false);
  const [active, setActive] = useState(0);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const text = q.trim();
    if (!text) {
      setHits([]);
      return;
    }
    let live = true;
    const t = setTimeout(async () => {
      try {
        const r = await api.get<SearchHit[]>("/api/search", { q: text, limit: 15 });
        if (live) {
          setHits(r);
          setActive(0);
          setOpen(true);
        }
      } catch {
        if (live) setHits([]);
      }
    }, 200);
    return () => {
      live = false;
      clearTimeout(t);
    };
  }, [q]);

  useEffect(() => {
    const close = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    document.addEventListener("mousedown", close);
    return () => document.removeEventListener("mousedown", close);
  }, []);

  const pick = (h: SearchHit) => {
    setOpen(false);
    setQ("");
    onPick(h);
  };

  return (
    <div ref={box} className="relative w-full max-w-md">
      <Search className="pointer-events-none absolute left-2.5 top-2 h-4 w-4 text-stone-500" />
      <input
        className="input w-full pl-8"
        placeholder="Search authors, series, books, narrators"
        value={q}
        onChange={(e) => setQ(e.target.value)}
        onFocus={() => hits.length && setOpen(true)}
        onKeyDown={(e) => {
          if (e.key === "ArrowDown") setActive((a) => Math.min(a + 1, hits.length - 1));
          else if (e.key === "ArrowUp") setActive((a) => Math.max(a - 1, 0));
          else if (e.key === "Enter" && hits[active]) pick(hits[active]);
          else if (e.key === "Escape") setOpen(false);
        }}
        aria-label="Search"
      />
      {open && q.trim() && (
        <ul className="absolute z-30 mt-1 max-h-96 w-full overflow-y-auto rounded-md border border-stone-700 bg-stone-900 shadow-xl">
          {hits.length === 0 && <li className="px-3 py-2 text-sm text-stone-500">No matches</li>}
          {hits.map((h, i) => {
            const Icon = HIT_ICON[h.entity_type] ?? BookAudio;
            const main = h.entity_type === "book" ? h.book_title : h.entity_type === "series" ? h.series_title : h.entity_type === "narrator" ? h.narrator : h.author_name;
            const sub = h.entity_type === "book" ? [h.series_title, h.author_name].filter(Boolean).join(" · ") : h.entity_type === "series" ? h.author_name : h.entity_type;
            return (
              <li key={`${h.entity_type}:${h.entity_id}`}>
                <button
                  className={cls("flex w-full items-center gap-2 px-3 py-2 text-left", i === active ? "bg-stone-800" : "hover:bg-stone-800")}
                  onMouseEnter={() => setActive(i)}
                  onClick={() => pick(h)}
                >
                  <Icon className="h-4 w-4 shrink-0 text-stone-500" />
                  <span className="min-w-0">
                    <span className="block truncate text-sm text-stone-100">{main}</span>
                    <span className="block truncate text-xs text-stone-500">{sub}</span>
                  </span>
                </button>
              </li>
            );
          })}
        </ul>
      )}
    </div>
  );
}

export function ScanButton({ running, onStarted }: { running: boolean; onStarted: () => void }) {
  const toast = useToast();
  const [busy, setBusy] = useState(false);
  return (
    <button
      className="btn"
      disabled={busy || running}
      title="Read the Audiobookshelf library now"
      onClick={async () => {
        setBusy(true);
        try {
          await api.post("/api/abs/scan");
          toast("ABS scan started");
          onStarted();
        } catch (e) {
          toast(errorText(e), "error");
        } finally {
          setBusy(false);
        }
      }}
    >
      {busy || running ? <Loader2 className="h-4 w-4 animate-spin" /> : <ScanLine className="h-4 w-4" />}
      <span className="hidden md:inline">{running ? "Scanning…" : "Scan ABS"}</span>
    </button>
  );
}

export function ProfileSwitcher({ profiles, value, onChange }: { profiles: Profile[]; value: string | null; onChange: (id: string) => void }) {
  const active = profiles.filter((p) => p.active);
  if (active.length === 0) return null;
  return (
    <label className="flex items-center gap-1.5 text-sm" title="Whose listening drives Up Next">
      <User className="h-4 w-4 text-stone-500" />
      <select className="input py-1" value={value ?? ""} onChange={(e) => onChange(e.target.value)} aria-label="Profile">
        {active.map((p) => (
          <option key={p.id} value={p.id}>
            {p.display_name}
          </option>
        ))}
      </select>
    </label>
  );
}

export function SettingsButton({ onClick, alert }: { onClick: () => void; alert: boolean }) {
  return (
    <button className="btn relative" onClick={onClick} aria-label="Settings">
      <Settings className="h-4 w-4" />
      {alert && <span className="absolute -right-0.5 -top-0.5 h-2.5 w-2.5 rounded-full bg-red-500" title="Failed notifications" />}
    </button>
  );
}

export function ThemeButton({ dark, onClick }: { dark: boolean; onClick: () => void }) {
  return (
    <button className="btn" onClick={onClick} aria-label={dark ? "Switch to light mode" : "Switch to dark mode"} title={dark ? "Light mode" : "Dark mode"}>
      {dark ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
    </button>
  );
}
