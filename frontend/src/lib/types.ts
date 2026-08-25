export type JobStatus = 'PENDING' | 'RUNNING' | 'COMPLETED' | 'FAILED' | 'CANCELLED'

export type InputKind = 'SEARCH_QUERY' | 'SEARCH_URL' | 'DIRECT_WEBPAGE' | 'INVALID'
export type InputType = 'auto' | 'query' | 'url'

export interface JobFunnel {
  // Source discovery. Zero on a direct-URL run, where the user supplied the
  // only source and nothing had to be discovered.
  queries_generated: number
  sources_discovered: number
  sources_scanned: number
  source_pages_processed: number
  businesses_discovered: number
  profiles_discovered: number
  profiles_fetched: number
  profiles_resolved: number
  profiles_failed: number
  unique_companies: number
  sources_blocked: number
  raw_links_found: number
  unique_urls: number
  unique_domains: number
  relevant_domains: number
  domains_queued: number
  domains_crawled: number
  domains_failed: number
  domains_blocked: number
  pages_crawled: number
  pages_failed: number
  emails_found: number
  contacts_found: number
  role_emails: number
  duplicates_removed: number
  low_quality_removed: number
  final_leads: number
}

export interface SearchIntent {
  raw_query?: string
  keywords?: string[]
  industry?: string
  business_type?: string
  service?: string
  location?: string
  city?: string
  state?: string
  country?: string
  category?: string
  modifiers?: string[]
  confidence?: number
}

export interface SourcePlanEntry {
  name: string
  base_url: string
  source_type: string
  scraper_type: string
  score: number
  reasons: string[]
}

export interface SkippedSource {
  name: string
  reason: string
  detail: string
}

export interface Job {
  job_id: string
  source_url: string
  /** Every page a direct-URL run was given; one entry when a single URL was. */
  source_urls: string[]
  source_domain: string
  source_type: string
  input_kind: InputKind
  input_value: string
  search_query: string
  search_engine: string
  target_leads: number
  discovery_report: Record<string, unknown>
  status: JobStatus
  stage: string
  progress: number
  status_message: string
  error: string
  error_code: string
  search_intent: SearchIntent
  funnel: JobFunnel
  failure_breakdown: Record<string, number>
  notes: string[]
  settings_snapshot: Record<string, unknown>
  created_at: string | null
  started_at: string | null
  finished_at: string | null
  runtime_seconds: number
}

export interface Lead {
  id: number
  email: string
  email_type: 'PERSONAL_BUSINESS' | 'ROLE' | 'UNKNOWN'
  first_name: string
  last_name: string
  full_name: string
  job_title: string
  company_name: string
  company_domain: string
  website: string
  phone: string
  mobile: string
  linkedin_url: string
  facebook_url: string
  instagram_url: string
  x_url: string
  youtube_url: string
  address: string
  city: string
  state: string
  country: string
  postal_code: string
  industry: string
  business_category: string
  description: string
  source_url: string
  source_domain: string
  source_type: string
  source_name: string
  discovery_sources: string[]
  directory_profile_url: string
  company_website: string
  discovered_at: string
  discovered_from_url: string
  contact_page_url: string
  profile_page_url: string
  page_kind: string
  all_source_urls: string[]
  extraction_method: string
  association: string
  extraction_timestamp: string
  lead_score: number
  score_reasons: string[]
  relevance_score: number
  relevance_reasons: string[]
  confidence: number
  is_inferred_email: boolean
  inferred_email: string
}

export interface Facet {
  value: string
  count: number
}

export interface LeadPage {
  items: Lead[]
  total: number
  limit: number
  offset: number
  facets: Record<string, Facet[]>
}

export interface DomainSummary {
  domain: string
  status: string
  company_name: string
  relevance_score: number
  pages_crawled: number
  pages_failed: number
  emails_found: number
  leads_found: number
  error: string
  discovered_from_url: string
}

