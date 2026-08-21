import { AlertTriangle, Check, ChevronDown, Loader2, Ruler } from "lucide-react"
import { useEffect, useState } from "react"

import type { ThresholdRecommendation, ThresholdSheet } from "@/lib/api"
import { api } from "@/lib/api"
import { Button } from "@/components/ui/button"

/**
 * Approving a measured threshold.
 *
 * The absolute threshold is the one value in a watch that cannot be read off a
 * schema — it depends on how big the numbers actually are. Left to a model it
 * gets guessed, and this watch set carries the evidence: one watch was gating
 * Brazilian state revenue at 100 BRL, a threshold a quiet afternoon clears.
 *
 * So the recommendation here is *measured*, from a previous run's extract at
 * the same grain findings are made at, and it arrives with the distribution it
 * came from. A watch that has never run says so rather than offering a number —
 * replacing one guess with another would be the same bug wearing a badge.
 *
 * Nothing is applied without a click. The button is "Apply", not "Fix", because
 * where the threshold should sit is a judgement about what is worth acting on, and
 * that judgement is not the machine's to make.
 */
export function ThresholdReview({ watchId, enabled }: { watchId: string; enabled: boolean }) {
  const [open, setOpen] = useState(false)
  const [sheet, setSheet] = useState<ThresholdSheet | null>(null)
  const [chosen, setChosen] = useState<Record<string, number>>({})
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [saved, setSaved] = useState(false)

  useEffect(() => {
    if (!open || sheet) return
    setBusy(true)
    api
      .thresholds(watchId)
      .then(setSheet)
      .catch((e: Error) => setError(e.message))
      .finally(() => setBusy(false))
  }, [open, sheet, watchId])

  async function apply() {
    if (!sheet) return
    setBusy(true)
    setError(null)
    try {
      const thresholds = Object.entries(chosen).map(([metric, min_amount]) => ({
        metric,
        min_amount,
      }))
      setSheet(await api.setThresholds(watchId, thresholds))
      setChosen({})
      setSaved(true)
      setTimeout(() => setSaved(false), 2000)
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setBusy(false)
    }
  }

  const pending = Object.keys(chosen).length

  return (
    <div className="space-y-2 border-t pt-3">
      <button
        type="button"
        onClick={() => setOpen((o) => !o)}
        className="flex items-center gap-1.5 text-xs text-muted-foreground hover:text-foreground"
      >
        <ChevronDown
          className={`size-3.5 transition-transform ${open ? "" : "-rotate-90"}`}
          aria-hidden
        />
        <Ruler className="size-3.5" aria-hidden />
        {open ? "Hide threshold check" : "Check these thresholds against the data"}
      </button>

      {open && (
        <div className="space-y-2">
          {busy && !sheet && (
            <p className="flex items-center gap-2 text-xs text-muted-foreground">
              <Loader2 className="size-3.5 animate-spin" /> measuring…
            </p>
          )}

          {error && (
            <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-1.5 text-xs">
              {error}
            </p>
          )}

          {saved && (
            <p className="flex items-center gap-1.5 rounded-md border border-emerald-500/40 bg-emerald-500/5 px-2.5 py-1.5 text-xs">
              <Check className="size-3.5 text-emerald-600 dark:text-emerald-400" />
              Written to the watch file and re-validated.
            </p>
          )}

          {sheet?.recommendations.map((rec) => (
            <ThresholdRow
              key={rec.metric}
              rec={rec}
              picked={chosen[rec.metric] !== undefined}
              disabled={!enabled || busy}
              onToggle={() =>
                setChosen((prev) => {
                  const next = { ...prev }
                  if (next[rec.metric] !== undefined) delete next[rec.metric]
                  else if (rec.recommended !== null) next[rec.metric] = rec.recommended
                  return next
                })
              }
            />
          ))}

          {sheet && sheet.recommendations.length === 0 && (
            <p className="text-xs text-muted-foreground">
              This watch declares no control totals, so there is no measure to set a threshold for.
            </p>
          )}

          {pending > 0 && (
            <Button size="sm" className="h-7 text-xs" onClick={apply} disabled={!enabled || busy}>
              {busy && <Loader2 className="mr-1 size-3 animate-spin" />}
              Apply {pending} threshold{pending > 1 ? "s" : ""}
            </Button>
          )}

          {sheet && !enabled && (
            <p className="text-xs text-muted-foreground">
              read-only — start the API with{" "}
              <code className="rounded bg-muted px-1">AID_ENABLE_AUTHORING=1</code> to apply
            </p>
          )}
        </div>
      )}
    </div>
  )
}

