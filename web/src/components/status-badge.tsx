import { AlertTriangle, CheckCircle2, CircleDashed, HelpCircle, ShieldAlert } from "lucide-react"

import { STATUS, type RunStatus } from "@/lib/api"
import { cn } from "@/lib/utils"
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip"

const TONE = {
  good: "border-emerald-600/30 bg-emerald-600/10 text-emerald-700 dark:text-emerald-400",
  warn: "border-amber-600/30 bg-amber-600/10 text-amber-700 dark:text-amber-400",
  bad: "border-rose-600/30 bg-rose-600/10 text-rose-700 dark:text-rose-400",
  muted: "border-border bg-muted text-muted-foreground",
} as const

const ICON = {
  delivered: CheckCircle2,
  nothing_notable: CircleDashed,
  inconclusive: AlertTriangle,
  withheld: ShieldAlert,
  aborted: ShieldAlert,
  unknown: HelpCircle,
} as const

export function StatusBadge({ status, className }: { status: RunStatus; className?: string }) {
  const meta = STATUS[status] ?? STATUS.unknown
  const Icon = ICON[status] ?? HelpCircle
  return (
    <Tooltip>
      <TooltipTrigger
        render={
          <span
            className={cn(
              "inline-flex shrink-0 cursor-help items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium",
              TONE[meta.tone],
              className,
            )}
          >
            <Icon className="size-3.5" aria-hidden />
            {meta.label}
          </span>
        }
      />
      <TooltipContent className="max-w-xs">{meta.help}</TooltipContent>
    </Tooltip>
  )
}
