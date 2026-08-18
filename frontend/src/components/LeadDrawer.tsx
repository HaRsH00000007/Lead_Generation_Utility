import { useEffect } from 'react'
import type { Lead } from '../lib/types'
import { EmailTypeBadge, ScoreBadge, locationOf } from './LeadTable'

interface Props {
  lead: Lead | null
  onClose: () => void
  onCopy: (text: string, label: string) => void
}

/** Human-readable wording for the machine-generated score reasons. */
const REASON_LABEL: Record<string, string> = {
  named_contact: 'Named professional',
  full_name_known: 'Full name known',
  strong_name_association: 'Name and email confirmed on the same profile',
  weak_name_association: 'Name association is uncertain',
  relevant_title: 'Relevant job title',
  senior_decision_maker_title: 'Senior decision-maker title',
  title_present: 'Job title present',
  company_domain: 'Company-domain email',
  professional_business_domain: 'Professional business domain',
  personal_business_address: 'Personal business address',
  generic_role_account: 'Generic role account',
  free_email_provider: 'Free email provider',
  disposable_address: 'Disposable address',
  malformed_address: 'Malformed address',
  email_found_on_team_page: 'Found on a team page',
  email_found_on_profile_page: 'Found on a profile page',
  email_found_on_contact_page: 'Found on a contact page',
  email_found_on_about_page: 'Found on an about page',
  email_found_on_company_website: 'Published on the company website',
  structured_extraction: 'Extracted from structured data',
  inferred_unverified_address: 'Inferred address (unverified)',
  complete_company_information: 'Complete company information',
  partial_company_information: 'Partial company information',
  phone_present: 'Phone number available',
  location_present: 'Location known',
  industry_match: 'Matches the search industry',
  location_match: 'Matches the search location',
  low_relevance_to_search_intent: 'Low relevance to the search intent',
  non_contactable_mailbox: 'Non-contactable mailbox',
  very_short_local_part: 'Very short mailbox name',
  unclassified_address: 'Address type could not be classified',
}

const NEGATIVE = new Set([
  'free_email_provider', 'generic_role_account', 'disposable_address', 'malformed_address',
  'low_relevance_to_search_intent', 'non_contactable_mailbox', 'very_short_local_part',
  'unclassified_address', 'weak_name_association', 'inferred_unverified_address',
])

const PAGE_KIND_LABEL: Record<string, string> = {
  team: 'Team Page', profile: 'Profile Page', contact: 'Contact Page',
  about: 'About Page', locations: 'Locations Page',
  directory_listing: 'Directory Listing', other: 'Website Page',
}