function fmt(value: number | null, unit: string): string {
  if (value === null) return "—"
  const n = Math.abs(value) >= 10 ? value.toLocaleString(undefined, { maximumFractionDigits: 0 })
                                  : value.toLocaleString(undefined, { maximumFractionDigits: 1 })
  return unit ? `${n} ${unit}` : n
}

function ThresholdRow({
  rec,
  picked,
  disabled,
  onToggle,
}: {
  rec: ThresholdRecommendation
  picked: boolean
  disabled: boolean
  onToggle: () => void
}) {
  // "unmeasurable" is not a soft version of a recommendation — it is the
  // absence of one, and it must not be rendered as though a number were being
  // withheld out of caution.
  if (rec.basis === "unmeasurable") {
    return (
      <div className="rounded-md border border-dashed px-2.5 py-2 text-xs">
        <p className="font-medium">
          {rec.metric}{" "}
          <span className="font-normal text-muted-foreground">
            threshold {fmt(rec.current, rec.unit)}
          </span>
        </p>
        <p className="mt-0.5 text-[11px] text-muted-foreground">{rec.explain}</p>
      </div>
    )
  }

  if (!rec.changed) {
    return (
      <div className="rounded-md border px-2.5 py-2 text-xs">
        <p className="flex items-center gap-1.5">
          <Check className="size-3.5 text-emerald-600 dark:text-emerald-400" />
          <span className="font-medium">{rec.metric}</span>
          <span className="text-muted-foreground">
            {fmt(rec.current, rec.unit)} matches the data
          </span>
        </p>
        <p className="mt-0.5 text-[11px] text-muted-foreground">{rec.explain}</p>
      </div>
    )
  }

  const tighter = (rec.recommended ?? 0) > (rec.current ?? 0)
  // The empty metric is the watch-level fallback, not a measure. Labelling it
  // with a blank name would read as a bug; it needs its own words.
  const name = rec.metric === "" ? "fallback threshold" : rec.metric

  return (
    <div
      className={`space-y-1.5 rounded-md border px-2.5 py-2 text-xs ${
        picked ? "border-emerald-500/50 bg-emerald-500/5" : "border-amber-500/40 bg-amber-500/5"
      }`}
    >
      <p className="flex flex-wrap items-center gap-1.5">
        <AlertTriangle className="size-3.5 text-amber-600 dark:text-amber-400" />
        <span className="font-medium">{name}</span>
        <code className="rounded bg-muted px-1 line-through opacity-70">
          {fmt(rec.current, rec.unit)}
        </code>
        <span aria-hidden>→</span>
        <code className="rounded bg-muted px-1 font-medium">{fmt(rec.recommended, rec.unit)}</code>
        <span className="text-[10px] uppercase tracking-wide text-muted-foreground">
          {tighter ? "stricter — fires less" : "looser — fires more"}
        </span>
      </p>

      <p className="text-[11px] leading-snug text-muted-foreground">{rec.explain}</p>

      <Button
        size="sm"
        variant={picked ? "default" : "secondary"}
        className="h-6 text-[11px]"
        disabled={disabled}
        onClick={onToggle}
      >
        {picked ? <Check className="mr-1 size-3" /> : null}
        {picked ? "Will apply" : "Use this"}
      </Button>
    </div>
  )
}
