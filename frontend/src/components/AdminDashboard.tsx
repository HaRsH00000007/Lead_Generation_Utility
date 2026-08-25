import { useCallback, useEffect, useRef, useState } from 'react'
import { api } from '../lib/api'
import type {
  AdminStats, DivisionCard, DivisionCardPage, DomainCard, DomainCardPage, DomainEmail,
} from '../lib/types'

/** How often the dashboard re-reads the system while it is on screen. */
const POLL_MS = 4000
const CARDS_PER_PAGE = 24

const SORTS: Array<{ value: string; label: string }> = [
  { value: 'leads', label: 'Most addresses' },
  { value: 'recent', label: 'Most recent' },
  { value: 'score', label: 'Best score' },
  { value: 'domain', label: 'A-Z' },
]

export function AdminDashboard() {
  const [stats, setStats] = useState<AdminStats | null>(null)
  const [divisions, setDivisions] = useState<DivisionCardPage | null>(null)
  const [page, setPage] = useState<DomainCardPage | null>(null)
  const [industries, setIndustries] = useState<string[]>([])
  const [search, setSearch] = useState('')
  const [industry, setIndustry] = useState('')
  const [sort, setSort] = useState('leads')
  const [offset, setOffset] = useState(0)
  const [live, setLive] = useState(true)
  const [error, setError] = useState('')
  //: Bumped whenever a poll returns a different lead total, to flash the pill.
  const [pulse, setPulse] = useState(0)

  const lastTotal = useRef<number | null>(null)
  const timer = useRef<number | null>(null)

  // The search box drives a query, so debounce it rather than firing a request
  // per keystroke.
  const [debouncedSearch, setDebouncedSearch] = useState('')
  useEffect(() => {
    const id = window.setTimeout(() => {
      setDebouncedSearch(search)
      setOffset(0)
    }, 300)
    return () => window.clearTimeout(id)
  }, [search])

  const load = useCallback(async () => {
    try {
      const [nextStats, nextDivisions, nextPage] = await Promise.all([
        api.getAdminStats(),
        api.getAdminDivisions(),
        api.getAdminDomains({
          limit: CARDS_PER_PAGE, offset, search: debouncedSearch, industry, sort,
        }),
      ])
      setDivisions(nextDivisions)
      if (lastTotal.current !== null && nextStats.leads.total !== lastTotal.current) {
        setPulse((n) => n + 1)
      }
      lastTotal.current = nextStats.leads.total
      setStats(nextStats)
      setPage(nextPage)
      setError('')
    } catch {
      setError('Could not read the dashboard. Is the backend running?')
    }
  }, [offset, debouncedSearch, industry, sort])

  useEffect(() => { void load() }, [load])

  useEffect(() => {
    api.getAdminIndustries().then((r) => setIndustries(r.industries)).catch(() => undefined)
  }, [])

  // Polling stops when live updates are off and when the tab is hidden - there
  // is no point asking the server questions nobody is looking at.
  useEffect(() => {
    if (!live) return
    const tick = () => { if (!document.hidden) void load() }
    timer.current = window.setInterval(tick, POLL_MS)
    return () => { if (timer.current !== null) window.clearInterval(timer.current) }
  }, [live, load])

  const totalPages = page ? Math.max(1, Math.ceil(page.total / page.limit)) : 1
  const currentPage = page ? Math.floor(page.offset / page.limit) + 1 : 1

  return (
    <>
      <section className="panel">
        <div className="panel-head">
          <span className="panel-title">Admin dashboard</span>
          <div className="admin-head-right">
            {stats && (
              <span className={`live-pill${live ? ' is-live' : ''}`} key={pulse}>
                <span className="live-dot" aria-hidden="true" />
                {live ? `Live · every ${POLL_MS / 1000}s` : 'Paused'}
              </span>
            )}
            <button
              type="button"
              className="btn btn-sm"
              onClick={() => setLive((v) => !v)}
              aria-pressed={live}
            >
              {live ? 'Pause' : 'Resume'}
            </button>
            <button type="button" className="btn btn-sm" onClick={() => void load()}>
              Refresh
            </button>
          </div>
        </div>

        {error && (
          <div className="notice notice-error" style={{ margin: '14px' }}>
            <span className="notice-icon">⚠</span>
            <div><strong>Dashboard unavailable</strong>{error}</div>
          </div>
        )}

        {stats && (
          <div className="panel-body">
            <StatGrid stats={stats} />
            <div className="admin-breakdowns">
              <Breakdown
                title="Leads by vertical"
                rows={stats.verticals.map((v) => ({ label: v.name, value: v.leads }))}
              />
              <Breakdown
                title="Leads by source"
                rows={stats.sources.map((s) => ({ label: s.name, value: s.leads }))}
              />
              <GeoBreakdown geography={stats.geography} />
            </div>
          </div>
        )}
      </section>

      {divisions && (
        <section className="panel">
          <div className="panel-head">
            <span className="panel-title">
              Business divisions
              <span className="panel-count">
                {' '}{divisions.covered} of {divisions.divisions.length} active ·{' '}
                {divisions.total_emails.toLocaleString()} emails
              </span>
            </span>
          </div>
          <div className="division-grid">
            {divisions.divisions.map((division) => (
              <DivisionCardView key={division.key} division={division} />
            ))}
          </div>
        </section>
      )}

      <section className="panel">
        <div className="panel-head">
          <span className="panel-title">
            Companies found
            {page && <span className="panel-count"> {page.total.toLocaleString()}</span>}
          </span>
        </div>

        <div className="admin-filters">
          <input
            className="admin-search"
            type="search"
            value={search}
            onChange={(e) => setSearch(e.target.value)}
            placeholder="Filter by domain, company or address…"
            spellCheck={false}
          />
          <select
            value={industry}
            onChange={(e) => { setIndustry(e.target.value); setOffset(0) }}
            aria-label="Vertical"
          >
            <option value="">All verticals</option>
            {industries.map((name) => (
              <option key={name} value={name}>{name}</option>
            ))}
          </select>
          <select
            value={sort}
            onChange={(e) => { setSort(e.target.value); setOffset(0) }}
            aria-label="Sort order"
          >
            {SORTS.map((option) => (
              <option key={option.value} value={option.value}>{option.label}</option>
            ))}
          </select>
        </div>

        {page && page.domains.length === 0 && (
          <div className="admin-empty">
            No domains match. {search || industry ? 'Try clearing the filters.' : 'Run a discovery job to populate this.'}
          </div>
        )}

        <div className="domain-grid">
          {page?.domains.map((card) => <DomainCardView key={card.domain} card={card} />)}
        </div>

        {page && page.total > page.limit && (
          <div className="admin-pager">
            <button
              className="btn btn-sm" type="button"
              disabled={offset === 0}
              onClick={() => setOffset(Math.max(0, offset - CARDS_PER_PAGE))}
            >
              ‹ Previous
            </button>
            <span className="cell-muted">Page {currentPage} of {totalPages}</span>
            <button
              className="btn btn-sm" type="button"
              disabled={offset + CARDS_PER_PAGE >= page.total}
              onClick={() => setOffset(offset + CARDS_PER_PAGE)}
            >
              Next ›
            </button>
          </div>
        )}
      </section>
    </>
  )
}

