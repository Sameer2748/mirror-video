import { useEffect, useRef, useState } from "react";
import { loadThumb } from "./thumbLoad";

export default function ClipThumb({ eid, ms, h, rev }: { eid: string; ms: number; h: number; rev: number }) {
  const slot = useRef<HTMLSpanElement>(null);
  const [on, setOn] = useState(false);
  const [src, setSrc] = useState<string | null>(null);

  useEffect(() => {
    const el = slot.current;
    if (!el || typeof IntersectionObserver === "undefined") { setOn(true); return; }
    const io = new IntersectionObserver((rows) => { if (rows.some((r) => r.isIntersecting)) setOn(true); },
      { rootMargin: "80px" });
    io.observe(el);
    return () => io.disconnect();
  }, []);

  useEffect(() => {
    if (!on) return;
    let dead = false;
    const url = `/api/episodes/${eid}/thumb?ms=${ms}&h=${h}&r=${rev}`;
    loadThumb(url).then((u) => { if (!dead) setSrc(u); }).catch(() => {});
    return () => { dead = true; };
  }, [on, eid, ms, h, rev]);

  return (
    <span ref={slot} className="thumb-slot">
      {src ? <img src={src} alt="" draggable={false} /> : null}
    </span>
  );
}
