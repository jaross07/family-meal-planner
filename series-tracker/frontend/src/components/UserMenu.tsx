import { ChevronDown, LogOut, UserRound } from "lucide-react";
import { useEffect, useRef, useState } from "react";

/** The signed-in user's name in the header; clicking it opens a menu with Sign out under it. */
export function UserMenu({ username, admin, onSignOut }: { username: string | null; admin: boolean; onSignOut: () => void }) {
  const [open, setOpen] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const onDown = (e: MouseEvent) => {
      if (ref.current && !ref.current.contains(e.target as Node)) setOpen(false);
    };
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", onDown);
    document.addEventListener("keydown", onKey);
    return () => {
      document.removeEventListener("mousedown", onDown);
      document.removeEventListener("keydown", onKey);
    };
  }, [open]);

  return (
    <div className="relative" ref={ref}>
      <button
        className="btn btn-ghost"
        aria-haspopup="menu"
        aria-expanded={open}
        title={`Signed in as ${username ?? "?"}`}
        onClick={() => setOpen((v) => !v)}
      >
        <UserRound className="h-4 w-4" />
        <span className="max-w-[8rem] truncate text-xs text-stone-300">{username}</span>
        <ChevronDown className="h-3 w-3 text-stone-500" />
      </button>
      {open && (
        <div role="menu" className="absolute right-0 z-50 mt-1 w-48 rounded-md border border-stone-700 bg-stone-900 py-1 shadow-xl">
          <div className="border-b border-stone-800 px-3 py-2 text-xs text-stone-400">
            Signed in as <span className="text-stone-200">{username}</span>
            {admin && <div className="text-stone-500">Audiobookshelf admin</div>}
          </div>
          <button
            role="menuitem"
            className="flex w-full items-center gap-2 px-3 py-2 text-left text-sm text-stone-200 hover:bg-stone-800"
            onClick={() => {
              setOpen(false);
              onSignOut();
            }}
          >
            <LogOut className="h-4 w-4" /> Sign out
          </button>
        </div>
      )}
    </div>
  );
}
