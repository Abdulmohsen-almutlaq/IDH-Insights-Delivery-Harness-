import {
  AlertTriangle,
  CheckCircle2,
  CircleAlert,
  FileWarning,
  GitMerge,
  Layers,
  RefreshCw,
  Ruler,
  ShieldCheck,
} from "lucide-react"

import type {
  AdminOverview,
  CatalogOverview,
  CatalogTable,
  Diagnostic,
  DraftSemanticsEntry,
  DraftWatchEntry,
  FanoutPair,
  ThresholdStatus,
  LintEntry,
} from "@/lib/api"
import { api } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { useHealth } from "@/lib/health"
import { Button } from "@/components/ui/button"
import { CommandHint } from "@/components/command-hint"
import { DatabaseOverviewEditor } from "@/components/database-overview"
import { DraftEditor } from "@/components/draft-editor"
import { JoinGraph } from "@/components/join-graph"
import { WatchComposer } from "@/components/watch-composer"
import { EmptyState, ErrorState, LoadingRows } from "@/components/states"
import { PageHeader } from "@/components/page-header"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Separator } from "@/components/ui/separator"
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table"

/* -------------------------------------------------------------------------- */

/**
 * A number with a stated meaning.
 *
 * `tone` is driven by whether the count represents outstanding work, not by the
 * number itself — five blocked tables on a fresh install is expected, five
 * failing watches is not. Colour that tracked magnitude instead would make the
 * dashboard shout at a healthy system.
 */
function Stat({
  icon: Icon,
  label,
  value,
  hint,
  tone = "neutral",
  href,
}: {
  icon: React.ElementType
  label: string
  value: number | string
  hint: string
  tone?: "neutral" | "good" | "warn" | "bad"
  /** Anchor of the section that explains this number. */
  href?: string
}) {
  const ring = {
    neutral: "text-muted-foreground",
    good: "text-emerald-600 dark:text-emerald-400",
    warn: "text-amber-600 dark:text-amber-400",
    bad: "text-red-600 dark:text-red-400",
  }[tone]

  const body = (
    <CardContent className="space-y-1 pt-5">
      <div className="flex items-center gap-1.5">
        <Icon className={`size-3.5 ${ring}`} aria-hidden />
        <p className="text-xs font-medium text-muted-foreground">{label}</p>
      </div>
      <p className={`font-mono text-2xl tabular-nums ${ring}`}>{value}</p>
      <p className="text-xs leading-snug text-muted-foreground">{hint}</p>
    </CardContent>
  )

  // The counts are the top of a page long enough to scroll past the thing each
  // one is counting. A stat that names outstanding work and cannot take you to
  // it makes the reader search for what the dashboard already found.
  if (!href) return <Card>{body}</Card>

  return (
    <Card className="transition-colors hover:border-foreground/20">
      <a href={href} className="block rounded-xl focus-visible:ring-2 focus-visible:ring-ring">
        {body}
      </a>
    </Card>
  )
}

function DiagnosticList({ items, tone }: { items: Diagnostic[]; tone: "error" | "warning" }) {
  if (items.length === 0) return null
  const colour =
    tone === "error"
      ? "border-red-500/40 bg-red-500/5"
      : "border-amber-500/40 bg-amber-500/5"

  return (
    <ul className="space-y-1.5">
      {items.map((d, i) => (
        <li key={`${d.rule}-${i}`} className={`rounded-md border px-2.5 py-1.5 text-xs ${colour}`}>
          <span className="font-mono text-[10px] uppercase tracking-wide text-muted-foreground">
            {d.rule}
          </span>
          <p className="mt-0.5 leading-snug">{d.message}</p>
        </li>
      ))}
    </ul>
  )
}

/* ------------------------------------------------------------------ review */

