/**
 * Client for the review API.
 *
 * Mostly reads. The writes are deliberately few and all of them go through
 * `send`, which sets `X-AID-Authoring` — see the note there for why that header
 * is not a secret and is not pretending to be one.
 *
 * What is writable: draft review decisions, draft promotion, and a promoted
 * watch's thresholds. What is not, and will not be until there is an
 * auth story: a watch's question, its datasets, its control totals, deleting
 * anything, and triggering a run.
 */

export type RunStatus =
  | "delivered"
  | "withheld"
  | "inconclusive"
  | "nothing_notable"
  | "aborted"
  | "unknown";

export interface Finding {
  claim: string;
  magnitude: number;
  absolute_value: number;
  direction: "up" | "down" | "flat";
  dimension_values: Record<string, string>;
  evidence_ids: string[];
  what_would_change_this: string;
  recommended_action: string;
}

export interface Invariant {
  name: string;
  passed: boolean;
  detail: string;
}

export interface ScriptSummary {
  n: string;
  script_id: string;
  purpose: string;
  exit_code: number | null;
  duration_s: number | null;
  artifacts: string[];
  has_result_line: boolean;
}

export interface RunSummary {
  run_id: string;
  watch_id: string | null;
  question: string | null;
  status: RunStatus;
  legacy: boolean;
  script_count: number;
  findings: Finding[];
  invariants: Invariant[];
  invariant_failures: number | null;
  aborted_reason?: string | null;
  budget_exhausted?: boolean;
  model?: string | null;
  llm_calls?: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number | null;
  finished_at?: string;
  extract?: { rows?: number; sha256?: string; view?: string } | null;
}

export interface ContextCall {
  seq: number;
  node: string;
  kind: string;
  components: { name: string; chars: number; est_tokens: number; preview: string }[];
  effective_input: number;
  effective_output: number;
  duration_s: number;
  estimated: boolean;
  tools_offered: string[];
  tool_calls: string[];
}

export interface RunDetail extends RunSummary {
  brief: string | null;
  scripts: ScriptSummary[];
  context: {
    calls: ContextCall[];
    by_node: { node: string; calls: number; input_tokens: number; output_tokens: number }[];
    total_input: number;
    total_output: number;
    peak_context: number;
    estimated: boolean;
  } | null;
}

export interface ScriptDetail {
  n: string;
  script_id: string;
  code: string;
  stdout: string;
  stderr: string;
  meta: Record<string, unknown>;
}

/** One measure's threshold, with the unit the absolute half is denominated in.
 *  Resolved server-side: the unit lives in the SOURCE table's semantics, two
 *  hops from the watch, and the browser cannot read those files. */
export interface MeasureThreshold {
  metric: string;
  column: string;
  unit: string;
  min_percent_change: number;
  min_amount: number;
  /** False when this measure is riding on the watch-level default, which may
   *  be denominated in a different measure's unit. */
  overridden: boolean;
}

export interface Watch {
  file: string;
  id?: string;
  schedule?: string;
  question?: string;
  datasets?: string[];
  dimensions?: string[];
  required_columns?: string[];
  threshold?: {
    min_percent_change: number;
    min_amount: number;
    per_measure?: Record<string, { min_percent_change?: number; min_amount?: number }>;
  };
  measures?: MeasureThreshold[];
  control_totals?: { metric: string; column: string; agg: string; tolerance: number }[];
  suppression?: { repeat_window_days: number };
  error?: string;
}

/** A threshold proposed from measured data, awaiting approval. */
export interface ThresholdRecommendation {
  metric: string;
  column: string;
  unit: string;
  /** "measured" — read off a previous run's extract at the finding grain.
   *  "unmeasurable" — the watch has never run, so there is nothing to measure.
   *  Never blur them: a guessed threshold is what this exists to replace. */
  basis: "measured" | "unmeasurable";
  current: number | null;
  recommended: number | null;
  relative: number;
  explain: string;
  groups: number;
  percentiles: Record<string, number>;
  source_run: string | null;
  /** Whether accepting would actually move the threshold. */
  changed: boolean;
}

export interface ThresholdSheet {
  watch_id: string;
  min_percent_change: number;
  min_amount: number;
  recommendations: ThresholdRecommendation[];
  actionable: number;
  warnings?: Diagnostic[];
}

