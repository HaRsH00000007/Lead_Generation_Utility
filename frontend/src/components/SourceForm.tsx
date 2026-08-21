import { useEffect, useState } from 'react'
import type { InputAnalysis, InputType, PageAnalysis } from '../lib/types'
import type { CreateJobPayload } from '../lib/api'

interface Props {
  onSubmit: (payload: CreateJobPayload) => void
  onAnalyze: (input: string, inputType: InputType) => Promise<InputAnalysis | null>
  busy: boolean
  limits: Record<string, number | boolean> | null
}

const SOURCE_TYPE_LABEL: Record<string, string> = {
  SEARCH_RESULTS: 'Search Results',
  DIRECTORY: 'Directory',
  COMPANY_LISTING: 'Company Listing',
  COMPANY_WEBSITE: 'Company Website',
  PROFESSIONAL_LISTING: 'Professional Listing',
  UNKNOWN: 'Unknown',
}

const INPUT_TYPES: Array<{ value: InputType; label: string; hint: string }> = [
  { value: 'auto', label: 'Auto Detect', hint: 'Work out what you pasted' },
  { value: 'query', label: 'Search Query', hint: 'Discover public sources' },
  { value: 'url', label: 'Public URL', hint: 'Crawl these pages directly — one or many' },
]

const TARGET_OPTIONS = [50, 100, 250, 500, 1000, 2500, 5000, 10000]

/**
 * Split a paste into entries the way the server does: lines, commas and
 * semicolons separate, and a line only splits on spaces when it holds more
 * than one URL. Purely for the count shown next to the box - the server
 * splits again and its answer is the one that runs.
 */
function splitEntries(value: string): string[] {
  const seen = new Set<string>()
  const out: string[] = []
  for (const line of value.split(/[\r\n,;]+/)) {
    const trimmed = line.trim()
    if (!trimmed) continue
    const tokens = trimmed.split(/\s+/).map(clean).filter(Boolean)
    const entries = tokens.filter(isUrlLike).length > 1 ? tokens : [clean(trimmed)]
    for (const entry of entries) {
      const key = entry.toLowerCase()
      if (!entry || seen.has(key)) continue
      seen.add(key)
      out.push(entry)
    }
  }
  return out
}

