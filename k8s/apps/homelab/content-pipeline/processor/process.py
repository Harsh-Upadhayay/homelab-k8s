#!/usr/bin/env python3
"""Gameplay clip cutter (the game is the GAME setting; GTA 6 today). Runs as a CronJob every 10 minutes; every step is idempotent,
so a run that dies halfway is simply finished by the next one.

Directory contract under /recordings (shared with the recorder and the agent):

  incoming/<name>.flv          nginx-rtmp writes the live broadcast here
  raw/<session>.mp4            finished session, remuxed (no re-encode)
  proxy/<session>/part-NN.mp4  720p30 parts of <= PART_MINUTES for the Gemini website
  proxy/<session>/parts.json   start offset (seconds) of each part
  moments/<session>/part-NN.json   written by the agent from Gemini's answer
  ready/<kind>/<id>.mp4 + .json    finished videos + title/description for posting
                               (the agent deletes each once it is on every platform)
  pool/<session>-NN.mp4 + .json  that session's best moments, kept only until the
                               weekly best-of is built, so raw sessions can go
  state/cut-<session>.done     marker: this session's moments have been cut
  state/week-<YYYY-Www>.done   marker: that week's long-form best-of is built

Moment JSON (the agent asks Gemini for exactly this):
  {"category": "story" | "freeroam" | "mixed",
   "moments": [{"start": "MM:SS" or "H:MM:SS", "end": "...",
                "type": "chase|crash|stunt|funny|firefight|mission|cutscene|other",
                "mode": "story" | "freeroam",
                "score": 1-10, "title": "...",
                "spoiler": false, "graphic_open": false}]}

Storage rule: nothing is kept longer than it is needed. A raw session is deleted
as soon as it has been cut, proxies with it, and the weekly pool once used.

Policy rules baked in (see README): spoiler moments never become shorts or titles;
moments flagged graphic_open never open a video (YouTube pays no ads on graphic
violence in the first 7 seconds); story episodes keep cutscenes inside gameplay,
never cutscene-only compilations (Rockstar removes those).
"""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(os.environ.get("ROOT", "/recordings"))
PART_MINUTES = int(os.environ.get("PART_MINUTES", "55"))  # Gemini app: 1 h per prompt
IDLE_SECONDS = int(os.environ.get("IDLE_SECONDS", "300"))  # flv untouched this long = done
POOL_MIN_SCORE = int(os.environ.get("POOL_MIN_SCORE", "6"))
SHORT_MIN_SCORE = int(os.environ.get("SHORT_MIN_SCORE", "7"))
FREEROAM_MIN_SCORE = int(os.environ.get("FREEROAM_MIN_SCORE", "6"))
STORY_MIN_SCORE = int(os.environ.get("STORY_MIN_SCORE", "3"))
LONGFORM_MINUTES = int(os.environ.get("LONGFORM_MINUTES", "15"))
GAME = os.environ.get("GAME", "GTA 6")
PAD = 1.5  # seconds of lead-in/out around each moment

D = {k: ROOT / k for k in ("incoming", "raw", "proxy", "moments", "ready", "pool", "state", "work")}


def log(msg: str) -> None:
    print(f"[cutter] {time.strftime('%Y-%m-%d %H:%M:%S')} {msg}", flush=True)


def run(cmd: list[str]) -> None:
    log("$ " + " ".join(cmd[:6]) + (" ..." if len(cmd) > 6 else ""))
    subprocess.run(cmd, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def duration(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], check=True, capture_output=True, text=True)
    return float(out.stdout.strip())


