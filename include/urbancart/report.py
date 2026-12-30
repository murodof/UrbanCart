"""T7: the daily report that operations reads every morning."""
from __future__ import annotations

import datetime as dt


def build_report(conn, business_date: dt.date, expected: list[str], files: dict) -> dict:
    """T7. The report dict of DATASET.md §5."""
    try:
        with conn.cursor() as cur:
            cur.execute("""
                SELECT store_id, rows_loaded, rows_rejected, duplicates
                FROM urbancart.load_audit
                WHERE business_date = %s""", (business_date,))
            audit = cur.fetchall()
            cur.execute("""
                SELECT reason, count(*)
                FROM urbancart.rejects
                WHERE business_date = %s
                GROUP BY reason""", (business_date,))
            rejects_by_reason = dict(sorted(cur.fetchall()))
            cur.execute("""
                SELECT coalesce(sum(net_amount), 0)
                FROM urbancart.daily_store_sales
                WHERE business_date = %s""", (business_date,))
            net_amount = cur.fetchone()[0]
        conn.commit()          # end the read transaction, so that no lock stays open
    except Exception:
        conn.rollback()
        raise

    loaded = {row[0] for row in audit}
    return {
        "business_date": business_date.isoformat(),
        "expected_stores": sorted(expected),
        "loaded_stores": sorted(loaded),
        "missing_stores": sorted(set(expected) - loaded),
        "ignored_files": sorted(path.name for store_id, path in files.items()
                                if store_id not in expected),
        "rows_loaded": sum(row[1] for row in audit),
        "rows_rejected": sum(row[2] for row in audit),
        "duplicates": sum(row[3] for row in audit),
        "rejects_by_reason": rejects_by_reason,
        "net_amount": f"{net_amount:.2f}",     # text: a JSON float could lose tiyins
    }
