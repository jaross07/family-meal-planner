import { ExternalLink, EyeOff } from "lucide-react";
import { api, type HygieneRow } from "../api";
import { Empty, ErrorBox, Loading, Spinner, useAction, useLoad } from "../components/ui";

const LABELS: Record<string, [string, string]> = {
  missing_asin: ["Missing ASIN", "Without an ASIN the tracker matches by title only, which is less reliable."],
  missing_series: ["No series", "The book has no series in ABS, so it can't count toward a series."],
  unparseable_sequence: ["Unreadable sequence", "The series number isn't a number (for example “Book One”)."],
  duplicate_asin: ["Duplicate ASIN", "Two library items share one ASIN; one is probably a duplicate."],
};

/** Safe link target: only http(s) URLs from the server's ABS_URL. */
function safeHref(url: string | null): string | null {
  if (!url) return null;
  try {
    const u = new URL(url);
    return u.protocol === "https:" || u.protocol === "http:" ? u.toString() : null;
  } catch {
    return null;
  }
}

export function HygieneView() {
  const { data, error, loading, reload, setData } = useLoad(
    () => api.get<{ counts: Record<string, number>; issues: Record<string, HygieneRow[]> }>("/api/hygiene"),
    [],
  );
  const { busy, run } = useAction();

  async function dismiss(row: HygieneRow) {
    const ok = await run(row.abs_item_id + row.issue, () => api.post(`/api/hygiene/${encodeURIComponent(row.abs_item_id)}/dismiss`), "Dismissed");
    if (ok) {
      // Dismissing hides every issue for that library item.
      setData((d) => {
        if (!d) return d;
        const issues: Record<string, HygieneRow[]> = {};
        const counts: Record<string, number> = {};
        for (const [k, rows] of Object.entries(d.issues)) {
          const left = rows.filter((r) => r.abs_item_id !== row.abs_item_id);
          if (left.length) {
            issues[k] = left;
            counts[k] = left.length;
          }
        }
        return { issues, counts };
      });
    }
  }

  if (loading && !data) return <Loading what="library issues" />;
  if (error) return <ErrorBox error={error} retry={reload} />;
  const groups = Object.entries(data?.issues ?? {});
  if (!groups.length) return <Empty>No library metadata issues. Audiobookshelf looks tidy.</Empty>;

  return (
    <div className="space-y-4 p-4">
      <p className="text-sm text-stone-400">
        Fix these in Audiobookshelf; the next ABS sync picks up the change. Dismiss an item to hide all of its issues here.
      </p>
      {groups.map(([issue, rows]) => {
        const [label, help] = LABELS[issue] ?? [issue, ""];
        return (
          <section key={issue} className="card">
            <header className="border-b border-stone-800 px-3 py-2">
              <h3 className="text-sm font-semibold">
                {label} <span className="font-normal text-stone-500">({rows.length})</span>
              </h3>
              {help && <p className="text-xs text-stone-500">{help}</p>}
            </header>
            <ul className="max-h-96 divide-y divide-stone-800/70 overflow-y-auto">
              {rows.map((r) => {
                const href = safeHref(r.abs_link);
                return (
                  <li key={r.abs_item_id + issue} className="flex items-center gap-3 px-3 py-2">
                    <div className="min-w-0 flex-1">
                      <div className="truncate text-sm">{r.title}</div>
                      <div className="truncate text-xs text-stone-500">{r.author_name ?? "Unknown author"}</div>
                    </div>
                    {href && (
                      <a className="btn btn-sm" href={href} target="_blank" rel="noopener noreferrer">
                        <ExternalLink className="h-3.5 w-3.5" /> Open in ABS
                      </a>
                    )}
                    <button className="btn btn-sm" disabled={busy !== null} onClick={() => dismiss(r)}>
                      {busy === r.abs_item_id + issue ? <Spinner className="h-3.5 w-3.5" /> : <EyeOff className="h-3.5 w-3.5" />} Dismiss
                    </button>
                  </li>
                );
              })}
            </ul>
          </section>
        );
      })}
    </div>
  );
}
