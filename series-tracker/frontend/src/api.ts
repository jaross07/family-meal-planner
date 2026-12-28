/** Thin client for the Session 4 API. Same origin: the tracker's sign-in cookie (HttpOnly, set by
 * /api/auth/login after Audiobookshelf accepts the password) rides on every request; in local dev
 * the Vite proxy adds the write secret instead. Nothing secret is readable by the page. */

/** Fired when the server says the sign-in is gone; the AuthGate shows the sign-in page. */
export const SIGNED_OUT_EVENT = "tracker:signed-out";

export interface Me {
  login_required: boolean;
  username: string | null;
  is_admin: boolean;
  profile_id: string | null;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

type Query = Record<string, string | number | boolean | null | undefined>;

function withQuery(path: string, query?: Query): string {
  if (!query) return path;
  const params = new URLSearchParams();
  for (const [k, v] of Object.entries(query)) {
    if (v !== undefined && v !== null && v !== "") params.set(k, String(v));
  }
  const qs = params.toString();
  return qs ? `${path}?${qs}` : path;
}

function describe(status: number, detail: unknown): string {
  if (typeof detail === "string") return detail;
  if (Array.isArray(detail)) {
    // FastAPI validation errors
    return detail.map((d) => (d && typeof d === "object" && "msg" in d ? String(d.msg) : String(d))).join("; ");
  }
  if (status === 401 || status === 403) return "Not signed in. Reload the page to sign in again.";
  if (status === 503) return "Write access is not configured on the server.";
  return `Request failed (${status})`;
}

async function request<T>(method: string, path: string, body?: unknown, query?: Query): Promise<T> {
  const init: RequestInit = { method, credentials: "same-origin", headers: { Accept: "application/json" } };
  if (body !== undefined) {
    init.body = JSON.stringify(body);
    (init.headers as Record<string, string>)["Content-Type"] = "application/json";
  }
  let resp: Response;
  try {
    resp = await fetch(withQuery(path, query), init);
  } catch {
    // Also what an expired Cloudflare Access session looks like: the redirect to the login
    // page is cross-origin, so fetch fails outright.
    throw new ApiError(0, "Can't reach the series tracker, or your sign-in expired. Reload the page.");
  }
  // Cloudflare Access answers an expired session with a redirect to its login page.
  if (resp.redirected && !resp.url.startsWith(window.location.origin)) {
    throw new ApiError(401, "Your sign-in expired. Reload the page.");
  }
  const text = await resp.text();
  let data: unknown = null;
  if (text) {
    try {
      data = JSON.parse(text);
    } catch {
      if (!resp.ok) throw new ApiError(resp.status, `Request failed (${resp.status})`);
      throw new ApiError(resp.status, "Unexpected response from the server. Reload the page.");
    }
  }
  if (!resp.ok) {
    const detail = data && typeof data === "object" && "detail" in data ? (data as { detail: unknown }).detail : null;
    if (resp.status === 401 && detail === "sign_in_required") {
      if (!path.startsWith("/api/auth/")) window.dispatchEvent(new Event(SIGNED_OUT_EVENT));
      throw new ApiError(401, "Please sign in again.");
    }
    throw new ApiError(resp.status, describe(resp.status, detail));
  }
  return data as T;
}

export const api = {
  get: <T>(path: string, query?: Query) => request<T>("GET", path, undefined, query),
  post: <T>(path: string, body?: unknown) => request<T>("POST", path, body ?? {}),
  put: <T>(path: string, body: unknown) => request<T>("PUT", path, body),
  del: <T>(path: string) => request<T>("DELETE", path),
};

/** Fetch every page of a list endpoint (the API caps a page at 200 rows). */
export async function getAll<T>(path: string, query: Query = {}, max = 5000): Promise<T[]> {
  const out: T[] = [];
  const limit = 200;
  for (let offset = 0; offset < max; offset += limit) {
    const page = await api.get<T[]>(path, { ...query, limit, offset });
    out.push(...page);
    if (page.length < limit) break;
  }
  return out;
}

/** The first ``count`` rows of a list, and whether there are more. */
export async function getFirst<T>(path: string, query: Query, count: number): Promise<{ rows: T[]; more: boolean }> {
  const rows: T[] = [];
  while (rows.length < count) {
    const limit = Math.min(200, count - rows.length);
    const page = await api.get<T[]>(path, { ...query, limit, offset: rows.length });
    rows.push(...page);
    if (page.length < limit) return { rows, more: false };
  }
  return { rows, more: true };
}

// -- types (mirror backend/api/*.py) -------------------------------------------------------------

export type Ownership = "owned" | "owned_via_omnibus" | "pending_ingest" | "missing" | "ignored";
export type ReleaseStatus = "released" | "upcoming" | "tba";
export type Confidence = "exact" | "range" | "fuzzy" | "needs_review";

/** A missing book waiting for a decision (GET /api/books/needs-review). */
export interface ReviewBook {
  id: string;
  title: string;
  sequence: string | null;
  series_id: string | null;
  series_title: string | null;
  author_id: string;
  author_name: string;
  asin: string | null;
  edition_type: string;
  is_omnibus: number;
  release_date: string | null;
  has_cover: number;
  narrators: string | null;
  /** Owned books at the same position in the same series. */
  owned_here: OwnedHere[];
}
export interface OwnedHere {
  id: string;
  title: string;
  asin: string | null;
  edition_type: string;
  is_omnibus: number;
  has_cover: number;
  narrators: string | null;
}
export type TrackingMode = "full_series" | "future_only" | "ignored";
export type EditionPref = "standard" | "dramatized" | "both";

export interface Book {
  id: string;
  /** Owned and linked to a library item in Audiobookshelf. */
  on_server?: number;
  title: string;
  sequence: string | null;
  series_id: string | null;
  author_id: string;
  asin: string | null;
  isbn: string | null;
  edition_type: "standard" | "dramatized";
  is_omnibus: number;
  omnibus_start?: number | null;
  omnibus_end?: number | null;
  /** The range was set by hand in the series drawer. */
  omnibus_locked?: number;
  release_date: string | null;
  release_status: ReleaseStatus;
  ownership_status: Ownership;
  match_confidence: Confidence;
  narrator_mismatch: number;
  audible_plus: number | null;
  price_list: number | null;
  price_sale: number | null;
  price_currency: string | null;
  has_cover: number;
  slip_count: number;
  narrators: string | null;
  covered_by_edition?: number;
  /** A book in no series tracked on its own (added from a link). */
  watched?: number;
  // list endpoints
  series_title?: string | null;
  author_name?: string;
  all_series?: string | null;
  // series detail
  series_sequence?: string | null;
  series_position?: number | null;
  is_primary?: number;
  wanted?: number;
  /** Usenet: releases that matched at the last check (null = never checked). */
  usenet_matches?: number | null;
  usenet_checked_at?: string | null;
  /** MyAnonamouse, the same way. */
  mam_matches?: number | null;
  mam_checked_at?: string | null;
}

/** GET /api/availability/status */
export interface UsenetStatus {
  search_configured: boolean;
  send_configured: boolean;
  can_send: boolean;
  category: string | null;
  sweep_per_night: number;
  recheck_days: number;
  wanted: number;
  checked: number;
  found: number;
}

/** GET /api/availability/status, `mam`: null for people who aren't admins, or when MAM_ID isn't set. */
export interface MamStatus {
  configured: boolean;
  wanted: number;
  checked: number;
  found: number;
  pass_days: number;
  searches_today: number;
  daily_limit: number;
  last_recent_scan: string | null;
  /** Why searches are paused, or null. */
  paused: string | null;
  /** Set when too many errors turned the search off, until an admin turns it back on. */
  off: { since: string; reason: string } | null;
}

/** GET /api/mam/errors, newest first. */
export interface MamError {
  id: number;
  occurred_at: string;
  kind: string;
  http_status: number | null;
  message: string;
}

export interface AvailabilityHit {
  source: string;
  guid: string;
  title: string;
  indexer: string | null;
  size_bytes: number | null;
  publish_date: string | null;
  grabs: number | null;
  score: number;
  info_url: string | null;
  looks_incomplete?: boolean; // far too small for the book's length
}

export interface AvailabilityCheck {
  checked_at: string;
  query: string | null;
  status: "found" | "none" | "error";
  result_count: number;
  match_count: number;
  error: string | null;
}

export interface AvailabilitySend {
  id: string;
  source: string;
  guid: string;
  title: string;
  client: string;
  sent_by: string;
  sent_at: string;
  status: "sent" | "failed";
  error: string | null;
}

/** GET /api/books/{id}/availability */
export interface Availability {
  book_id: string;
  checks: Record<string, AvailabilityCheck>;
  hits: AvailabilityHit[];
  sends: AvailabilitySend[];
}

export interface Series {
  id: string;
  title: string;
  author_id: string;
  author_name: string;
  /** The catalog sync looks for new series by this author (book 1 of a series not tracked yet). */
  author_watch_new_series: number;
  tracking_mode: TrackingMode;
  include_novellas: number;
  edition_preference: EditionPref;
  provider_mode: string;
  is_completed: number;
  mapping_locked: number;
  last_synced_at: string | null;
  audible_series_asin: string | null;
  hardcover_series_id: number | null;
  owned_count: number;
  missing_count: number;
  upcoming_count: number;
}

export interface SeriesDetail extends Omit<Series, "owned_count" | "missing_count" | "upcoming_count"> {
  aliases: string[];
  books: Book[];
  created_at?: string;
}

export interface Stats {
  missing: number;
  upcoming: number;
  tba: number;
  owned: number;
  needs_review: number;
  series_tracked: number;
  authors: number;
  narrators_followed: number;
  authors_followed: number;
  acquiring: number;
  notifications_failed: number;
  removals_open?: number;
  last_runs: { job_type: string; status: string; started_at: string; finished_at: string | null; error?: string | null }[];
}

export interface SearchHit {
  entity_type: "author" | "series" | "book" | "narrator";
  entity_id: string;
  author_name: string | null;
  series_title: string | null;
  book_title: string | null;
  narrator: string | null;
  asin: string | null;
}

export interface ProviderHealth {
  provider_name: string;
  status: "healthy" | "degraded" | "broken";
  http_status: number | null;
  error_message: string | null;
  last_checked_at: string | null;
  last_healthy_at: string | null;
}

export interface BackupStatus {
  status: "ok" | "red" | "unknown";
  last_check: string | null;
  last_result?: string;
  age_days?: number;
  error?: string | null;
  newest_snapshot: string | null;
  snapshot_age_days: number | null;
}

export type VmLevel = "unknown" | "green" | "amber" | "red";

export interface VmJob {
  kind: "backup" | "drill" | "seedbox" | "seedbox-drill" | "audiobooks" | "audiobooks-verify" | "b2-copy" | "deploy";
  present: boolean;
  level: VmLevel;
  status?: string | null;
  message: string | null;
  alerts: string[];
  started_at?: string | null;
  finished_at?: string | null;
  last_success_at?: string | null;
  stamp?: string | null;
  host?: string | null;
  local_bytes?: number | null;
  offsite?: { status?: string; total_bytes?: number; warn_bytes?: number; max_bytes?: number; pruned_for_cap: string[] };
  seedbox?: { databases?: number; media_files?: number; media_bytes?: number; bucket_bytes?: number };
  /** audiobooks.json: the library on the seedbox and what tonight's run did. */
  audiobooks?: { files?: number; bytes?: number; copied_files?: number; copied_bytes?: number; deleted_files?: number; complete?: boolean };
  /** audiobooks-verify.json: the monthly sample check. */
  verify?: { files?: number; bytes?: number; differences?: number };
}

export const VM_JOBS = [
  ["backup", "Nightly backup"],
  ["drill", "Sunday restore drill"],
  ["seedbox", "Seedbox backup"],
  ["seedbox-drill", "Seedbox restore drill"],
  ["audiobooks", "Audiobook backup (B2)"],
  ["audiobooks-verify", "Monthly audiobook check"],
  ["b2-copy", "Second copy of the small backups (B2)"],
  ["deploy", "Auto-deploy from GitHub"],
] as const;

/** Status files: the VM backup (docs/BACKUP.md) and, when set up, the seedbox backup (docs/SEEDBOX_BACKUP.md) and the auto-deploy (docs/DEPLOY.md). */
export interface VmBackup {
  configured: boolean;
  level: VmLevel;
  backup: VmJob | null;
  drill: VmJob | null;
  /** The Whatbox seedbox backup; null when it isn't set up. */
  seedbox?: VmJob | null;
  "seedbox-drill"?: VmJob | null;
  /** The audiobook backup to B2 (docs/AUDIOBOOK_BACKUP.md); null when it isn't set up. */
  audiobooks?: VmJob | null;
  "audiobooks-verify"?: VmJob | null;
  /** The second copy of the VM and seedbox backups in B2 (docs/B2_COPY.md); null when it isn't set up. */
  "b2-copy"?: VmJob | null;
  /** scripts/auto-deploy.sh (docs/DEPLOY.md); null until it is set up. */
  deploy?: VmJob | null;
  error?: string;
}

export interface AppHealth {
  status: string;
  database: { ok: boolean; busy: boolean; error: string | null };
  scheduler: { running: boolean; enabled: boolean };
  jobs: { running: string[]; last: Record<string, unknown> };
}

export interface Profile {
  id: string;
  display_name: string;
  abs_user_id: string | null;
  is_default: number;
  active: number;
  created_at: string;
  has_stored_token: number;
  last_verified_at: string | null;
}

export interface UpNextSeries {
  series_id: string;
  series_title: string;
  author_name: string;
  last_listened_at: number;
  reached: number | null;
  listening: { id: string; title: string; sequence: string | null; progress: number; on_server: number } | null;
  next:
    | {
        id: string;
        title: string;
        sequence: string | null;
        release_status: ReleaseStatus;
        release_date: string | null;
        ownership_status: Ownership;
        action: "listen" | "get" | "wait";
        on_server: number;
      }
    | null;
}

/** A link matched by title alone comes back for confirmation instead of being tracked. */
export interface WatchLinkConfirm {
  kind: "confirm";
  asin: string;
  title: string;
  authors: string[];
  series_title: string | null;
}

export interface WatchLinkResult {
  asin: string;
  kind: "series" | "book";
  book_id: string | null;
  author_id: string | null;
  title: string;
  series_id: string | null;
  series_title: string | null;
  owned: boolean;
  /** Audible's name for the series when the tracker calls it something else. */
  audible_series?: string | null;
}

export interface FollowedAuthor {
  id: string;
  name: string;
  series_count: number;
  owned_count: number;
  /** Nothing by this author yet, neither books nor series: often a misspelled name. */
  empty: number;
}

/** Following a name Audible doesn't know comes back for confirmation instead of being added. */
export interface FollowConfirm {
  kind: "confirm";
  name: string;
  suggestions: string[];
  /** False when Audible couldn't be reached. */
  checked: boolean;
}
export type FollowResult = FollowConfirm | { kind: "author"; author_id: string; name: string };

export interface AuthorSeries {
  id: string;
  title: string;
  tracking_mode: TrackingMode;
  edition_preference: EditionPref;
  is_completed: number;
  last_synced_at: string | null;
  owned_count: number;
  missing_count: number;
  upcoming_count: number;
}

export interface AuthorDetail {
  id: string;
  name: string;
  watch_new_series: number;
  ignored: number;
  aliases: string[];
  series: AuthorSeries[];
  books: Book[];
}

export interface Narrator {
  id: string;
  name: string;
  followed: number;
  last_scanned_at: string | null;
  owned_count: number;
  book_count: number;
}

export interface HygieneRow {
  abs_item_id: string;
  title: string;
  author_name: string | null;
  issue: string;
  abs_link: string | null;
}

export interface SettingMeta {
  key: string;
  description: string;
  secret: boolean;
  configured: boolean;
  source: "db" | "env" | "none";
  updated_at: string | null;
  last_verified_at: string | null;
  value?: string;
}

export interface NotificationRow {
  id: string;
  event_type: string;
  delivery_status: "queued" | "sent" | "failed" | "suppressed";
  attempts: number;
  created_at: string;
  sent_at: string | null;
  next_attempt_at: string | null;
  last_error: string | null;
  title: string;
  body: string;
}

export interface AuditRow {
  id: number;
  entity_type: string;
  entity_id: string;
  field: string;
  old_value: string | null;
  new_value: string | null;
  actor: string;
  changed_at: string;
}

export interface DateHistory {
  book_id: string;
  title: string;
  release_date: string | null;
  slip_count: number;
  history: { old_date: string | null; new_date: string | null; source_provider: string | null; changed_at: string }[];
}

export interface UpstreamHit {
  asin: string;
  title: string;
  subtitle: string | null;
  authors: string[];
  narrators: string[];
  release_date: string | null;
  owned: boolean;
  series: { name: string; sequence: string | null; asin: string | null }[];
}

// -- removal list (backend/api/removals.py) ------------------------------------------------------

export interface RemovalItem {
  abs_item_id: string;
  title: string;
  rel_path?: string | null;
  size_bytes: number | null;
  abs_link?: string | null;
}

export interface RemovalListening {
  username: string;
  title: string | null;
  progress: number;
  is_finished: boolean;
  in_progress: boolean;
  recent: boolean;
  on_request: boolean;
  last_update: number | null;
}

export interface RemovalRequest {
  id: string;
  kind: "book" | "series";
  book_id: string | null;
  series_id: string | null;
  title: string;
  author_name: string | null;
  series_title: string | null;
  sequence: string | null;
  has_cover: boolean;
  requested_by: string;
  note: string | null;
  status: "open" | "kept" | "removed" | "withdrawn";
  created_at: string;
  decided_by: string | null;
  decided_at: string | null;
  items: RemovalItem[];
  size_bytes: number;
  still_wanted_by: { username: string; created_at: string }[];
  listening: RemovalListening[];
  warning: boolean;
  mine: boolean;
  i_still_want: boolean;
}

export interface RemovalList {
  requests: RemovalRequest[];
  open_count: number;
  open_bytes: number;
  listening_fresh: boolean;
}

export interface RemovalTarget {
  id: string;
  kind: "book" | "series";
  requested_by: string;
}

export interface RemovalTargets {
  books: Record<string, RemovalTarget>;
  series: Record<string, RemovalTarget>;
}
