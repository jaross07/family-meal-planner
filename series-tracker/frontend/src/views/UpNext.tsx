import { Clock, Download, Headphones } from "lucide-react";
import { api, type RemovalTargets, type UpNextSeries } from "../api";
import { Empty, ErrorBox, Loading, useLoad } from "../components/ui";
import { NoLongerWantedButton } from "../components/Removal";
import { useApp } from "../context";
import { cls, fmtDate, relativeAge, seqLabel } from "../util";

const ACTION = {
  listen: { label: "Listen next", icon: Headphones, style: "bg-emerald-900/60 text-emerald-200" },
  get: { label: "Get next", icon: Download, style: "bg-red-900/60 text-red-200" },
  wait: { label: "Waiting", icon: Clock, style: "bg-amber-900/60 text-amber-200" },
} as const;

export function UpNextView() {
  const app = useApp();
  const { data, error, loading, reload } = useLoad(
    () => api.get<{ profile_id: string | null; series: UpNextSeries[] }>("/api/up-next", { profile_id: app.profileId, limit: 40 }),
    [app.profileId, app.version],
  );
  const removals = useLoad(() => api.get<RemovalTargets>("/api/removals/targets"), [app.version]);
  if (loading && !data) return <Loading what="active series" />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  if (!data || data.profile_id === null) return <Empty>No listening profile yet. Add one in Settings → Profiles.</Empty>;
  if (data.series.length === 0)
    return <Empty>Nothing listened to in the last 120 days on this profile. Progress comes from the ABS sync.</Empty>;

  return (
    <div className="grid gap-3 p-4 sm:grid-cols-2 xl:grid-cols-3">
      {data.series.map((s) => {
        const action = s.next ? ACTION[s.next.action] : null;
        const notWanted = (b: { id: string; title: string; on_server: number }) =>
          removals.data && !removals.data.series[s.series_id] && (b.on_server || removals.data.books[b.id]) ? (
            <span className="relative z-10 shrink-0">
              <NoLongerWantedButton compact kind="book" id={b.id} title={b.title} target={removals.data.books[b.id]} onChange={removals.reload} />
            </span>
          ) : null;
        return (
          <div key={s.series_id} className="card relative p-4 text-left hover:border-stone-600">
            {/* Covers the card, so all of it opens the series except the buttons above it. */}
            <button className="absolute inset-0 rounded-[inherit]" aria-label={`Open ${s.series_title}`} onClick={() => app.openSeries(s.series_id)} />
            <div className="flex items-start justify-between gap-2">
              <div className="min-w-0">
                <div className="truncate font-medium text-stone-100">{s.series_title}</div>
                <div className="truncate text-sm text-stone-500">{s.author_name}</div>
              </div>
              <span className="shrink-0 text-xs text-stone-500">{relativeAge(new Date(s.last_listened_at).toISOString())}</span>
            </div>
            {s.listening && (
              <div className="mt-3">
                <div className="text-xs text-stone-500">Listening</div>
                <div className="flex items-center gap-2">
                  <span className="min-w-0 flex-1 truncate text-sm">
                    {seqLabel(s.listening.sequence)} {s.listening.title}
                  </span>
                  {notWanted(s.listening)}
                </div>
                <div className="mt-1 h-1.5 overflow-hidden rounded bg-stone-800">
                  <div className="h-full bg-amber-500" style={{ width: `${Math.round(s.listening.progress * 100)}%` }} />
                </div>
              </div>
            )}
            <div className="mt-3">
              {s.next && action ? (
                <div className="flex items-center gap-2">
                  <span className={cls("badge", action.style)}>
                    <action.icon className="h-3 w-3" /> {action.label}
                  </span>
                  <span className="min-w-0 flex-1 truncate text-sm">
                    {seqLabel(s.next.sequence)} {s.next.title}
                  </span>
                  {s.next.id !== s.listening?.id && notWanted(s.next)}
                  {s.next.action === "wait" && (
                    <span className="ml-auto shrink-0 text-xs text-stone-400">{fmtDate(s.next.release_date)}</span>
                  )}
                </div>
              ) : (
                <div className="text-sm text-stone-500">Caught up: no later book known.</div>
              )}
            </div>
          </div>
        );
      })}
    </div>
  );
}
