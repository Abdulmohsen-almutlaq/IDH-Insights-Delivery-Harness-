import { AlertTriangle, Check, HelpCircle, Loader2, Pencil } from "lucide-react"
import { useState } from "react"

import type { ColumnFact, Decision, DraftKind, ReviewItem, ReviewSheet } from "@/lib/api"
import { api } from "@/lib/api"
import { Button } from "@/components/ui/button"

/**
 * The review surface: only the places a generated file is *not* proven.
 *
 * A reviewer's job is to decide which lines to believe, and everything else in
 * the file is either proven by a query or plumbing. Showing the whole document
 * makes them hunt for the four lines that need them; showing only those four,
 * each with its basis and its current value, is the same review with the
 * searching removed.
 *
 * Decisions apply one at a time rather than as a batch you submit at the end.
 * Each one rewrites the file and re-runs the gate, so the verdict a reviewer
 * sees is always the verdict the Promote button will act on — there is no
 * pending state that can disagree with the file on disk.
 */

const KIND_STYLE: Record<ReviewItem["kind"], { label: string; className: string; help: string }> = {
  todo: {
    label: "DECIDE",
    className: "border-amber-500/50 text-amber-600 dark:text-amber-400",
    help: "Nothing can prove this either way. It blocks promotion until you choose.",
  },
  guessed: {
    label: "GUESSED",
    className: "border-sky-500/50 text-sky-600 dark:text-sky-400",
    help: "A model read the column name and inferred this. Usable as-is; confirm or change it.",
  },
  suspect: {
    label: "SUSPECT",
    className: "border-orange-500/50 text-orange-600 dark:text-orange-400",
    help: "The profiler thinks this looks wrong but cannot prove it.",
  },
}

function renderValue(value: unknown): string {
  if (value === null || value === undefined) return "not set"
  if (Array.isArray(value)) return value.length ? `[${value.join(", ")}]` : "empty"
  if (typeof value === "boolean") return value ? "yes" : "no"
  return String(value)
}

/**
 * An empty value is not something you can confirm.
 *
 * `grain_keys: []` is present in the document, so "accept" is mechanically
 * legal — it would drop the marker and leave the file exactly as blocked as
 * before, with the blocker now invisible. Offering that button teaches the
 * reviewer the buttons do not mean anything.
 */
function isEmpty(value: unknown): boolean {
  if (value === null || value === undefined || value === "") return true
  return Array.isArray(value) && value.length === 0
}

export function ReviewItems({
  kind,
  name,
  sheet,
  enabled,
  onChanged,
}: {
  kind: DraftKind
  name: string
  sheet: ReviewSheet
  enabled: boolean
  onChanged: (next: ReviewSheet) => void
}) {
  const [pending, setPending] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)

  async function decide(decision: Decision) {
    setPending(decision.path)
    setError(null)
    try {
      onChanged(await api.decide(kind, name, [decision]))
    } catch (e) {
      setError((e as Error).message)
    } finally {
      setPending(null)
    }
  }

  if (sheet.items.length === 0) {
    return (
      <p className="flex items-center gap-1.5 rounded-md border border-emerald-500/40 bg-emerald-500/5 px-2.5 py-2 text-xs">
        <Check className="size-3.5 text-emerald-600 dark:text-emerald-400" />
        Nothing left to review — every value is proven or already confirmed.
      </p>
    )
  }

  // Blocking items first: they are the difference between a draft you can
  // promote and one you cannot, and a reviewer scanning top-down should hit
  // them before the advisory ones.
  const ordered = [...sheet.items].sort((a, b) => Number(b.blocking) - Number(a.blocking))

  return (
    <div className="space-y-2">
      <p className="text-xs text-muted-foreground">
        {sheet.blocking > 0
          ? `${sheet.blocking} decision(s) block promotion, ${sheet.items.length - sheet.blocking} more worth a look.`
          : `${sheet.items.length} guessed value(s) — none block promotion.`}
      </p>

      {error && (
        <p className="rounded-md border border-red-500/40 bg-red-500/5 px-2.5 py-1.5 text-xs">
          {error}
        </p>
      )}

      {ordered.map((item) => (
        <ReviewRow
          key={item.path}
          item={item}
          busy={pending === item.path}
          disabled={!enabled || pending !== null}
          onDecide={decide}
        />
      ))}
    </div>
  )
}

