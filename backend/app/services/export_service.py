"""CSV / Excel / JSON export."""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime, timezone

from ..models.lead import Lead

# Order matters: this is what a marketer sees when the file opens.
EXPORT_COLUMNS: tuple[tuple[str, str], ...] = (
    ("first_name", "First Name"),
    ("last_name", "Last Name"),
    ("full_name", "Full Name"),
    ("job_title", "Job Title"),
    ("company_name", "Company"),
    ("company_domain", "Company Domain"),
    ("email", "Email"),
    ("email_type", "Email Type"),
    ("phone", "Phone"),
    ("mobile", "Mobile"),
    ("website", "Website"),
    ("linkedin_url", "LinkedIn"),
    ("facebook_url", "Facebook"),
    ("instagram_url", "Instagram"),
    ("x_url", "X"),
    ("address", "Address"),
    ("city", "City"),
    ("state", "State"),
    ("postal_code", "Postal Code"),
    ("country", "Country"),
    ("industry", "Industry"),
    ("business_category", "Category"),
    ("description", "Description"),
    ("lead_score", "Lead Score"),
    ("score_reasons", "Score Reasons"),
    ("relevance_score", "Relevance"),
    ("source_name", "Discovery Source"),
    ("discovery_sources", "All Sources"),
    ("source_url", "Source URL"),
    ("source_domain", "Source Domain"),
    ("directory_profile_url", "Directory Profile URL"),
    ("company_website", "Company Website"),
    ("discovered_from_url", "Discovered From"),
    ("contact_page_url", "Found On Page"),
    ("profile_page_url", "Profile URL"),
    ("page_kind", "Page Type"),
    ("extraction_method", "Extraction Method"),
    ("extraction_timestamp", "Extracted At"),
    ("discovered_at", "Discovered At"),
)


def _value(lead: Lead, attribute: str) -> str:
    value = getattr(lead, attribute, "")
    if value is None:
        return ""
    if isinstance(value, (list, tuple)):
        return ", ".join(str(v) for v in value)
    if isinstance(value, bool):
        return "yes" if value else "no"
    return str(value)


def to_csv(leads: list[Lead]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer, quoting=csv.QUOTE_MINIMAL, lineterminator="\r\n")
    writer.writerow([header for _, header in EXPORT_COLUMNS])
    for lead in leads:
        writer.writerow([_sanitize(_value(lead, attribute)) for attribute, _ in EXPORT_COLUMNS])
    # BOM so Excel opens UTF-8 correctly on Windows.
    return b"\xef\xbb\xbf" + buffer.getvalue().encode("utf-8")


def _sanitize(value: str) -> str:
    """Neutralise spreadsheet formula injection in exported cells."""
    if value and value[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value


def to_json(leads: list[Lead], *, job_id: str = "") -> bytes:
    payload = {
        "job_id": job_id,
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "count": len(leads),
        "leads": [lead.as_dict() for lead in leads],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")


def to_xlsx(leads: list[Lead]) -> bytes:
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Leads"

    header_font = Font(bold=True, color="FFFFFF")
    header_fill = PatternFill("solid", fgColor="1F2937")
    sheet.append([header for _, header in EXPORT_COLUMNS])
    for cell in sheet[1]:
        cell.font = header_font
        cell.fill = header_fill
        cell.alignment = Alignment(vertical="center")

    for lead in leads:
        row = []
        for attribute, _ in EXPORT_COLUMNS:
            value = getattr(lead, attribute, "")
            if isinstance(value, (list, tuple)):
                value = ", ".join(str(v) for v in value)
            elif isinstance(value, bool):
                value = "yes" if value else "no"
            elif value is None:
                value = ""
            if isinstance(value, str):
                value = _sanitize(value)
            row.append(value)
        sheet.append(row)

    widths = {
        "Email": 32, "Company": 28, "Full Name": 22, "Job Title": 26,
        "Website": 30, "Source URL": 40, "Found On Page": 40,
        "Discovered From": 40, "Description": 50, "Score Reasons": 40,
        "Address": 30, "LinkedIn": 30, "Profile URL": 34,
    }
    for index, (_, header) in enumerate(EXPORT_COLUMNS, start=1):
        sheet.column_dimensions[get_column_letter(index)].width = widths.get(header, 16)

    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions

    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def export(leads: list[Lead], fmt: str, *, job_id: str = "") -> tuple[bytes, str, str]:
    """Return (content, media_type, filename)."""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    short = (job_id or "export")[:8]
    fmt = (fmt or "csv").lower()

    if fmt == "xlsx":
        return (
            to_xlsx(leads),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            f"leads-{short}-{stamp}.xlsx",
        )
    if fmt == "json":
        return to_json(leads, job_id=job_id), "application/json", f"leads-{short}-{stamp}.json"
    return to_csv(leads), "text/csv; charset=utf-8", f"leads-{short}-{stamp}.csv"
