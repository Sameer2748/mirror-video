"""The cleaning sheet reads the Drive link under a file name, as the Mirror Video sheet does."""
import io

import openpyxl

from dubstudio.cleanup import sheet

A = "https://drive.google.com/open?id=AAA&usp=drive_copy"
B = "https://drive.google.com/open?id=BBB"


def _book(rows, links=None):
    wb = openpyxl.Workbook()
    ws = wb.active
    for r in rows:
        ws.append(r)
    for ref, url in (links or {}).items():
        ws[ref].hyperlink = url
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def test_the_link_under_a_file_name_is_used():
    data = _book([["Episode number", "Source video"], [101, "EP101.mp4"], [102, B], [103, f'=HYPERLINK("{A}","EP103.mp4")']],
                 {"B2": A})
    r = sheet.parse_rows(data, "s.xlsx")
    assert r["bad"] == []
    assert [(x["number"], x["video"]) for x in r["ok"]] == [(101, A), (102, B), (103, A)]


def test_a_visible_link_wins_and_a_link_under_the_number_is_ignored():
    data = _book([["Episode number", "Source video"], [7, B]], {"A2": A, "B2": A})
    assert [(x["number"], x["video"]) for x in sheet.parse_rows(data, "s.xlsx")["ok"]] == [(7, B)]


def test_a_plain_file_name_says_what_is_wrong():
    r = sheet.parse_rows(_book([["Episode number", "Source video"], [101, "EP101.mp4"]]), "s.xlsx")
    assert r["ok"] == [] and "not a link" in r["bad"][0]["error"]