/* -------------------------------------------------------------------------- */

function ReviewRow({
  item,
  busy,
  disabled,
  onDecide,
}: {
  item: ReviewItem
  busy: boolean
  disabled: boolean
  onDecide: (decision: Decision) => void
}) {
  const settled = item.present && !isEmpty(item.current)
  const [editing, setEditing] = useState(!settled)
  const [draft, setDraft] = useState(() => toInput(item))
  const style = KIND_STYLE[item.kind]

  return (
    <div
      className={`space-y-2 rounded-md border px-3 py-2 ${
        item.blocking ? "border-amber-500/40 bg-amber-500/5" : ""
      }`}
    >
      <div className="flex flex-wrap items-center gap-2">
        <span
          className={`rounded border px-1.5 py-0.5 text-[10px] font-medium uppercase tracking-wide ${style.className}`}
          title={style.help}
        >
          {item.blocking ? <AlertTriangle className="mr-1 inline size-3" /> : null}
          {style.label}
        </span>
        <span className="text-xs font-medium">{item.label}</span>
        <code className="text-[10px] text-muted-foreground">{item.path}</code>
      </div>

      <p className="text-xs leading-snug text-muted-foreground">{item.message}</p>

      {item.detail.length > 0 && (
        <ul className="space-y-0.5 border-l-2 pl-2.5">
          {item.detail.map((line, i) => (
            <li key={i} className="font-mono text-[10px] leading-snug text-muted-foreground">
              {line}
            </li>
          ))}
        </ul>
      )}

      {!editing ? (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-xs">
            Current: <code className="rounded bg-muted px-1.5 py-0.5">{renderValue(item.current)}</code>
          </span>
          <Button
            size="sm"
            variant="secondary"
            className="h-7 text-xs"
            disabled={disabled}
            onClick={() => onDecide({ path: item.path, action: "accept" })}
          >
            {busy ? <Loader2 className="mr-1 size-3 animate-spin" /> : <Check className="mr-1 size-3" />}
            Keep this
          </Button>
          <Button
            size="sm"
            variant="ghost"
            className="h-7 text-xs"
            disabled={disabled}
            onClick={() => setEditing(true)}
          >
            <Pencil className="mr-1 size-3" />
            Change
          </Button>
        </div>
      ) : (
        <div className="flex flex-wrap items-center gap-2">
          <ValueInput item={item} value={draft} onChange={setDraft} disabled={disabled} />
          <Button
            size="sm"
            className="h-7 text-xs"
            disabled={disabled}
            onClick={() => onDecide({ path: item.path, action: "set", value: fromInput(item, draft) })}
          >
            {busy && <Loader2 className="mr-1 size-3 animate-spin" />}
            Save
          </Button>
          {settled && (
            <Button
              size="sm"
              variant="ghost"
              className="h-7 text-xs"
              disabled={disabled}
              onClick={() => setEditing(false)}
            >
              Cancel
            </Button>
          )}
          {!settled && (
            <span className="flex items-center gap-1 text-[10px] text-muted-foreground">
              <HelpCircle className="size-3" />
              {item.present
                ? "empty in the file — there is nothing to keep"
                : "not set in the file — there is nothing to keep"}
            </span>
          )}
        </div>
      )}
    </div>
  )
}

/* ------------------------------------------------------- value marshalling */

function toInput(item: ReviewItem): string {
  if (Array.isArray(item.current)) return item.current.join(", ")
  if (typeof item.current === "boolean") return item.current ? "true" : "false"
  return item.current === null || item.current === undefined ? "" : String(item.current)
}

/**
 * The typed value the API stores.
 *
 * Types are not cosmetic here: writing "false" as a string into `additive`
 * would be truthy to every consumer, and a materiality floor as a string
 * silently fails every numeric comparison downstream.
 */
function fromInput(item: ReviewItem, raw: string): unknown {
  switch (item.field_type) {
    case "boolean":
      return raw === "true"
    case "number": {
      const n = Number(raw)
      return Number.isFinite(n) ? n : 0
    }
    case "list":
      return raw
        .split(",")
        .map((s) => s.trim())
        .filter(Boolean)
    default:
      return raw
  }
}

