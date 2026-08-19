import { useState } from "react"
import { Link, useParams } from "react-router-dom"
import { ArrowLeft, Check, FileCode2, TriangleAlert, X } from "lucide-react"

import { api, formatCost, formatTokens, type Finding, type Invariant } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { StatusBadge } from "@/components/status-badge"
import { ErrorState, LoadingRows } from "@/components/states"
import { EvidenceSheet } from "@/components/evidence-sheet"
import { BriefView } from "@/components/brief-view"
import { Button } from "@/components/ui/button"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"
import { Separator } from "@/components/ui/separator"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"

function pct(x: number) {
  return `${x >= 0 ? "+" : ""}${(x * 100).toFixed(1)}%`
}

function FindingCard({ finding, onEvidence }: { finding: Finding; onEvidence: (id: string) => void }) {
  const dims = Object.entries(finding.dimension_values)
  const down = finding.direction === "down"
  return (
    <Card>
      <CardHeader className="gap-2">
        <div className="flex flex-wrap items-baseline gap-3">
          <span
            className={`font-mono text-2xl font-semibold tabular-nums ${
              down ? "text-rose-600 dark:text-rose-400" : "text-emerald-600 dark:text-emerald-400"
            }`}
          >
            {pct(finding.magnitude)}
          </span>
          {dims.map(([k, v]) => (
            <span key={k} className="rounded bg-secondary px-2 py-0.5 text-sm font-medium">
              {v}
              <span className="ml-1 text-xs text-muted-foreground">{k}</span>
            </span>
          ))}
          {finding.absolute_value !== 0 && (
            <span className="text-sm tabular-nums text-muted-foreground">
              {Math.abs(finding.absolute_value).toLocaleString(undefined, {
                maximumFractionDigits: 0,
              })}{" "}
              absolute
            </span>
          )}
        </div>
        <CardTitle className="text-base font-normal leading-snug">{finding.claim}</CardTitle>
      </CardHeader>

      <CardContent className="space-y-4 text-sm">
        <div className="grid gap-4 sm:grid-cols-2">
          <div>
            <p className="mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              What would change this
            </p>
            <p className="text-muted-foreground">{finding.what_would_change_this}</p>
          </div>
          <div>
            <p className="mb-1 text-xs font-medium uppercase tracking-wide text-muted-foreground">
              Recommended action
            </p>
            <p className="text-muted-foreground">{finding.recommended_action}</p>
          </div>
        </div>

        <Separator />

        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs font-medium uppercase tracking-wide text-muted-foreground">
            Evidence
          </span>
          {finding.evidence_ids.map((id) => (
            <button
              key={id}
              onClick={() => onEvidence(id)}
              className="inline-flex items-center gap-1.5 rounded-md border bg-background px-2 py-1 font-mono text-xs transition-colors hover:border-foreground/30 hover:bg-accent"
            >
              <FileCode2 className="size-3" aria-hidden />
              {id}
            </button>
          ))}
          <span className="text-xs text-muted-foreground">— click to see the code that ran</span>
        </div>
      </CardContent>
    </Card>
  )
}

function InvariantRow({ inv }: { inv: Invariant }) {
  return (
    <div className="flex items-start gap-2 border-b py-2 text-sm last:border-0">
      {inv.passed ? (
        <Check className="mt-0.5 size-4 shrink-0 text-emerald-600" aria-label="passed" />
      ) : (
        <X className="mt-0.5 size-4 shrink-0 text-rose-600" aria-label="failed" />
      )}
      <div className="min-w-0">
        <p className="font-mono text-xs">{inv.name}</p>
        <p className="text-xs text-muted-foreground">{inv.detail}</p>
      </div>
    </div>
  )
}

/**
 * Compact a count for display.
 *
 * A stat tile is read at a glance, and `1,284,392` is not glanceable — the eye
 * has to count digit groups to place the magnitude. The exact figure is on the
 * run record for anyone who needs it.
 */
function compact(n: number | null | undefined): string {
  if (n == null) return "—"
  return new Intl.NumberFormat(undefined, { notation: "compact", maximumFractionDigits: 1 })
    .format(n)
}