def ts(value) -> float:
    """'MM:SS', 'H:MM:SS' or a number -> seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    parts = [float(p) for p in str(value).strip().split(":")]
    secs = 0.0
    for p in parts:
        secs = secs * 60 + p
    return secs


def write_json(path: Path, data) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(path)


# ── 1. finished broadcasts -> raw MP4 ────────────────────────────────────────────
def remux_finished() -> None:
    for flv in sorted(D["incoming"].glob("*.flv")):
        if time.time() - flv.stat().st_mtime < IDLE_SECONDS:
            continue  # still being written by an active broadcast
        session = re.sub(r"[^A-Za-z0-9_-]", "", flv.stem.split("-", 1)[-1]) or flv.stem
        out = D["raw"] / f"{session}.mp4"
        if not out.exists():
            tmp = D["work"] / f"{session}.mp4"
            # Stream copy: the PS5 already sent H.264/AAC, so this is a container
            # change only — seconds, lossless.
            run(["ffmpeg", "-y", "-i", str(flv), "-c", "copy", "-movflags", "+faststart", str(tmp)])
            shutil.move(tmp, out)
        if duration(out) < 60:
            log(f"{session}: under a minute, discarding (accidental broadcast)")
            out.unlink()
        flv.unlink()


# ── 2. raw -> proxy parts small enough for the Gemini website ────────────────────
def make_proxies() -> None:
    for raw in sorted(D["raw"].glob("*.mp4")):
        s = raw.stem
        pdir = D["proxy"] / s
        if (pdir / "parts.json").exists() or (D["state"] / f"cut-{s}.done").exists():
            continue
        pdir.mkdir(parents=True, exist_ok=True)
        total, seg, offsets = duration(raw), PART_MINUTES * 60, []
        for i, start in enumerate(range(0, int(total) + 1, seg)):
            part = pdir / f"part-{i:02d}.mp4"
            # 720p30 at ~1.5 Mbit/s keeps a 55-minute part near 700 MB, well under
            # the Gemini app's 2 GB file limit, and is plenty for spotting moments.
            run(["ffmpeg", "-y", "-ss", str(start), "-i", str(raw), "-t", str(seg),
                 "-vf", "scale=-2:720,fps=30", "-c:v", "libx264", "-preset", "veryfast",
                 "-b:v", "1500k", "-c:a", "aac", "-b:a", "96k", str(part)])
            offsets.append({"part": part.name, "offset": start})
        write_json(pdir / "parts.json", {"session": s, "parts": offsets})
        (D["moments"] / s).mkdir(parents=True, exist_ok=True)
        log(f"{s}: {len(offsets)} proxy part(s) ready for analysis")


# ── 3. moments -> finished videos ────────────────────────────────────────────────
def load_moments(s: str) -> list[dict] | None:
    pj = D["proxy"] / s / "parts.json"
    if not pj.exists():
        return None
    parts = json.loads(pj.read_text())["parts"]
    out = []
    for p in parts:
        mj = D["moments"] / s / p["part"].replace(".mp4", ".json")
        if not mj.exists():
            return None  # agent hasn't finished this session yet
        data = json.loads(mj.read_text())
        for m in data.get("moments", []):
            try:
                start, end = ts(m["start"]) + p["offset"], ts(m["end"]) + p["offset"]
            except (KeyError, ValueError):
                continue
            if end - start < 3:
                continue
            m = dict(m, start=max(0.0, start - PAD), end=end + PAD, session=s,
                     score=int(m.get("score", 0)),
                     mode=m.get("mode") or data.get("category", "freeroam"))
            out.append(m)
    return sorted(out, key=lambda m: m["start"])


def cut(src: Path, start: float, end: float, dst: Path, vertical: bool = False) -> None:
    """Re-encode one segment to a uniform 1080p30 H.264 so segments concat cleanly."""
    vf = ("crop=ih*9/16:ih,scale=1080:1920" if vertical else "scale=-2:1080") + ",fps=30"
    run(["ffmpeg", "-y", "-ss", f"{start:.2f}", "-i", str(src), "-t", f"{end - start:.2f}",
         "-vf", vf, "-c:v", "libx264", "-preset", "medium", "-crf", "20",
         "-c:a", "aac", "-b:a", "160k", "-ar", "48000", str(dst)])


def compile_video(moments: list[dict], dst: Path) -> bool:
    """Cut each moment and concatenate. A graphic opener is moved later."""
    if not moments:
        return False
    if moments[0].get("graphic_open"):
        safe = [m for m in moments if not m.get("graphic_open")]
        if not safe:
            return False
        moments = [safe[0]] + [m for m in moments if m is not safe[0]]
    work = D["work"] / dst.stem
    work.mkdir(parents=True, exist_ok=True)
    listing = []
    for i, m in enumerate(moments):
        seg = work / f"{i:03d}.mp4"
        cut(D["raw"] / f"{m['session']}.mp4", m["start"], m["end"], seg)
        listing.append(f"file '{seg}'")
    (work / "list.txt").write_text("\n".join(listing))
    tmp = work / "out.mp4"
    run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(work / "list.txt"),
         "-c", "copy", "-movflags", "+faststart", str(tmp)])
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(tmp, dst)
    shutil.rmtree(work, ignore_errors=True)
    return True


def sidecar(dst: Path, kind: str, title: str, moments: list[dict]) -> None:
    write_json(dst.with_suffix(".json"), {
        "kind": kind, "title": title[:95],
        "types": sorted({m.get("type", "other") for m in moments}),
        "moment_titles": [m.get("title", "") for m in moments if not m.get("spoiler")][:10],
        "created": dt.datetime.now().isoformat(timespec="seconds"),
    })


def cut_session(s: str, moments: list[dict]) -> None:
    raw = D["raw"] / f"{s}.mp4"
    # Shorts: one strong, spoiler-free, non-graphic-opening moment each, 15–59 s.
    for i, m in enumerate(x for x in moments if x["score"] >= SHORT_MIN_SCORE
                          and not x.get("spoiler") and not x.get("graphic_open")):
        end = min(m["end"], m["start"] + 59)
        if end - m["start"] < 15:
            end = m["start"] + 15
        dst = D["ready"] / "shorts" / f"{s}-{i:02d}.mp4"
        if not dst.exists():
            dst.parent.mkdir(parents=True, exist_ok=True)
            cut(raw, m["start"], end, dst, vertical=True)
            sidecar(dst, "short", m.get("title", f"{GAME} moment"), [m])
    # Story episode: the session's story gameplay in order, cutscenes included in
    # context. The ending/spoiler moments are dropped entirely (Rockstar policy).
    story = [m for m in moments if m["mode"] == "story" and m["score"] >= STORY_MIN_SCORE
             and not m.get("spoiler")]
    if sum(m["end"] - m["start"] for m in story) >= 180:
        dst = D["ready"] / "story" / f"{s}.mp4"
        if not dst.exists() and compile_video(story, dst):
            sidecar(dst, "story", f"{GAME} story playthrough, session {s[:8]}", story)
    # Free-roam compilation: the session's best free-roam moments.
    fr = [m for m in moments if m["mode"] == "freeroam" and m["score"] >= FREEROAM_MIN_SCORE]
    if sum(m["end"] - m["start"] for m in fr) >= 120:
        dst = D["ready"] / "freeroam" / f"{s}.mp4"
        if not dst.exists() and compile_video(fr, dst):
            top = max(fr, key=lambda m: m["score"])
            sidecar(dst, "freeroam", f"{GAME} free roam: {top.get('title', 'best moments')}", fr)


def save_pool(s: str, moments: list[dict]) -> None:
    """Keep this session's best moments as finished 1080p clips for the weekly
    best-of, so the multi-GB raw session can be deleted right away."""
    best = [m for m in moments if m["score"] >= POOL_MIN_SCORE and not m.get("spoiler")]
    for i, m in enumerate(sorted(best, key=lambda m: -m["score"])[:12]):
        dst = D["pool"] / f"{s}-{i:02d}.mp4"
        if not dst.exists():
            cut(D["raw"] / f"{s}.mp4", m["start"], m["end"], dst)
            write_json(dst.with_suffix(".json"), m)


def cut_ready_sessions() -> None:
    for pj in sorted(D["proxy"].glob("*/parts.json")):
        s = pj.parent.name
        if (D["state"] / f"cut-{s}.done").exists():
            continue
        moments = load_moments(s)
        if moments is None:
            continue
        cut_session(s, moments)
        save_pool(s, moments)
        (D["state"] / f"cut-{s}.done").touch()
        # Everything derived from this session now exists; drop the heavy inputs.
        shutil.rmtree(pj.parent, ignore_errors=True)
        (D["raw"] / f"{s}.mp4").unlink(missing_ok=True)
        log(f"{s}: cut {len(moments)} moments, raw session deleted")


# ── 4. weekly long-form best-of, from the pool ───────────────────────────────────
def weekly_longform() -> None:
    last_week = (dt.date.today() - dt.timedelta(days=7)).isocalendar()
    tag = f"{last_week[0]}-W{last_week[1]:02d}"
    marker = D["state"] / f"week-{tag}.done"
    # Wait until Wednesday so late-week sessions have had two nights to be analysed;
    # marking the week done earlier would silently drop them from the best-of.
    if marker.exists() or dt.date.today().weekday() < 2:
        return
    clips = []
    for meta in D["pool"].glob("*.json"):
        clip = meta.with_suffix(".mp4")
        week = dt.date.fromtimestamp(meta.stat().st_mtime).isocalendar()[:2]
        if clip.exists() and week == last_week[:2]:
            clips.append((json.loads(meta.read_text()), clip, meta))
    picked, total = [], 0.0
    for m, clip, meta in sorted(clips, key=lambda c: -c[0]["score"]):
        if total >= LONGFORM_MINUTES * 60:
            break
        picked.append((m, clip, meta))
        total += m["end"] - m["start"]
    if total >= 300:  # under 5 minutes isn't worth a long video
        picked.sort(key=lambda c: (c[0]["session"], c[0]["start"]))
        if picked[0][0].get("graphic_open"):
            safe = next((c for c in picked if not c[0].get("graphic_open")), None)
            if safe:
                picked.remove(safe)
                picked.insert(0, safe)
        work = D["work"] / f"week-{tag}"
        work.mkdir(parents=True, exist_ok=True)
        # Pool clips were all encoded by cut() with identical settings, so they
        # concatenate with a stream copy, no re-encode.
        (work / "list.txt").write_text("\n".join(f"file '{c[1]}'" for c in picked))
        dst = D["ready"] / "longform" / f"{tag}.mp4"
        dst.parent.mkdir(parents=True, exist_ok=True)
        run(["ffmpeg", "-y", "-f", "concat", "-safe", "0", "-i", str(work / "list.txt"),
             "-c", "copy", "-movflags", "+faststart", str(work / "out.mp4")])
        shutil.move(work / "out.mp4", dst)
        shutil.rmtree(work, ignore_errors=True)
        sidecar(dst, "longform", f"{GAME} best moments of the week ({tag})", [c[0] for c in picked])
    for _, clip, meta in clips:  # that week's pool has done its job
        clip.unlink(missing_ok=True)
        meta.unlink(missing_ok=True)
    marker.touch()


# ── 5. safety net ────────────────────────────────────────────────────────────────
def prune() -> None:
    """Pool clips that somehow missed their week, and moment files of sessions long
    cut, are cleared after a month so nothing accumulates silently."""
    cutoff = time.time() - 30 * 86400
    for p in list(D["pool"].glob("*")) + list(D["moments"].glob("*/*.json")):
        if p.stat().st_mtime < cutoff:
            p.unlink(missing_ok=True)


def main() -> int:
    for p in D.values():
        p.mkdir(parents=True, exist_ok=True)
    for step in (remux_finished, make_proxies, cut_ready_sessions, weekly_longform, prune):
        try:
            step()
        except subprocess.CalledProcessError as e:
            log(f"{step.__name__} failed: {e.stderr.decode('utf-8', 'replace')[-500:] if e.stderr else e}")
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
