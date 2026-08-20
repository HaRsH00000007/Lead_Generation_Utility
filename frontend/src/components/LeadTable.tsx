import { useState } from 'react'
import type { Facet, Lead, LeadFilters, LeadPage } from '../lib/types'

interface Props {
  page: LeadPage | null
  loading: boolean
  filters: LeadFilters
  onFiltersChange: (next: LeadFilters) => void
  selected: Set<number>
  onSelectedChange: (next: Set<number>) => void
  onOpenLead: (lead: Lead) => void
  onExport: (format: 'csv' | 'xlsx' | 'json', selectedOnly: boolean) => void
  onDownloadRun: () => void
  onDownloadMaster: () => void
  masterRows: number | null
  offset: number
  limit: number
  onOffsetChange: (next: number) => void
  jobFinished: boolean
}

const COLUMNS: Array<{ key: string; label: string; sortable?: boolean }> = [
  { key: 'full_name', label: 'Name', sortable: true },
  { key: 'job_title', label: 'Title' },
  { key: 'company_name', label: 'Company', sortable: true },
  { key: 'email', label: 'Email', sortable: true },
  { key: 'phone', label: 'Phone' },
  { key: 'city', label: 'Location', sortable: true },
  { key: 'industry', label: 'Industry', sortable: true },
  { key: 'lead_score', label: 'Score', sortable: true },
  { key: 'email_type', label: 'Email Type', sortable: true },
  { key: 'source', label: 'Source' },
]