/* -------------------------------------------------------------------------- */
/* statistics                                                                  */
/* -------------------------------------------------------------------------- */

function StatGrid({ stats }: { stats: AdminStats }) {
  const tiles = [
    { label: 'Unique emails', value: stats.leads.unique_emails, hint: `${stats.leads.total.toLocaleString()} rows across all runs` },
    { label: 'Companies', value: stats.leads.companies, hint: `${stats.crawl.domains_discovered.toLocaleString()} domains discovered` },
    { label: 'Named contacts', value: stats.leads.named_contacts, hint: `${stats.leads.role_emails.toLocaleString()} role addresses` },
    { label: 'With phone', value: stats.leads.with_phone, hint: `avg score ${stats.leads.average_score}` },
    { label: 'Pages crawled', value: stats.crawl.pages_crawled, hint: `${stats.crawl.domains_crawled.toLocaleString()} domain crawls` },
    { label: 'Runs', value: stats.jobs.total, hint: `${stats.jobs.active} active · ${formatDuration(stats.jobs.runtime_seconds)} crawling` },
  ]

  return (
    <>
      <div className="stat-grid">
        {tiles.map((tile) => (
          <div className="stat-tile" key={tile.label}>
            <span className="stat-label">{tile.label}</span>
            <span className="stat-value">{tile.value.toLocaleString()}</span>
            <span className="stat-hint">{tile.hint}</span>
          </div>
        ))}
      </div>
      <div className="admin-freshness">
        <span>
          <strong>{stats.leads.last_24h.toLocaleString()}</strong> addresses in the last 24h
          {stats.leads.last_hour > 0 && <> · <strong>{stats.leads.last_hour.toLocaleString()}</strong> in the last hour</>}
        </span>
        {stats.leads.last_lead_at && (
          <span className="cell-muted">Newest: {formatWhen(stats.leads.last_lead_at)}</span>
        )}
      </div>
    </>
  )
}