export interface TableSemantics {
  table: string;
  declared: boolean;
  /** True when this file describes a table that is not in the database.
   *  `null` when the database could not be reached. */
  orphaned?: boolean | null;
  grain?: string;
  grain_keys: string[];
  never_sum: string[];
  time_column?: string | null;
  warnings: string[];
  columns: Record<string, { type?: string; meaning?: string; unit?: string; additive?: boolean }>;
  error?: string;
}

/* ------------------------------------------------------------------ admin */

export interface Diagnostic {
  rule: string
  message: string
}

export interface LintEntry {
  id: string
  ok: boolean
  errors: Diagnostic[]
  warnings: Diagnostic[]
}

export interface DraftWatchEntry extends LintEntry {
  file: string
  unresolved: string[]
}

export interface DraftSemanticsEntry {
  id: string
  file: string
  unresolved: string[]
}

export interface CatalogTable {
  name: string
  rows: number
  columns: number
  documented: boolean
  sampled: boolean
  grain_keys: string[]
  /** "proven" — a unique column measured just now. "declared" — from the
   *  semantics file, re-proven at promotion but not right now. Never blur them. */
  grain_source: "proven" | "declared" | null
  /** A `_draft_` semantics file exists for this table. Blocked-with-a-draft is
   *  a different situation from blocked-and-untouched. */
  has_draft: boolean
  /** Outstanding judgement calls in that draft; 0 means ready to promote. */
  draft_unresolved: number | null
  never_sum: string[]
  suspect: string[]
}

export interface FanoutPair {
  left: string
  right: string
  key: string
  explain: string
}

/** One measured relationship between two tables. */
export interface JoinEdge {
  left: string
  right: string
  key: string
  /** Measured by comparing distinct-key counts against row counts on each
   *  side — NOT read from a FOREIGN KEY. A constraint would say the reference
   *  is valid; only this says whether the join preserves the grain. */
  kind: "ONE-TO-ONE" | "ONE-TO-MANY" | "MANY-TO-ONE" | "MANY-TO-MANY"
  left_unique: boolean
  right_unique: boolean
  fans_out: boolean
  explain: string
}

export interface CatalogOverview {
  generated_at: string
  fingerprint: string
  table_count: number
  row_total: number
  documented: string[]
  blocked: string[]
  orphan_semantics: string[]
  fanout_pairs: FanoutPair[]
  /** The whole relationship graph, not only the dangerous edges. */
  joins: JoinEdge[]
  /** Foreign keys the database itself declares. `null` when the DB was
   *  unreachable — shown as unknown, never silently as zero. */
  declared_fk_count: number | null
  /** Tables in the database right now, for comparison against `tables`.
   *  `null` when the database could not be reached. */
  live_tables: string[] | null
  tables: CatalogTable[]
}

/** Per-watch summary of whether its thresholds match the data. */
export interface ThresholdStatus {
  watch_id: string
  actionable: number
  unmeasurable: number
  measures: number
}

export interface AdminOverview {
  catalog: CatalogOverview | null
  watches: LintEntry[]
  drafts: { watches: DraftWatchEntry[]; semantics: DraftSemanticsEntry[] }
  thresholds: ThresholdStatus[]
  counts: {
    watches: number
    watches_failing: number
    watches_warning: number
    blocked_tables: number
    blocked_with_ready_draft: number
    fanout_pairs: number
    draft_watches: number
    draft_semantics: number
    unresolved: number
    /** Measures whose threshold the data disagrees with, across all watches. */
    thresholds_off: number
  }
}

export type JobState = "running" | "done" | "failed"

export interface AuthorResult {
  ok: boolean
  refused?: boolean
  reason?: string
  draft_id?: string
  file?: string
  attempts?: number
  tables?: string[]
  errors?: Diagnostic[]
  warnings?: Diagnostic[]
}

/** What a finished run job reports. Distinct from `AuthorResult`: authoring
 *  produces a file, a run produces a run. */
export interface RunResult {
  run_id: string | null
  status: RunStatus | null
  aborted_reason?: string | null
  findings: number
  invariant_failures: number
  scripts: number
  scripted: boolean
}

