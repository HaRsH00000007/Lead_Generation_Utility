"""Export every stored accounting lead to one deduplicated CSV.

Uses the same column set and the same dedupe priority as the master export
(email -> email+domain -> name+domain), so colleagues at one firm stay as
separate rows while the same person never appears twice.

    python export_accounting.py --out ../exports/Accounting_Master_2026-08-24.csv
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import select

from app.db.session import init_db, session_scope
from app.models.job import LeadJob
from app.models.lead import Lead
from app.services.master_export_service import COLUMNS, _derive, _write, dedupe_keys

ACCOUNTING_INDUSTRIES = {"accounting", "finance"}


def main() -> int:
    parser = argparse.ArgumentParser()
    default = (Path(__file__).resolve().parent.parent / "exports" /
               f"Accounting_Master_{datetime.now(timezone.utc):%Y-%m-%d}.csv")
    parser.add_argument("--out", default=str(default))
    parser.add_argument("--include-blank-industry", action="store_true",
                        help="also include leads whose job targeted accounting "
                             "but whose own industry field is blank")
    args = parser.parse_args()

    init_db()
    with session_scope() as session:
        jobs = {j.id: j for j in session.execute(select(LeadJob)).scalars().all()}
        accounting_jobs = {
            pk for pk, job in jobs.items()
            if (job.search_intent or {}).get("industry", "").lower() in ACCOUNTING_INDUSTRIES
        }
        leads = session.execute(
            select(Lead).order_by(Lead.lead_score.desc())
        ).scalars().all()

        selected = []
        for lead in leads:
            industry = (lead.industry or "").lower()
            if industry in ACCOUNTING_INDUSTRIES:
                selected.append(lead)
            elif args.include_blank_industry and not industry and lead.job_id in accounting_jobs:
                selected.append(lead)

        rows = [_derive(lead, jobs.get(lead.job_id)) for lead in selected]

    seen: set[str] = set()
    unique: list[dict] = []
    for row in rows:
        keys = dedupe_keys(row)
        if not keys or any(k in seen for k in keys):
            continue
        seen.update(keys)
        unique.append(row)

    out = Path(args.out)
    _write(out, unique)
    named = sum(1 for r in unique if r.get("Full Name"))
    firms = len({(r.get("Company Domain") or "").lower() for r in unique if r.get("Company Domain")})
    print(f"rows written .......... {len(unique)}")
    print(f"  with a person's name  {named}")
    print(f"  distinct firms ...... {firms}")
    print(f"  dropped as duplicate  {len(rows) - len(unique)}")
    print(f"file .................. {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
