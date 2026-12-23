"""Smooth the slowed clips of an episode with RIFE (MIT licence), before the render.

A slowed clip is filled today by showing frames twice, which looks jerky. Here every output frame between two source
frames is made new, at the same length and the same speed: matching, groups, edits and the audio do not change.

Which clips (owner, 2026-12-23): slower than 0.8x and matched to the source, also the ones over 10 s (since the same
evening; 40 s is only what fits in memory). Not: a dub line without a match, B-roll, an imported clip, a black gap.

`dubstitch render` uses a file only when its key (source video, window, frames, fps) is the clip's own, so a clip changed
in the editor afterwards plays as before.
Usage: smoothslow.py --job todo.json --video V --rife rife.tar.gz     (the GPU job of dubstudio/smooth.py: each clip is
                                                                       uploaded as soon as it is made)
       smoothslow.py --work W --rife <folder with model/ and train_log/> [--list]     (this machine; W/pieces/smooth)
"""
import argparse, hashlib, json, os, subprocess, sys, tarfile, tempfile, time, urllib.request

BELOW, MAX_S, MIN_FRAMES = 0.8, 40.0, 6
FAR = 22.0        # mean grey difference of 64x64 thumbnails: too far apart to make a frame between
# RIFE 4.25 stands still for the first and the last tenth between two frames and moves evenly in between (measured on
# optical flow, 2026-12-23: asked for 0.1 it gives 0.00, 0.3 -> 0.25, 0.5 -> 0.48, 0.9 -> 1.00). Asked with this
# correction the movement does not stop for a moment at every source frame.
STILL = 0.1


VERSION = "v2"     # part of every file name: a better way of smoothing makes new files (dubstitch.smooth_key has it too)


def key(seg, nf, fps, src_bytes, version=VERSION):
    """The file name of a smoothed clip: which source video (its size tells a cleaned copy from the original), which
    window, how many frames. `dubstitch.smooth_file` makes the same name."""
    return hashlib.md5(f"{src_bytes}|{seg['us_start_ms']:.3f}|{seg['us_end_ms']:.3f}|{nf}|{fps}|{version}".encode()).hexdigest()[:16]


def frames_of(seg, fps):
    return max(round(seg["it_end_ms"] * fps / 1000) - round((seg.get("it_start_ms") or 0) * fps / 1000), 1)


def choose(segments, rows, fps, below=BELOW, max_s=MAX_S):
    """-> [(index, speed, seconds, why not or None)] for every clip slower than `below`."""
    out = []
    for i, s in enumerate(segments):
        a, b = s.get("it_start_ms") or 0, s["it_end_ms"]
        dur = (b - a) / 1000
        if dur <= 0 or s.get("black"):
            continue
        speed = (s["us_end_ms"] - s["us_start_ms"]) / 1000 / dur
        if speed >= below:
            continue
        mine = [r for r in rows or [] if min(r["dub_end"], b) - max(r["dub_start"], a) > 100]
        why = None
        if s.get("video"):
            why = "imported clip"
        elif s.get("broll") or "b-roll" in str(s.get("note") or "").lower():
            why = "B-roll, not a matched clip"
        elif dur > max_s:
            why = f"longer than {max_s:g} s"
        elif any(r.get("src") is None for r in mine):
            why = "a dub line here has no match"
        elif (s["us_end_ms"] - s["us_start_ms"]) / 1000 * fps < MIN_FRAMES:
            why = "too few source frames"
        out.append((i, round(speed, 3), round(dur, 2), why))
    return out


def level(diff, k, r=6):
    """How much a new picture differs from the one before it around frame k: a high percentile, because footage that
    holds every picture for 2-3 frames has mostly zeros here. A cut next to it does not count."""
    import numpy as np
    near = [diff[q] for q in range(max(1, k - r), min(len(diff), k + r + 1)) if q != k]
    near = [d for d in near if d < 20] or near
    return float(np.percentile(near, 80)) if near else 0.0


def unique_frames(small, diff):
    """Source frames that show a new picture. AI and converted footage repeats 20-30% of its frames, some of it holds
    every picture for 2-3 frames (8-12 real pictures a second); keeping the repeats would keep the stutter. A slow real
    movement adds up against the last picture kept, so it is not taken for a repeat."""
    import numpy as np
    keep = [0]
    for k in range(1, len(diff)):
        m = level(diff, k)
        if m > .06 and diff[k] < .25 * m and float(np.abs(small[k] - small[keep[-1]]).mean()) < .35 * m:
            continue
        keep.append(k)
    return keep


