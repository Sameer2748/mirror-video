"""Cleanup import sheet: episode number + source video link (optional SRT)."""
from __future__ import annotations

import csv
import io
import re
from urllib.parse import urlparse

SAFE_SCHEMES = {"https", "http", "file"}

_HEADER = {
    "episode": "number", "ep": "number", "episode number": "number", "ep number": "number", "number": "number",
    "source video": "video", "source video link": "video", "video": "video", "video link": "video",
    "src video": "video", "source": "video",
    "srt": "srt", "srt url": "srt", "subtitle": "srt", "subtitles": "srt",
    "show": "show", "show_id": "show", "show code": "show",
    "workflow": "workflow",
}


def _cell(v):
    if v is None:
        return ""
    if isinstance(v, float) and v.is_integer():
        return str(int(v))
    return str(v).strip()


def _norm_header(h):
    return re.sub(r"\s+", " ", (h or "").strip().lower())


def url_ok(u: str, *, allow_file=False):
    if not u:
        return "missing URL"
    try:
        p = urlparse(u)
    except Exception:
        return "bad URL"
    if p.scheme.lower() == "file" and allow_file:
        return None
    if not p.scheme:
        return f"'{u}' is a file name, not a link, and there is no link under it"
    if p.scheme.lower() not in {"https", "http"}:
        return f"scheme {p.scheme!r} is not allowed"
    host = (p.hostname or "").lower()
    if host in {"localhost", "127.0.0.1", "0.0.0.0"}:
        return "local URL is not allowed"
    return None


def tabs_and_preview(data: bytes, name: str) -> dict:
    lower = (name or "").lower()
    if lower.endswith(".csv"):
        rows = list(csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace"))))
        return {"tabs": ["csv"], "tab": "csv", "headers": rows[0] if rows else [], "preview": rows[:12]}
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    tabs = list(wb.sheetnames)
    ws = wb[tabs[0]]
    rows = []
    for i, row in enumerate(ws.iter_rows(values_only=True)):
        rows.append([_cell(c) for c in row])
        if i >= 11:
            break
    wb.close()
    return {"tabs": tabs, "tab": tabs[0], "headers": rows[0] if rows else [], "preview": rows}


def _rows(data: bytes, name: str, tab: str | None):
    lower = (name or "").lower()
    if lower.endswith(".csv") or (tab or "") == "csv":
        return list(csv.reader(io.StringIO(data.decode("utf-8-sig", errors="replace"))))
    from openpyxl import load_workbook
    wb = load_workbook(io.BytesIO(data), data_only=True)
    ws = wb[tab] if tab and tab in wb.sheetnames else wb[wb.sheetnames[0]]
    # A Drive file pasted in Google Sheets shows only its name; the link is under it. Read as the Mirror Video sheet does.
    # Only video and srt cells: a link under an episode number must not replace the number.
    from ..linksheet import _resolved_cell, _sheet_hyperlinks
    extra = _sheet_hyperlinks(ws)
    formulas = load_workbook(io.BytesIO(data), data_only=False)
    fs = formulas[ws.title]
    rows, links = [], set()
    for n, row in enumerate(ws.iter_rows()):
        vals = [_cell(c.value) for c in row]
        if n == 0:
            links = {i for i, h in enumerate(vals) if _HEADER.get(_norm_header(h)) in ("video", "srt")}
        else:
            for i in links:
                if i < len(row) and not urlparse(vals[i]).scheme:
                    link = _resolved_cell(fs[row[i].coordinate], extra)
                    if link.lower().startswith(("http://", "https://")):
                        vals[i] = link
        rows.append(vals)
    formulas.close()
    wb.close()
    return rows


def parse_rows(data: bytes, name: str, tab: str | None = None, defaults: dict | None = None,
               allow_file=False):
    rows = _rows(data, name, tab)
    if not rows:
        return {"ok": [], "bad": [{"row": 1, "error": "empty sheet"}]}
    headers = [_HEADER.get(_norm_header(h), "") for h in rows[0]]
    if "number" not in headers or "video" not in headers:
        return {"ok": [], "bad": [{"row": 1, "error": "need Episode number and Source video link columns"}]}
    defaults = defaults or {}
    ok, bad = [], []
    for i, row in enumerate(rows[1:], start=2):
        rec = dict(defaults)
        for key, val in zip(headers, row):
            if key:
                rec[key] = val
        try:
            rec["number"] = int(float(rec.get("number") or 0))
        except (TypeError, ValueError):
            rec["number"] = 0
        rec["video"] = rec.get("video") or ""
        rec["srt"] = rec.get("srt") or ""
        rec["show"] = rec.get("show") or defaults.get("show_id") or ""
        rec["workflow"] = (rec.get("workflow") or "motion").strip().lower()
        if rec["workflow"] not in ("motion", "stills"):
            rec["workflow"] = "motion"
        if rec["number"] <= 0:
            bad.append({"row": i, "error": "episode number required"})
            continue
        err = url_ok(rec["video"], allow_file=allow_file)
        if err:
            bad.append({"row": i, "number": rec["number"], "error": err})
            continue
        ok.append(rec)
    return {"ok": ok, "bad": bad}