/**
 * Magnitude across categories, so one hue and a length encoding. The value is
 * direct-labelled: reading a number off a bar is not the reader's job.
 */
function Breakdown({ title, rows }: { title: string; rows: Array<{ label: string; value: number }> }) {
  const shown = rows.slice(0, 6)
  const max = Math.max(1, ...shown.map((r) => r.value))
  return (
    <div className="breakdown">
      <div className="breakdown-title">{title}</div>
      {shown.length === 0 && <div className="cell-muted">Nothing yet.</div>}
      {shown.map((row) => (
        <div className="breakdown-row" key={row.label}>
          <span className="breakdown-label" title={row.label}>{row.label}</span>
          <span className="breakdown-track">
            <span className="breakdown-bar" style={{ width: `${(row.value / max) * 100}%` }} />
          </span>
          <span className="breakdown-value">{row.value.toLocaleString()}</span>
        </div>
      ))}
    </div>
  )
}

/**
 * Geography is a state, not a series, so it wears the reserved status colours -
 * and every band carries its label and count, never colour alone.
 */
function GeoBreakdown({ geography }: { geography: AdminStats['geography'] }) {
  const total = geography.in_area + geography.out_of_area + geography.unknown
  const bands = [
    { key: 'in', label: 'In area', value: geography.in_area },
    { key: 'out', label: 'Out of area', value: geography.out_of_area },
    { key: 'unknown', label: 'No location published', value: geography.unknown },
  ]
  return (
    <div className="breakdown">
      <div className="breakdown-title">Geography</div>
      {total === 0 ? (
        <div className="cell-muted">Nothing yet.</div>
      ) : (
        <>
          <div className="geo-bar" role="img"
            aria-label={bands.map((b) => `${b.label} ${b.value}`).join(', ')}>
            {bands.map((band) => band.value > 0 && (
              <span key={band.key} className={`geo-seg geo-${band.key}`}
                style={{ width: `${(band.value / total) * 100}%` }} />
            ))}
          </div>
          {bands.map((band) => (
            <div className="breakdown-row geo-legend-row" key={band.key}>
              <span className={`geo-swatch geo-${band.key}`} aria-hidden="true" />
              <span className="breakdown-label">{band.label}</span>
              <span className="breakdown-value">{band.value.toLocaleString()}</span>
            </div>
          ))}
        </>
      )}
    </div>
  )
}

/* -------------------------------------------------------------------------- */
/* division cards                                                              */
/* -------------------------------------------------------------------------- */

/**
 * One Headfield service line. The headline is the number the business asks
 * for - how many addresses have been scraped for this division so far.
 *
 * A division with no runs still gets a card. Zero is a real answer: it says
 * nothing has been done here yet, and dropping the card would hide the gap.
 */