def shots(keep, jump):
    """[(first, last)] positions in `keep`, split at the cuts inside the clip. jump[q]: thumbnail difference of picture q
    to the one before it. A fast camera move differs as much as a cut, but so do its neighbours."""
    out, a = [], 0
    for q in range(1, len(keep)):
        near = sorted(jump[w] for w in range(max(1, q - 3), min(len(keep), q + 4)) if w != q)
        if jump[q] > FAR and jump[q] > 2.5 * (near[len(near) // 2] if near else 0):
            out.append((a, q - 1)); a = q
    return out + [(a, len(keep) - 1)]


def even_times(keep, parts, n, step):
    """When each picture is shown (in source frames). Inside a shot the pictures are spread evenly, within about a frame
    of their real time, and the last one is reached just as the shot ends: it does not freeze there."""
    import numpy as np
    T = np.array(keep, float)
    for a, b in parts:
        t = T[a:b + 1].copy(); end = (keep[b + 1] if b + 1 < len(keep) else n) - step
        if len(t) > 5:
            w = np.array([1, 2, 3, 4, 5, 4, 3, 2, 1], float)
            p = np.concatenate([2 * t[0] - t[4:0:-1], t, 2 * t[-1] - t[-2:-6:-1]])
            q = np.convolve(p, w / w.sum(), "same")[4:4 + len(t)]
            t = np.clip(q, t - 1.5, t + 1.5); t[0] = keep[a]
        if len(t) > 1 and end > t[0]:
            t = t[0] + (t - t[0]) * (end - t[0]) / max(t[-1] - t[0], 1e-6)
        T[a:b + 1] = np.maximum.accumulate(t)
    return T


class Rife:
    def __init__(self, folder):
        os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
        sys.path.insert(0, os.path.abspath(folder))
        import torch
        self.t = torch
        self.dev = torch.device("cuda" if torch.cuda.is_available() else "mps" if torch.backends.mps.is_available() else "cpu")
        import model.warplayer as warp
        from train_log.RIFE_HDv3 import Model
        for m in list(sys.modules.values()):                    # its files fix the device at import: cuda or cpu only
            if getattr(m, "__name__", "").startswith(("model", "train_log")) and hasattr(m, "device"):
                m.device = self.dev
        warp.device = self.dev
        self.m = Model(); self.m.load_model(os.path.join(folder, "train_log"), -1); self.m.eval(); self.m.flownet.to(self.dev)

    def load(self, f):
        h, w = f.shape[:2]
        x = self.t.from_numpy(f[:, :, ::-1].copy()).permute(2, 0, 1)[None].float().to(self.dev) / 255
        return self.t.nn.functional.pad(x, (0, -w % 128, 0, -h % 128))

    def between(self, a, b, r, h, w):
        with self.t.no_grad():
            o = self.m.inference(a, b, r, 1.0)
        return (o[0, :, :h, :w].clamp(0, 1) * 255).round().byte().permute(1, 2, 0).cpu().numpy()[:, :, ::-1]


def smooth_clip(rife, src, t0, t1, nf, fps, out):
    """nf frames at `fps` that play the source window t0-t1 evenly. -> counts"""
    import numpy as np, cv2
    pr = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height,r_frame_rate",
                         "-of", "csv=p=0", src], capture_output=True, text=True).stdout.strip().split(",")
    w, h = int(pr[0]), int(pr[1]); a, b = pr[2].split("/"); sfps = float(a) / float(b or 1)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{t0:.3f}", "-to", f"{t1:.3f}", "-i", src, "-an", "-f", "rawvideo",
                          "-pix_fmt", "bgr24", "-"], capture_output=True).stdout
    F = np.frombuffer(raw, np.uint8); F = F[:len(F) // (w * h * 3) * (w * h * 3)].reshape(-1, h, w, 3)
    if len(F) < MIN_FRAMES:
        raise RuntimeError(f"only {len(F)} source frames")
    small = [cv2.GaussianBlur(cv2.cvtColor(cv2.resize(f, (270, 270), interpolation=cv2.INTER_AREA), cv2.COLOR_BGR2GRAY), (3, 3), 0).astype(np.float32) for f in F]
    diff = [0.0] + [float(np.abs(small[k] - small[k - 1]).mean()) for k in range(1, len(F))]
    keep = unique_frames(small, diff); step = (t1 - t0) * sfps / nf
    th = [cv2.resize(small[k], (64, 64), interpolation=cv2.INTER_AREA) for k in keep]
    jump = [0.0] + [float(np.abs(th[q] - th[q - 1]).mean()) for q in range(1, len(keep))]
    parts = shots(keep, jump); T = even_times(keep, parts, len(F), step); last = {b for _a, b in parts}
    enc = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-an",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(fps), out + ".part.mp4"], stdin=subprocess.PIPE)
    made = held = 0; at = (-1, None, None)
    for n in range(nf):
        x = n * step; j = int(np.searchsorted(T, x, "right")) - 1; j = min(max(j, 0), len(keep) - 1)
        if j in last:                                                    # the shot's last picture, until the cut
            y = F[keep[j]]
        else:
            r = float((x - T[j]) / max(T[j + 1] - T[j], 1e-6))
            if r < .03 or r > .97:
                y = F[keep[j + (r > .5)]]
            elif jump[j + 1] > FAR:                                       # a jump no frame can be made for
                y = F[keep[j + (r > .5)]]; held += 1
            else:
                if at[0] != j:
                    at = (j, rife.load(F[keep[j]]), rife.load(F[keep[j + 1]]))
                y = rife.between(at[1], at[2], STILL + (1 - 2 * STILL) * r, h, w); made += 1
        enc.stdin.write(np.ascontiguousarray(y).tobytes())
    enc.stdin.close()
    if enc.wait():
        raise RuntimeError("the encoder failed")
    os.replace(out + ".part.mp4", out)
    return dict(source_frames=len(F), repeats=len(F) - len(keep), frames=nf, made=made, held=held)


def upload(url, path, tries=4):
    for n in range(tries):
        try:
            with open(path, "rb") as f:
                urllib.request.urlopen(urllib.request.Request(url, data=f.read(), method="PUT",
                                                              headers={"Content-Type": "video/mp4"}), timeout=300).read()
            return
        except Exception:
            if n == tries - 1:
                raise
            time.sleep(2 * 2 ** n)


def run_job(path, video, rife_tar):
    clips = json.load(open(path, encoding="utf-8"))["clips"]; d = tempfile.mkdtemp(); ok = 0; t = time.time()
    with tarfile.open(rife_tar) as z:
        z.extractall(os.path.join(d, "rife"))
    rife = Rife(os.path.join(d, "rife")); print("device", rife.dev, flush=True)
    for c in clips:
        t1 = time.time(); out = os.path.join(d, c["key"] + ".mp4")
        try:
            r = smooth_clip(rife, video, c["t0"], c["t1"], c["nf"], c["fps"], out); upload(c["put"], out); ok += 1
            print(f"clip {c['key']} smoothed", r, f"{time.time() - t1:.1f} s", flush=True)
        except Exception as ex:                                  # the render plays this clip as before
            print(f"clip {c['key']} not smoothed: {str(ex)[:300]}", flush=True)
            try:                                                 # a few bytes instead of a clip: a render does not wait for it
                open(out, "wb").write(b"failed"); upload(c["put"], out)
            except Exception:
                pass
        if os.path.exists(out):
            os.remove(out)
    print(f"{ok}/{len(clips)} clips smoothed in {time.time() - t:.0f} s", flush=True)
    return 0 if ok or not clips else 1


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--work"); p.add_argument("--job"); p.add_argument("--video"); p.add_argument("--rife", default=""); p.add_argument("--below", type=float, default=BELOW)
    p.add_argument("--max-clip", type=float, default=MAX_S); p.add_argument("--list", action="store_true", help="only say which clips")
    a = p.parse_args(); W = a.work
    if a.job:
        sys.exit(run_job(a.job, a.video, a.rife))
    cfg = json.load(open(os.path.join(W, "config.json"), encoding="utf-8")); fps = int(cfg.get("out_fps") or 25)
    segs = json.load(open(os.path.join(W, "manifest_groups.json"), encoding="utf-8"))["segments"]
    rp = os.path.join(W, "rows.json"); rows = json.load(open(rp, encoding="utf-8")) if os.path.isfile(rp) else []
    rows = rows if isinstance(rows, list) else rows.get("rows") or []
    todo = choose(segs, rows, fps, a.below, a.max_clip)
    for i, sp, d, why in todo:
        print(f"clip {i}: {sp:.2f}x, {d:.2f} s -> {'left as it is: ' + why if why else 'smooth'}", flush=True)
    if a.list:
        return
    D = os.path.join(W, "pieces", "smooth"); size = os.path.getsize(cfg["src_video"]); os.makedirs(D, exist_ok=True); t = time.time(); rife = None; done = []
    for i, sp, d, why in todo:
        if why:
            continue
        s = segs[i]; nf = frames_of(s, fps); name = key(s, nf, fps, size) + ".mp4"; out = os.path.join(D, name); t1 = time.time()
        rec = dict(clip=i, speed=sp, seconds=d, file=name)
        if not os.path.isfile(out):
            try:
                rife = rife or Rife(a.rife)
                rec.update(smooth_clip(rife, cfg["src_video"], s["us_start_ms"] / 1000, s["us_end_ms"] / 1000, nf, fps, out), took=round(time.time() - t1, 1))
            except Exception as ex:                              # the render plays this clip as before
                print(f"clip {i} not smoothed: {str(ex)[:200]}", flush=True); continue
        done.append(rec); print(f"clip {i} smoothed", {k: v for k, v in rec.items() if k not in ('clip', 'file')}, flush=True)
    json.dump(dict(below=a.below, max_clip=a.max_clip, fps=fps, clips=done, skipped=[dict(clip=i, speed=sp, seconds=d, why=w) for i, sp, d, w in todo if w]),
              open(os.path.join(D, "smooth.json"), "w"), indent=1)
    print(f"{len(done)} clips smoothed in {time.time() - t:.0f} s", flush=True)


if __name__ == "__main__":
    main()
