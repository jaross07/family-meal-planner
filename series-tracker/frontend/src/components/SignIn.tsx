import { BookAudio, LogIn } from "lucide-react";
import { useCallback, useEffect, useState, type FormEvent, type ReactNode } from "react";
import { ApiError, SIGNED_OUT_EVENT, api, type Me } from "../api";
import { Spinner, errorText } from "./ui";

export const PROFILE_KEY = "series-tracker.profile";

/** Shows the sign-in page until the server knows who this is, then the app. */
export function AuthGate({ children }: { children: (me: Me, signOut: () => void) => ReactNode }) {
  const [me, setMe] = useState<Me | null>(null);
  const [state, setState] = useState<"checking" | "signed-out" | "error" | "ok">("checking");
  const [error, setError] = useState<string | null>(null);

  const check = useCallback(async () => {
    setState("checking");
    try {
      setMe(await api.get<Me>("/api/auth/me"));
      setState("ok");
    } catch (e) {
      if (e instanceof ApiError && e.status === 401) setState("signed-out");
      else {
        setError(errorText(e));
        setState("error");
      }
    }
  }, []);

  useEffect(() => {
    void check();
    const onSignedOut = () => {
      setMe(null);
      setState("signed-out");
    };
    window.addEventListener(SIGNED_OUT_EVENT, onSignedOut);
    return () => window.removeEventListener(SIGNED_OUT_EVENT, onSignedOut);
  }, [check]);

  async function signOut() {
    try {
      await api.post("/api/auth/logout");
    } finally {
      setMe(null);
      setState("signed-out");
    }
  }

  if (state === "ok" && me) return <>{children(me, signOut)}</>;
  if (state === "signed-out")
    return (
      <SignInPage
        onSignedIn={(who) => {
          // Up Next opens on the profile linked to this Audiobookshelf user.
          if (who.profile_id) localStorage.setItem(PROFILE_KEY, who.profile_id);
          setMe(who);
          setState("ok");
        }}
      />
    );
  return (
    <div className="flex h-screen items-center justify-center text-sm text-stone-400">
      {state === "error" ? (
        <div className="space-y-2 text-center">
          <div>{error}</div>
          <button className="btn" onClick={check}>
            Try again
          </button>
        </div>
      ) : (
        <Spinner />
      )}
    </div>
  );
}

function SignInPage({ onSignedIn }: { onSignedIn: (me: Me) => void }) {
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  async function submit(e: FormEvent) {
    e.preventDefault();
    if (!username.trim()) return;
    setBusy(true);
    setError(null);
    try {
      onSignedIn(await api.post<Me>("/api/auth/login", { username: username.trim(), password }));
    } catch (err) {
      setError(errorText(err));
      setPassword("");
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex min-h-screen items-center justify-center bg-stone-950 px-4">
      <form onSubmit={submit} className="w-full max-w-sm space-y-4 rounded-lg border border-stone-800 bg-stone-900 p-6 shadow-xl">
        <div className="flex items-center gap-2 text-lg font-semibold text-stone-50">
          <BookAudio className="h-6 w-6 text-amber-500" />
          Series Tracker
        </div>
        <p className="text-sm text-stone-400">Sign in with your Audiobookshelf username and password.</p>
        <label className="block space-y-1">
          <span className="text-xs font-medium uppercase tracking-wide text-stone-400">Username</span>
          <input
            className="input w-full"
            autoComplete="username"
            autoFocus
            value={username}
            onChange={(e) => setUsername(e.target.value)}
          />
        </label>
        <label className="block space-y-1">
          <span className="text-xs font-medium uppercase tracking-wide text-stone-400">Password</span>
          <input
            className="input w-full"
            type="password"
            autoComplete="current-password"
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </label>
        {error && (
          <div className="rounded-md border border-red-900 bg-red-950/60 px-3 py-2 text-sm text-red-200" role="alert">
            {error}
          </div>
        )}
        <button className="btn btn-primary w-full justify-center" type="submit" disabled={busy || !username.trim()}>
          {busy ? <Spinner /> : <LogIn className="h-4 w-4" />}
          Sign in
        </button>
      </form>
    </div>
  );
}
