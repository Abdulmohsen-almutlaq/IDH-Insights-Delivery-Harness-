import { api } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { useHealth } from "@/lib/health"
import { EmptyState, ErrorState, LoadingRows } from "@/components/states"
import { PageHeader } from "@/components/page-header"
import { ThresholdReview } from "@/components/threshold-review"
import { RunWatch } from "@/components/run-watch"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"

export function WatchesPage() {
  const { data, error, loading } = useAsync(() => api.watches())
  const { authoringEnabled: enabled } = useHealth()

  return (
    <div className="space-y-8">
      <PageHeader
        title="Watches"
        description="One declarative question each. Thresholds and suppression are what stop a scheduled scan from becoming noise."
      />

      {loading && <LoadingRows rows={2} />}
      {error && <ErrorState error={error} />}
      {data?.length === 0 && (
        <EmptyState
          title="Nothing is being monitored yet"
          hint="A watch is one question, asked on a schedule. Tables have to be described before one can be written."
          action={{ to: "/setup", label: "Open setup" }}
        />
      )}

      <div className="grid gap-4 lg:grid-cols-2">
        {data?.map((w) => (
          <Card key={w.file}>
            <CardHeader>
              <div className="flex items-center justify-between gap-2">
                <CardTitle className="font-mono text-sm">{w.id ?? w.file}</CardTitle>
                <span className="rounded border px-2 py-0.5 font-mono text-xs text-muted-foreground">
                  {w.schedule}
                </span>
              </div>
              <p className="text-sm">{w.question}</p>
            </CardHeader>
            <CardContent className="space-y-3 text-sm">
              {/* The relative threshold is a ratio and means the same for every
                  measure. The absolute threshold is not — it is denominated in the
                  measure's own unit, so it is shown per measure, with that
                  unit, rather than as one bare number that reads as universal. */}
              <div>
                <p className="text-xs text-muted-foreground">Relative threshold</p>
                <p className="font-mono tabular-nums">
                  {w.threshold ? `${(w.threshold.min_percent_change * 100).toFixed(0)}%` : "—"}
                </p>
              </div>

              <div>
                <p className="mb-1 text-xs text-muted-foreground">
                  Absolute threshold — in each measure's own unit
                </p>
                {w.measures && w.measures.length > 0 ? (
                  <div className="space-y-0.5">
                    {w.measures.map((m) => (
                      <p key={m.metric} className="flex flex-wrap items-baseline gap-1.5 text-xs">
                        <code className="rounded bg-muted px-1">{m.metric}</code>
                        <span className="font-mono tabular-nums">
                          {m.min_amount.toLocaleString()}
                        </span>
                        {m.unit ? (
                          <span className="text-muted-foreground">{m.unit}</span>
                        ) : (
                          <span
                            className="text-muted-foreground"
                            title="No unit declared for this measure's source column."
                          >
                            (unit not declared)
                          </span>
                        )}
                        {!m.overridden && (w.measures?.length ?? 0) > 1 && (
                          <span className="text-[10px] text-amber-600 dark:text-amber-400">
                            shared default
                          </span>
                        )}
                      </p>
                    ))}
                  </div>
                ) : (
                  <p className="font-mono text-xs tabular-nums">
                    {w.threshold?.min_amount?.toLocaleString() ?? "—"}
                  </p>
                )}
              </div>

              {w.required_columns && w.required_columns.length > 0 && (
                <div>
                  <p className="mb-1 text-xs text-muted-foreground">
                    Required output columns — the extract contract
                  </p>
                  <div className="flex flex-wrap gap-1">
                    {w.required_columns.map((c) => (
                      <code key={c} className="rounded bg-muted px-1.5 py-0.5 text-xs">
                        {c}
                      </code>
                    ))}
                  </div>
                </div>
              )}

              {w.control_totals?.map((ct) => (
                <p key={ct.metric} className="text-xs text-muted-foreground">
                  Reconciles <code className="rounded bg-muted px-1">{ct.metric}</code> ={" "}
                  {ct.agg}({ct.column}) within {ct.tolerance}
                </p>
              ))}

              <div className="flex flex-wrap gap-1 pt-1">
                {w.datasets?.map((d) => (
                  <span key={d} className="rounded bg-secondary px-1.5 py-0.5 text-xs">
                    {d}
                  </span>
                ))}
              </div>

              {w.id && <RunWatch watchId={w.id} enabled={enabled} />}
              {w.id && <ThresholdReview watchId={w.id} enabled={enabled} />}
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  )
}
