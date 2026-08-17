import { AlertTriangle, Ban, ChevronDown, Clock, KeyRound, Unplug } from "lucide-react"
import { useState } from "react"
import { Link } from "react-router-dom"

import { api, type TableSemantics } from "@/lib/api"
import { useAsync } from "@/lib/hooks"
import { EmptyState, ErrorState, LoadingRows } from "@/components/states"
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card"

/**
 * The columns, which the API was already returning and this page was throwing
 * away — so the meaning of every column, the thing the semantics layer exists
 * to record, was reachable only by opening the YAML.
 *
 * Additivity is the column that earns the table. `additive: false` is not a
 * style note: it is the difference between a correct SUM and a confidently
 * wrong one, and it needs to be visible without hovering.
 */
function ColumnTable({ table }: { table: TableSemantics }) {
  const [open, setOpen] = useState(false)
  const columns = Object.entries(table.columns ?? {})
  if (columns.length === 0) return null

  const neverSum = new Set(table.never_sum)
  const keys = new Set(table.grain_keys)

  return (
    <div className="space-y-2">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
      >
        <ChevronDown
          className={`size-3.5 transition-transform ${open ? "" : "-rotate-90"}`}
          aria-hidden
        />
        {open ? "Hide" : "Show"} {columns.length} column{columns.length === 1 ? "" : "s"}
      </button>

      {open && (
        <div className="overflow-x-auto rounded-md border">
          <table className="w-full text-xs">
            <thead className="border-b bg-muted/40 text-left">
              <tr>
                <th className="px-2.5 py-1.5 font-medium">Column</th>
                <th className="px-2.5 py-1.5 font-medium">Type</th>
                <th className="px-2.5 py-1.5 font-medium">Sum?</th>
                <th className="px-2.5 py-1.5 font-medium">Means</th>
              </tr>
            </thead>
            <tbody className="divide-y">
              {columns.map(([name, col]) => (
                <tr key={name}>
                  <td className="whitespace-nowrap px-2.5 py-1.5 font-mono">
                    {name}
                    {keys.has(name) && (
                      <span className="ml-1.5 text-[9px] uppercase text-muted-foreground">key</span>
                    )}
                  </td>
                  <td className="whitespace-nowrap px-2.5 py-1.5 text-muted-foreground">
                    {col.type ?? "—"}
                    {col.unit && <span className="ml-1 text-[10px]">({col.unit})</span>}
                  </td>
                  <td className="whitespace-nowrap px-2.5 py-1.5">
                    {neverSum.has(name) || col.additive === false ? (
                      <span className="text-rose-700 dark:text-rose-400">never</span>
                    ) : col.additive ? (
                      <span className="text-emerald-600 dark:text-emerald-400">yes</span>
                    ) : (
                      <span className="text-muted-foreground">—</span>
                    )}
                  </td>
                  <td className="px-2.5 py-1.5 leading-snug text-muted-foreground">
                    {col.meaning ?? "—"}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

/**
 * The grain is the load-bearing field. A table without one must not be
 * queried, so an undeclared table is shown as a gap rather than omitted.
 */
export function TablesPage() {
  const { data, error, loading } = useAsync(() => api.tables())

  return (
    <div className="space-y-6">
      <div>
        <h1 className="text-xl font-semibold tracking-tight">Semantics</h1>
        <p className="text-sm text-muted-foreground">
          What one row of each table actually is. Schema says <code>revenue: DOUBLE</code>; this says
          whether summing it double-counts — the difference between a correct number and a
          confidently wrong one.
        </p>
        <p className="mt-1 text-xs text-muted-foreground">
          Promoted files only. Drafts are inert until renamed, so they are in the review queue under{" "}
          <Link to="/admin" className="underline underline-offset-2 hover:text-foreground">
            Admin
          </Link>
          , not here.
        </p>
      </div>

      {loading && <LoadingRows rows={3} />}
      {error && <ErrorState error={error} />}
      {data?.length === 0 && (
        <EmptyState
          title="No semantics declared"
          hint={
            <>
              Generate them with{" "}
              <code className="rounded bg-muted px-1 py-0.5 text-xs">aid catalog describe</code>,
              then review and promote each draft under Admin. Nothing is queryable until a table's
              grain is declared and proven.
            </>
          }
        />
      )}

      <div className="space-y-4">
        {data?.map((t) => (
          <Card key={t.table}>
            <CardHeader className="gap-1">
              <div className="flex flex-wrap items-center gap-2">
                <CardTitle className="font-mono text-sm">{t.table}</CardTitle>
                {!t.declared && (
                  <span className="inline-flex items-center gap-1 rounded-full border border-rose-600/30 bg-rose-600/10 px-2 py-0.5 text-xs text-rose-700 dark:text-rose-400">
                    <AlertTriangle className="size-3" aria-hidden />
                    no grain declared
                  </span>
                )}
                {/* Documentation for a table that is not there. Left visible
                    rather than filtered out — the inconsistency is the point,
                    and a watch naming this table will fail, not succeed. */}
                {t.orphaned && (
                  <span className="inline-flex items-center gap-1 rounded-full border border-amber-600/30 bg-amber-600/10 px-2 py-0.5 text-xs text-amber-700 dark:text-amber-400">
                    <Unplug className="size-3" aria-hidden />
                    no such table in the database
                  </span>
                )}
              </div>
              {t.grain && <p className="text-sm text-muted-foreground">{t.grain}</p>}
            </CardHeader>

            <CardContent className="space-y-3 text-sm">
              {t.grain_keys.length > 0 && (
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                    <KeyRound className="size-3" aria-hidden /> grain
                  </span>
                  {t.grain_keys.map((k) => (
                    <code key={k} className="rounded bg-secondary px-1.5 py-0.5 text-xs">
                      {k}
                    </code>
                  ))}
                </div>
              )}

              {t.never_sum.length > 0 && (
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                    <Ban className="size-3" aria-hidden /> never sum
                  </span>
                  {t.never_sum.map((c) => (
                    <code
                      key={c}
                      className="rounded bg-rose-600/10 px-1.5 py-0.5 text-xs text-rose-700 dark:text-rose-400"
                    >
                      {c}
                    </code>
                  ))}
                </div>
              )}

              {t.time_column && (
                <div className="flex flex-wrap items-center gap-2">
                  <span className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                    <Clock className="size-3" aria-hidden /> time axis
                  </span>
                  <code className="rounded bg-secondary px-1.5 py-0.5 text-xs">{t.time_column}</code>
                </div>
              )}

              {t.warnings.length > 0 && (
                <ul className="space-y-1.5 border-l-2 border-amber-600/40 pl-3">
                  {t.warnings.map((w, i) => (
                    <li key={i} className="text-xs text-muted-foreground">
                      {w}
                    </li>
                  ))}
                </ul>
              )}

              <ColumnTable table={t} />
            </CardContent>
          </Card>
        ))}
      </div>
    </div>
  )
}