export function LeadDrawer({ lead, onClose, onCopy }: Props) {
  useEffect(() => {
    function onKey(event: KeyboardEvent) {
      if (event.key === 'Escape') onClose()
    }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [onClose])

  if (!lead) return null
  const socials = [
    ['LinkedIn', lead.linkedin_url], ['Facebook', lead.facebook_url],
    ['Instagram', lead.instagram_url], ['X', lead.x_url],
  ].filter(([, url]) => !!url) as Array<[string, string]>

  return (
    <>
      <div className="drawer-scrim" onClick={onClose} />
      <aside className="drawer" role="dialog" aria-label="Lead detail">
        <div className="drawer-head">
          <div style={{ display: 'flex', alignItems: 'flex-start', gap: 12 }}>
            <div style={{ flex: 1, minWidth: 0 }}>
              <h2>{lead.full_name || lead.email}</h2>
              <div className="subtitle">{lead.job_title || 'No title found'}</div>
            </div>
            <ScoreBadge score={lead.lead_score} />
            <button className="btn btn-sm btn-ghost" onClick={onClose} aria-label="Close">✕</button>
          </div>
          <div className="tag-row">
            <EmailTypeBadge type={lead.email_type} />
            {lead.page_kind && (
              <span className="badge badge-neutral">
                Found on: {PAGE_KIND_LABEL[lead.page_kind] ?? lead.page_kind}
              </span>
            )}
            {lead.is_inferred_email && <span className="badge badge-role">Inferred / unverified</span>}
          </div>
        </div>

        <div className="drawer-body">
          <Section title="Contact">
            <Row label="Email">
              <span className="cell-mono">{lead.email}</span>
              <button className="copy-btn" onClick={() => onCopy(lead.email, 'Email')}>copy</button>
            </Row>
            {lead.phone && <Row label="Phone"><span className="cell-mono">{lead.phone}</span>
              <button className="copy-btn" onClick={() => onCopy(lead.phone, 'Phone')}>copy</button></Row>}
            {lead.mobile && <Row label="Mobile"><span className="cell-mono">{lead.mobile}</span></Row>}
            {lead.inferred_email && (
              <Row label="Inferred">
                <span className="cell-mono">{lead.inferred_email}</span>
                <span className="badge badge-role" style={{ marginLeft: 6 }}>unverified</span>
              </Row>
            )}
          </Section>

          <Section title="Company">
            <Row label="Company">{lead.company_name || <span className="no-value">Not found</span>}</Row>
            <Row label="Domain"><span className="cell-mono">{lead.company_domain}</span></Row>
            {lead.website && <Row label="Website">
              <a href={lead.website} target="_blank" rel="noreferrer noopener">{lead.website}</a>
            </Row>}
            {lead.industry && <Row label="Industry">{lead.industry}</Row>}
            {(lead.address || locationOf(lead)) && (
              <Row label="Location">
                {[lead.address, locationOf(lead), lead.postal_code].filter(Boolean).join(', ')}
              </Row>
            )}
          </Section>

          {socials.length > 0 && (
            <Section title="Social">
              {socials.map(([label, url]) => (
                <Row key={label} label={label}>
                  <a href={url} target="_blank" rel="noreferrer noopener" className="cell-clip"
                    style={{ display: 'inline-block', maxWidth: 260 }}>{url}</a>
                </Row>
              ))}
            </Section>
          )}

          <Section title={`Score — ${lead.lead_score}/100`}>
            <ul className="reason-list">
              {lead.score_reasons.map((reason) => {
                const negative = NEGATIVE.has(reason)
                return (
                  <li key={reason}>
                    <span className={negative ? 'cross' : 'tick'}>{negative ? '✕' : '✓'}</span>
                    <span>{REASON_LABEL[reason] ?? reason.replace(/_/g, ' ')}</span>
                  </li>
                )
              })}
            </ul>
            {lead.relevance_reasons.length > 0 && (
              <div className="tag-row" style={{ marginTop: 10 }}>
                <span className="tag">relevance {lead.relevance_score}</span>
                {lead.relevance_reasons.map((r) => <span className="tag" key={r}>{r.replace(/_/g, ' ')}</span>)}
              </div>
            )}
          </Section>

          <Section title="Provenance">
            {lead.discovery_sources.length > 0 && (
              <Row label="Discovered by">
                {lead.discovery_sources.join(', ')}
                {lead.discovery_sources.length > 1 && (
                  <span className="badge badge-neutral" style={{ marginLeft: 6 }}>
                    {lead.discovery_sources.length} sources
                  </span>
                )}
              </Row>
            )}
            <Row label="Source"><Link url={lead.source_url} /></Row>
            {lead.directory_profile_url && (
              <Row label="Directory profile"><Link url={lead.directory_profile_url} /></Row>
            )}
            {lead.company_website && lead.company_website !== lead.website && (
              <Row label="Company site"><Link url={lead.company_website} /></Row>
            )}
            {lead.discovered_from_url && lead.discovered_from_url !== lead.source_url && (
              <Row label="Discovered via"><Link url={lead.discovered_from_url} /></Row>
            )}
            {lead.contact_page_url && <Row label="Found on"><Link url={lead.contact_page_url} /></Row>}
            {lead.profile_page_url && lead.profile_page_url !== lead.directory_profile_url && (
              <Row label="Profile"><Link url={lead.profile_page_url} /></Row>
            )}
            <Row label="Method">
              <span className="badge badge-neutral">{lead.extraction_method}</span>
              {lead.association && <span className="badge badge-neutral" style={{ marginLeft: 6 }}>
                assoc: {lead.association.replace(/_/g, ' ')}
              </span>}
            </Row>
            {lead.extraction_timestamp && (
              <Row label="Extracted">{new Date(lead.extraction_timestamp).toLocaleString()}</Row>
            )}
            {lead.all_source_urls.length > 1 && (
              <Row label="Also seen on">
                <div style={{ display: 'grid', gap: 4 }}>
                  {lead.all_source_urls.slice(1, 6).map((url) => (
                    url.startsWith('also:')
                      ? <span key={url} className="cell-mono" style={{ fontSize: 11 }}>{url}</span>
                      : <Link key={url} url={url} />
                  ))}
                </div>
              </Row>
            )}
          </Section>

          {lead.description && (
            <Section title="Notes">
              <p style={{ margin: 0, color: 'var(--text-muted)', fontSize: 12.5 }}>{lead.description}</p>
            </Section>
          )}
        </div>
      </aside>
    </>
  )
}

function Section({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div className="detail-section">
      <h3>{title}</h3>
      <dl style={{ margin: 0 }}>{children}</dl>
    </div>
  )
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="detail-row">
      <dt>{label}</dt>
      <dd>{children}</dd>
    </div>
  )
}

function Link({ url }: { url: string }) {
  return (
    <a href={url} target="_blank" rel="noreferrer noopener" className="cell-clip"
      style={{ display: 'inline-block', maxWidth: 280, fontSize: 12.5 }} title={url}>
      {url.replace(/^https?:\/\//, '')}
    </a>
  )
}