export interface JobStats {
  job_id: string
  status: JobStatus
  funnel: JobFunnel
  failure_breakdown: Record<string, number>
  score_distribution: Record<string, number>
  email_type_breakdown: Record<string, number>
  top_domains: DomainSummary[]
  domains: DomainSummary[]
  runtime_seconds: number
  notes: string[]
}

/** Preflight for whatever the user typed. */
export interface InputAnalysis {
  input_value: string
  input_kind: InputKind
  source_label: string
  engine: string
  engine_label: string
  search_query: string
  search_intent: SearchIntent
  needs_discovery: boolean
  /** False means nothing was fetched - true of every search input. */
  fetched: boolean
  status: string
  message: string
  warning: string
  error: string
  expanded_queries: string[]
  planned_sources: SourcePlanEntry[]
  skipped_sources: SkippedSource[]
  entry_urls: string[]
  /** Every URL a direct-URL run would crawl, in the order they were pasted. */
  urls: string[]
  /** The first page, kept for callers that only ever handled one. */
  page: PageAnalysis | null
  /** One entry per URL, preflighted together. */
  pages: PageAnalysis[]
  /** Pasted entries that will not be crawled, and why. */
  skipped_urls: SkippedSource[]
}

export interface PageAnalysis {
  url: string
  valid: boolean
  reachable: boolean
  source_type: string
  title: string
  description: string
  fetch_status: string
  search_intent: SearchIntent
  candidate_links: number
  candidate_domains: number
  message: string
  warning: string
}

export interface LeadFilters {
  search: string
  min_score?: number
  email_type: string[]
  industry: string[]
  city: string[]
  company: string[]
  has_phone?: boolean
  has_name?: boolean
  has_title?: boolean
  sort_by: string
  sort_dir: 'asc' | 'desc'
}

export const EMPTY_FILTERS: LeadFilters = {
  search: '',
  email_type: [],
  industry: [],
  city: [],
  company: [],
  sort_by: 'lead_score',
  sort_dir: 'desc',
}

// --- admin dashboard --------------------------------------------------------

export interface AdminStats {
  generated_at: string
  jobs: {
    total: number
    by_status: Record<string, number>
    active: number
    runtime_seconds: number
  }
  leads: {
    total: number
    unique_emails: number
    companies: number
    named_contacts: number
    role_emails: number
    with_phone: number
    average_score: number
    last_hour: number
    last_24h: number
    last_lead_at: string
  }
  crawl: {
    pages_crawled: number
    emails_found: number
    domains_crawled: number
    domains_discovered: number
    domains_by_status: Record<string, number>
  }
  verticals: Array<{ name: string; leads: number }>
  sources: Array<{ name: string; leads: number }>
  geography: { in_area: number; out_of_area: number; unknown: number }
}

export interface DomainEmail {
  id: number
  email: string
  email_type: string
  full_name: string
  job_title: string
  score: number
  found_at: string
  page_url: string
}

export interface DomainCard {
  domain: string
  company_name: string
  website: string
  industry: string
  source_name: string
  city: string
  country: string
  area_match: string
  leads: number
  unique_emails: number
  named_contacts: number
  role_emails: number
  average_score: number
  last_seen: string
  pages_crawled: number
  status: string
  emails: DomainEmail[]
}

export interface DomainCardPage {
  total: number
  limit: number
  offset: number
  sort: string
  domains: DomainCard[]
  generated_at: string
}

export interface DivisionEmail {
  id: number
  email: string
  email_type: string
  full_name: string
  company_name: string
  found_at: string
}

/** One of Headfield's service lines, with what has been harvested for it. */
export interface DivisionCard {
  key: string
  name: string
  short: string
  blurb: string
  emails: number
  unique_emails: number
  companies: number
  named_contacts: number
  role_emails: number
  with_phone: number
  average_score: number
  runs: number
  last_seen: string
  top_sources: Array<{ name: string; emails: number }>
  recent_emails: DivisionEmail[]
}

export interface DivisionCardPage {
  divisions: DivisionCard[]
  total_emails: number
  covered: number
  generated_at: string
}
