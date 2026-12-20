import { ArrowRight } from "lucide-react";
import { api, type DateHistory as History } from "../api";
import { fmtDate, fmtTimestamp } from "../util";
import { Empty, ErrorBox, Loading, Modal, useLoad } from "./ui";

export function DateHistoryModal({ bookId, onClose }: { bookId: string; onClose: () => void }) {
  const { data, error, loading, reload } = useLoad(() => api.get<History>(`/api/books/${bookId}/date-history`), [bookId]);
  return (
    <Modal title={data ? `Release date history: ${data.title}` : "Release date history"} onClose={onClose}>
      {loading && !data && <Loading />}
      {error && <ErrorBox error={error} retry={reload} />}
      {data && (
        <>
          <p className="mb-3 text-sm text-stone-400">
            Current date <span className="text-stone-100">{fmtDate(data.release_date)}</span>
            {data.slip_count > 0 && <> · moved {data.slip_count}×</>}
          </p>
          {data.history.length === 0 ? (
            <Empty>No date changes recorded.</Empty>
          ) : (
            <ol className="relative ml-2 border-l border-stone-700">
              {data.history.map((h, i) => (
                <li key={i} className="mb-4 ml-4">
                  <span className="absolute -left-1.5 mt-1.5 h-3 w-3 rounded-full border border-stone-900 bg-amber-500" />
                  <div className="flex flex-wrap items-center gap-2 text-sm">
                    {h.old_date === null ? (
                      <span className="text-stone-300">First date: {fmtDate(h.new_date)}</span>
                    ) : (
                      <>
                        <span className="text-stone-400 line-through">{fmtDate(h.old_date)}</span>
                        <ArrowRight className="h-3.5 w-3.5 text-stone-500" />
                        <span className="text-stone-100">{fmtDate(h.new_date)}</span>
                      </>
                    )}
                  </div>
                  <div className="text-xs text-stone-500">
                    {fmtTimestamp(h.changed_at)}
                    {h.source_provider && <> · {h.source_provider}</>}
                  </div>
                </li>
              ))}
            </ol>
          )}
        </>
      )}
    </Modal>
  );
}