function ReviewQueue({
  drafts,
  enabled,
  onChanged,
}: {
  drafts: AdminOverview["drafts"]
  enabled: boolean
  onChanged: () => void
}) {
  const total = drafts.watches.length + drafts.semantics.length
  if (total === 0) {
    return (
      <EmptyState
        title="Nothing waiting for review"
        hint={
          <>
            Drafts appear here after <code className="rounded bg-muted px-1">aid watch new</code> or{" "}
            <code className="rounded bg-muted px-1">aid catalog describe</code>.
          </>
        }
      />
    )
  }

  return (
    <div className="space-y-4">
      {drafts.watches.map((d) => (
        <DraftWatchCard key={d.file} draft={d} enabled={enabled} onChanged={onChanged} />
      ))}
      {drafts.semantics.length > 0 && (
        <Card>
          <CardHeader>
            <CardTitle className="text-sm">Semantics drafts</CardTitle>
            <p className="text-xs text-muted-foreground">
              Generated table documentation. A model proposed the prose; the grain was proven in
              SQL. Read the lines marked GUESSED — those are what review is for.
            </p>
          </CardHeader>
          <CardContent className="space-y-3">
            {drafts.semantics.map((d) => (
              <DraftSemanticsRow key={d.file} draft={d} enabled={enabled} onChanged={onChanged} />
            ))}
          </CardContent>
        </Card>
      )}
    </div>
  )
}

function DraftWatchCard({
  draft,
  enabled,
  onChanged,
}: {
  draft: DraftWatchEntry
  enabled: boolean
  onChanged: () => void
}) {
  const blocked = !draft.ok || draft.unresolved.length > 0
  return (
    <Card>
      <CardHeader>
        <div className="flex flex-wrap items-center justify-between gap-2">
          <CardTitle className="font-mono text-sm">{draft.id}</CardTitle>
          <span
            className={`rounded border px-2 py-0.5 text-[10px] uppercase tracking-wide ${
              blocked
                ? "border-amber-500/50 text-amber-600 dark:text-amber-400"
                : "border-emerald-500/50 text-emerald-600 dark:text-emerald-400"
            }`}
          >
            {blocked ? "needs review" : "ready to promote"}
          </span>
        </div>
        <p className="font-mono text-xs text-muted-foreground">watches/{draft.file}</p>
      </CardHeader>
      <CardContent className="space-y-3">
        <DiagnosticList items={draft.errors} tone="error" />
        <DiagnosticList items={draft.warnings} tone="warning" />

        {draft.unresolved.length > 0 && (
          <div className="space-y-1.5">
            <p className="text-xs text-muted-foreground">
              Outstanding judgement calls — each blocks promotion
            </p>
            {draft.unresolved.map((line, i) => (
              <p
                key={i}
                className="rounded-md border border-amber-500/40 bg-amber-500/5 px-2.5 py-1.5 font-mono text-xs"
              >
                {line}
              </p>
            ))}
          </div>
        )}

        <DraftEditor kind="watches" name={draft.id} enabled={enabled} onPromoted={onChanged} />
        {!enabled && <CommandHint command={`aid watch promote ${draft.id}`} label="Or from a shell:" />}
      </CardContent>
    </Card>
  )
}

function DraftSemanticsRow({
  draft,
  enabled,
  onChanged,
}: {
  draft: DraftSemanticsEntry
  enabled: boolean
  onChanged: () => void
}) {
  return (
    <div className="space-y-2 rounded-md border p-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <code className="text-xs font-medium">{draft.id}</code>
        {draft.unresolved.length > 0 ? (
          <span className="text-[10px] uppercase tracking-wide text-amber-600 dark:text-amber-400">
            {draft.unresolved.length} unresolved
          </span>
        ) : (
          <span className="text-[10px] uppercase tracking-wide text-emerald-600 dark:text-emerald-400">
            ready
          </span>
        )}
      </div>
      {draft.unresolved.map((line, i) => (
        <p key={i} className="font-mono text-xs leading-snug text-muted-foreground">
          {line}
        </p>
      ))}
      <DraftEditor kind="semantics" name={draft.id} enabled={enabled} onPromoted={onChanged} />
      {!enabled && <CommandHint command={`aid semantics promote ${draft.id}`} />}
    </div>
  )
}