/** Strip list decoration: "1. ", "- ", quotes, and trailing punctuation. */
function clean(part: string): string {
  return part
    .trim()
    .replace(/^(?:[-*•]\s*|\d{1,3}[.)]\s*)+/, '')
    .replace(/^['"<>[\]()]+|['"<>[\]()]+$/g, '')
    .replace(/[.,;]+$/, '')
    .trim()
}

function isUrlLike(value: string): boolean {
  const text = value.trim()
  if (!text) return false
  if (/^https?:\/\//i.test(text)) return true
  return !text.includes(' ') && /^[\w-]+(\.[\w-]+)+/.test(text)
}

/** Client-side guess, purely to label the box before the server answers. */
function guessKind(value: string): 'SEARCH_QUERY' | 'SEARCH_URL' | 'DIRECT_WEBPAGE' | '' {
  const text = value.trim()
  if (!text) return ''
  const isUrl = /^https?:\/\//i.test(text) || (!text.includes(' ') && /^[\w-]+(\.[\w-]+)+/.test(text))
  if (!isUrl) return 'SEARCH_QUERY'
  return /^(https?:\/\/)?(www\.)?(google|bing|duckduckgo|search\.yahoo|yahoo|ecosia|startpage|yandex|baidu|search\.brave)\./i.test(text)
    ? 'SEARCH_URL'
    : 'DIRECT_WEBPAGE'
}

export function SourceForm({ onSubmit, onAnalyze, busy, limits }: Props) {
  const [input, setInput] = useState('')
  const [inputType, setInputType] = useState<InputType>('auto')
  const [targetLeads, setTargetLeads] = useState(100)
  const [advanced, setAdvanced] = useState(false)
  const [preview, setPreview] = useState<InputAnalysis | null>(null)
  const [checking, setChecking] = useState(false)

  const [maxSources, setMaxSources] = useState<string>('')
  const [maxDomains, setMaxDomains] = useState<string>('')
  const [maxPages, setMaxPages] = useState<string>('')
  const [maxTotal, setMaxTotal] = useState<string>('')
  const [minScore, setMinScore] = useState<string>('')
  const [keepRole, setKeepRole] = useState(true)
  const [pagination, setPagination] = useState(true)

  const num = (value: string) => (value.trim() === '' ? undefined : Number(value))
  const detected = inputType === 'auto' ? guessKind(input) : ''

  // Public URL mode takes a list, so it gets a box you can paste a list into.
  const isUrlList = inputType === 'url'
  const entries = isUrlList ? splitEntries(input) : []
  const urlCount = entries.filter(isUrlLike).length
  // The box grows a line at a time with what is pasted, plus one spare line to
  // type into. There is no cap here - CSS stops it at 40vh and scrolls, so a
  // hundred URLs neither run off the screen nor hide behind a tiny window.
  const inputRows = Math.max(2, input.split('\n').length + 1)

  // Any edit invalidates a preview that described the previous input.
  useEffect(() => { setPreview(null) }, [input, inputType])

  function submit(event: React.FormEvent) {
    event.preventDefault()
    if (!input.trim() || busy) return
    onSubmit({
      input: input.trim(),
      input_type: inputType,
      target_leads: targetLeads,
      max_sources: num(maxSources),
      max_domains: num(maxDomains),
      max_pages_per_domain: num(maxPages),
      max_total_pages: num(maxTotal),
      min_lead_score: num(minScore),
      keep_role_emails: keepRole,
      follow_pagination: pagination,
    })
  }

  async function check() {
    if (!input.trim()) return
    setChecking(true)
    setPreview(null)
    try {
      setPreview(await onAnalyze(input.trim(), inputType))
    } finally {
      setChecking(false)
    }
  }

  return (
    <section className="panel">
      <form className="hero" onSubmit={submit}>
        <h1>Lead Generation</h1>
        <p className="lede">
          {isUrlList ? (
            <>
              Paste one <b>public directory URL</b> per line — or several, separated by
              commas. They are crawled in one run and the companies they list are merged,
              so a firm that appears in three directories is still crawled once.
            </>
          ) : (
            <>
              Enter a <b>search query</b> such as “Law firms in New York City”, or paste a{' '}
              <b>public directory URL</b>. A search-engine URL works too — its search phrase is
              read out of the address and used as the query. Search engines are never crawled.
            </>
          )}
        </p>

        <label className="field-label" htmlFor="lead-input">
          {isUrlList ? 'Public URLs — one per line' : 'Search query or public source'}
        </label>
        <div className={`url-row${isUrlList ? ' url-row-stacked' : ''}`}>
          {isUrlList ? (
            <textarea
              id="lead-input"
              className="url-input url-textarea"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder={'https://clutch.co/hr/recruiting\nhttps://themanifest.com/hr/recruiting\nhttps://www.goodfirms.co/directory/hr'}
              rows={inputRows}
              spellCheck={false}
              autoComplete="off"
            />
          ) : (
            <input
              id="lead-input"
              className="url-input"
              type="text"
              value={input}
              onChange={(e) => setInput(e.target.value)}
              placeholder="Law firms in New York City"
              spellCheck={false}
              autoComplete="off"
            />
          )}
          <div className="url-actions">
            <button className="btn" type="button" onClick={check} disabled={!input.trim() || checking || busy}>
              {checking ? 'Checking…' : 'Check input'}
            </button>
            <button className="btn btn-primary" type="submit" disabled={!input.trim() || busy}>
              {busy ? 'Discovering…' : 'Start Discovery'}
            </button>
          </div>
        </div>

        {isUrlList && input.trim() && (
          <p className="url-count">
            {urlCount} URL{urlCount === 1 ? '' : 's'} ready to crawl
            {entries.length > urlCount && (
              <span className="url-count-bad">
                {' '}· {entries.length - urlCount} line
                {entries.length - urlCount === 1 ? '' : 's'} not a URL, and will be skipped
              </span>
            )}
          </p>
        )}

        <div className="input-controls">
          <fieldset className="radio-group">
            <legend>Input type</legend>
            {INPUT_TYPES.map((option) => (
              <label key={option.value} className={`radio${inputType === option.value ? ' is-on' : ''}`}>
                <input
                  type="radio"
                  name="input-type"
                  value={option.value}
                  checked={inputType === option.value}
                  onChange={() => setInputType(option.value)}
                />
                <span>
                  {option.label}
                  {option.value === 'auto' && detected && (
                    <em className="detected"> — {KIND_LABEL[detected]}</em>
                  )}
                </span>
              </label>
            ))}
          </fieldset>

          <div className="field target-field">
            <label htmlFor="target-leads">Target leads</label>
            <select
              id="target-leads"
              value={targetLeads}
              onChange={(e) => setTargetLeads(Number(e.target.value))}
            >
              {TARGET_OPTIONS.map((n) => (
                <option key={n} value={n}>{n.toLocaleString()}</option>
              ))}
            </select>
            <span className="hint">Widens discovery; not a guarantee</span>
          </div>
        </div>

        {preview && <InputPreview result={preview} />}

        <button type="button" className="adv-toggle" onClick={() => setAdvanced(!advanced)}>
          {advanced ? '▾' : '▸'} Crawl settings
          {limits && !advanced && (
            <span style={{ marginLeft: 8, opacity: 0.75 }}>
              (up to {String(limits.discovery_max_sources)} sources ·{' '}
              {String(limits.max_domains_per_run)} domains ·{' '}
              {String(limits.max_pages_per_domain)} pages/domain)
            </span>
          )}
        </button>

        {advanced && (
          <div className="adv-grid">
            <NumberField
              label="Max public sources" value={maxSources} onChange={setMaxSources}
              placeholder={String(limits?.discovery_max_sources ?? '')}
              hint="Directories scanned per run"
            />
            <NumberField
              label="Max domains per run" value={maxDomains} onChange={setMaxDomains}
              placeholder={String(limits?.max_domains_per_run ?? '')} hint="Company websites to crawl"
            />
            <NumberField
              label="Max pages per domain" value={maxPages} onChange={setMaxPages}
              placeholder={String(limits?.max_pages_per_domain ?? '')} hint="Contact/team pages per site"
            />
            <NumberField
              label="Max total pages" value={maxTotal} onChange={setMaxTotal}
              placeholder={String(limits?.max_total_pages ?? '')} hint="Whole-run fetch budget"
            />
            <NumberField
              label="Minimum lead score" value={minScore} onChange={setMinScore}
              placeholder={String(limits?.min_lead_score ?? '')} hint="Leads below this are dropped"
            />
            <div className="field">
              <label>Options</label>
              <label className="check">
                <input type="checkbox" checked={keepRole} onChange={(e) => setKeepRole(e.target.checked)} />
                Keep role addresses (info@, contact@)
              </label>
              <label className="check">
                <input type="checkbox" checked={pagination} onChange={(e) => setPagination(e.target.checked)} />
                Follow directory pagination
              </label>
            </div>
          </div>
        )}
      </form>
    </section>
  )
}

const KIND_LABEL: Record<string, string> = {
  SEARCH_QUERY: 'search query',
  SEARCH_URL: 'search engine URL',
  DIRECT_WEBPAGE: 'public webpage',
  INVALID: 'not usable',
}

function NumberField(props: {
  label: string; value: string; onChange: (v: string) => void; placeholder: string; hint: string
}) {
  return (
    <div className="field">
      <label>{props.label}</label>
      <input
        type="number" min={1} value={props.value} placeholder={props.placeholder}
        onChange={(e) => props.onChange(e.target.value)}
      />
      <span className="hint">{props.hint}</span>
    </div>
  )
}

function InputPreview({ result }: { result: InputAnalysis }) {
  if (result.input_kind === 'INVALID') {
    return (
      <div className="notice notice-error">
        <span className="notice-icon">⚠</span>
        <div><strong>This input cannot be processed</strong>{result.error || result.message}</div>
      </div>
    )
  }
  return result.needs_discovery ? <SearchPreview result={result} /> : <PagePreview result={result} />
}

/**
 * The search-input preview. Everything shown here was worked out offline: for a
 * Google URL we read the q parameter and never request the page, which is why
 * there is no fetch status and no ROBOTS_BLOCKED to report.
 */
function SearchPreview({ result }: { result: InputAnalysis }) {
  const intent = result.search_intent ?? {}
  return (
    <div className={`notice ${result.warning ? 'notice-warn' : 'notice-good'}`}>
      <span className="notice-icon">{result.warning ? '⚠' : '✓'}</span>
      <div style={{ flex: 1 }}>
        <strong>{result.source_label}</strong>

        <div className="plan-line">
          <span className="plan-key">Search intent</span>
          <span className="plan-value">{result.search_query}</span>
        </div>
        <div className="plan-line">
          <span className="plan-key">Status</span>
          <span className="plan-value">{result.status}</span>
        </div>
        {!result.fetched && (
          <div className="plan-line">
            <span className="plan-key">Requests made</span>
            <span className="plan-value">
              None{result.engine_label ? ` — ${result.engine_label} was not contacted` : ''}
            </span>
          </div>
        )}

        <div className="tag-row">
          {intent.industry && <span className="tag">industry: {intent.industry}</span>}
          {intent.business_type && <span className="tag">type: {intent.business_type}</span>}
          {intent.location && <span className="tag">location: {intent.location}</span>}
          {intent.service && <span className="tag">service: {intent.service}</span>}
        </div>

        {result.warning && <p className="plan-warning">{result.warning}</p>}

        {result.planned_sources.length > 0 && (
          <details className="plan-details">
            <summary>
              {result.planned_sources.length} public source
              {result.planned_sources.length === 1 ? '' : 's'} and{' '}
              {result.expanded_queries.length} query variations planned
            </summary>
            <div className="plan-cols">
              <div>
                <div className="filter-group-label">Sources</div>
                <ul className="plan-list">
                  {result.planned_sources.map((s) => (
                    <li key={s.name}>
                      <b>{s.name}</b>
                      <span className="cell-muted"> — {s.source_type.replace(/_/g, ' ').toLowerCase()}</span>
                    </li>
                  ))}
                </ul>
              </div>
              <div>
                <div className="filter-group-label">Query variations</div>
                <ul className="plan-list">
                  {result.expanded_queries.slice(0, 12).map((q) => <li key={q}>{q}</li>)}
                </ul>
              </div>
            </div>
            {result.skipped_sources.length > 0 && (
              <>
                <div className="filter-group-label" style={{ marginTop: 10 }}>
                  Not scanned ({result.skipped_sources.length})
                </div>
                <ul className="plan-list">
                  {result.skipped_sources.slice(0, 8).map((s) => (
                    <li key={s.name}>
                      <b>{s.name}</b> <span className="cell-muted">— {s.detail}</span>
                    </li>
                  ))}
                </ul>
              </>
            )}
          </details>
        )}
      </div>
    </div>
  )
}

/**
 * Preflight for a list of pasted URLs. Every page is reported on its own -
 * a run over ten directories where two are blocked should say which two,
 * before it starts, rather than after.
 */
function MultiPagePreview({ result }: { result: InputAnalysis }) {
  const pages = result.pages
  const readable = pages.filter((p) => p.reachable)
  const domains = readable.reduce((sum, p) => sum + p.candidate_domains, 0)
  const tone = readable.length === 0 ? 'notice-error' : result.warning ? 'notice-warn' : 'notice-good'

  return (
    <div className={`notice ${tone}`}>
      <span className="notice-icon">{readable.length === pages.length ? '✓' : '⚠'}</span>
      <div style={{ flex: 1 }}>
        <strong>
          {readable.length} of {pages.length} pages readable
          {readable.length > 0 && ` — ${domains} company domain${domains === 1 ? '' : 's'} visible`}
        </strong>

        <ul className="plan-list url-list">
          {pages.map((page) => (
            <li key={page.url} className={page.reachable ? '' : 'url-list-bad'}>
              <span className="url-list-mark">{page.reachable ? '✓' : '✕'}</span>
              <span className="url-list-url">{page.url}</span>
              <span className="cell-muted">
                {page.reachable
                  ? ` — ${SOURCE_TYPE_LABEL[page.source_type] ?? page.source_type}, ${page.candidate_domains} domain${page.candidate_domains === 1 ? '' : 's'}`
                  : ` — ${page.fetch_status || 'unreadable'}`}
              </span>
            </li>
          ))}
        </ul>

        {result.skipped_urls.length > 0 && (
          <>
            <div className="filter-group-label" style={{ marginTop: 10 }}>
              Not crawled ({result.skipped_urls.length})
            </div>
            <ul className="plan-list url-list">
              {result.skipped_urls.map((entry) => (
                <li key={entry.name} className="url-list-bad">
                  <span className="url-list-mark">✕</span>
                  <span className="url-list-url">{entry.name}</span>
                  <span className="cell-muted"> — {entry.detail || entry.reason}</span>
                </li>
              ))}
            </ul>
          </>
        )}
      </div>
    </div>
  )
}

function PagePreview({ result }: { result: InputAnalysis }) {
  if (result.pages.length > 1) return <MultiPagePreview result={result} />

  const page: PageAnalysis | null = result.page
  if (!page) return null

  if (!page.valid) {
    return (
      <div className="notice notice-error">
        <span className="notice-icon">⚠</span>
        <div><strong>This URL cannot be processed</strong>{page.message}</div>
      </div>
    )
  }
  if (!page.reachable) {
    return (
      <div className="notice notice-error">
        <span className="notice-icon">⚠</span>
        <div>
          <strong>The page could not be read ({page.fetch_status})</strong>
          {page.message}
        </div>
      </div>
    )
  }

  const intent = page.search_intent ?? {}
  return (
    <div className={`notice ${page.warning ? 'notice-warn' : 'notice-good'}`}>
      <span className="notice-icon">{page.warning ? '⚠' : '✓'}</span>
      <div style={{ flex: 1 }}>
        <strong>
          {SOURCE_TYPE_LABEL[page.source_type] ?? page.source_type}
          {page.title ? ` — ${page.title}` : ''}
        </strong>
        {page.warning ? (
          page.warning
        ) : (
          <>
            {page.candidate_domains} company domain{page.candidate_domains === 1 ? '' : 's'} visible
            on this page ({page.candidate_links} candidate links).
          </>
        )}
        <div className="tag-row">
          {intent.industry && <span className="tag">industry: {intent.industry}</span>}
          {intent.location && <span className="tag">location: {intent.location}</span>}
          {(intent.keywords ?? []).slice(0, 4).map((k) => <span className="tag" key={k}>{k}</span>)}
        </div>
      </div>
    </div>
  )
}
