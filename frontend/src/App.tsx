import { useCallback, useEffect, useRef, useState } from 'react'
import { api, ApiError, type CreateJobPayload } from './lib/api'
import { EMPTY_FILTERS, type InputAnalysis, type InputType, type Job, type JobStats, type Lead, type LeadFilters, type LeadPage } from './lib/types'
import { SourceForm } from './components/SourceForm'
import { RunStatus } from './components/RunStatus'
import { LeadTable } from './components/LeadTable'
import { LeadDrawer } from './components/LeadDrawer'
import { AdminDashboard } from './components/AdminDashboard'
import {
  applyTheme, loadPreference, resolveTheme, savePreference, watchSystemTheme,
  THEME_OPTIONS, type ThemePreference,
} from './lib/theme'

const PAGE_SIZE = 100
const POLL_MS = 1500

type View = 'discovery' | 'admin'

export default function App() {
  const [view, setView] = useState<View>('discovery')
  const [themePref, setThemePref] = useState<ThemePreference>(loadPreference)
  const [limits, setLimits] = useState<Record<string, number | boolean> | null>(null)
  const [job, setJob] = useState<Job | null>(null)
  const [stats, setStats] = useState<JobStats | null>(null)
  const [leadPage, setLeadPage] = useState<LeadPage | null>(null)
  const [leadsLoading, setLeadsLoading] = useState(false)
  const [filters, setFilters] = useState<LeadFilters>(EMPTY_FILTERS)
  const [offset, setOffset] = useState(0)
  const [selected, setSelected] = useState<Set<number>>(new Set())
  const [openLead, setOpenLead] = useState<Lead | null>(null)
  const [history, setHistory] = useState<Job[]>([])
  const [error, setError] = useState('')
  const [toast, setToast] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [masterRows, setMasterRows] = useState<number | null>(null)

  const pollRef = useRef<number | null>(null)

  useEffect(() => {
    applyTheme(resolveTheme(themePref))
    savePreference(themePref)
    if (themePref !== 'system') return
    // Only track the OS while the user has actually asked us to.
    return watchSystemTheme(applyTheme)
  }, [themePref])

  useEffect(() => {
    api.getConfig().then((c) => setLimits(c.limits)).catch(() => undefined)
    api.getMasterStats().then((m) => setMasterRows(m.rows)).catch(() => undefined)
    refreshHistory()
  }, [])

  const showToast = useCallback((message: string) => {
    setToast(message)
    window.setTimeout(() => setToast(''), 2600)
  }, [])

  function refreshHistory() {
    api.listJobs(15).then(setHistory).catch(() => undefined)
  }

  // --- job polling ---------------------------------------------------------
  const stopPolling = useCallback(() => {
    if (pollRef.current !== null) {
      window.clearInterval(pollRef.current)
      pollRef.current = null
    }
  }, [])

  const startPolling = useCallback((jobId: string) => {
    stopPolling()
    pollRef.current = window.setInterval(async () => {
      try {
        const fresh = await api.getJob(jobId)
        setJob(fresh)
        if (fresh.status !== 'RUNNING' && fresh.status !== 'PENDING') {
          stopPolling()
          setSubmitting(false)
          refreshHistory()
          api.getStats(jobId).then(setStats).catch(() => undefined)
        }
      } catch {
        stopPolling()
        setSubmitting(false)
      }
    }, POLL_MS)
  }, [stopPolling])

  useEffect(() => stopPolling, [stopPolling])

  // Reload leads whenever the job, filters or page changes.
  useEffect(() => {
    if (!job) return
    let cancelled = false
    setLeadsLoading(true)
    api
      .listLeads(job.job_id, filters, PAGE_SIZE, offset)
      .then((page) => { if (!cancelled) setLeadPage(page) })
      .catch(() => { if (!cancelled) setLeadPage(null) })
      .finally(() => { if (!cancelled) setLeadsLoading(false) })
    return () => { cancelled = true }
  }, [job?.job_id, job?.status, job?.funnel.final_leads, filters, offset])

  useEffect(() => { setOffset(0) }, [filters])

  // --- actions -------------------------------------------------------------
  async function createJob(payload: CreateJobPayload) {
    setError('')
    setSubmitting(true)
    setStats(null)
    setLeadPage(null)
    setSelected(new Set())
    setFilters(EMPTY_FILTERS)
    setOffset(0)
    try {
      const created = await api.createJob(payload)
      setJob(created)
      startPolling(created.job_id)
      refreshHistory()
    } catch (err) {
      setSubmitting(false)
      setError(err instanceof ApiError ? err.message : 'Could not start the job.')
    }
  }

  async function analyze(value: string, inputType: InputType): Promise<InputAnalysis | null> {
    try {
      return await api.analyze(value, inputType)
    } catch (err) {
      setError(err instanceof ApiError ? err.message : 'Could not analyse that input.')
      return null
    }
  }

  async function cancel() {
    if (!job) return
    try {
      setJob(await api.cancelJob(job.job_id))
      showToast('Cancelling the run…')
    } catch {
      showToast('Could not cancel the run.')
    }
  }

  async function openJob(target: Job) {
    stopPolling()
    setJob(target)
    setSelected(new Set())
    setFilters(EMPTY_FILTERS)
    setOffset(0)
    setStats(null)
    api.getStats(target.job_id).then(setStats).catch(() => undefined)
    if (target.status === 'RUNNING' || target.status === 'PENDING') {
      setSubmitting(true)
      startPolling(target.job_id)
    } else {
      setSubmitting(false)
    }
  }

  async function downloadRunCsv() {
    if (!job) return
    try {
      const { filename } = await api.downloadRunCsv(job.job_id)
      const saved = await api.saveRunCsv(job.job_id)
      setMasterRows(saved.master.rows)
      showToast(`Saved ${filename} · master now ${saved.master.rows} leads (+${saved.master.added})`)
    } catch {
      showToast('Could not download the CSV.')
    }
  }

  async function downloadMasterCsv() {
    try {
      const { filename } = await api.downloadMasterCsv()
      showToast(`Downloaded ${filename}.`)
    } catch {
      showToast('Could not download the master CSV.')
    }
  }

  async function exportLeads(format: 'csv' | 'xlsx' | 'json', selectedOnly: boolean) {
    if (!job) return
    try {
      const count = await api.exportLeads(job.job_id, format, {
        leadIds: selectedOnly ? [...selected] : undefined,
        filters,
      })
      showToast(`Exported ${count} lead${count === 1 ? '' : 's'} as ${format.toUpperCase()}.`)
    } catch {
      showToast('Export failed.')
    }
  }

  function copy(text: string, label: string) {
    navigator.clipboard.writeText(text).then(
      () => showToast(`${label} copied.`),
      () => showToast('Could not copy to clipboard.'),
    )
  }

  const jobFinished = !!job && job.status !== 'RUNNING' && job.status !== 'PENDING'

  return (
    <div className="app">
      <header className="topbar">
        <div className="brand">
          <span className="brand-mark">L</span>
          <span>Lead Generation</span>
          <span className="brand-sub">Discovery &amp; Extraction Engine</span>
        </div>
        <nav className="view-switch" role="group" aria-label="View">
          <button
            type="button"
            className={`view-opt${view === 'discovery' ? ' active' : ''}`}
            onClick={() => setView('discovery')}
            aria-pressed={view === 'discovery'}
          >
            Discovery
          </button>
          <button
            type="button"
            className={`view-opt${view === 'admin' ? ' active' : ''}`}
            onClick={() => setView('admin')}
            aria-pressed={view === 'admin'}
          >
            Admin
          </button>
        </nav>
        <div className="topbar-spacer" />
        <div className="theme-switch" role="group" aria-label="Colour theme">
          {THEME_OPTIONS.map((option) => (
            <button
              key={option.value}
              type="button"
              className={`theme-opt${themePref === option.value ? ' active' : ''}`}
              onClick={() => setThemePref(option.value)}
              title={option.hint}
              aria-pressed={themePref === option.value}
            >
              <span aria-hidden="true">{option.glyph}</span>
              <span className="theme-opt-label">{option.label}</span>
            </button>
          ))}
        </div>
      </header>

      <main className="main">
        {view === 'admin' && <AdminDashboard />}

        {view === 'discovery' && (
          <>
        <SourceForm onSubmit={createJob} onAnalyze={analyze} busy={submitting} limits={limits} />

        {error && (
          <div className="notice notice-error" style={{ marginTop: 0 }}>
            <span className="notice-icon">⚠</span>
            <div><strong>Could not start the run</strong>{error}</div>
          </div>
        )}

        {job && <RunStatus job={job} stats={stats} onCancel={cancel} />}

        {job && (
          <LeadTable
            page={leadPage}
            loading={leadsLoading}
            filters={filters}
            onFiltersChange={setFilters}
            selected={selected}
            onSelectedChange={setSelected}
            onOpenLead={setOpenLead}
            onExport={exportLeads}
            onDownloadRun={downloadRunCsv}
            onDownloadMaster={downloadMasterCsv}
            masterRows={masterRows}
            offset={offset}
            limit={PAGE_SIZE}
            onOffsetChange={setOffset}
            jobFinished={jobFinished}
          />
        )}

        {history.length > 0 && (
          <section className="panel">
            <div className="panel-head">
              <span className="panel-title">Recent runs</span>
            </div>
            <div className="panel-body">
              {history.map((entry) => (
                <div key={entry.job_id}
                  className={`job-row${entry.job_id === job?.job_id ? ' active' : ''}`}
                  onClick={() => openJob(entry)}>
                  <span className={`status-pill status-${entry.status}`}>{entry.status}</span>
                  <span className="url" title={entry.input_value || entry.source_url}>
                    {entry.search_query || entry.input_value || entry.source_url}
                  </span>
                  <span className="cell-muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
                    {entry.funnel.final_leads} leads
                  </span>
                  <span className="cell-muted" style={{ fontSize: 12, whiteSpace: 'nowrap' }}>
                    {entry.created_at ? new Date(entry.created_at).toLocaleString() : ''}
                  </span>
                </div>
              ))}
            </div>
          </section>
        )}
          </>
        )}
      </main>

      <LeadDrawer lead={openLead} onClose={() => setOpenLead(null)} onCopy={copy} />
      {toast && <div className="toast">{toast}</div>}
    </div>
  )
}
