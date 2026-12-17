"""Screen every cleaned frame for leftover source cards. Not a guarantee of zero misses."""
from __future__ import annotations

import json
from pathlib import Path


def screen_frames(video, *, languages=("en",), gpu=False, detector=None, max_frames=None):
    """Return {checked, flags:[{frame,t,reason,text}], failed}.

    Default detector: bright lower-third card. EasyOCR is optional and unbenchmarked.
    """
    import cv2
    import numpy as np

    cap = cv2.VideoCapture(str(video))
    fps = cap.get(cv2.CAP_PROP_FPS) or 25
    flags = []
    checked = 0
    failed = 0
    ocr = None
    if detector is None:
        try:
            import easyocr
            ocr = easyocr.Reader(list(languages), gpu=gpu)
        except Exception:
            ocr = None

    def default_detect(gray, bgr):
        h, w = gray.shape
        band = gray[int(h * 0.55):, :]
        bright = (band > 200).mean()
        hits = []
        if bright > 0.08:
            hits.append({"reason": "bright_card", "score": float(bright)})
        if ocr is not None:
            try:
                texts = ocr.readtext(bgr[int(h * 0.50):], detail=1, paragraph=False)
            except Exception:
                texts = []
            for _box, text, conf in texts or []:
                if text and conf >= 0.35 and len(text.strip()) >= 2:
                    hits.append({"reason": "ocr", "text": text, "score": float(conf)})
        if detector:
            hits.extend(detector(gray, bgr) or [])
        return hits

    while True:
        ok, frame = cap.read()
        if not ok:
            break
        if max_frames is not None and checked >= max_frames:
            break
        try:
            gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            hits = default_detect(gray, frame)
        except Exception:
            failed += 1
            hits = [{"reason": "unknown", "text": "frame unreadable"}]
        if hits:
            flags.append({"frame": checked, "t": checked / fps, "hits": hits})
        checked += 1
    cap.release()
    return {
        "checked": checked,
        "failed": failed,
        "flags": flags,
        "complete": failed == 0 and (max_frames is None or checked > 0),
        "note": "A clean OCR scan is not proof every subtitle is gone.",
    }


def write_qc(path, report):
    Path(path).write_text(json.dumps(report, indent=2), encoding="utf-8")
    return path