/**
 * One headline number.
 *
 * Two details that look like nitpicks and are not:
 *
 * - **Proportional figures, not `tabular-nums`.** Tabular gives every digit the
 *   width of a zero, which is right for a column that must align vertically and
 *   wrong here — at this size `121` visibly gaps. These four tiles sit side by
 *   side, not stacked, so nothing needs to align.
 * - **Sans, not mono.** The mono face read as "this is a code artifact". It is a
 *   headline figure.
 */
function StatTile({
  label,
  value,
  status,
  note,
}: {
  label: string
  value: string
  status?: "bad"
  note?: string
}) {
  return (
    <div className="rounded-xl bg-card px-4 py-3 ring-1 ring-foreground/10">
      <dt className="text-xs text-muted-foreground">{label}</dt>
      <dd className="mt-1 flex items-baseline gap-1.5">
        <span
          className={cn(
            "text-2xl font-semibold",
            status === "bad" && "text-rose-600 dark:text-rose-400",
          )}
        >
          {value}
        </span>
        {note ? (
          <span className="inline-flex items-center gap-1 text-xs font-medium text-rose-600 dark:text-rose-400">
            <TriangleAlert className="size-3" aria-hidden />
            {note}
          </span>
        ) : null}
      </dd>
    </div>
  )
}

