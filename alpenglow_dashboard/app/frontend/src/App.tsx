/* Root: providers + router (C1).
 *
 * Provider order: ToastProvider (global) → UiStateProvider (shared Overview
 * filters, see store/ui.tsx) → router. The Shell is the layout route that
 * carries the sidebar + polled data context; the three views nest under it:
 *   /                → Overview   (C2)
 *   /security        → Security: services with open findings, by verdict
 *   /updates         → Updates    (C3)
 *   /services/:id    → Detail     (C4)
 */

import { lazy, Suspense } from "react";
import { BrowserRouter, Navigate, Route, Routes } from "react-router-dom";

import { ToastProvider } from "./store/toast";
import { UiStateProvider } from "./store/ui";

// The editor carries CodeMirror, so it loads only when opened.
const ProvingRules = lazy(() => import("./views/ProvingRules").then((m) => ({ default: m.ProvingRules })));
const AgentEdit = lazy(() => import("./views/AgentEdit").then((m) => ({ default: m.AgentEdit })));
import { AgentRun } from "./views/AgentRun";
import { Agents } from "./views/Agents";
import { Detail } from "./views/Detail";
import { DiscordSettings } from "./views/DiscordSettings";
import { Overview } from "./views/Overview";
import { Proving, ProvingStack } from "./views/Proving";
import { Security } from "./views/Security";
import { Shell } from "./views/Shell";
import { Updates } from "./views/Updates";

export default function App() {
  return (
    <ToastProvider>
      <UiStateProvider>
        <BrowserRouter>
          <Routes>
            <Route element={<Shell />}>
              <Route index element={<Overview />} />
              <Route path="updates" element={<Updates />} />
              <Route path="security" element={<Security />} />
              <Route path="agents" element={<Agents />} />
              <Route path="proving" element={<Proving />} />
              <Route path="proving/rules" element={<Suspense fallback={null}><ProvingRules /></Suspense>} />
              <Route path="proving/:name" element={<ProvingStack />} />
              <Route path="agents/runs/:id" element={<AgentRun />} />
              <Route path="agents/:name/edit" element={
                  <Suspense fallback={null}>
                    <AgentEdit />
                  </Suspense>
                } />
              <Route path="services/:id" element={<Detail />} />
              <Route path="settings/discord" element={<DiscordSettings />} />
              <Route path="*" element={<Navigate to="/" replace />} />
            </Route>
          </Routes>
        </BrowserRouter>
      </UiStateProvider>
    </ToastProvider>
  );
}