function ValueInput({
  item,
  value,
  onChange,
  disabled,
}: {
  item: ReviewItem
  value: string
  onChange: (v: string) => void
  disabled: boolean
}) {
  const base =
    "rounded-md border bg-background px-2 py-1 text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring disabled:opacity-60"

  if (item.field_type === "boolean") {
    return (
      <div className="flex gap-1">
        {[
          { v: "true", label: "Yes — safe to sum" },
          { v: "false", label: "No" },
        ].map(({ v, label }) => (
          <button
            key={v}
            type="button"
            disabled={disabled}
            onClick={() => onChange(v)}
            className={`rounded-md border px-2 py-1 text-xs transition-colors ${
              value === v
                ? "bg-secondary font-medium text-secondary-foreground"
                : "text-muted-foreground hover:bg-muted"
            }`}
          >
            {label}
          </button>
        ))}
      </div>
    )
  }

  // A column-valued list — grain keys, never_sum. Picking these by typing
  // means picking them blind, and grain picked blind is the failure the whole
  // semantics layer exists to prevent. So: the table, with the cardinality that
  // answers the question, and checkboxes over it.
  if (item.field_type === "list" && item.facts.length > 0) {
    return <ColumnPicker facts={item.facts} value={value} onChange={onChange} disabled={disabled} />
  }

  if (item.choices.length > 0 && item.field_type !== "list") {
    return (
      <select
        value={value}
        disabled={disabled}
        onChange={(e) => onChange(e.target.value)}
        className={base}
      >
        {item.field_type === "string" && <option value="">(none)</option>}
        {item.choices.map((c) => (
          <option key={c} value={c}>
            {c}
          </option>
        ))}
      </select>
    )
  }

  return (
    <input
      type={item.field_type === "number" ? "number" : "text"}
      value={value}
      disabled={disabled}
      onChange={(e) => onChange(e.target.value)}
      placeholder={item.field_type === "list" ? "comma, separated, values" : ""}
      className={`${base} min-w-56 flex-1 font-mono`}
    />
  )
}

/**
 * The table, as a pick-list.
 *
 * Nothing here validates the choice, and it must not pretend to: a selection
 * is only a proposal. Promotion re-runs `GROUP BY keys HAVING count(*) > 1`
 * against every live row and refuses with the duplicate-group count if the
 * claim is false. That refusal is the guarantee — this component's job is to
 * put the cardinalities in front of the person so the guess is an informed one.
 */
function ColumnPicker({
  facts,
  value,
  onChange,
  disabled,
}: {
  facts: ColumnFact[]
  value: string
  onChange: (v: string) => void
  disabled: boolean
}) {
  const chosen = value
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean)

  function toggle(name: string) {
    const next = chosen.includes(name) ? chosen.filter((c) => c !== name) : [...chosen, name]
    // Ordered by the table, not by click order — grain keys read as a
    // composite key and a stable order makes two files comparable.
    onChange(facts.filter((f) => next.includes(f.name)).map((f) => f.name).join(", "))
  }

  return (
    <div className="w-full space-y-1.5">
      <div className="divide-y rounded-md border">
        {facts.map((fact) => {
          const on = chosen.includes(fact.name)
          return (
            <label
              key={fact.name}
              className={`flex cursor-pointer items-start gap-2 px-2.5 py-1.5 text-xs ${
                on ? "bg-secondary/60" : "hover:bg-muted/50"
              } ${disabled ? "cursor-not-allowed opacity-60" : ""}`}
            >
              <input
                type="checkbox"
                checked={on}
                disabled={disabled}
                onChange={() => toggle(fact.name)}
                className="mt-0.5"
              />
              <span className="min-w-0 flex-1">
                <span className="font-mono">{fact.name}</span>
                <span className="ml-1.5 text-[10px] text-muted-foreground">{fact.type}</span>
                <span className="block text-[10px] text-muted-foreground">
                  {fact.is_unique && (
                    <span className="mr-1 font-medium text-emerald-600 dark:text-emerald-400">
                      unique
                    </span>
                  )}
                  {fact.note}
                </span>
              </span>
            </label>
          )
        })}
      </div>
      <p className="text-[10px] text-muted-foreground">
        {chosen.length === 0
          ? "Pick the columns that together make one row unique."
          : `Claiming one row = one (${chosen.join(", ")}). This is tested against every row before promotion.`}
      </p>
    </div>
  )
}
