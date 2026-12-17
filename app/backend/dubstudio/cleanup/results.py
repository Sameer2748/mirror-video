"""Downloadable cleanup results sheet (episode, cleaned link, geometry link, QC)."""
from __future__ import annotations

import io


def workbook(rows):
    from openpyxl import Workbook
    wb = Workbook()
    ws = wb.active
    ws.title = "cleanup"
    ws.append(["episode", "cleaned_video", "cleanup_data", "qc_report", "status", "flags", "engine", "caption_style", "message"])
    for r in rows:
        ws.append([
            r.get("number"),
            r.get("public_cleaned") or r.get("cleaned_url") or r.get("cleaned_key") or "",
            r.get("public_geometry") or r.get("geometry_url") or r.get("geometry_key") or "",
            r.get("public_qc") or r.get("qc_url") or r.get("qc_key") or "",
            r.get("state") or "",
            r.get("flags") or 0,
            r.get("engine") or "",
            r.get("caption_style") or "",
            r.get("message") or r.get("reason") or "",
        ])
    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
