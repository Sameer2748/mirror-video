/** Editor filmstrip: few ffmpeg tiles, retry 429/502, do not stampede the API. */

export const THUMB_IN_FLIGHT = 4;

export function thumbTileCount(widthPx: number, laneH: number, zoom: number): number {
  if (widthPx < 16) return 1;
  if (zoom < 12) return 1;
  const cap = zoom < 36 ? 2 : 8;
  const step = Math.max(laneH * 1.2, 40);
  return Math.max(1, Math.min(cap, Math.ceil(widthPx / step)));
}

type Job = { url: string; attempt: number; resolve: (u: string) => void; reject: (e: Error) => void; signal?: AbortSignal };

const done = new Map<string, string>();
const pending = new Map<string, Promise<string>>();
const queue: Job[] = [];
let active = 0;

export function resetThumbPool() {
  done.clear();
  pending.clear();
  queue.length = 0;
  active = 0;
}

function sleep(ms: number, signal?: AbortSignal) {
  return new Promise<void>((resolve, reject) => {
    const t = window.setTimeout(() => resolve(), ms);
    signal?.addEventListener("abort", () => { window.clearTimeout(t); reject(new DOMException("aborted", "AbortError")); }, { once: true });
  });
}

function kick() {
  while (active < THUMB_IN_FLIGHT && queue.length) {
    const job = queue.shift()!;
    if (job.signal?.aborted) { job.reject(new DOMException("aborted", "AbortError")); continue; }
    active += 1;
    run(job).finally(() => { active -= 1; kick(); });
  }
}

async function run(job: Job) {
  try {
    if (job.signal?.aborted) throw new DOMException("aborted", "AbortError");
    const r = await fetch(job.url, { credentials: "same-origin", signal: job.signal });
    if (r.status === 429 || r.status === 502 || r.status === 503) {
      if (job.attempt >= 5) throw new Error(`thumb ${r.status}`);
      const wait = Math.min(4000, 400 * 2 ** job.attempt);
      await sleep(wait, job.signal);
      job.attempt += 1;
      queue.push(job);
      return;
    }
    if (!r.ok) throw new Error(`thumb ${r.status}`);
    const blob = await r.blob();
    const obj = URL.createObjectURL(blob);
    done.set(job.url, obj);
    pending.delete(job.url);
    job.resolve(obj);
  } catch (e) {
    pending.delete(job.url);
    job.reject(e instanceof Error ? e : new Error(String(e)));
  }
}

export function loadThumb(url: string, signal?: AbortSignal): Promise<string> {
  const hit = done.get(url);
  if (hit) return Promise.resolve(hit);
  const open = pending.get(url);
  if (open) return open;
  const p = new Promise<string>((resolve, reject) => {
    queue.push({ url, attempt: 0, resolve, reject, signal });
    kick();
  });
  pending.set(url, p);
  return p;
}