/* ------------------------------------------------------------------ health */

function WatchHealth({ watches }: { watches: LintEntry[] }) {
  if (watches.length === 0) {
    return <EmptyState title="No promoted watches" hint="Nothing is being monitored yet." />
  }

  return (
    <div className="space-y-3">
      {watches.map((w) => (
        <Card key={w.id}>
          <CardHeader className="pb-3">
            <div className="flex items-center gap-2">
              {w.ok ? (
                <CheckCircle2 className="size-4 text-emerald-600 dark:text-emerald-400" aria-hidden />
              ) : (
                <CircleAlert className="size-4 text-red-600 dark:text-red-400" aria-hidden />
              )}
              <CardTitle className="font-mono text-sm">{w.id}</CardTitle>
              {w.ok && w.warnings.length === 0 && (
                <span className="text-xs text-muted-foreground">clean</span>
              )}
            </div>
          </CardHeader>
          {(w.errors.length > 0 || w.warnings.length > 0) && (
            <CardContent className="space-y-2 pt-0">
              <DiagnosticList items={w.errors} tone="error" />
              <DiagnosticList items={w.warnings} tone="warning" />
            </CardContent>
          )}
        </Card>
      ))}
    </div>
  )
}

/**
 * Whether the profile still describes the database.
 *
 * A stale catalog does not fail loudly — it weakens the gates that read it,
 * because a table it has never heard of is reported as "not checked" rather
 * than as an error. The fingerprint was already on screen and told nobody
 * anything; this compares it against the live table list.
 */
function CatalogFreshness({ catalog }: { catalog: CatalogOverview | null }) {
  if (!catalog || catalog.live_tables === null) return null

  const profiled = new Set(catalog.tables.map((t) => t.name))
  const live = new Set(catalog.live_tables)
  const added = catalog.live_tables.filter((t) => !profiled.has(t))
  const dropped = catalog.tables.map((t) => t.name).filter((t) => !live.has(t))
  if (added.length === 0 && dropped.length === 0) return null

  return (
    <Alert>
      <AlertTriangle className="size-4" />
      <AlertTitle>The catalog no longer matches the database</AlertTitle>
      <AlertDescription className="space-y-2">
        {added.length > 0 && (
          <p>
            <strong>{added.length} new table(s)</strong> not in the profile:{" "}
            <code className="rounded bg-muted px-1">{added.join(", ")}</code>. Retrieval cannot see
            them and the fan-out check does not cover them.
          </p>
        )}
        {dropped.length > 0 && (
          <p>
            <strong>{dropped.length} profiled table(s)</strong> no longer exist:{" "}
            <code className="rounded bg-muted px-1">{dropped.join(", ")}</code>.
          </p>
        )}
        <CommandHint command="aid catalog build --force" />
      </AlertDescription>
    </Alert>
  )
}

/**
 * Which watches are gated by a threshold the data disagrees with.
 *
 * The detail and the approve button live on the Watches page; this is the
 * pointer, because "what needs a human" is this page's whole job and a threshold
 * set 80x too low is the kind of defect that produces a weekly report nobody
 * reads rather than an error anyone sees.
 */
function ThresholdSummary({ thresholds }: { thresholds: ThresholdStatus[] }) {
  const off = thresholds.filter((f) => f.actionable > 0)
  const unmeasured = thresholds.filter((f) => f.actionable === 0 && f.unmeasurable > 0)
  if (off.length === 0 && unmeasured.length === 0) return null

  return (
    <Alert>
      <Ruler className="size-4" />
      <AlertTitle>Thresholds</AlertTitle>
      <AlertDescription className="space-y-1.5">
        {off.map((f) => (
          <p key={f.watch_id}>
            <code className="rounded bg-muted px-1">{f.watch_id}</code> —{" "}
            <strong>
              {f.actionable} of {f.measures}
            </strong>{" "}
            measure(s) have a threshold the last run's data disagrees with. Open it under Watches to see
            the measured value and approve or reject it.
          </p>
        ))}
        {unmeasured.map((f) => (
          <p key={f.watch_id} className="text-muted-foreground">
            <code className="rounded bg-muted px-1">{f.watch_id}</code> — never run, so its threshold
            cannot be measured. No number is proposed for it.
          </p>
        ))}
      </AlertDescription>
    </Alert>
  )
}

