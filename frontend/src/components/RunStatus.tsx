import type { Job, JobStats } from '../lib/types'

const INPUT_KIND_LABEL: Record<string, string> = {
  SEARCH_QUERY: 'Search query',
  SEARCH_URL: 'Search engine URL',
  DIRECT_WEBPAGE: 'Public webpage',
}

interface Props {
  job: Job
  stats: JobStats | null
  onCancel: () => void
}

const STAGE_LABEL: Record<string, string> = {
  QUEUED: 'Queued',
  VALIDATING: 'Validating input',
  PARSING_INTENT: 'Reading search intent',
  EXPANDING_QUERY: 'Expanding the query',
  SELECTING_SOURCES: 'Selecting public sources',
  SCANNING_SOURCES: 'Scanning public sources',
  RESOLVING_PROFILES: 'Opening listing profiles',
  FETCHING_SOURCE: 'Fetching source page',
  ANALYZING_SOURCE: 'Analysing source page',
  DISCOVERING_LINKS: 'Discovering links',
  RESOLVING_DOMAINS: 'Resolving company domains',
  CRAWLING: 'Crawling websites',
  EXTRACTING: 'Extracting contacts',
  NORMALIZING: 'Cleaning and deduplicating',
  SCORING: 'Scoring leads',
  STORING: 'Storing leads',
  DONE: 'Finished',
}

export function RunStatus({ job, stats, onCancel }: Props) {
  const running = job.status === 'RUNNING' || job.status === 'PENDING'
  const funnel = job.funnel
  const intent = job.search_intent ?? {}
  const discovery = job.input_kind === 'SEARCH_QUERY' || job.input_kind === 'SEARCH_URL'

  return (
    <section className="panel">
      <div className="panel-head">
        <span className="panel-title">Run Status</span>
        <span className={`status-pill status-${job.status}`}>
          {running && <span className="spinner" style={{ width: 10, height: 10, borderWidth: 1.5 }} />}
          {job.status}
        </span>
        <div className="topbar-spacer" />
        {job.runtime_seconds > 0 && (
          <span className="cell-muted" style={{ fontSize: 12 }}>
            {job.runtime_seconds.toFixed(1)}s
          </span>
        )}
        {running && (
          <button className="btn btn-sm btn-danger" onClick={onCancel}>Cancel run</button>
        )}
      </div>

      <div className="panel-body">
        <div className="status-line">
          {running && <span className="spinner" />}
          <span style={{ fontWeight: 550 }}>{STAGE_LABEL[job.stage] ?? job.stage}</span>
          <span className="cell-muted">{job.status_message}</span>
        </div>

        <div className="progress-track">
          <div
            className={`progress-fill${running && job.progress < 3 ? ' indeterminate' : ''}`}
            style={{ width: `${Math.max(2, job.progress)}%` }}
          />
        </div>

        <div className="kv-list" style={{ marginTop: 12 }}>
          {discovery ? (
            <>
              <span>Search intent: <b>{job.search_query || job.input_value}</b></span>
              <span>
                Input: <b>{INPUT_KIND_LABEL[job.input_kind] ?? job.input_kind}</b>
                {job.search_engine && ` (${job.search_engine}, not crawled)`}
              </span>
              {job.target_leads > 0 && <span>Target: <b>{job.target_leads.toLocaleString()}</b></span>}
            </>
          ) : (
            <>
              {(job.source_urls?.length ?? 0) > 1 ? (
                <span title={job.source_urls.join('\n')}>
                  Sources: <b>{job.source_urls.length} pages</b>
                  <span className="cell-muted"> — {job.source_urls[0]} +{job.source_urls.length - 1} more</span>
                </span>
              ) : (
                <span>Source: <b style={{ fontFamily: 'var(--mono)' }}>{job.source_url}</b></span>
              )}
              <span>Type: <b>{job.source_type.replace(/_/g, ' ')}</b></span>
            </>
          )}
          {intent.industry && <span>Industry: <b>{intent.industry}</b></span>}
          {intent.location && <span>Location: <b>{intent.location}</b></span>}
        </div>

        {job.status === 'FAILED' && (
          <div className="notice notice-error">
            <span className="notice-icon">⚠</span>
            <div>
              <strong>Run failed{job.error_code ? ` (${job.error_code})` : ''}</strong>
              {job.error}
            </div>
          </div>
        )}

        <div className="metrics" style={{ marginTop: 16 }}>
          {discovery && <Metric label="Sources scanned" value={funnel.sources_scanned} />}
          {discovery && <Metric label="Businesses found" value={funnel.businesses_discovered} />}
          {funnel.profiles_discovered > 0 && (
            <Metric label="Company sites from profiles" value={funnel.profiles_resolved} />
          )}
          <Metric label="Domains discovered" value={funnel.unique_domains} />
          <Metric label="Domains crawled" value={funnel.domains_crawled} />
          <Metric label="Pages crawled" value={funnel.pages_crawled} />
          <Metric label="Emails discovered" value={funnel.emails_found} />
          <Metric label="Named contacts" value={funnel.contacts_found} />
          <Metric label="Final leads" value={funnel.final_leads} final />
        </div>

        <DiscoveryFunnel job={job} discovery={discovery} />

        {job.notes.length > 0 && (
          <div className="notice">
            <span className="notice-icon">ℹ</span>
            <div>
              <strong>Run notes</strong>
              <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                {job.notes.map((note, i) => <li key={i}>{note}</li>)}
              </ul>
            </div>
          </div>
        )}

        {Object.keys(job.failure_breakdown).length > 0 && (
          <div style={{ marginTop: 14 }}>
            <div className="filter-group-label" style={{ marginBottom: 7 }}>Crawl failures</div>
            <div className="chip-row">
              {Object.entries(job.failure_breakdown)
                .sort((a, b) => b[1] - a[1])
                .map(([code, count]) => (
                  <span className="chip" key={code} style={{ cursor: 'default' }}>
                    {code} <span className="count">{count}</span>
                  </span>
                ))}
            </div>
          </div>
        )}

        {stats && stats.domains.length > 0 && <DomainBreakdown stats={stats} />}
      </div>
    </section>
  )
}

