import { StrictMode, Suspense, lazy } from 'react'
import { createRoot } from 'react-dom/client'
import './index.css'
import App from './App.jsx'

// The new browser shell (TabManager in the main process) while it is being brought up; the switch goes away after.
// Loaded lazily so its styles never touch the current shell.
const Root = import.meta.env.VITE_COMEX_SHELL === 'tabmanager' ? lazy(() => import('./BrowserApp.jsx')) : App

createRoot(document.getElementById('root')).render(
  <StrictMode>
    <Suspense fallback={null}>
      <Root />
    </Suspense>
  </StrictMode>,
)