/* ----------------------------------------------------------------- catalog */

function FanoutPanel({ pairs }: { pairs: FanoutPair[] }) {
  if (pairs.length === 0) return null
  return (
    <Alert>
      <GitMerge className="size-4" />
      <AlertTitle>{pairs.length} proven fan-out pair(s)</AlertTitle>
      <AlertDescription className="space-y-2">
        <p>
          Joining either pair on the shared key alone multiplies every measure on both sides — and
          exits successfully. Derived from measured column uniqueness, not from anyone remembering
          to write it down. The watch gate rejects a watch declaring both.
        </p>
        <ul className="space-y-1">
          {pairs.map((p) => (
            <li key={`${p.left}-${p.right}-${p.key}`} className="font-mono text-xs">
              {p.left} ⇄ {p.right} <span className="text-muted-foreground">on {p.key}</span>
            </li>
          ))}
        </ul>
      </AlertDescription>
    </Alert>
  )
}

/**
 * Why a table is unusable, at the granularity that changes what you do next.
 *
 * "Blocked" alone was misleading: a table whose draft is written and clean is
 * one command from being live, and a table that genuinely has no grain can
 * never be promoted at all. Showing both as the same amber word made a
 * finished job look like an untouched one.
 */
function TableState({ table }: { table: CatalogTable }) {
  if (table.documented) {
    return <span className="text-xs text-emerald-600 dark:text-emerald-400">documented</span>
  }
  if (table.has_draft && table.draft_unresolved === 0) {
    return (
      <span className="text-xs text-sky-600 dark:text-sky-400">draft ready — promote it</span>
    )
  }
  if (table.has_draft) {
    return (
      <span className="text-xs text-amber-600 dark:text-amber-400">
        draft needs review ({table.draft_unresolved})
      </span>
    )
  }
  return <span className="text-xs text-muted-foreground">blocked — no draft yet</span>
}

function CatalogTableRow({ table }: { table: CatalogTable }) {
  return (
    <TableRow className={table.documented ? undefined : "opacity-70"}>
      <TableCell className="font-mono text-xs">
        {table.name}
        {/* SAMPLED is not a weaker PROVEN, it is a different claim: the profile
            was measured on a subset, so uniqueness was not tested on every row.
            Rendering it identically is how a sampled grain gets believed. */}
        {table.sampled && (
          <span
            className="ml-1.5 rounded border border-amber-500/50 px-1 text-[9px] uppercase tracking-wide text-amber-600 dark:text-amber-400"
            title="Profiled on a sample, not every row. Statistics here are estimates."
          >
            sampled
          </span>
        )}
      </TableCell>
      <TableCell className="text-right font-mono text-xs tabular-nums">
        {table.rows.toLocaleString()}
      </TableCell>
      <TableCell className="font-mono text-xs">
        {table.grain_keys.length > 0 ? (
          <span className="flex flex-wrap items-baseline gap-1.5">
            <span>[{table.grain_keys.join(", ")}]</span>
            {/* A measured fact and a declared one must not look alike. */}
            <span
              className={
                table.grain_source === "proven"
                  ? "text-[10px] uppercase text-emerald-600 dark:text-emerald-400"
                  : "text-[10px] uppercase text-muted-foreground"
              }
            >
              {table.grain_source}
            </span>
          </span>
        ) : (
          <span className="text-amber-600 dark:text-amber-400">unknown</span>
        )}
      </TableCell>
      <TableCell className="font-mono text-xs text-muted-foreground">
        {table.never_sum.length > 0 ? table.never_sum.join(", ") : "—"}
      </TableCell>
      <TableCell className="font-mono text-xs text-muted-foreground">
        {table.suspect.length > 0 ? table.suspect.join(", ") : "—"}
      </TableCell>
      <TableCell>
        <TableState table={table} />
      </TableCell>
    </TableRow>
  )
}

