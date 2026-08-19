import { AlertCircle, ArrowRight, Inbox } from "lucide-react"
import { Link } from "react-router-dom"

import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Skeleton } from "@/components/ui/skeleton"

export function LoadingRows({ rows = 4 }: { rows?: number }) {
  return (
    <div className="space-y-3">
      {Array.from({ length: rows }).map((_, i) => (
        <Skeleton key={i} className="h-20 w-full" />
      ))}
    </div>
  )
}

export function ErrorState({ error }: { error: string }) {
  // A 502 is the API being down as surely as a network error is — nginx serves
  // this page and proxies /api, so the page loading proves nothing about the
  // backend. Reporting that as "something went wrong" sent people looking for a
  // bug in the UI when the fix was to start one container.
  const offline = /failed to fetch|networkerror|502|503|504|bad gateway/i.test(error)
  return (
    <Alert variant="destructive">
      <AlertCircle className="size-4" />
      <AlertTitle>{offline ? "The API is not running" : "Something went wrong"}</AlertTitle>
      <AlertDescription className="space-y-2">
        <p className="font-mono text-xs">{error}</p>
        {offline && (
          <div className="space-y-1">
            <p>The page you are looking at is served by nginx; the data comes from a separate
              service. Start it with:</p>
            <code className="block rounded bg-muted px-2 py-1 text-xs">
              docker compose up -d api
            </code>
            <p className="text-xs opacity-80">
              Developing against a local uvicorn instead? Set{" "}
              <code className="rounded bg-muted px-1 py-0.5">
                AID_API_UPSTREAM=host.docker.internal:8000
              </code>
            </p>
          </div>
        )}
      </AlertDescription>
    </Alert>
  )
}

/**
 * Nothing here yet.
 *
 * `action` is the important half. An empty page that only says "no runs yet"
 * makes the reader work out what to do next; one that offers the step that
 * fills it does not. Prefer it over a command to copy — a command in a UI goes
 * stale the moment a flag changes, and a link cannot.
 */
export function EmptyState({
  title,
  hint,
  action,
}: {
  title: string
  hint?: React.ReactNode
  action?: { to: string; label: string }
}) {
  return (
    <div className="flex flex-col items-center gap-2 rounded-xl border border-dashed py-20 text-center">
      <Inbox className="size-8 text-muted-foreground" aria-hidden />
      <p className="font-medium">{title}</p>
      {hint && <p className="max-w-md px-6 text-sm leading-relaxed text-muted-foreground">{hint}</p>}
      {action && (
        <Link
          to={action.to}
          className="mt-2 inline-flex items-center gap-1.5 rounded-md bg-primary px-3 py-1.5 text-sm font-medium text-primary-foreground transition-opacity hover:opacity-90"
        >
          {action.label}
          <ArrowRight className="size-3.5" />
        </Link>
      )}
    </div>
  )
}
