import { Trash2, Undo2 } from "lucide-react";
import { useState } from "react";
import { api, type RemovalTarget } from "../api";
import { useApp } from "../context";
import { cls } from "../util";
import { Modal, Spinner, useAction } from "./ui";

/** "No longer wanted" on an owned book or a whole series: opens a short form with an optional
 * note. When the book or series is already on the removal list, shows who marked it, and lets
 * them take it back. */
export function NoLongerWantedButton({
  kind,
  id,
  title,
  target,
  label = "No longer wanted",
  compact = false,
  onChange,
}: {
  kind: "book" | "series";
  id: string;
  title: string;
  target: RemovalTarget | undefined;
  label?: string;
  /** Icon only, for tight rows. */
  compact?: boolean;
  onChange: () => void;
}) {
  const app = useApp();
  const [open, setOpen] = useState(false);
  const [note, setNote] = useState("");
  const { busy, run } = useAction();

  if (target) {
    const canUndo = app.admin || (app.username !== null && app.username === target.requested_by);
    return (
      <span className="inline-flex items-center gap-1">
        <span className="badge bg-rose-950 text-rose-200" title={`On the removal list, marked by ${target.requested_by}`}>
          <Trash2 className="h-3 w-3" /> {compact ? "Marked" : <>Marked by {target.requested_by}</>}
        </span>
        {canUndo && (
          <button
            className="btn btn-ghost btn-sm"
            disabled={busy !== null}
            title="Take the mark back"
            aria-label="Take the mark back"
            onClick={async () => {
              if (await run("undo", () => api.del(`/api/removals/${target.id}`), "Taken off the removal list")) {
                onChange();
                app.changed();
              }
            }}
          >
            {busy ? <Spinner className="h-3.5 w-3.5" /> : <Undo2 className="h-3.5 w-3.5" />}
          </button>
        )}
      </span>
    );
  }

  async function submit() {
    const body = { kind, [kind === "book" ? "book_id" : "series_id"]: id, note: note.trim() || null };
    if (await run("mark", () => api.post("/api/removals", body), "Added to the removal list")) {
      setOpen(false);
      setNote("");
      onChange();
      app.changed();
    }
  }

  return (
    <>
      <button className={cls("btn btn-sm", compact && "btn-ghost")} onClick={() => setOpen(true)}
        title={kind === "series" ? "Mark the whole series as no longer wanted" : "Mark as no longer wanted"}
        aria-label={compact ? `Mark ${title} as no longer wanted` : undefined}>
        <Trash2 className="h-3.5 w-3.5" /> {!compact && label}
      </button>
      {open && (
        <Modal title={kind === "series" ? "Whole series no longer wanted" : "No longer wanted"} onClose={() => setOpen(false)}>
          <div className="space-y-3 text-sm">
            <p>
              <span className="font-medium text-stone-100">{title}</span>{" "}
              {kind === "series"
                ? "goes on the removal list with every book of it on the server. Once it's removed, the series stops being tracked."
                : "goes on the removal list."}{" "}
              Everyone can see the list, and an admin decides what to delete. Nothing is deleted yet.
            </p>
            <label className="block space-y-1 text-xs text-stone-400">
              Note (optional)
              <input
                className="input w-full"
                value={note}
                maxLength={500}
                autoFocus
                placeholder="For example: finished it, won't listen again"
                onChange={(e) => setNote(e.target.value)}
                onKeyDown={(e) => e.key === "Enter" && submit()}
              />
            </label>
            <div className="flex justify-end gap-2">
              <button className="btn" onClick={() => setOpen(false)}>
                Cancel
              </button>
              <button className="btn btn-primary" disabled={busy !== null} onClick={submit}>
                {busy && <Spinner className="h-3.5 w-3.5" />} Add to removal list
              </button>
            </div>
          </div>
        </Modal>
      )}
    </>
  );
}