export interface Job {
  id: string
  kind: string
  state: JobState
  stage: string
  started_at: string
  finished_at: string | null
  result: (AuthorResult & Partial<RunResult>) | null
  error: string | null
}

/** Whether a run would work, asked before offering the button. */
export interface Runnable {
  watch_id: string
  runnable: boolean
  /** Why not — lint errors, Docker down, missing sandbox image. */
  problems: string[]
  busy_with: Job | null
  authoring_enabled: boolean
}

/**
 * Setup — the screen an operator lands on before anything works.
 *
 * Every button's enabled state and the reason it is disabled come from the
 * server, deliberately. Re-deciding "can this run yet" in TypeScript would give
 * the rule two homes, and the visible one is the half that would be wrong.
 */
export interface SetupAction {
  label: string
  endpoint: string
  enabled: boolean
  /** Shown in place of the cost when the button is off. Never invented here. */
  disabled_reason: string | null
  /** What clicking it will spend. Model calls are money, so it is stated. */
  cost: string
}

export interface SetupStep {
  id: "database" | "sandbox" | "model" | "catalog" | "semantics" | "watch"
  title: string
  done: boolean
  summary: string
  detail: string | null
  action: SetupAction | null
  hint?: string
}

export interface SetupStatus {
  database: { ok: boolean; schema: string | null; tables: number; detail: string | null }
  sandbox: {
    ok: boolean
    kind: "docker" | "remote"
    target: string
    detail: string | null
    /** Whether the image can be built from where the API is running. */
    buildable: boolean
    /** Why it cannot be, when it cannot. Never invented in the browser. */
    blocked_reason: string | null
  }
  llm: Omit<LlmStatus, "providers" | "defaults">
  authoring_enabled: boolean
  busy: Job[]
  steps: SetupStep[]
  /** The first unfinished step, so the page can point at one thing. */
  next_step: SetupStep["id"] | null
}

export interface CatalogResult {
  tables: number
  undocumented: string[]
  fanout_pairs: { left: string; right: string; key: string }[]
}

export interface DescribeResult {
  drafted: string[]
  grain_unknown: string[]
  failed: { table: string; error: string }[]
}

export interface LlmStatus {
  provider: string | null
  model: string | null
  base_url: string | null
  key_set: boolean
  /** Length only — enough to spot a truncated paste, not worth intercepting. */
  key_length: number
  /** Which source won. The environment beats the stored file, and saying so is
   *  the only way "I set that env var and the page shows something else" is
   *  explainable. */
  key_source: "environment" | "stored" | null
  key_required: boolean
  /** False when there is no encryption key, so the form must not be offered. */
  storable: boolean
  error: string | null
  providers: string[]
  defaults: Record<string, { model?: string; base_url?: string }>
}

export interface LlmTestResult {
  ok: boolean
  provider?: string
  model?: string
  detail: string
}

async function get<T>(path: string): Promise<T> {
  const res = await fetch(path);
  if (!res.ok) {
    const body = await res.text().catch(() => "");
    throw new Error(`${res.status} ${res.statusText}${body ? ` — ${body.slice(0, 200)}` : ""}`);
  }
  return res.json() as Promise<T>;
}

/**
 * The one write call.
 *
 * `X-AID-Authoring` is not a secret and is not pretending to be one. It is a
 * custom header, which is the point: a form post or an <img> cannot set one,
 * and a cross-origin fetch that tries triggers a preflight the API refuses. It
 * stops another page in this browser from spending your API credits; it does
 * not authenticate anybody.
 */
export type DraftKind = "watches" | "semantics"

export interface DraftReport {
  id: string
  ok: boolean
  errors: Diagnostic[]
  warnings: Diagnostic[]
  unresolved: string[]
}

export interface DraftFile {
  kind: DraftKind
  name: string
  file: string
  text: string
  report: DraftReport
}

/** One profiled column, as evidence for a decision about which columns to pick. */
export interface ColumnFact {
  name: string
  type: string
  n_distinct: number | null
  rows: number | null
  null_rate: number | null
  is_unique: boolean
  /** Pre-phrased one-liner — "19,015 distinct over 1,000,163 rows". */
  note: string
}

