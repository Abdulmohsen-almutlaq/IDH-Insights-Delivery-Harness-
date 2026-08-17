import { Link } from "react-router-dom"
import { ChevronRight, FlaskConical, RefreshCw, TriangleAlert } from "lucide-react"
import { useState } from "react"

import { STATUS, api, formatCost, formatRunTime, type RunStatus, type RunSummary } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { cn } from "@/lib/utils"
import { StatusBadge } from "@/components/status-badge"
import { Button } from "@/components/ui/button"
import { EmptyState, ErrorState, LoadingRows } from "@/components/states"

function headline(run: RunSummary): string {
  if (run.findings.length) return run.findings[0].claim
  if (run.status === "inconclusive") return "Ran out of iterations before answering the question"
  if (run.status === "withheld") return run.aborted_reason ?? "Findings withheld — nothing verified"
  if (run.status === "nothing_notable") return "No change crossed the materiality threshold"
  return run.question ?? "—"
}

function RunRow({ run }: { run: RunSummary }) {
  const extra = run.findings.length > 1 ? run.findings.length - 1 : 0
  return (
    <Link
      to={`/runs/${encodeURIComponent(run.run_id)}`}
      className="group flex items-start gap-4 rounded-lg border bg-card p-4 transition-colors hover:border-foreground/20 hover:bg-accent/40"
    >
      <div className="min-w-0 flex-1 space-y-1.5">
        <div className="flex flex-wrap items-center gap-2">
          <StatusBadge status={run.status} />
          <span className="text-sm font-medium">{run.watch_id ?? run.run_id}</span>
          <span className="text-xs text-muted-foreground">{formatRunTime(run.run_id)}</span>
        </div>

        <p className="text-sm text-muted-foreground">
          {headline(run)}
          {extra > 0 && <span className="ml-1 text-xs">+{extra} more</span>}
        </p>

        <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1">
            <FlaskConical className="size-3" aria-hidden />
            {run.script_count} script{run.script_count === 1 ? "" : "s"}
          </span>
          {run.invariant_failures != null && run.invariant_failures > 0 && (
            <span className="inline-flex items-center gap-1 text-amber-600 dark:text-amber-400">
              <TriangleAlert className="size-3" aria-hidden />
              {run.invariant_failures} invariant failure
              {run.invariant_failures === 1 ? "" : "s"}
            </span>
          )}
          {run.extract?.rows != null && <span>{run.extract.rows.toLocaleString()} rows</span>}
          {run.cost_usd != null && <span>{formatCost(run.cost_usd)}</span>}
          {run.model && <span className="font-mono">{run.model}</span>}
        </div>
      </div>

      <ChevronRight className="mt-1 size-4 shrink-0 text-muted-foreground transition-transform group-hover:translate-x-0.5" />
    </Link>
  )
}

/**
 * A filter chip that states how many rows it will leave.
 *
 * The count is on the chip rather than discovered by clicking, because the
 * useful question here is "were there any withheld runs at all" — and a filter
 * you have to try in order to answer that is a filter that makes you hunt.
 */
function Chip({
  active,
  count,
  label,
  onClick,
}: {
  active: boolean
  count: number
  label: string
  onClick: () => void
}) {
  return (
    <button
      type="button"
      onClick={onClick}
      disabled={count === 0 && !active}
      className={cn(
        "rounded-full border px-2.5 py-1 text-xs transition-colors disabled:opacity-40",
        active
          ? "border-foreground/30 bg-secondary font-medium text-secondary-foreground"
          : "text-muted-foreground hover:bg-muted enabled:hover:text-foreground",
      )}
    >
      {label}
      <span className="ml-1.5 tabular-nums opacity-60">{count}</span>
    </button>
  )
}

export function RunsPage() {
  const { data, error, loading, reload } = useAsync(() => api.runs())
  const [watchFilter, setWatchFilter] = useState<string | null>(null)
  const [statusFilter, setStatusFilter] = useState<RunStatus | null>(null)

  const runs = data ?? []
  // Counted against the OTHER filter, not against everything, so the numbers
  // describe what a click would actually produce rather than a hypothetical
  // unfiltered list.
  const byWatch = runs.filter((r) => !statusFilter || r.status === statusFilter)
  const byStatus = runs.filter((r) => !watchFilter || r.watch_id === watchFilter)
  const shown = runs.filter(
    (r) => (!watchFilter || r.watch_id === watchFilter) && (!statusFilter || r.status === statusFilter),
  )

  const watches = [...new Set(runs.map((r) => r.watch_id).filter(Boolean))] as string[]
  const statuses = [...new Set(runs.map((r) => r.status))]

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold tracking-tight">Runs</h1>
          <p className="text-sm text-muted-foreground">
            Every brief, and the evidence behind it. Open a run to trace a number back to the script
            that computed it.
          </p>
        </div>
        <Button variant="ghost" size="sm" onClick={reload} disabled={loading} className="text-xs">
          <RefreshCw className={cn("mr-1.5 size-3.5", loading && "animate-spin")} aria-hidden />
          Refresh
        </Button>
      </div>

      {loading && !data && <LoadingRows />}
      {error && <ErrorState error={error} />}
      {data && data.length === 0 && (
        <EmptyState
          title="No runs yet"
          hint={
            <>
              Run one with{" "}
              <code className="rounded bg-muted px-1 py-0.5 text-xs">aid run &lt;watch-id&gt;</code>{" "}
              — the ids are on the Watches page.
            </>
          }
        />
      )}

      {runs.length > 1 && (
        <div className="space-y-2">
          {watches.length > 1 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="mr-1 text-xs text-muted-foreground">Watch</span>
              <Chip
                active={watchFilter === null}
                count={byWatch.length}
                label="All"
                onClick={() => setWatchFilter(null)}
              />
              {watches.map((w) => (
                <Chip
                  key={w}
                  active={watchFilter === w}
                  count={byWatch.filter((r) => r.watch_id === w).length}
                  label={w}
                  onClick={() => setWatchFilter(watchFilter === w ? null : w)}
                />
              ))}
            </div>
          )}
          {statuses.length > 1 && (
            <div className="flex flex-wrap items-center gap-1.5">
              <span className="mr-1 text-xs text-muted-foreground">Outcome</span>
              <Chip
                active={statusFilter === null}
                count={byStatus.length}
                label="All"
                onClick={() => setStatusFilter(null)}
              />
              {statuses.map((s) => (
                <Chip
                  key={s}
                  active={statusFilter === s}
                  count={byStatus.filter((r) => r.status === s).length}
                  label={STATUS[s].label}
                  onClick={() => setStatusFilter(statusFilter === s ? null : s)}
                />
              ))}
            </div>
          )}
        </div>
      )}

      {shown.length > 0 && (
        <div className="space-y-2">
          {shown.map((run) => (
            <RunRow key={run.run_id} run={run} />
          ))}
        </div>
      )}
      {data && data.length > 0 && shown.length === 0 && (
        <EmptyState title="No runs match those filters" hint="Clear one to see more." />
      )}
    </div>
  )
}