function DivisionCardView({ division }: { division: DivisionCard }) {
  const idle = division.emails === 0
  return (
    <article className={`division-card${idle ? ' is-idle' : ''}`}>
      <header className="division-head">
        <span className="division-badge">{division.short}</span>
        <div className="division-title">
          <span className="division-name">{division.name}</span>
          <span className="division-blurb">{division.blurb}</span>
        </div>
      </header>

      <div className="division-hero">
        <span className="division-hero-value">{division.emails.toLocaleString()}</span>
        <span className="division-hero-label">
          {idle ? 'no addresses yet' : `emails scraped · ${division.unique_emails.toLocaleString()} unique`}
        </span>
      </div>

      {idle ? (
        <p className="division-idle">No runs for this division yet.</p>
      ) : (
        <>
          <dl className="division-stats">
            <div><dt>Companies</dt><dd>{division.companies.toLocaleString()}</dd></div>
            <div><dt>Named</dt><dd>{division.named_contacts.toLocaleString()}</dd></div>
            <div><dt>Runs</dt><dd>{division.runs}</dd></div>
            <div><dt>Avg score</dt><dd>{division.average_score}</dd></div>
          </dl>

          {division.top_sources.length > 0 && (
            <div className="division-sources">
              {division.top_sources.map((source) => (
                <span className="tag" key={source.name} title={`${source.emails} addresses`}>
                  {source.name} · {source.emails.toLocaleString()}
                </span>
              ))}
            </div>
          )}

          <ul className="email-list">
            {division.recent_emails.map((entry) => (
              <li className="email-row" key={entry.id}>
                <span className="email-address" title={entry.email}>{entry.email}</span>
                <span className="email-side">
                  <span className="email-person" title={entry.company_name}>
                    {entry.full_name || entry.company_name}
                  </span>
                  <span className={`email-kind${entry.email_type === 'ROLE' ? ' is-role' : ''}`}>
                    {entry.email_type === 'ROLE' ? 'role' : 'person'}
                  </span>
                </span>
              </li>
            ))}
          </ul>

          <footer className="domain-card-foot">
            <span className="cell-muted">{division.with_phone.toLocaleString()} with phone</span>
            <span className="cell-muted">{formatWhen(division.last_seen)}</span>
          </footer>
        </>
      )}
    </article>
  )
}

/* -------------------------------------------------------------------------- */
/* domain cards                                                                */
/* -------------------------------------------------------------------------- */

function DomainCardView({ card }: { card: DomainCard }) {
  const hidden = card.unique_emails - card.emails.length
  return (
    <article className="domain-card">
      <header className="domain-card-head">
        <div className="domain-card-title">
          <span className="domain-card-name" title={card.company_name || card.domain}>
            {card.company_name || card.domain}
          </span>
          <a className="domain-card-domain" href={card.website} target="_blank" rel="noreferrer noopener">
            {card.domain}
          </a>
        </div>
        <span className="domain-card-count" title="Distinct addresses on this domain">
          {card.unique_emails.toLocaleString()}
        </span>
      </header>

      <div className="domain-card-meta">
        {card.industry && <span className="tag">{card.industry}</span>}
        {(card.city || card.country) && (
          <span className="tag">{[card.city, card.country].filter(Boolean).join(', ')}</span>
        )}
        {card.area_match === 'OUT_OF_AREA' && <span className="tag tag-warn">out of area</span>}
        {card.pages_crawled > 0 && <span className="tag">{card.pages_crawled} pages</span>}
      </div>

      <ul className="email-list">
        {card.emails.map((entry) => <EmailRow key={entry.id} entry={entry} />)}
      </ul>

      <footer className="domain-card-foot">
        <span className="cell-muted">
          {hidden > 0 ? `+${hidden.toLocaleString()} more` : 'All addresses shown'}
        </span>
        <span className="cell-muted" title={card.source_name}>
          {card.named_contacts > 0 && `${card.named_contacts} named · `}
          {formatWhen(card.last_seen)}
        </span>
      </footer>
    </article>
  )
}

function EmailRow({ entry }: { entry: DomainEmail }) {
  const role = entry.email_type === 'ROLE'
  return (
    <li className="email-row">
      <span className="email-address" title={entry.email}>
        {entry.page_url ? (
          <a href={entry.page_url} target="_blank" rel="noreferrer noopener">{entry.email}</a>
        ) : entry.email}
      </span>
      <span className="email-side">
        {entry.full_name && <span className="email-person" title={entry.job_title}>{entry.full_name}</span>}
        <span className={`email-kind${role ? ' is-role' : ''}`}>{role ? 'role' : 'person'}</span>
      </span>
    </li>
  )
}

/* -------------------------------------------------------------------------- */

function formatDuration(seconds: number): string {
  if (!seconds) return '0m'
  const hours = Math.floor(seconds / 3600)
  const minutes = Math.round((seconds % 3600) / 60)
  return hours > 0 ? `${hours}h ${minutes}m` : `${minutes}m`
}

function formatWhen(iso: string): string {
  if (!iso) return '—'
  const then = new Date(iso).getTime()
  if (Number.isNaN(then)) return '—'
  const seconds = Math.max(0, Math.round((Date.now() - then) / 1000))
  if (seconds < 60) return 'just now'
  if (seconds < 3600) return `${Math.floor(seconds / 60)}m ago`
  if (seconds < 86400) return `${Math.floor(seconds / 3600)}h ago`
  return `${Math.floor(seconds / 86400)}d ago`
}