/** One place the file is not proven, and what it would take to settle it. */
export interface ReviewItem {
  path: string
  kind: "todo" | "guessed" | "suspect"
  message: string
  label: string
  field_type: "boolean" | "number" | "string" | "list" | "enum"
  current: unknown
  /** False when the field is absent — then only "set" is possible, not "accept". */
  present: boolean
  choices: string[]
  /** Populated for column-valued fields: the table, so the choice can be made
   *  by looking at cardinalities rather than by guessing. */
  facts: ColumnFact[]
  /** The marker's own comment block — for grain, which key sets were tested
   *  and the duplicate counts that killed them. */
  detail: string[]
  /** Only TODOs block promotion; a GUESSED value is usable as it stands. */
  blocking: boolean
}

export interface ReviewSheet {
  kind: DraftKind
  name: string
  file: string
  items: ReviewItem[]
  blocking: number
  report: DraftReport
}

export interface Decision {
  path: string
  action: "accept" | "set"
  value?: unknown
}

/** A rejected promotion returns structured diagnostics, not a sentence. */
export interface GateRefusal {
  message: string
  errors: Diagnostic[]
}

export class ApiError extends Error {
  // Declared as fields and assigned in the body: TypeScript's parameter-property
  // shorthand emits real code, which `erasableSyntaxOnly` forbids.
  status: number
  refusal?: GateRefusal

  constructor(message: string, status: number, refusal?: GateRefusal) {
    super(message)
    this.status = status
    this.refusal = refusal
  }
}

async function send<T>(path: string, body: unknown, method: "POST" | "PUT"): Promise<T> {
  const res = await fetch(path, {
    method,
    headers: { "Content-Type": "application/json", "X-AID-Authoring": "1" },
    body: JSON.stringify(body),
  })
  if (!res.ok) {
    let detail: unknown = ""
    try {
      detail = ((await res.json()) as { detail?: unknown }).detail
    } catch {
      detail = await res.text().catch(() => "")
    }
    // The gate returns an object so the UI can list each failed rule rather
    // than flattening them into one unreadable line.
    if (detail && typeof detail === "object" && "errors" in detail) {
      const refusal = detail as GateRefusal
      throw new ApiError(refusal.message, res.status, refusal)
    }
    throw new ApiError(String(detail || `${res.status} ${res.statusText}`), res.status)
  }
  return res.json() as Promise<T>
}

const post = <T,>(path: string, body: unknown) => send<T>(path, body, "POST")

/** The workspace's orientation note. Text, not a parsed object: the file's
 *  comments carry the rule that nothing in it is evidence, and a reader
 *  editing it needs that in front of them. */
export interface DatabaseOverview {
  text: string
  exists: boolean
  path: string
  /** Prompts that read it — so the UI can say what filling this in improves. */
  used_by: string[]
}

