import { Check, Monitor, Moon, Palette, Sun } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ACCENTS, NEUTRALS, type Mode, useTheme } from "../theme";
import { cls } from "../util";

const MODES: { id: Mode; label: string; icon: typeof Sun }[] = [
  { id: "light", label: "Light", icon: Sun },
  { id: "dark", label: "Dark", icon: Moon },
  { id: "system", label: "System", icon: Monitor },
];

/** Header button with the look: light or dark, accent colour and grey tone. Saved per browser. */
export function ThemePicker() {
  const { theme, update } = useTheme();
  const [open, setOpen] = useState(false);
  const box = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!open) return;
    const close = (e: MouseEvent) => box.current && !box.current.contains(e.target as Node) && setOpen(false);
    const esc = (e: KeyboardEvent) => e.key === "Escape" && setOpen(false);
    document.addEventListener("mousedown", close);
    window.addEventListener("keydown", esc);
    return () => {
      document.removeEventListener("mousedown", close);
      window.removeEventListener("keydown", esc);
    };
  }, [open]);

  return (
    <div ref={box} className="relative">
      <button className="btn" onClick={() => setOpen((o) => !o)} aria-label="Theme" aria-expanded={open} title="Theme">
        <Palette className="h-4 w-4" />
      </button>
      {open && (
        <div className="absolute right-0 z-30 mt-1 w-64 space-y-3 rounded-md border border-stone-700 bg-stone-900 p-3 shadow-xl">
          <div>
            <div className="mb-1.5 text-xs font-medium uppercase tracking-wide text-stone-400">Mode</div>
            <div className="grid grid-cols-3 gap-1 rounded-md bg-stone-950 p-0.5" role="radiogroup" aria-label="Mode">
              {MODES.map(({ id, label, icon: Icon }) => (
                <button
                  key={id}
                  role="radio"
                  aria-checked={theme.mode === id}
                  className={cls(
                    "flex items-center justify-center gap-1 rounded px-2 py-1 text-xs",
                    theme.mode === id ? "bg-stone-700 text-stone-50" : "text-stone-400 hover:text-stone-200",
                  )}
                  onClick={() => update({ mode: id })}
                >
                  <Icon className="h-3.5 w-3.5" /> {label}
                </button>
              ))}
            </div>
          </div>
          <div>
            <div className="mb-1.5 text-xs font-medium uppercase tracking-wide text-stone-400">Accent</div>
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Accent colour">
              {ACCENTS.map((a) => (
                <Swatch key={a.id} id={a.id} label={a.label} active={theme.accent === a.id} onPick={() => update({ accent: a.id })} />
              ))}
            </div>
          </div>
          <div>
            <div className="mb-1.5 text-xs font-medium uppercase tracking-wide text-stone-400">Greys</div>
            <div className="flex flex-wrap gap-1.5" role="radiogroup" aria-label="Grey tone">
              {NEUTRALS.map((n) => (
                <Swatch key={n.id} id={n.id} label={n.label} active={theme.neutral === n.id} onPick={() => update({ neutral: n.id })} />
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

function Swatch({ id, label, active, onPick }: { id: string; label: string; active: boolean; onPick: () => void }) {
  return (
    <button
      role="radio"
      aria-checked={active}
      aria-label={label}
      title={label}
      className={cls(
        "flex h-7 w-7 items-center justify-center rounded-full ring-offset-2 ring-offset-stone-900",
        active ? "ring-2 ring-stone-200" : "hover:ring-2 hover:ring-stone-600",
      )}
      style={{ background: `var(--swatch-${id})` }}
      onClick={onPick}
    >
      {active && <Check className="h-4 w-4 text-white drop-shadow" />}
    </button>
  );
}
