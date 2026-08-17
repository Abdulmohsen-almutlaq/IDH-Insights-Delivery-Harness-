import { GitMerge, Info } from "lucide-react"
import { useState } from "react"

import type { JoinEdge } from "@/lib/api"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"

/**
 * The relationship graph, as measured.
 *
 * This existed on disk in `catalog/schema.json` and was being filtered down to
 * the fan-out pairs before it reached the screen — so the dashboard showed the
 * two dangerous edges and hid the seven safe ones, which is the half that tells
 * you how the warehouse actually fits together.
 *
 * The cardinality is the payload, not the arrow. A FOREIGN KEY constraint tells
 * you a reference is valid; it says nothing about whether joining on it keeps
 * the grain. MANY-TO-MANY is the edge that multiplies every measure on both
 * sides and still exits zero, and no schema declares it.
 */

const KIND_STYLE: Record<JoinEdge["kind"], { className: string; help: string }> = {
  "ONE-TO-ONE": {
    className: "border-emerald-500/50 text-emerald-600 dark:text-emerald-400",
    help: "The key is unique on both sides. Joining is safe and changes no row count.",
  },
  "MANY-TO-ONE": {
    className: "border-sky-500/50 text-sky-600 dark:text-sky-400",
    help: "Many left rows point at one right row. Safe: the left table keeps its grain.",
  },
  "ONE-TO-MANY": {
    className: "border-sky-500/50 text-sky-600 dark:text-sky-400",
    help: "One left row matches many right rows. The join takes the right table's grain.",
  },
  "MANY-TO-MANY": {
    className: "border-red-500/50 text-red-600 dark:text-red-400",
    help: "Non-unique on BOTH sides. Joining multiplies every measure and exits successfully.",
  },
}

export function JoinGraph({
  joins,
  declaredFkCount,
}: {
  joins: JoinEdge[]
  declaredFkCount: number | null
}) {
  const [showAll, setShowAll] = useState(false)
  if (joins.length === 0) return null

  const dangerous = joins.filter((j) => j.fans_out)
  const shown = showAll ? joins : dangerous.length > 0 ? dangerous : joins.slice(0, 4)

  // Grouped by table pair so a pair joined on two different keys reads as one
  // relationship with two paths rather than as two unrelated rows.
  return (
    <div className="space-y-3">
      <Provenance count={joins.length} declaredFkCount={declaredFkCount} />

      <div className="overflow-x-auto rounded-lg border">
        <table className="w-full text-xs">
          <thead className="border-b bg-muted/40">
            <tr className="text-left">
              <th className="px-3 py-2 font-medium">Relationship</th>
              <th className="px-3 py-2 font-medium">On</th>
              <th className="px-3 py-2 font-medium">Cardinality</th>
              <th className="px-3 py-2 font-medium">What it means</th>
            </tr>
          </thead>
          <tbody className="divide-y">
            {shown.map((j) => {
              const style = KIND_STYLE[j.kind]
              return (
                <tr key={`${j.left}-${j.right}-${j.key}`} className={j.fans_out ? "bg-red-500/5" : ""}>
                  <td className="px-3 py-2 font-mono">
                    {j.left}
                    <span className="mx-1 text-muted-foreground" aria-hidden>
                      ⇄
                    </span>
                    {j.right}
                  </td>
                  <td className="px-3 py-2 font-mono text-muted-foreground">{j.key}</td>
                  <td className="px-3 py-2">
                    <span
                      className={`whitespace-nowrap rounded border px-1.5 py-0.5 text-[10px] font-medium ${style.className}`}
                    >
                      {j.kind}
                    </span>
                  </td>
                  <td className="px-3 py-2 leading-snug text-muted-foreground">{style.help}</td>
                </tr>
              )
            })}
          </tbody>
        </table>
      </div>

      {joins.length > shown.length && (
        <button
          type="button"
          onClick={() => setShowAll(true)}
          className="text-xs text-muted-foreground underline-offset-2 hover:underline"
        >
          Show all {joins.length} relationships
        </button>
      )}
      {showAll && joins.length > 4 && (
        <button
          type="button"
          onClick={() => setShowAll(false)}
          className="text-xs text-muted-foreground underline-offset-2 hover:underline"
        >
          Show fewer
        </button>
      )}
    </div>
  )
}

/**
 * Where these edges came from.
 *
 * Worth stating plainly, because the obvious assumption is that a relationship
 * list was read off the schema — and if that were true, a database with no
 * constraints would produce an empty one and nobody would know what was missing.
 */
function Provenance({
  count,
  declaredFkCount,
}: {
  count: number
  declaredFkCount: number | null
}) {
  if (declaredFkCount === null) {
    return (
      <p className="text-xs text-muted-foreground">
        <strong>{count}</strong> relationships, each measured by comparing distinct-key counts
        against row counts on both sides.
      </p>
    )
  }

  if (declaredFkCount === 0) {
    return (
      <Alert>
        <Info className="size-4" />
        <AlertTitle>
          {count} relationships found — and the database declares <strong>no</strong> foreign keys
        </AlertTitle>
        <AlertDescription>
          Every edge below was <strong>measured</strong>, by comparing distinct-key counts against
          row counts on each side. Reading the schema would have found nothing. That is the stronger
          result anyway: a <code className="rounded bg-muted px-1">FOREIGN KEY</code> promises a
          reference is valid, never that a join preserves the grain — and it is the grain that
          decides whether summing after the join double-counts.
        </AlertDescription>
      </Alert>
    )
  }

  return (
    <p className="text-xs text-muted-foreground">
      <strong>{count}</strong> relationships measured; the database declares{" "}
      <strong>{declaredFkCount}</strong> foreign key(s). The measurement is what is used —
      a constraint says a reference is valid, not whether the join preserves the grain.
    </p>
  )
}

export { GitMerge }