export const api = {
  runs: () => get<RunSummary[]>("/api/runs"),
  run: (id: string) => get<RunDetail>(`/api/runs/${encodeURIComponent(id)}`),
  script: (id: string, n: string) =>
    get<ScriptDetail>(`/api/runs/${encodeURIComponent(id)}/scripts/${encodeURIComponent(n)}`),
  watches: () => get<Watch[]>("/api/watches"),
  tables: () => get<TableSemantics[]>("/api/tables"),
  admin: () => get<AdminOverview>("/api/admin/overview"),
  databaseOverview: () => get<DatabaseOverview>("/api/admin/database-overview"),
  saveDatabaseOverview: (text: string) =>
    send<DatabaseOverview>("/api/admin/database-overview", { text }, "PUT"),
  generateDatabaseOverview: () => post<Job>("/api/admin/database-overview/generate", {}),
  draft: (kind: DraftKind, name: string) =>
    get<DraftFile>(`/api/admin/drafts/${kind}/${encodeURIComponent(name)}`),
  review: (kind: DraftKind, name: string) =>
    get<ReviewSheet>(`/api/admin/drafts/${kind}/${encodeURIComponent(name)}/review`),
  decide: (kind: DraftKind, name: string, decisions: Decision[]) =>
    send<ReviewSheet>(
      `/api/admin/drafts/${kind}/${encodeURIComponent(name)}/review`,
      { decisions },
      "POST",
    ),
  saveDraft: (kind: DraftKind, name: string, text: string) =>
    send<DraftFile>(`/api/admin/drafts/${kind}/${encodeURIComponent(name)}`, { text }, "PUT"),
  promoteDraft: (kind: DraftKind, name: string) =>
    send<{ promoted: string; file: string }>(
      `/api/admin/drafts/${kind}/${encodeURIComponent(name)}/promote`,
      {},
      "POST",
    ),
  thresholds: (watchId: string) =>
    get<ThresholdSheet>(`/api/admin/watches/${encodeURIComponent(watchId)}/thresholds`),
  setThresholds: (
    watchId: string,
    thresholds: { metric: string; min_amount: number }[],
  ) =>
    send<ThresholdSheet>(
      `/api/admin/watches/${encodeURIComponent(watchId)}/thresholds`,
      { thresholds },
      "PUT",
    ),
  runnable: (watchId: string) =>
    get<Runnable>(`/api/admin/watches/${encodeURIComponent(watchId)}/runnable`),
  runWatch: (watchId: string, scripted = false) =>
    post<Job>(`/api/admin/watches/${encodeURIComponent(watchId)}/run`, { scripted }),
  health: () => get<{ ok: boolean; runs?: number; authoring_enabled: boolean }>("/api/health"),
  authorWatch: (question: string, id?: string) =>
    post<Job>("/api/admin/watches", id ? { question, id } : { question }),
  job: (jobId: string) => get<Job>(`/api/admin/jobs/${encodeURIComponent(jobId)}`),
  setup: () => get<SetupStatus>("/api/admin/setup"),
  llm: () => get<LlmStatus>("/api/admin/setup/llm"),
  saveLlm: (body: {
    provider?: string
    model?: string
    api_key?: string
    base_url?: string
  }) => post<LlmStatus>("/api/admin/setup/llm", body),
  testLlm: () => post<LlmTestResult>("/api/admin/setup/llm/test", {}),
  /**
   * Start whatever a setup step's action points at.
   *
   * Replaced one-function-per-endpoint (`buildCatalog`, `describeTables`).
   *
   * The endpoint comes from `SetupAction.endpoint`, which the server already
   * sends. Mapping step ids to functions here meant a step gaining an action
   * silently fired a different step's endpoint — the failure that arrives with
   * no error, because both return a Job and the page happily polls the wrong one.
   */
  setupAction: (endpoint: string) => post<Job>(endpoint, {}),
};

/**
 * The four terminal states are not interchangeable, and the UI must not blur
 * them. `inconclusive` (ran out of iterations, question unanswered) and
 * `nothing_notable` (a genuine all-clear) looked identical in an earlier
 * version of the pipeline — that was a real bug, and rendering them with the
 * same badge would reintroduce it in the presentation layer.
 */
export const STATUS: Record<
  RunStatus,
  { label: string; tone: "good" | "warn" | "bad" | "muted"; help: string }
> = {
  delivered: {
    label: "Finding delivered",
    tone: "good",
    help: "Findings cleared the threshold gate and every figure reconciled.",
  },
  nothing_notable: {
    label: "Nothing notable",
    tone: "muted",
    help: "A genuine all-clear — the analysis ran and nothing crossed the threshold.",
  },
  inconclusive: {
    label: "Inconclusive",
    tone: "warn",
    help: "The agent ran out of iterations. The question is UNANSWERED — this is not an all-clear.",
  },
  withheld: {
    label: "Withheld",
    tone: "bad",
    help: "Findings were produced but no control total ever reconciled, so nothing is verified.",
  },
  aborted: {
    label: "Aborted",
    tone: "bad",
    help: "A gate rejected the run before any analysis could be trusted.",
  },
  unknown: {
    label: "Legacy run",
    tone: "muted",
    help: "This run predates the run summary file, so its status cannot be determined.",
  },
};

export function formatTokens(n: number | undefined | null): string {
  if (n == null) return "—";
  return n.toLocaleString();
}

export function formatCost(usd: number | null | undefined): string {
  if (usd == null) return "—";
  return usd < 0.01 ? `$${usd.toFixed(5)}` : `$${usd.toFixed(3)}`;
}

export function formatRunTime(runId: string): string {
  // olist_revenue_by_state__20260810T232052Z
  const m = runId.match(/__(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/);
  if (!m) return "";
  const [, y, mo, d, h, mi] = m;
  return `${y}-${mo}-${d} ${h}:${mi}`;
}