export function LeadTable(props: Props) {
  const { page, loading, filters, onFiltersChange, selected, onSelectedChange, onOpenLead } = props
  const [showFilters, setShowFilters] = useState(false)
  const items = page?.items ?? []
  const total = page?.total ?? 0
  const facets = page?.facets ?? {}

  const allOnPageSelected = items.length > 0 && items.every((l) => selected.has(l.id))

  function toggleAll() {
    const next = new Set(selected)
    if (allOnPageSelected) items.forEach((l) => next.delete(l.id))
    else items.forEach((l) => next.add(l.id))
    onSelectedChange(next)
  }

  function toggleOne(id: number) {
    const next = new Set(selected)
    next.has(id) ? next.delete(id) : next.add(id)
    onSelectedChange(next)
  }

  function sortBy(key: string) {
    if (!COLUMNS.find((c) => c.key === key)?.sortable) return
    onFiltersChange({
      ...filters,
      sort_by: key,
      sort_dir: filters.sort_by === key && filters.sort_dir === 'desc' ? 'asc' : 'desc',
    })
  }

  function toggleFacet(field: keyof LeadFilters, value: string) {
    const current = filters[field] as string[]
    const next = current.includes(value) ? current.filter((v) => v !== value) : [...current, value]
    onFiltersChange({ ...filters, [field]: next })
  }

  const activeFilterCount =
    filters.email_type.length + filters.industry.length + filters.city.length + filters.company.length +
    (filters.min_score != null ? 1 : 0) + (filters.has_phone != null ? 1 : 0) +
    (filters.has_name != null ? 1 : 0) + (filters.has_title != null ? 1 : 0)

  return (
    <section className="panel">
      <div className="panel-head">
        <span className="panel-title">Leads</span>
        <span className="cell-muted">{total.toLocaleString()} total</span>
        <div className="topbar-spacer" />
        <button className="btn btn-primary btn-sm" onClick={props.onDownloadRun} disabled={total === 0}
          title="Save this run's leads as a named CSV and add them to the master file">
          ⭳ Download CSV
        </button>
        <button className="btn btn-sm" onClick={props.onDownloadMaster}
          title="Every unique lead accumulated across all runs">
          Master CSV{props.masterRows != null ? ` (${props.masterRows.toLocaleString()})` : ''}
        </button>
        <button className="btn btn-sm" onClick={() => props.onExport('csv', false)} disabled={total === 0}>
          Export All (CSV)
        </button>
        <button className="btn btn-sm" onClick={() => props.onExport('xlsx', false)} disabled={total === 0}>
          Excel
        </button>
        <button className="btn btn-sm" onClick={() => props.onExport('json', false)} disabled={total === 0}>
          JSON
        </button>
      </div>

      <div className="toolbar">
        <div className="search-box">
          <span className="search-icon">⌕</span>
          <input
            type="search"
            value={filters.search}
            placeholder="Search name, company, email, title, city…"
            onChange={(e) => onFiltersChange({ ...filters, search: e.target.value })}
          />
        </div>
        <button className={`chip${showFilters || activeFilterCount ? ' active' : ''}`} onClick={() => setShowFilters(!showFilters)}>
          Filters {activeFilterCount > 0 && <span className="count">{activeFilterCount}</span>}
        </button>
        <button className={`chip${filters.has_name ? ' active' : ''}`}
          onClick={() => onFiltersChange({ ...filters, has_name: filters.has_name ? undefined : true })}>
          Has name
        </button>
        <button className={`chip${filters.has_title ? ' active' : ''}`}
          onClick={() => onFiltersChange({ ...filters, has_title: filters.has_title ? undefined : true })}>
          Has title
        </button>
        <button className={`chip${filters.has_phone ? ' active' : ''}`}
          onClick={() => onFiltersChange({ ...filters, has_phone: filters.has_phone ? undefined : true })}>
          Has phone
        </button>
        {activeFilterCount > 0 && (
          <button className="btn btn-sm btn-ghost" onClick={() => onFiltersChange({
            ...filters, email_type: [], industry: [], city: [], company: [],
            min_score: undefined, has_phone: undefined, has_name: undefined, has_title: undefined,
          })}>
            Clear filters
          </button>
        )}
      </div>

      {showFilters && (
        <div className="filter-panel">
          <FacetGroup label="Score" options={facets.score_buckets ?? []}
            isActive={(v) => filters.min_score === bucketMin(v)}
            onToggle={(v) => onFiltersChange({
              ...filters, min_score: filters.min_score === bucketMin(v) ? undefined : bucketMin(v),
            })} />
          <FacetGroup label="Email type" options={facets.email_type ?? []}
            isActive={(v) => filters.email_type.includes(v)}
            onToggle={(v) => toggleFacet('email_type', v)} />
          <FacetGroup label="Industry" options={facets.industry ?? []}
            isActive={(v) => filters.industry.includes(v)}
            onToggle={(v) => toggleFacet('industry', v)} />
          <FacetGroup label="Location" options={facets.city ?? []}
            isActive={(v) => filters.city.includes(v)}
            onToggle={(v) => toggleFacet('city', v)} />
          <FacetGroup label="Company" options={(facets.company_name ?? []).slice(0, 25)}
            isActive={(v) => filters.company.includes(v)}
            onToggle={(v) => toggleFacet('company', v)} />
        </div>
      )}

      {selected.size > 0 && (
        <div className="selection-bar">
          <strong>{selected.size} selected</strong>
          <button className="btn btn-sm btn-primary" onClick={() => props.onExport('csv', true)}>
            Export Selected (CSV)
          </button>
          <button className="btn btn-sm" onClick={() => props.onExport('xlsx', true)}>Excel</button>
          <button className="btn btn-sm btn-ghost" onClick={() => onSelectedChange(new Set())}>
            Deselect all
          </button>
        </div>
      )}

      {items.length === 0 ? (
        <EmptyState loading={loading} hasFilters={activeFilterCount > 0 || !!filters.search.trim()}
          jobFinished={props.jobFinished} />
      ) : (
        <>
          <div className="table-wrap">
            <table className="leads">
              <thead>
                <tr>
                  <th className="col-check">
                    <input type="checkbox" checked={allOnPageSelected} onChange={toggleAll}
                      aria-label="Select all on this page" />
                  </th>
                  {COLUMNS.map((col) => (
                    <th key={col.key} className={col.sortable ? 'sortable' : undefined}
                      onClick={() => sortBy(col.key)}>
                      {col.label}
                      {filters.sort_by === col.key && (filters.sort_dir === 'desc' ? ' ↓' : ' ↑')}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {items.map((lead) => (
                  <tr key={lead.id} className={selected.has(lead.id) ? 'selected' : undefined}
                    onClick={() => onOpenLead(lead)}>
                    <td className="col-check" onClick={(e) => e.stopPropagation()}>
                      <input type="checkbox" checked={selected.has(lead.id)}
                        onChange={() => toggleOne(lead.id)} aria-label={`Select ${lead.email}`} />
                    </td>
                    <td className="cell-strong">{lead.full_name || <span className="no-value">—</span>}</td>
                    <td className="cell-muted cell-clip">{lead.job_title || <span className="no-value">—</span>}</td>
                    <td className="cell-clip">{lead.company_name || lead.company_domain || <span className="no-value">—</span>}</td>
                    <td className="cell-mono cell-clip">{lead.email}</td>
                    <td className="cell-mono">{lead.phone || <span className="no-value">—</span>}</td>
                    <td className="cell-muted">{locationOf(lead) || <span className="no-value">—</span>}</td>
                    <td className="cell-muted">{lead.industry || <span className="no-value">—</span>}</td>
                    <td><ScoreBadge score={lead.lead_score} /></td>
                    <td><EmailTypeBadge type={lead.email_type} /></td>
                    <td>
                      {lead.contact_page_url ? (
                        <a href={lead.contact_page_url} target="_blank" rel="noreferrer noopener"
                          onClick={(e) => e.stopPropagation()}>View source</a>
                      ) : <span className="no-value">—</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="pager">
            <span className="cell-muted">
              {props.offset + 1}–{Math.min(props.offset + items.length, total)} of {total.toLocaleString()}
            </span>
            <div style={{ display: 'flex', gap: 8 }}>
              <button className="btn btn-sm" disabled={props.offset === 0}
                onClick={() => props.onOffsetChange(Math.max(0, props.offset - props.limit))}>
                ‹ Previous
              </button>
              <button className="btn btn-sm" disabled={props.offset + props.limit >= total}
                onClick={() => props.onOffsetChange(props.offset + props.limit)}>
                Next ›
              </button>
            </div>
          </div>
        </>
      )}
    </section>
  )
}

function bucketMin(bucket: string): number {
  return Number(bucket.split('-')[0])
}

function FacetGroup(props: {
  label: string; options: Facet[]; isActive: (value: string) => boolean; onToggle: (value: string) => void
}) {
  if (props.options.length === 0) return null
  return (
    <div className="filter-group">
      <span className="filter-group-label">{props.label}</span>
      <div className="chip-row">
        {props.options.map((option) => (
          <button key={option.value} className={`chip${props.isActive(option.value) ? ' active' : ''}`}
            onClick={() => props.onToggle(option.value)}>
            {option.value} <span className="count">{option.count}</span>
          </button>
        ))}
      </div>
    </div>
  )
}

export function ScoreBadge({ score }: { score: number }) {
  const level = score >= 75 ? 'high' : score >= 50 ? 'mid' : 'low'
  return <span className={`score score-${level}`}>{score}</span>
}

export function EmailTypeBadge({ type }: { type: string }) {
  const map: Record<string, [string, string]> = {
    PERSONAL_BUSINESS: ['badge-personal', 'Personal'],
    ROLE: ['badge-role', 'Role'],
    UNKNOWN: ['badge-unknown', 'Unknown'],
  }
  const [cls, label] = map[type] ?? ['badge-unknown', type]
  return <span className={`badge ${cls}`}>{label}</span>
}

export function locationOf(lead: Lead): string {
  return [lead.city, lead.state].filter(Boolean).join(', ') || lead.country || ''
}

function EmptyState({ loading, hasFilters, jobFinished }: {
  loading: boolean; hasFilters: boolean; jobFinished: boolean
}) {
  if (loading) {
    return <div className="empty"><div className="spinner" style={{ margin: '0 auto 12px' }} />Loading leads…</div>
  }
  if (hasFilters) {
    return (
      <div className="empty">
        <div className="empty-icon">⌕</div>
        <h3>No leads match these filters</h3>
        Try clearing a filter or widening the score range.
      </div>
    )
  }
  return (
    <div className="empty">
      <div className="empty-icon">◍</div>
      <h3>{jobFinished ? 'No leads were extracted from this source' : 'Leads will appear here as they are found'}</h3>
      {jobFinished
        ? 'The crawled pages did not publish any usable public contact details. Try a directory page with more listed businesses.'
        : 'The crawl is still running.'}
    </div>
  )
}
