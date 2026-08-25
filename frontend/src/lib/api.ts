import type {
  AdminStats, DivisionCardPage, DomainCardPage, InputAnalysis, InputType, Job, JobStats, Lead, LeadFilters, LeadPage,
} from './types'

const BASE = '/api/leadgen'

export class ApiError extends Error {
  status: number
  constructor(message: string, status: number) {
    super(message)
    this.status = status
  }
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${BASE}${path}`, {
    headers: { 'Content-Type': 'application/json' },
    ...init,
  })
  if (!response.ok) {
    let detail = `Request failed (${response.status})`
    try {
      const body = await response.json()
      if (typeof body?.detail === 'string') detail = body.detail
    } catch {
      /* keep the generic message */
    }
    throw new ApiError(detail, response.status)
  }
  if (response.status === 204) return undefined as T
  return (await response.json()) as T
}

export interface CreateJobPayload {
  /** What the user typed: a search query, a search-engine URL, or a webpage. */
  input: string
  input_type: InputType
  target_leads?: number
  max_sources?: number
  max_domains?: number
  max_pages_per_domain?: number
  max_total_pages?: number
  min_lead_score?: number
  keep_role_emails?: boolean
  follow_pagination?: boolean
}

export interface SourceRow {
  name: string
  base_url: string
  source_type: string
  scraper_type: string
  categories: string[]
  regions: string[]
  enabled: boolean
  notes: string
}

export const api = {
  getConfig: () => request<{ limits: Record<string, number | boolean>; app_name: string }>('/config'),

  /**
   * Preflight the input. For a search query or a search-engine URL this is
   * answered entirely offline - no request leaves the server, so a Google URL
   * is read for its query and never fetched.
   */
  analyze: (input: string, inputType: InputType = 'auto') =>
    request<InputAnalysis>('/analyze', {
      method: 'POST',
      body: JSON.stringify({ input, input_type: inputType }),
    }),

  listSources: () =>
    request<{ enabled: SourceRow[]; disabled: SourceRow[]; total: number }>('/sources'),

  createJob: (payload: CreateJobPayload) =>
    request<Job>('/jobs', { method: 'POST', body: JSON.stringify(payload) }),

  getJob: (jobId: string) => request<Job>(`/jobs/${jobId}`),

  listJobs: (limit = 20) => request<Job[]>(`/jobs?limit=${limit}`),

  cancelJob: (jobId: string) => request<Job>(`/jobs/${jobId}/cancel`, { method: 'POST' }),

  deleteJob: (jobId: string) => request<void>(`/jobs/${jobId}`, { method: 'DELETE' }),

  getStats: (jobId: string) => request<JobStats>(`/jobs/${jobId}/stats`),

  getLead: (leadId: number) => request<Lead>(`/leads/${leadId}`),

  listLeads: (jobId: string, filters: LeadFilters, limit: number, offset: number) => {
    const params = new URLSearchParams()
    params.set('limit', String(limit))
    params.set('offset', String(offset))
    params.set('sort_by', filters.sort_by)
    params.set('sort_dir', filters.sort_dir)
    if (filters.search.trim()) params.set('search', filters.search.trim())
    if (filters.min_score != null) params.set('min_score', String(filters.min_score))
    if (filters.has_phone != null) params.set('has_phone', String(filters.has_phone))
    if (filters.has_name != null) params.set('has_name', String(filters.has_name))
    if (filters.has_title != null) params.set('has_title', String(filters.has_title))
    filters.email_type.forEach((v) => params.append('email_type', v))
    filters.industry.forEach((v) => params.append('industry', v))
    filters.city.forEach((v) => params.append('city', v))
    filters.company.forEach((v) => params.append('company', v))
    return request<LeadPage>(`/jobs/${jobId}/leads?${params.toString()}`)
  },

  /** Downloads a file from an endpoint that sets Content-Disposition. */
  async downloadFile(path: string, fallbackName: string): Promise<{ filename: string; count: number }> {
    const response = await fetch(`${BASE}${path}`)
    if (!response.ok) throw new ApiError('Download failed.', response.status)
    const disposition = response.headers.get('content-disposition') ?? ''
    const filename = /filename="?([^"]+)"?/.exec(disposition)?.[1] ?? fallbackName
    const count = Number(response.headers.get('x-lead-count') ?? '0')
    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
    return { filename, count }
  },

  /** This run's leads, saved server-side under a descriptive name. */
  downloadRunCsv: (jobId: string) =>
    api.downloadFile(`/jobs/${jobId}/download`, 'leads.csv'),

  /** Every unique lead accumulated across all runs. */
  downloadMasterCsv: () =>
    api.downloadFile('/master/download', 'master_leads.csv'),

  // --- admin dashboard ----------------------------------------------------
  getAdminStats: () => request<AdminStats>('/admin/stats'),

  getAdminDivisions: () => request<DivisionCardPage>('/admin/divisions'),

  getAdminDomains: (params: {
    limit?: number; offset?: number; search?: string; industry?: string; sort?: string
  } = {}) => {
    const query = new URLSearchParams()
    if (params.limit != null) query.set('limit', String(params.limit))
    if (params.offset != null) query.set('offset', String(params.offset))
    if (params.search) query.set('search', params.search)
    if (params.industry) query.set('industry', params.industry)
    if (params.sort) query.set('sort', params.sort)
    return request<DomainCardPage>(`/admin/domains?${query.toString()}`)
  },

  getAdminIndustries: () => request<{ industries: string[] }>('/admin/industries'),

  getMasterStats: () =>
    request<{ exists: boolean; filename: string; rows: number; unique_emails: number; companies: number; path: string }>('/master'),

  saveRunCsv: (jobId: string) =>
    request<{ run: { filename: string; rows: number }; master: { filename: string; rows: number; added: number } }>(
      `/jobs/${jobId}/export-file`, { method: 'POST' },
    ),

  /** Triggers a browser download of the export file. */
  async exportLeads(
    jobId: string,
    format: 'csv' | 'xlsx' | 'json',
    options: { leadIds?: number[]; filters?: LeadFilters } = {},
  ): Promise<number> {
    const body: Record<string, unknown> = { job_id: jobId, format }
    if (options.leadIds?.length) body.lead_ids = options.leadIds
    const filters = options.filters
    if (filters && !options.leadIds?.length) {
      if (filters.search.trim()) body.search = filters.search.trim()
      if (filters.min_score != null) body.min_score = filters.min_score
      if (filters.email_type.length) body.email_types = filters.email_type
      if (filters.has_name != null) body.has_name = filters.has_name
      if (filters.has_phone != null) body.has_phone = filters.has_phone
    }

    const response = await fetch(`${BASE}/export`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    })
    if (!response.ok) throw new ApiError('Export failed.', response.status)

    const disposition = response.headers.get('content-disposition') ?? ''
    const match = /filename="?([^"]+)"?/.exec(disposition)
    const filename = match?.[1] ?? `leads.${format}`
    const count = Number(response.headers.get('x-lead-count') ?? '0')

    const blob = await response.blob()
    const url = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = url
    anchor.download = filename
    document.body.appendChild(anchor)
    anchor.click()
    anchor.remove()
    URL.revokeObjectURL(url)
    return count
  },
}
