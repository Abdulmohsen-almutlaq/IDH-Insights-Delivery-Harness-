import { NavLink, Outlet } from "react-router-dom"
import { Database, Eye, FileText, Moon, Pencil, PlugZap, ShieldCheck, Sun } from "lucide-react"
import { useEffect, useState } from "react"

import { Button } from "@/components/ui/button"
import { useHealth } from "@/lib/health"
import { cn } from "@/lib/utils"

const NAV = [
  { to: "/runs", label: "Runs", icon: FileText, hint: "Briefs and their evidence" },
  { to: "/watches", label: "Watches", icon: Eye, hint: "Monitored questions" },
  { to: "/tables", label: "Semantics", icon: Database, hint: "What one row means" },
  { to: "/admin", label: "Admin", icon: ShieldCheck, hint: "What needs a human" },
  { to: "/setup", label: "Setup", icon: PlugZap, hint: "Connect a database and a sandbox" },
]

function ThemeToggle() {
  const [dark, setDark] = useState(
    () =>
      localStorage.getItem("aid-theme") === "dark" ||
      (!localStorage.getItem("aid-theme") &&
        window.matchMedia("(prefers-color-scheme: dark)").matches),
  )
  useEffect(() => {
    document.documentElement.classList.toggle("dark", dark)
    localStorage.setItem("aid-theme", dark ? "dark" : "light")
  }, [dark])

  return (
    <Button variant="ghost" size="icon" onClick={() => setDark((d) => !d)} aria-label="Toggle theme">
      {dark ? <Sun className="size-4" /> : <Moon className="size-4" />}
    </Button>
  )
}

/**
 * Whether this instance accepts writes.
 *
 * The badge used to read "read-only" unconditionally, which stopped being true
 * the moment drafts became promotable from the browser. A permanent label
 * describing a permission the app no longer has is worse than no label: it is
 * the header telling you the opposite of what the buttons below it will do.
 */
function WriteState() {
  const { ready, authoringEnabled } = useHealth()
  if (!ready) return null

  return authoringEnabled ? (
    <span
      className="hidden items-center gap-1 rounded border border-amber-500/50 px-2 py-0.5 text-[10px] uppercase tracking-wide text-amber-600 md:inline-flex dark:text-amber-400"
      title="AID_ENABLE_AUTHORING is set. Drafts can be promoted and materiality floors edited from this browser."
    >
      <Pencil className="size-3" aria-hidden />
      authoring on
    </span>
  ) : (
    <span
      className="hidden rounded border px-2 py-0.5 text-[10px] uppercase tracking-wide text-muted-foreground md:inline"
      title="No write endpoint is reachable. Start the API with AID_ENABLE_AUTHORING=1 to allow promotion."
    >
      read-only
    </span>
  )
}

/**
 * How much setup is left, visible from every page.
 *
 * Unfinished setup is the reason most other pages are empty, and without this
 * the connection between the two is something the operator has to work out.
 * Silent when there is nothing outstanding — a badge that is always there stops
 * being read.
 */
function SetupBadge() {
  const { ready, remaining } = useHealth()
  if (!ready || !remaining) return null
  return (
    <span
      className="ml-0.5 rounded-full bg-amber-500/15 px-1.5 text-[10px] font-medium text-amber-700 dark:text-amber-400"
      title={`${remaining} setup step${remaining === 1 ? "" : "s"} outstanding`}
    >
      {remaining}
    </span>
  )
}

export function Layout() {
  return (
    <div className="min-h-screen bg-background text-foreground">
      <header className="sticky top-0 z-30 border-b bg-background/80 backdrop-blur">
        <div className="mx-auto flex h-14 max-w-7xl items-center gap-6 px-6">
          <div className="flex items-baseline gap-2">
            <span className="text-sm font-semibold tracking-tight">AI Data Investigation Platform</span>
            <span className="hidden text-xs text-muted-foreground sm:inline">
              the model never computes the numbers
            </span>
          </div>

          <nav className="flex items-center gap-1">
            {NAV.map(({ to, label, icon: Icon, hint }) => (
              <NavLink
                key={to}
                to={to}
                title={hint}
                className={({ isActive }) =>
                  cn(
                    "flex items-center gap-1.5 rounded-md px-3 py-1.5 text-sm transition-colors",
                    isActive
                      ? "bg-secondary font-medium text-secondary-foreground"
                      : "text-muted-foreground hover:bg-muted hover:text-foreground",
                  )
                }
              >
                <Icon className="size-4" aria-hidden />
                {label}
                {to === "/setup" ? <SetupBadge /> : null}
              </NavLink>
            ))}
          </nav>

          <div className="ml-auto flex items-center gap-2">
            <WriteState />
            <ThemeToggle />
          </div>
        </div>
      </header>

      <main className="mx-auto max-w-7xl px-6 py-8">
        <Outlet />
      </main>
    </div>
  )
}