/* -------------------------------------------------------------------------- */

export function AdminPage() {
  const { data, error, loading, reload } = useAsync(() => api.admin())
  // Whether the server will accept writes. One app-wide fetch, passed down —
  // eight drafts should not mean eight probes, and the header must not be able
  // to disagree with the buttons on this page.
  const { authoringEnabled: enabled } = useHealth()

  return (
    <div className="space-y-8">
      <PageHeader
        title="Admin"
        description="What needs a human. Drafts can be reviewed and promoted here, and a watch's thresholds can be corrected. Nothing else is writable — not a question, not a dataset, not a control total — because this service has no authentication."
        action={
          <Button variant="ghost" size="sm" onClick={reload} disabled={loading} className="text-xs">
            <RefreshCw className={`mr-1.5 size-3.5 ${loading ? "animate-spin" : ""}`} aria-hidden />
            Refresh
          </Button>
        }
      />

      {loading && <LoadingRows rows={3} />}
      {error && <ErrorState error={error} />}

      {data && (
        <>
          <section className="grid gap-4 sm:grid-cols-2 lg:grid-cols-4">
            <Stat
              icon={ShieldCheck}
              label="Watches failing lint"
              value={data.counts.watches_failing}
              hint={`of ${data.counts.watches} promoted`}
              tone={data.counts.watches_failing > 0 ? "bad" : "good"}
              href="#watch-health"
            />
            <Stat
              icon={FileWarning}
              label="Awaiting review"
              value={data.counts.draft_watches + data.counts.draft_semantics}
              hint={`${data.counts.unresolved} outstanding judgement call(s)`}
              tone={data.counts.unresolved > 0 ? "warn" : "good"}
              href="#review-queue"
            />
            <Stat
              icon={Layers}
              label="Tables blocked"
              value={data.counts.blocked_tables}
              hint={
                data.counts.blocked_with_ready_draft > 0
                  ? `${data.counts.blocked_with_ready_draft} have a clean draft — one promote away`
                  : "no proven grain, so nobody knows what one row is — any SUM could be silently wrong"
              }
              tone={data.counts.blocked_tables > 0 ? "warn" : "good"}
              href="#schema"
            />
            <Stat
              icon={GitMerge}
              label="Fan-out pairs"
              value={data.counts.fanout_pairs}
              hint="proven MANY-TO-MANY; the gate rejects watches declaring both sides"
              tone="neutral"
              href="#schema"
            />
            <Stat
              icon={Ruler}
              label="Thresholds off the data"
              value={data.counts.thresholds_off}
              hint={
                data.counts.thresholds_off > 0
                  ? "measured against a past run — a threshold set too low reports every period forever"
                  : "every measured threshold matches the scale of its data"
              }
              tone={data.counts.thresholds_off > 0 ? "warn" : "good"}
              href="#thresholds"
            />
          </section>

          {/* Placed above the review queue on purpose. Everything below is
              reviewing what a model produced; this is the one input only a
              person can give, and it makes every later review shorter. */}
          <DatabaseOverviewEditor enabled={enabled} />

          <CatalogFreshness catalog={data.catalog} />
          <div id="thresholds" className="scroll-mt-20">
            <ThresholdSummary thresholds={data.thresholds} />
          </div>

          {!data.catalog && (
            <Alert variant="destructive">
              <AlertTriangle className="size-4" />
              <AlertTitle>No catalog on disk</AlertTitle>
              <AlertDescription className="space-y-2">
                <p>
                  Without it, dataset existence and fan-out are not checked — the gate reports them
                  as unverified rather than passing them.
                </p>
                <CommandHint command="aid catalog build" />
              </AlertDescription>
            </Alert>
          )}

          <WatchComposer catalog={data.catalog} onDrafted={reload} />

          <section id="review-queue" className="scroll-mt-20 space-y-3">
            <div>
              <h2 className="text-sm font-semibold">Review queue</h2>
              <p className="text-xs text-muted-foreground">
                Drafts are structurally inert — the runner cannot load an underscore-prefixed file.
                Promotion is a rename, not a flag anyone can forget to check.
              </p>
            </div>
            <ReviewQueue drafts={data.drafts} enabled={enabled} onChanged={reload} />
          </section>

          <Separator />

          <section id="watch-health" className="scroll-mt-20 space-y-3">
            <div>
              <h2 className="text-sm font-semibold">Watch health</h2>
              <p className="text-xs text-muted-foreground">
                Every promoted watch, against the same rule chain that gates a generated draft.
              </p>
            </div>
            <WatchHealth watches={data.watches} />
          </section>

          {data.catalog && (
            <>
              <Separator />
              <section id="schema" className="scroll-mt-20 space-y-3">
                <div className="flex flex-wrap items-baseline justify-between gap-2">
                  <div>
                    <h2 className="text-sm font-semibold">Schema</h2>
                    <p className="text-xs text-muted-foreground">
                      {data.catalog.table_count} tables ·{" "}
                      {data.catalog.row_total.toLocaleString()} rows · profiled{" "}
                      {data.catalog.generated_at.slice(0, 16).replace("T", " ")}
                    </p>
                    {/* The headline the per-row states add up to. A reader
                        should not have to count rows to learn how much of the
                        warehouse is actually usable. */}
                    <p className="mt-0.5 text-xs">
                      <span className="text-emerald-600 dark:text-emerald-400">
                        {data.catalog.documented.length} documented
                      </span>
                      <span className="text-muted-foreground"> · </span>
                      <span
                        className={
                          data.catalog.blocked.length > 0
                            ? "text-amber-600 dark:text-amber-400"
                            : "text-muted-foreground"
                        }
                      >
                        {data.catalog.blocked.length} blocked
                      </span>
                      {data.catalog.blocked.length > 0 && (
                        <span className="text-muted-foreground">
                          {" "}
                          — {data.catalog.blocked.join(", ")}
                        </span>
                      )}
                    </p>
                  </div>
                  <code className="text-[10px] text-muted-foreground">
                    fingerprint {data.catalog.fingerprint}
                  </code>
                </div>

                <FanoutPanel pairs={data.catalog.fanout_pairs} />

                <div className="space-y-2">
                  <h3 className="text-xs font-semibold">Relationships</h3>
                  <JoinGraph
                    joins={data.catalog.joins}
                    declaredFkCount={data.catalog.declared_fk_count}
                  />
                </div>

                {data.catalog.orphan_semantics.length > 0 && (
                  <Alert>
                    <AlertTriangle className="size-4" />
                    <AlertTitle>Stale semantics</AlertTitle>
                    <AlertDescription>
                      {data.catalog.orphan_semantics.join(", ")} — a file describing a table that no
                      longer exists. It is ignored rather than trusted, so a watch naming that table
                      is reported as missing, not as documented.
                    </AlertDescription>
                  </Alert>
                )}

                <div className="overflow-x-auto rounded-lg border">
                  <Table>
                    <TableHeader>
                      <TableRow>
                        <TableHead>Table</TableHead>
                        <TableHead className="text-right">Rows</TableHead>
                        <TableHead>Proven grain</TableHead>
                        <TableHead>Never sum (proven)</TableHead>
                        <TableHead>Suspect</TableHead>
                        <TableHead>State</TableHead>
                      </TableRow>
                    </TableHeader>
                    <TableBody>
                      {data.catalog.tables.map((t) => (
                        <CatalogTableRow key={t.name} table={t} />
                      ))}
                    </TableBody>
                  </Table>
                </div>

                {data.catalog.blocked.length > 0 && (
                  <CommandHint
                    command="aid catalog describe"
                    label={`Draft semantics for the ${data.catalog.blocked.length} blocked table(s):`}
                  />
                )}
              </section>
            </>
          )}
        </>
      )}
    </div>
  )
}