function Metric({ label, value, final }: { label: string; value: number; final?: boolean }) {
  return (
    <div className={`metric${final ? ' is-final' : ''}`}>
      <div className="metric-value">{value.toLocaleString()}</div>
      <div className="metric-label">{label}</div>
    </div>
  )
}

/**
 * The mandatory discovery funnel: exactly where leads are gained and lost,
 * from raw links through to the final stored leads.
 */
function DiscoveryFunnel({ job, discovery }: { job: Job; discovery: boolean }) {
  const f = job.funnel
  // The source-discovery rows only mean anything when the engine discovered the
  // sources itself; on a direct-URL run the user supplied the only source.
  const sourceRows: Array<{ label: string; value: number; kind?: 'loss' | 'final' }> = discovery
    ? [
        { label: 'Query variations', value: f.queries_generated },
        { label: 'Sources discovered', value: f.sources_discovered },
        { label: 'Sources scanned', value: f.sources_scanned },
        { label: 'Source pages processed', value: f.source_pages_processed },
        { label: 'Businesses discovered', value: f.businesses_discovered },
        { label: 'Unique companies', value: f.unique_companies },
        { label: 'Sources blocked', value: f.sources_blocked, kind: 'loss' },
      ]
    : []
  // Profile resolution runs on any directory, whether the user supplied it or
  // the engine discovered it, so these rows are not gated on discovery mode.
  const profileRows: Array<{ label: string; value: number; kind?: 'loss' | 'final' }> =
    f.profiles_discovered > 0
      ? [
          { label: 'Directory profiles found', value: f.profiles_discovered },
          { label: 'Profiles opened', value: f.profiles_fetched },
          { label: 'Profiles unreachable', value: f.profiles_failed, kind: 'loss' },
          { label: 'Company websites extracted', value: f.profiles_resolved },
        ]
      : []
  const rows: Array<{ label: string; value: number; kind?: 'loss' | 'final' }> = [
    ...sourceRows,
    ...profileRows,
    { label: 'URLs discovered', value: f.raw_links_found },
    { label: 'Unique URLs', value: f.unique_urls },
    { label: 'Unique domains', value: f.unique_domains },
    { label: 'Relevant domains', value: f.relevant_domains },
    { label: 'Domains queued', value: f.domains_queued },
    { label: 'Domains crawled', value: f.domains_crawled },
    { label: 'Pages crawled', value: f.pages_crawled },
    { label: 'Emails discovered', value: f.emails_found },
    { label: 'Named contacts', value: f.contacts_found },
    { label: 'Role accounts', value: f.role_emails },
    { label: 'Duplicates removed', value: f.duplicates_removed, kind: 'loss' },
    { label: 'Low-quality removed', value: f.low_quality_removed, kind: 'loss' },
    { label: 'Final leads', value: f.final_leads, kind: 'final' },
  ]
  const max = Math.max(...rows.map((r) => r.value), 1)

  return (
    <div style={{ marginTop: 18 }}>
      <div className="filter-group-label" style={{ marginBottom: 9 }}>Discovery funnel</div>
      <div className="funnel">
        {rows.map((row) => (
          <div className={`funnel-row${row.kind ? ` is-${row.kind}` : ''}`} key={row.label}>
            <div className="funnel-label">{row.label}</div>
            <div className="funnel-bar">
              <span style={{ width: `${Math.max(row.value > 0 ? 1.5 : 0, (row.value / max) * 100)}%` }} />
            </div>
            <div className="funnel-value">{row.value.toLocaleString()}</div>
          </div>
        ))}
      </div>
    </div>
  )
}

function DomainBreakdown({ stats }: { stats: JobStats }) {
  const shown = stats.domains.slice(0, 25)
  return (
    <div style={{ marginTop: 20 }}>
      <div className="filter-group-label" style={{ marginBottom: 7 }}>
        Domains ({stats.domains.length})
      </div>
      <div className="table-wrap">
        <table className="domain-table">
          <thead>
            <tr>
              <th>Domain</th><th>Company</th><th>Status</th>
              <th style={{ textAlign: 'right' }}>Pages</th>
              <th style={{ textAlign: 'right' }}>Emails</th>
              <th style={{ textAlign: 'right' }}>Leads</th>
              <th style={{ textAlign: 'right' }}>Relevance</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((d) => (
              <tr key={d.domain}>
                <td className="dom">{d.domain}</td>
                <td className="cell-clip">{d.company_name || <span className="no-value">—</span>}</td>
                <td>
                  <span className={`badge ${d.status === 'CRAWLED' ? 'badge-personal' : d.status === 'BLOCKED' ? 'badge-role' : 'badge-neutral'}`}>
                    {d.status}
                  </span>
                </td>
                <td style={{ textAlign: 'right' }}>{d.pages_crawled}</td>
                <td style={{ textAlign: 'right' }}>{d.emails_found}</td>
                <td style={{ textAlign: 'right' }}>{d.leads_found}</td>
                <td style={{ textAlign: 'right' }}>{d.relevance_score}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      {stats.domains.length > shown.length && (
        <div className="cell-muted" style={{ fontSize: 12, marginTop: 8 }}>
          Showing the top {shown.length} of {stats.domains.length} domains.
        </div>
      )}
    </div>
  )
}
