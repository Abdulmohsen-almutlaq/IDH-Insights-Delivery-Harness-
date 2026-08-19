import type { ReactNode } from "react"

/**
 * The top of every page.
 *
 * Extracted because four pages had each grown their own version, and they had
 * drifted: three heading sizes, two spacing values, and a description that ran
 * the full 1280px on two of them and was capped on a third. None of that was a
 * decision — it was four people writing the same block on different days.
 *
 * Two things it fixes:
 *
 * **Reading width.** The description is capped near 65 characters per line. Set
 * across the full grid width, a two-line paragraph becomes one very long line
 * and the eye loses the return sweep between them. The page can stay wide for
 * data; the prose must not.
 *
 * **A stable landmark.** Same size, same spacing, same place on every page, so
 * moving between them does not feel like arriving somewhere unrelated.
 */
export function PageHeader({
  title,
  description,
  action,
  children,
}: {
  title: string
  description?: ReactNode
  /** Right-aligned control — a refresh button, a filter toggle. */
  action?: ReactNode
  /** Secondary line under the description: counts, freshness, provenance. */
  children?: ReactNode
}) {
  return (
    <header className="flex flex-wrap items-start justify-between gap-x-6 gap-y-3">
      <div className="min-w-0 space-y-1.5">
        <h1 className="text-2xl font-semibold tracking-tight">{title}</h1>
        {description ? (
          <p className="max-w-[65ch] text-sm leading-relaxed text-muted-foreground">
            {description}
          </p>
        ) : null}
        {children}
      </div>
      {action ? <div className="shrink-0">{action}</div> : null}
    </header>
  )
}
