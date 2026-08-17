import { Navigate, Route, BrowserRouter as Router, Routes } from "react-router-dom"

import { TooltipProvider } from "@/components/ui/tooltip"
import { HealthProvider } from "@/lib/health"
import { Layout } from "@/components/layout"
import { RunsPage } from "@/pages/runs"
import { RunDetailPage } from "@/pages/run-detail"
import { WatchesPage } from "@/pages/watches"
import { TablesPage } from "@/pages/tables"
import { AdminPage } from "@/pages/admin"

export default function App() {
  return (
    <TooltipProvider delay={200}>
      <HealthProvider>
      <Router>
        <Routes>
          <Route element={<Layout />}>
            <Route path="/" element={<Navigate to="/runs" replace />} />
            <Route path="/runs" element={<RunsPage />} />
            <Route path="/runs/:runId" element={<RunDetailPage />} />
            <Route path="/watches" element={<WatchesPage />} />
            <Route path="/tables" element={<TablesPage />} />
            <Route path="/admin" element={<AdminPage />} />
          </Route>
        </Routes>
      </Router>
      </HealthProvider>
    </TooltipProvider>
  )
}
