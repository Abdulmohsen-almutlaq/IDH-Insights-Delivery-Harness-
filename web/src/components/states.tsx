import { AlertCircle, Inbox } from "lucide-react"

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
  const offline = /failed to fetch|networkerror/i.test(error)
  return (
    <Alert variant="destructive">
      <AlertCircle className="size-4" />
      <AlertTitle>{offline ? "Cannot reach the API" : "Something went wrong"}</AlertTitle>
      <AlertDescription className="space-y-2">
        <p className="font-mono text-xs">{error}</p>
        {offline && (
          <p>
            Start it with{" "}
            <code className="rounded bg-muted px-1 py-0.5 text-xs">
              uvicorn aid.api:app --host 127.0.0.1
            </code>
          </p>
        )}
      </AlertDescription>
    </Alert>
  )
}

export function EmptyState({ title, hint }: { title: string; hint?: React.ReactNode }) {
  return (
    <div className="flex flex-col items-center gap-2 rounded-lg border border-dashed py-16 text-center">
      <Inbox className="size-8 text-muted-foreground" aria-hidden />
      <p className="font-medium">{title}</p>
      {hint && <p className="max-w-md text-sm text-muted-foreground">{hint}</p>}
    </div>
  )
}