export function RunDetailPage() {
  const { runId = "" } = useParams()
  const { data, error, loading } = useAsync(() => api.run(runId), [runId])
  const [evidence, setEvidence] = useState<string | null>(null)

  if (loading) return <LoadingRows rows={3} />
  if (error) return <ErrorState error={error} />
  if (!data) return null

  const failures = data.invariants.filter((i) => !i.passed)

  return (
    <div className="space-y-8">
      <div className="space-y-3">
        <Button
          variant="ghost"
          size="sm"
          className="-ml-2"
          render={
            <Link to="/runs">
              <ArrowLeft className="size-4" /> All runs
            </Link>
          }
        />

        <div className="flex flex-wrap items-center gap-3">
          <StatusBadge status={data.status} />
          <h1 className="text-2xl font-semibold tracking-tight">{data.watch_id ?? data.run_id}</h1>
        </div>
        {data.question && <p className="max-w-3xl text-muted-foreground">{data.question}</p>}
      </div>

      {/* Why the run ended the way it did — stated before any numbers. */}
      {data.status === "inconclusive" && (
        <div className="flex gap-3 rounded-xl bg-amber-500/5 p-4 text-sm ring-1 ring-amber-500/30">
          <TriangleAlert className="mt-0.5 size-4 shrink-0 text-amber-600" aria-hidden />
          <div>
            <p className="font-medium">The question was not answered</p>
            <p className="text-muted-foreground">
              The analysis ran out of iterations before reaching a conclusion. This is not an
              all-clear — re-run, or raise the iteration budget for this watch.
            </p>
          </div>
        </div>
      )}
      {data.status === "withheld" && (
        <div className="flex gap-3 rounded-xl bg-destructive/5 p-4 text-sm ring-1 ring-destructive/30">
          <TriangleAlert className="mt-0.5 size-4 shrink-0 text-rose-600" aria-hidden />
          <div>
            <p className="font-medium">Findings withheld — nothing verified them</p>
            <p className="text-muted-foreground">{data.aborted_reason}</p>
          </div>
        </div>
      )}

      <dl className="grid grid-cols-2 gap-3 sm:grid-cols-4">
        <StatTile label="Scripts" value={compact(data.script_count)} />
        <StatTile
          label="Invariant failures"
          value={data.invariant_failures == null ? "—" : compact(data.invariant_failures)}
          // Status is never carried by colour alone — the icon and the word
          // "failed" are what a colourblind or greyscale reader gets.
          status={data.invariant_failures ? "bad" : undefined}
          note={data.invariant_failures ? "failed" : undefined}
        />
        <StatTile label="Extract rows" value={compact(data.extract?.rows)} />
        <StatTile label="Cost" value={formatCost(data.cost_usd)} />
      </dl>

      <Tabs defaultValue="findings">
        {/* Findings first — this page is for reviewing the work, and only the
            findings view links each number to the script that produced it.
            Brief second: it is the deliverable, not a debug artifact. */}
        <TabsList>
          <TabsTrigger value="findings">Findings ({data.findings.length})</TabsTrigger>
          <TabsTrigger value="brief">Brief</TabsTrigger>
          <TabsTrigger value="checks">
            Checks {failures.length > 0 && `(${failures.length} failed)`}
          </TabsTrigger>
          <TabsTrigger value="scripts">Scripts ({data.scripts.length})</TabsTrigger>
          <TabsTrigger value="context">Context</TabsTrigger>
        </TabsList>

        <TabsContent value="findings" className="space-y-4 pt-4">
          {data.findings.length === 0 ? (
            <p className="rounded-xl border border-dashed p-10 text-center text-sm text-muted-foreground">
              No findings were emitted in this run.
            </p>
          ) : (
            data.findings.map((f, i) => (
              <FindingCard key={i} finding={f} onEvidence={setEvidence} />
            ))
          )}
        </TabsContent>

        <TabsContent value="checks" className="pt-4">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Automatic checks</CardTitle>
              <p className="text-sm text-muted-foreground">
                Run after every script, outside the model's control. Execution success is not
                analysis correctness — a wrong join grain double-counts and still exits 0.
              </p>
            </CardHeader>
            <CardContent>
              {data.invariants.length === 0 ? (
                <p className="text-sm text-muted-foreground">No checks recorded.</p>
              ) : (
                data.invariants.map((inv, i) => <InvariantRow key={i} inv={inv} />)
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="scripts" className="space-y-2 pt-4">
          {data.scripts.map((s) => (
            <button
              key={s.n}
              onClick={() => setEvidence(s.script_id)}
              className="flex w-full items-start gap-3 rounded-xl bg-card p-4 text-left ring-1 ring-foreground/10 transition-all hover:bg-accent/40 hover:ring-foreground/20"
            >
              {s.exit_code === 0 ? (
                <Check className="mt-0.5 size-4 shrink-0 text-emerald-600" aria-label="ok" />
              ) : (
                <X className="mt-0.5 size-4 shrink-0 text-rose-600" aria-label="failed" />
              )}
              <div className="min-w-0 flex-1">
                <p className="font-mono text-xs">{s.script_id}</p>
                <p className="truncate text-sm">{s.purpose}</p>
              </div>
              <span className="shrink-0 text-xs text-muted-foreground">{s.duration_s}s</span>
            </button>
          ))}
        </TabsContent>

        <TabsContent value="context" className="pt-4">
          <Card>
            <CardHeader>
              <CardTitle className="text-base">Context window</CardTitle>
              <p className="text-sm text-muted-foreground">
                What was sent to the model, per node.
                {data.context?.estimated && " Figures are estimated from character count."}
              </p>
            </CardHeader>
            <CardContent>
              {!data.context ? (
                <p className="text-sm text-muted-foreground">No context log for this run.</p>
              ) : (
                <div className="space-y-1">
                  {data.context.by_node.map((n) => {
                    const share = (n.input_tokens / data.context!.total_input) * 100
                    return (
                      <div key={n.node} className="space-y-1 py-1.5">
                        <div className="flex items-baseline justify-between text-sm">
                          <span className="font-mono text-xs">{n.node}</span>
                          <span className="tabular-nums text-muted-foreground">
                            {formatTokens(n.input_tokens)} in · {formatTokens(n.output_tokens)} out ·{" "}
                            {n.calls} call{n.calls === 1 ? "" : "s"}
                          </span>
                        </div>
                        <div className="h-1.5 overflow-hidden rounded-full bg-muted">
                          <div className="h-full bg-foreground/40" style={{ width: `${share}%` }} />
                        </div>
                      </div>
                    )
                  })}
                  <Separator className="my-3" />
                  <p className="text-sm tabular-nums text-muted-foreground">
                    Total {formatTokens(data.context.total_input)} in ·{" "}
                    {formatTokens(data.context.total_output)} out · peak context{" "}
                    {formatTokens(data.context.peak_context)}
                  </p>
                </div>
              )}
            </CardContent>
          </Card>
        </TabsContent>

        <TabsContent value="brief" className="pt-4">
          {data.brief ? (
            <BriefView markdown={data.brief} />
          ) : (
            <p className="rounded-xl border border-dashed p-10 text-center text-sm text-muted-foreground">
              This run produced no brief.
            </p>
          )}
        </TabsContent>
      </Tabs>

      <EvidenceSheet runId={runId} scriptId={evidence} onClose={() => setEvidence(null)} />
    </div>
  )
}
