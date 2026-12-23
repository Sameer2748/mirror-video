"""Smooth the slowed clips of an episode with RIFE (MIT licence), before the render.

A slowed clip is filled today by showing frames twice, which looks jerky. Here every output frame between two source
frames is made new, at the same length and the same speed: matching, groups, edits and the audio do not change.

Which clips (owner, 2026-12-23): slower than 0.8x, at most 10 s long, matched to the source. Not: a longer clip (a
place where the story did not match), a dub line without a match, B-roll, an imported clip, a black gap.

`dubstitch render` uses a file only when its key (source video, window, frames, fps) is the clip's own, so a clip changed
in the editor afterwards plays as before.
Usage: smoothslow.py --job todo.json --video V --rife rife.tar.gz     (the GPU job of dubstudio/smooth.py: each clip is
                                                                       uploaded as soon as it is made)
       smoothslow.py --work W --rife <folder with model/ and train_log/> [--list]     (this machine; W/pieces/smooth)
"""
import argparse, hashlib, json, os, subprocess, sys, tarfile, tempfile, time, urllib.request

BELOW, MAX_S, MIN_FRAMES = 0.8, 10.0, 6
CUT, FAR = 28.0, 22.0        # mean grey difference of 64x64 thumbnails: a cut / too far apart to make a frame between


def key(seg, nf, fps, src_bytes):
    """The file name of a smoothed clip: which source video (its size tells a cleaned copy from the original), which
    window, how many frames. `dubstitch.smooth_file` makes the same name."""
    return hashlib.md5(f"{src_bytes}|{seg['us_start_ms']:.3f}|{seg['us_end_ms']:.3f}|{nf}|{fps}|v1".encode()).hexdigest()[:16]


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


def unique_times(diff):
    """Source frames that really are new, and when each belongs. AI and converted footage repeats 20-30% of its
    frames; keeping the repeats would keep the stutter. Times stay within about a frame of the real ones."""
    import numpy as np
    n, keep = len(diff), [0]
    for k in range(1, n):
        near = [diff[q] for q in range(max(1, k - 3), min(n, k + 4)) if q != k]
        m = float(np.median(near)) if near else 0.0
        if k != n - 1 and m > .15 and diff[k] < .25 * m:
            continue
        keep.append(k)
    t = np.array(keep, float)
    p = np.concatenate([2 * t[0] - t[4:0:-1], t, 2 * t[-1] - t[-2:-6:-1]]) if len(t) > 5 else t
    if len(t) > 5:
        w = np.array([1, 2, 3, 4, 5, 4, 3, 2, 1], float)
        t = np.convolve(p, w / w.sum(), "same")[4:4 + len(keep)]
        t[0], t[-1] = keep[0], keep[-1]
        t = np.maximum.accumulate(t)
    return keep, t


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
    keep, T = unique_times(diff)
    th = [cv2.resize(small[k], (64, 64), interpolation=cv2.INTER_AREA) for k in keep]
    enc = subprocess.Popen(["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24", "-s", f"{w}x{h}", "-r", str(fps), "-i", "-", "-an",
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "14", "-pix_fmt", "yuv420p", "-r", str(fps), out + ".part.mp4"], stdin=subprocess.PIPE)
    made = held = 0; at = (-1, None, None); step = (t1 - t0) * sfps / nf
    for n in range(nf):
        x = min(n * step, float(T[-1])); j = int(np.searchsorted(T, x, "right")) - 1; j = min(max(j, 0), len(keep) - 1)
        if j + 1 >= len(keep):
            y = F[keep[j]]
        else:
            r = float((x - T[j]) / max(T[j + 1] - T[j], 1e-6))
            if r < .03 or r > .97:
                y = F[keep[j + (r > .5)]]
            elif float(np.abs(th[j + 1] - th[j]).mean()) > FAR:          # a cut, or a jump no frame can be made for
                y = F[keep[j + (r > .5)]]; held += 1
            else:
                if at[0] != j:
                    at = (j, rife.load(F[keep[j]]), rife.load(F[keep[j + 1]]))
                y = rife.between(at[1], at[2], r, h, w); made += 1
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
