#!/usr/bin/env python3
"""Yoto card maker: upload audiobooks or audio files, edit the track list, icons and cover, print a card label,
and upload the result as a Yoto Make Your Own (MYO) playlist.

Making and editing cards needs no login. Uploading to Yoto needs an OIDC login and a connected Yoto account.
Stdlib + ffmpeg only. All settings come from environment variables, see README.md.
"""
import base64
import datetime
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ENV = os.environ.get
DATA = Path(ENV("DATA", "/data")).resolve()
PROJECTS = DATA / "projects"
BASE_URL = ENV("BASE_URL", "http://127.0.0.1:8077").rstrip("/")
OIDC_ISSUER = ENV("OIDC_ISSUER", "").rstrip("/")
OIDC_CLIENT_ID = ENV("OIDC_CLIENT_ID", "")
OIDC_CLIENT_SECRET = ENV("OIDC_CLIENT_SECRET", "")
YOTO_CLIENT_ID = ENV("YOTO_CLIENT_ID", "")
YOTO_AUTH = ENV("YOTO_AUTH", "https://login.yotoplay.com")
YOTO_API = ENV("YOTO_API", "https://api.yotoplay.com")
YOTO_SCOPES = ("user:content:view user:content:manage user:icons:manage family:devices:view family:device-status:view "
               "offline_access")
KEEP_DAYS = int(ENV("KEEP_DAYS", "30"))           # untouched projects are deleted after this
MAX_UPLOAD = int(ENV("MAX_UPLOAD_MB", "2000")) * 1_000_000
LIBRARY = Path(ENV("LIBRARY")).resolve() if ENV("LIBRARY") else None  # optional read-only audiobook folder
LABELS_URL = ENV("LABELS_URL", "").rstrip("/")  # optional label printer page
HOME_URL = ENV("HOME_URL", "")  # optional link back to a dashboard, shown in the top bar

AUDIO_EXT = {".m4b", ".m4a", ".mp3", ".aac"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".gif"}
# MYO limits, support.yotoplay.com article 11564: 100 tracks, 60 min / 100 MB per track, 5 h / 500 MB per card
MAX_TRACK_S = 60 * 60
MAX_TRACK_BYTES = 95_000_000  # a little under 100 MB for container overhead
MAX_TRACKS = 100
MAX_CARD_S = 5 * 3600
MAX_CARD_BYTES = 500_000_000
SESSION_DAYS = 7
# Yoto card = ID-1 / CR80 size, 54 x 85.6 mm, corner radius ~3.2 mm. Designs are drawn at 300 dpi.
CARD_MM = (54, 85.6)
CARD_PX = (638, 1011)

# ---------------------------------------------------------------- audio + images


def natural(p):
    """Sort key so "Track 2" comes before "Track 10"."""
    return [int(x) if x.isdigit() else x.lower() for x in re.split(r"(\d+)", str(p))]


def lib_path(rel):
    """A path inside LIBRARY, or None for anything outside it (.., absolute paths, symlinks out)."""
    if not LIBRARY:
        return None
    p = (LIBRARY / (rel or "")).resolve()
    return p if p.exists() and (p == LIBRARY or LIBRARY in p.parents) else None


def lib_audio(p):
    """Audio files in a library folder and its subfolders (CD1/CD2...), in natural order; or the file itself."""
    if p.is_file():
        return [p] if p.suffix.lower() in AUDIO_EXT else []
    return sorted((f for f in p.rglob("*") if f.suffix.lower() in AUDIO_EXT and f.is_file()),
                  key=lambda f: natural(f.relative_to(p)))


def lib_index():
    """Every audio file in LIBRARY and every folder holding some, for the search box: [[path, files in it, or null]]."""
    counts, files = {}, []
    for root, dirs, names in os.walk(LIBRARY):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        rel = Path(root).relative_to(LIBRARY)
        for n in names:
            if not n.startswith(".") and Path(n).suffix.lower() in AUDIO_EXT:
                files.append([str(rel / n), None])
                for a in (rel, *rel.parents):
                    counts[a] = counts.get(a, 0) + 1
    return [[str(d), n] for d, n in sorted(counts.items(), key=lambda x: natural(x[0])) if str(d) != "."] + sorted(files, key=lambda x: natural(x[0]))


def plan_tracks(chapters, total, bitrate=0, title="Part", max_len=MAX_TRACK_S, max_bytes=MAX_TRACK_BYTES):
    """chapters: [(title, start, end)] seconds; bitrate in bit/s. Cut chapters too long or too big into equal parts."""
    if not chapters:
        chapters = [(title, 0.0, total)]
    tracks = []
    for ctitle, start, end in chapters:
        dur = end - start
        n = max(1, -(-int(dur) // max_len), -(-int(dur * bitrate / 8) // max_bytes))  # ceil
        step = dur / n
        for i in range(n):
            t = ctitle if n == 1 else f"{ctitle}, part {i + 1} of {n}"
            tracks.append((t, start + i * step, start + (i + 1) * step))
    return tracks


def probe(path):
    """Returns (title, duration s, chapters, bitrate bit/s), or None if ffprobe can't read the file."""
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_chapters",
                        "-show_format", "-show_streams", str(path)], capture_output=True, text=True)
    if r.returncode:
        return None
    d = json.loads(r.stdout)
    f = d["format"]
    if not any(s.get("codec_type") == "audio" for s in d.get("streams", [])) or "duration" not in f:
        return None
    chapters = [(c.get("tags", {}).get("title") or f"Chapter {i + 1}", float(c["start_time"]), float(c["end_time"]))
                for i, c in enumerate(d.get("chapters", []))]
    tags = {k.lower(): v for k, v in f.get("tags", {}).items()}
    return tags.get("title") or path.stem, float(f["duration"]), chapters, int(f.get("bit_rate") or 0)


def ffmpeg(*args):
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *map(str, args)], capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError("ffmpeg: " + r.stderr.strip()[-300:])


def pixel_icon(image, dest):
    """Any image -> 16x16, 16-colour PNG (square centre crop)."""
    ffmpeg("-i", image, "-frames:v", 1, "-vf",
           "crop='min(iw,ih)':'min(iw,ih)',scale=16:16:flags=area,split[a][b];"
           "[a]palettegen=max_colors=16[p];[b][p]paletteuse=dither=none", dest)


def export_track(p, t, dest):
    """Cut one track out of its source file without re-encoding."""
    ext = ".mp3" if Path(t["src"]).suffix.lower() == ".mp3" else ".m4a"
    out = dest.with_suffix(ext)
    ffmpeg("-ss", f"{t['start']:.3f}", "-to", f"{t['end']:.3f}", "-i", p.dir / "sources" / t["src"],
           "-map", "0:a", "-c", "copy", "-map_chapters", "-1", "-map_metadata", "-1", out)
    return out


def safe_name(name, keep_ext=True):
    p = Path(name or "file")
    stem = "".join(c for c in p.stem if c.isalnum() or c in " -_(),.").strip()[:80] or "file"
    return stem + (p.suffix.lower() if keep_ext else "")


def parse_time(s):
    """'1:02:03', '62:03' or '3723' -> seconds."""
    sec = 0.0
    for part in s.strip().split(":"):
        sec = sec * 60 + float(part)
    return sec


def tracks_n(n):
    return f"{n} track" + ("" if n == 1 else "s")


def size(b):
    return f"{b / 1e9:.1f} GB" if b >= 1e9 else f"{b / 1e6:.0f} MB"


def ago(iso):
    """'5 min ago' for an ISO time from Yoto, or '' if it can't be read."""
    try:
        s = time.time() - datetime.datetime.fromisoformat(iso.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return ""
    return ("just now" if s < 60 else f"{s // 60:.0f} min ago" if s < 3600 else f"{s // 3600:.0f} h ago" if s < 86400
            else f"{s // 86400:.0f} days ago")


def meter(frac, label, warn=True):
    """A fill bar for how much of a limit is used; warn colour from 90 % (warn=False for a battery: full is good)."""
    return (f"<span class='fill{' hot' if warn and frac >= .9 else ''}' title='{html.escape(label)}' role=img aria-label='{html.escape(label)}'>"
            f"<i style=width:{min(frac, 1) * 100:.1f}%></i></span>")


def fmt(sec):
    sec = int(sec)
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"

# ---------------------------------------------------------------- projects


class Project:
    """One card: DATA/projects/<id>/ with project.json, sources/, icons/, cover.jpg, icon.png (made from the cover)."""
    lock = threading.RLock()

    def __init__(self, pid):
        if not re.fullmatch(r"[0-9a-f]{12}", pid or ""):
            raise KeyError(pid)
        self.id, self.dir = pid, PROJECTS / pid
        if not (self.dir / "project.json").exists():
            raise KeyError(pid)
        self.data = json.loads((self.dir / "project.json").read_text())

    @classmethod
    def create(cls, title):
        pid = secrets.token_hex(6)
        d = PROJECTS / pid
        (d / "sources").mkdir(parents=True)
        (d / "icons").mkdir()
        (d / "project.json").write_text(json.dumps({"title": title or "New card", "tracks": [], "sources": {},
                                                     "card_id": None}))
        return cls(pid)

    @classmethod
    def all(cls):
        out = []
        for d in sorted(PROJECTS.glob("*/project.json"), key=lambda f: -f.stat().st_mtime) if PROJECTS.exists() else []:
            try:
                out.append(cls(d.parent.name))
            except (KeyError, ValueError):
                pass
        return out

    @classmethod
    def cleanup(cls):
        for p in cls.all():
            if time.time() - (p.dir / "project.json").stat().st_mtime > KEEP_DAYS * 86400:
                shutil.rmtree(p.dir, ignore_errors=True)

    def save(self):
        tmp = self.dir / "project.json.tmp"
        tmp.write_text(json.dumps(self.data, indent=1))
        tmp.replace(self.dir / "project.json")

    @property
    def tracks(self):
        return self.data["tracks"]

    def has_cover(self):
        return (self.dir / "cover.jpg").exists()

    def has_design(self):
        return (self.dir / "design.png").exists()

    def thumb(self):
        """Best picture for this card: the designed cover, else the plain cover, else None."""
        return "design.png" if self.has_design() else "cover.jpg" if self.has_cover() else None

    def set_cover(self, image):
        ffmpeg("-i", image, "-frames:v", 1, "-vf", "scale='min(1200,iw)':-2", self.dir / "cover.jpg")
        pixel_icon(self.dir / "cover.jpg", self.dir / "icon.png")

    def add_source(self, name, path):
        """Probe an uploaded file and append its tracks. Returns an error string or None."""
        info = probe(path)
        if not info:
            path.unlink(missing_ok=True)
            return f"{name}: not an audio file ffmpeg can read"
        title, total, chapters, bitrate = info
        with self.lock:
            self.data.pop("undo", None)
            self.data["sources"][name] = {"duration": total, "bitrate": bitrate}
            for t, s, e in plan_tracks(chapters, total, bitrate, title=title):
                self.tracks.append({"title": t, "src": name, "start": s, "end": e, "icon": None})
            if len(self.data["sources"]) == 1 and self.data["title"] == "New card":
                self.data["title"] = title
            self.save()
        if not self.has_cover():
            art = self.dir / "embedded.jpg"
            try:
                ffmpeg("-i", path, "-an", "-frames:v", 1, art)
                self.set_cover(art)
            except RuntimeError:
                pass  # no embedded cover art
            art.unlink(missing_ok=True)
        return None

    def track_bytes(self, t):
        return (t["end"] - t["start"]) * self.data["sources"].get(t["src"], {}).get("bitrate", 0) / 8

    def problems(self):
        out = []
        if len(self.tracks) > MAX_TRACKS:
            out.append(f"{len(self.tracks)} tracks, the limit is {MAX_TRACKS}.")
        if sum(t["end"] - t["start"] for t in self.tracks) > MAX_CARD_S:
            out.append(f"Longer than {MAX_CARD_S // 3600} h, over one card's limit.")
        for i, t in enumerate(self.tracks, 1):
            if t["end"] - t["start"] > MAX_TRACK_S or self.track_bytes(t) > MAX_TRACK_BYTES:
                out.append(f"Track {i} is over 60 min or ~95 MB: split it.")
        return out

    # -- track edits; i is 0-based. Each returns an error string or None.
    def edit(self, op, i, at=None):
        tr = self.tracks
        if not 0 <= i < len(tr):
            return "no such track"
        if op == "up" and i > 0:
            tr[i - 1], tr[i] = tr[i], tr[i - 1]
        elif op == "down" and i < len(tr) - 1:
            tr[i + 1], tr[i] = tr[i], tr[i + 1]
        elif op == "delete":
            tr.pop(i)
        elif op == "merge":
            # shortcut: only joins back-to-back parts of the same file; joining different files would need a re-encode
            if i + 1 >= len(tr) or tr[i]["src"] != tr[i + 1]["src"] or abs(tr[i]["end"] - tr[i + 1]["start"]) > 0.05:
                return "Only neighbouring parts of the same file can be merged."
            tr[i]["end"] = tr.pop(i + 1)["end"]
        elif op == "split":
            t = tr[i]
            if at is None or not 0 < at < t["end"] - t["start"]:
                return "Split time must be inside the track (e.g. 12:30 from the track's start)."
            tr.insert(i + 1, {**t, "title": t["title"] + " (2)", "start": t["start"] + at})
            t["end"] = t["start"] + at
        return None

# ---------------------------------------------------------------- http client + oauth helpers


def http(method, url, *, headers=None, body=None, form=None, json_body=None, timeout=60):
    """Small urllib wrapper: returns parsed JSON (or raw bytes). Raises RuntimeError with the status on errors."""
    headers = dict(headers or {})
    if form is not None:
        body = urllib.parse.urlencode(form).encode()
        headers["Content-Type"] = "application/x-www-form-urlencoded"
    elif json_body is not None:
        body = json.dumps(json_body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"{method} {url.split('?')[0]} -> {e.code} {e.read()[:300]!r}") from None
    try:
        return json.loads(data)
    except ValueError:
        return data


def pkce():
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def jwt_claims(token):
    """Payload of a JWT without checking the signature: only use on tokens received straight from the
    token endpoint over TLS (OIDC Core 3.1.3.7 allows this for the code flow)."""
    part = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))


def check_id_token(claims, issuer, client_id, nonce, now=None):
    now = now or time.time()
    aud = claims.get("aud")
    aud = aud if isinstance(aud, list) else [aud]
    if claims.get("iss") != issuer or client_id not in aud or claims.get("nonce") != nonce or claims.get("exp", 0) < now:
        raise ValueError("id_token failed checks")
    return claims


_oidc_conf = {}


def oidc_conf():
    if not _oidc_conf:
        _oidc_conf.update(http("GET", OIDC_ISSUER + "/.well-known/openid-configuration"))
    return _oidc_conf

# ---------------------------------------------------------------- signed cookies


def _key():
    f = DATA / "session.key"
    if not f.exists():
        DATA.mkdir(parents=True, exist_ok=True)
        f.write_bytes(secrets.token_bytes(32))
        f.chmod(0o600)
    return f.read_bytes()


def sign(obj, key):
    raw = base64.urlsafe_b64encode(json.dumps(obj).encode()).decode()
    return raw + "." + hmac.new(key, raw.encode(), hashlib.sha256).hexdigest()


def unsign(value, key):
    raw, _, mac = (value or "").rpartition(".")
    if not raw or not hmac.compare_digest(mac, hmac.new(key, raw.encode(), hashlib.sha256).hexdigest()):
        return None
    obj = json.loads(base64.urlsafe_b64decode(raw))
    return obj if obj.get("exp", 0) > time.time() else None

# ---------------------------------------------------------------- yoto


class Yoto:
    """One Yoto account for the whole app. Refresh tokens are single-use, so the new one is saved every time."""
    lock = threading.Lock()
    file = DATA / "yoto.json"
    icons_file = DATA / "yoto-icons.json"

    @classmethod
    def connected(cls):
        return cls.file.exists()

    @classmethod
    def save(cls, tok):
        old = json.loads(cls.file.read_text()) if cls.file.exists() else {}
        old.update({k: tok[k] for k in ("access_token", "refresh_token") if tok.get(k)})
        tmp = cls.file.with_suffix(".tmp")
        tmp.write_text(json.dumps(old))
        tmp.chmod(0o600)
        tmp.replace(cls.file)

    @classmethod
    def token(cls):
        with cls.lock:
            tok = json.loads(cls.file.read_text())
            if jwt_claims(tok["access_token"]).get("exp", 0) < time.time() + 120:
                new = http("POST", YOTO_AUTH + "/oauth/token", form={
                    "grant_type": "refresh_token", "client_id": YOTO_CLIENT_ID, "refresh_token": tok["refresh_token"]})
                cls.save(new)
                tok = json.loads(cls.file.read_text())
            return tok["access_token"]

    @classmethod
    def call(cls, method, path, **kw):
        headers = {"Authorization": "Bearer " + cls.token(), **kw.pop("headers", {})}
        return http(method, YOTO_API + path, headers=headers, **kw)

    @classmethod
    def public_icons(cls):
        """Yoto's public icon library, cached for a day: [{mediaId, title, publicTags, url}]."""
        if cls.icons_file.exists() and time.time() - cls.icons_file.stat().st_mtime < 86400:
            return json.loads(cls.icons_file.read_text())
        icons = cls.call("GET", "/media/displayIcons/user/yoto").get("displayIcons", [])
        cls.icons_file.write_text(json.dumps(icons))
        return icons


def search_icons(icons, q, limit=120):
    words = q.lower().split()
    hits = [i for i in icons
            if all(w in (i.get("title", "") + " " + " ".join(i.get("publicTags") or [])).lower() for w in words)]
    return hits[:limit]


def upload_audio(f, status):
    sha = hashlib.sha256()
    with open(f, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            sha.update(chunk)
    q = urllib.parse.urlencode({"sha256": sha.hexdigest(), "filename": f.name})
    up = Yoto.call("GET", "/media/transcode/audio/uploadUrl?" + q)
    up = up.get("upload", up)
    if up.get("uploadUrl"):  # null when Yoto already has this exact file
        status("uploading")
        with open(f, "rb") as fh:
            http("PUT", up["uploadUrl"], body=fh, timeout=600,
                 headers={"Content-Type": "audio/mpeg" if f.suffix == ".mp3" else "audio/mp4",
                          "Content-Length": str(f.stat().st_size)})
    status("transcoding")
    for _ in range(300):  # up to ~15 min
        t = Yoto.call("GET", f"/media/upload/{up['uploadId']}/transcoded?loudnorm=false")
        t = t.get("transcode", t)
        if t.get("transcodedSha256"):
            return t
        time.sleep(3)
    raise RuntimeError(f"Yoto did not finish transcoding {f.name}")


def build_content(title, tracks, transcoded, icon_ids, cover_url, card_id):
    """tracks: [{title}], transcoded: Yoto transcode results, icon_ids: Yoto mediaId (or None) per track."""
    chapters = []
    for i, (tr, t, icon) in enumerate(zip(tracks, transcoded, icon_ids), 1):
        info = t.get("transcodedInfo", {})
        ch = info.get("channels")
        track = {"key": "01", "title": tr["title"], "overlayLabel": str(i), "type": "audio",
                 "trackUrl": "yoto:#" + t["transcodedSha256"], "duration": info.get("duration"),
                 "fileSize": info.get("fileSize"), "format": info.get("format"),
                 "channels": {1: "mono", 2: "stereo"}.get(ch, ch)}
        track = {k: v for k, v in track.items() if v is not None}
        chapter = {"key": f"{i:03d}", "title": tr["title"], "overlayLabel": str(i), "tracks": [track]}
        if icon:
            chapter["display"] = track["display"] = {"icon16x16": "yoto:#" + icon}
        chapters.append(chapter)
    body = {"title": title, "content": {"chapters": chapters},
            "metadata": {"media": {"duration": sum(t.get("transcodedInfo", {}).get("duration") or 0 for t in transcoded),
                                   "fileSize": sum(t.get("transcodedInfo", {}).get("fileSize") or 0 for t in transcoded)}}}
    if cover_url:
        body["metadata"]["cover"] = {"imageL": cover_url}
    if card_id:
        body["cardId"] = card_id
    return body


JOBS = {}  # project id -> {"status": str, "done": bool, "error": str}


def upload_job(p):
    job = JOBS[p.id]

    def status(s):
        job["status"] = s

    try:
        uploaded = {}  # local icon file -> Yoto mediaId, so each image is uploaded once per job

        def icon_id(t):
            ic = t.get("icon") or ("cover" if p.has_cover() else None)
            if not ic:
                return None
            if isinstance(ic, dict) and ic.get("yoto"):
                return ic["yoto"]
            f = p.dir / "icon.png" if ic == "cover" else p.dir / ic["file"]
            if f not in uploaded:
                rgba = p.dir / "icon-upload.png"  # Yoto takes only 8-bit RGBA PNGs; ours are 16-colour palette PNGs
                ffmpeg("-i", f, "-pix_fmt", "rgba", rgba)
                r = Yoto.call("POST", f"/media/displayIcons/user/me/upload?autoConvert=false&filename={f.name}",
                              body=rgba.read_bytes(), headers={"Content-Type": "image/png"})
                rgba.unlink()
                uploaded[f] = r.get("displayIcon", r).get("mediaId")
            return uploaded[f]

        tracks = list(p.tracks)
        status("uploading icons and cover")
        icons = [icon_id(t) for t in tracks]
        cover_url = None
        use_design = p.data.get("cover_design") and p.has_design()
        if use_design or p.has_cover():
            f = p.dir / ("design.png" if use_design else "cover.jpg")
            r = Yoto.call("POST", "/media/coverImage/user/me/upload?autoconvert=true&coverType=default",
                          body=f.read_bytes(), headers={"Content-Type": "image/png" if use_design else "image/jpeg"})
            cover_url = r.get("coverImage", r).get("mediaUrl")
        work = p.dir / "export"
        work.mkdir(exist_ok=True)
        transcoded = []
        for i, t in enumerate(tracks, 1):
            status(f"track {i}/{len(tracks)}: cutting")
            f = export_track(p, t, work / f"{i:02d}")
            transcoded.append(upload_audio(f, lambda s, i=i: status(f"track {i}/{len(tracks)}: {s}")))
            f.unlink()
        status("creating playlist")
        r = Yoto.call("POST", "/content", json_body=build_content(p.data["title"], tracks, transcoded, icons, cover_url,
                                                                   p.data.get("card_id")))
        with Project.lock:
            p.data["card_id"] = r.get("card", r).get("cardId")
            p.save()
        status("done")
    except Exception as e:
        traceback.print_exc()
        job["error"] = str(e)
    finally:
        job["done"] = True

# ---------------------------------------------------------------- web


PAGE = """<!doctype html><meta charset=utf-8><meta name=viewport content="width=device-width">
<title>Yoto cards</title><link rel=icon href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='7' fill='%230a171b'/%3E%3Ctext x='16' y='25' font-size='26' text-anchor='middle' fill='%23fff'%3E&#10033;%3C/text%3E%3C/svg%3E">{head}<style>
{house}
/* ---- yoto-cards only: teal theme + its own components ---- */
:root{{--a-hi:#d9fbf5;--a:#7fd3c9;--a-deep:#4fb8b0;--bg:#0a171b;--panel:#0d1d22;--line:#1c2f35;--text:#eef3f3;--muted:#8b9b9e;
--accent:#16363e;--accent2:#1f4952}}
header nav{{margin-left:auto;display:flex;gap:1.2rem;align-items:center;font-size:.9rem}} header nav a{{text-decoration:none}}
main{{padding:3rem 2rem 4rem}}
.eyebrow{{color:var(--text)}} .eyebrow a{{text-decoration:none;color:var(--muted)}} .eyebrow a:hover{{color:var(--text)}}
.eyebrow:before{{content:"\\2731  ";color:var(--a)}}
h1{{margin:0 0 2rem}}
.bar{{display:grid;grid-template-columns:1fr auto;border:1px solid var(--line);border-radius:var(--r);overflow:hidden}}
.bar>*{{padding:1.1rem 1.4rem}} .bar label{{display:block;font-size:.85rem}}
.bar input{{all:unset;display:block;width:100%;color:var(--text);font-size:1.05rem;margin-top:.2rem}}
.cta{{display:inline-block;width:auto;font-size:1.1rem;padding:1.1rem 2.6rem;border-radius:0}} .cta[disabled]{{box-shadow:none}}
.pill.primary{{color:var(--text);background:linear-gradient(180deg,#1f4a52,#163840);border-color:#2a5a63;box-shadow:inset 0 1px 0 #ffffff14}}
.pill.primary:hover{{background:linear-gradient(180deg,#265a63,#1a434c)}}
.pill.sm{{min-height:32px}} .pill.ico{{min-width:32px;justify-content:center;padding:.2rem .5rem}}
html{{scroll-padding-bottom:7rem}}
.track,.head,.row,.list,.flash{{border-color:#ffffff0d!important}}
.track .pill.sm:not(:hover){{border-color:#ffffff14}}
.track a:not(.pill){{text-decoration:none}} .track a:not(.pill):hover{{text-decoration:underline}}
.row .muted,.track .meta,.head,.finish .sum{{font-variant-numeric:tabular-nums}}
.list{{margin-top:2.5rem;border-top:1px solid var(--line)}}
.row{{display:grid;grid-template-columns:88px 1fr auto;gap:1.5rem;align-items:center;padding:1.25rem 0;
border-bottom:1px solid var(--line);text-decoration:none}}
.row .thumb{{width:88px;height:88px;border-radius:12px;outline:1px solid #ffffff10;outline-offset:-1px;object-fit:cover;background:var(--accent)}}
.row h3{{font-size:1.25rem;letter-spacing:-.02em;font-weight:600;margin:0 0 .25rem}}
.icon{{width:36px;height:36px;image-rendering:pixelated;border-radius:4px;background:#000;vertical-align:middle;display:inline-block;
box-shadow:0 0 0 1px #bff3ea22,0 0 6px #7fd3c966,0 0 18px #4fb8b02e,0 3px 10px #0008;filter:saturate(1.08)}}
.icon.big{{width:72px;height:72px;border-radius:10px;box-shadow:0 0 0 1px #bff3ea2a,0 0 10px #7fd3c977,0 0 28px #4fb8b033,0 6px 16px #0009}}
.layout{{display:grid;grid-template-columns:280px 1fr;border:1px solid var(--line);border-radius:var(--r)}}
.layout,.bar,.steps div{{background:linear-gradient(180deg,#ffffff09,#ffffff02 40%),var(--panel);
box-shadow:inset 0 1px 0 #ffffff12,0 24px 60px -30px #000c;border-color:#ffffff10}}
.side{{padding:1.6rem;border-right:1px solid var(--line)}} .side section{{margin-bottom:2rem}}
.side .cover{{width:100%;max-width:240px;border-radius:10px;display:block;margin-bottom:.8rem;outline:1px solid #ffffff10;outline-offset:-1px}}
.side .design,.side .cover{{box-shadow:0 18px 40px -18px #000,0 0 0 1px #ffffff12}}
.tracks{{min-width:0}} .track{{display:grid;grid-template-columns:2rem 44px 1fr auto;gap:.9rem;align-items:center;
padding:.9rem 1.4rem;border-bottom:1px solid var(--line);transition:background .2s}} .track:last-child{{border-bottom:0}}
.track:hover{{background:linear-gradient(90deg,#7fd3c90a,transparent 70%)}}
.track a:hover .icon{{transform:scale(1.08);transition:transform .15s}}
.track .n{{color:var(--muted);font-variant-numeric:tabular-nums}}
.track input.t{{all:unset;width:100%;font-size:1.05rem;font-weight:550;border-bottom:1px solid transparent;padding:.15rem 0}}
.track input.t:focus,.track input.t:hover{{border-bottom-color:var(--line)}}
.track .meta{{display:flex;flex-wrap:wrap;gap:.8rem;align-items:center;margin-top:.35rem;font-size:.85rem}}
.track .acts{{display:flex;gap:.35rem;flex-wrap:wrap;justify-content:flex-end;max-width:21rem}}
.track.lib{{grid-template-columns:2rem minmax(0,1fr) auto}}
.kpis{{display:grid;grid-template-columns:repeat(auto-fit,minmax(9.5rem,1fr));gap:.8rem;margin-bottom:1.2rem}}
.kpis .panel{{margin:0;padding:1.1rem 1.3rem}} .kpis b{{display:block;font-size:1.7rem;font-weight:650;letter-spacing:-.02em;font-variant-numeric:tabular-nums}}
.fill{{display:inline-block;vertical-align:middle;width:7rem;height:.4rem;border-radius:999px;background:#ffffff14;overflow:hidden}}
.fill i{{display:block;height:100%;border-radius:inherit;background:linear-gradient(90deg,#4aa3b8,#7fd3c9);box-shadow:0 0 8px #7fd3c966}} .fill.hot i{{background:var(--warn);box-shadow:none}}
.track.stat{{grid-template-columns:minmax(0,1fr) auto}} .stat .meta span{{white-space:nowrap}} .track.lib.sel{{background:#7fd3c914;box-shadow:inset 3px 0 #7fd3c9}}
.track.lib mark{{background:none;color:#7fd3c9;font-weight:600}} .search.libq input{{flex:1;min-width:0}}
.track input.at{{all:unset;width:4.2rem;border:1px solid var(--line);border-radius:999px;padding:.2rem .6rem;font-size:.8rem}}
audio{{height:30px;width:min(220px,100%);min-width:0}} .head{{display:flex;justify-content:space-between;align-items:center;padding:1rem 1.4rem;
border-bottom:1px solid var(--line)}}
.problems{{margin:1rem 0 0;padding:1rem 1.4rem;border:1px solid #5a2f2a;border-radius:var(--r);color:var(--warn);list-style:none}}
input[type=file]{{font-size:.8rem;color:var(--muted);max-width:100%}}
input[type=file]::file-selector-button{{border:1px solid var(--line);border-radius:999px;background:var(--accent);color:var(--text);
padding:.35rem .9rem;margin-right:.6rem;cursor:pointer}}
.grid{{display:flex;flex-wrap:wrap;gap:.5rem}} .grid a{{display:block;padding:6px;border:1px solid var(--line);border-radius:12px}}
.grid a:hover{{border-color:#7fd3c9}} .grid a img{{filter:drop-shadow(0 0 4px #7fd3c966) drop-shadow(0 0 12px #4fb8b026)}}
.search{{display:flex;gap:.5rem;margin-bottom:1rem}}
.search input{{all:unset;border:1px solid var(--line);border-radius:999px;padding:.35rem .9rem;min-width:16rem}}
.panel{{padding:1.6rem;margin-bottom:1.2rem}}
.sm{{font-size:.85rem}} #st{{font-size:.85rem;color:var(--muted);display:block;margin-top:.4rem}}
.drop{{padding:1.1rem;font-size:.9rem}} .drop:hover,.drop.over{{background:#0f262b}}
.drop b{{display:block;color:var(--text);font-size:1rem;margin-bottom:.2rem}} .drop input{{position:absolute;opacity:0;width:1px;height:1px}}
.drop.big{{margin:1.4rem;padding:3rem 1rem}}
.drop:focus-within{{outline:2px solid #7fd3c9;outline-offset:2px}}
progress{{width:100%;height:6px;accent-color:#7fd3c9}}
.menu{{position:relative}} .menu summary{{list-style:none}} .menu summary::-webkit-details-marker{{display:none}}
.menu[open] .pop{{position:absolute;right:0;top:calc(100% + 6px);z-index:5;min-width:13rem;display:flex;flex-direction:column;gap:.3rem;
padding:.6rem;background:#0f2328;border:1px solid #2c4a52;border-radius:12px;box-shadow:0 12px 30px #0008}}
.pop .pill{{justify-content:flex-start}} .pop .splitat{{display:flex;gap:.3rem}}
.flash{{display:flex;gap:1rem;align-items:center;justify-content:space-between;padding:.8rem 1.4rem;border-bottom:1px solid var(--line);
background:#0f262b;font-size:.9rem}} .flash.err{{color:var(--warn);background:#2a1715}}
#saved{{font-size:.8rem}}
.finish{{position:sticky;bottom:1rem;z-index:4;display:flex;flex-wrap:wrap;gap:.6rem 1rem;align-items:center;
margin-top:1.5rem;padding:.8rem .8rem .8rem 1.4rem;border:1px solid #2c4a52;border-radius:var(--r);
background:linear-gradient(180deg,#132a30ee,#0d1d22ee);backdrop-filter:blur(8px);box-shadow:inset 0 1px 0 #ffffff14,0 20px 50px -10px #000d}}
.finish .sum{{flex:1;min-width:12rem;font-size:.9rem}} .finish .sum ul{{margin:.2rem 0 0;padding-left:1.1rem;color:var(--warn)}}
.finish .cta{{border-radius:10px;padding:.8rem 1.6rem;font-size:1rem;white-space:nowrap}}
.status{{font-size:.75rem;padding:.15rem .6rem;margin-left:.5rem;vertical-align:middle;font-weight:500;letter-spacing:0}}
.status.ok{{box-shadow:0 0 10px #86e0b222}}
.steps{{display:grid;grid-template-columns:repeat(3,1fr);gap:1rem;margin:2rem 0}} .steps div{{border:1px solid var(--line);
border-radius:var(--r);padding:1.2rem;animation:rise .6s both}} .steps div:nth-child(2){{animation-delay:.08s}} .steps div:nth-child(3){{animation-delay:.16s}}
.steps b{{display:block;font-size:1.6rem;background:linear-gradient(135deg,#bff3ea,#4aa3b8);-webkit-background-clip:text;background-clip:text;color:transparent}}
h1 input{{border-bottom:1px dashed transparent!important}} h1 input:hover,h1 input:focus{{border-bottom-color:#2c4a52!important}}
.side .design{{width:150px;aspect-ratio:638/1011;object-fit:cover;border-radius:10px;display:block;margin-bottom:.8rem}}
.coverrow{{display:flex;gap:.8rem;align-items:flex-end}} .coverrow .cover{{max-width:170px;margin:0}}
summary:focus-visible{{outline:2px solid var(--a);outline-offset:2px}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fill,minmax(160px,1fr));gap:2.2rem 1.6rem;margin-top:2.5rem}}
.tile{{text-decoration:none;animation:rise .6s both;animation-delay:calc(var(--i) * 50ms)}}
.tile .art{{position:relative;aspect-ratio:54/85.6;border-radius:12px;overflow:hidden;
background:linear-gradient(160deg,#245a62,#10262c 60%,#0b1a1e);box-shadow:inset 0 1px 0 #ffffff1f,0 0 0 1px #ffffff12,0 22px 40px -22px #000;
transition:transform .35s cubic-bezier(.2,.8,.2,1),box-shadow .35s}}
.tile .art img{{width:100%;height:100%;object-fit:cover;display:block}}
.tile .art:after{{content:"";position:absolute;inset:0;background:linear-gradient(115deg,transparent 35%,#ffffff1c 50%,transparent 65%);
transform:translateX(-100%);transition:transform .7s}}
.tile:hover .art{{transform:translateY(-6px) rotate(-1deg);box-shadow:inset 0 1px 0 #ffffff1f,0 0 0 1px #7fd3c955,0 30px 50px -20px #000,0 0 40px -10px #7fd3c966}}
.tile:hover .art:after{{transform:translateX(100%)}}
.tile .blank{{position:absolute;inset:0;display:grid;place-items:center;font-size:4rem;color:#7fd3c933}}
.tiles+p{{margin-top:2.5rem}}
.tile .status{{position:absolute;top:.6rem;left:.6rem;margin:0;background:#0a171bb3;backdrop-filter:blur(6px)}}
.tile h3{{margin:.9rem 0 .15rem;font-size:1rem;font-weight:600;letter-spacing:-.01em}}
@media (max-width:860px){{.finish .sum{{flex-basis:100%}} .layout.has{{display:flex;flex-direction:column}} .layout.has .tracks{{order:-1}}
.side .design{{width:110px}} main{{padding:2rem 1.25rem 3rem}} header{{padding:1rem 1.25rem}}
.layout{{border:0;background:none;border-radius:0;box-shadow:none}} .side{{padding:0 0 1.5rem}} .side .cover{{max-width:160px}}
.track{{padding:.75rem 0}} .head{{padding:1rem 0}} .steps{{grid-template-columns:1fr}} .finish{{bottom:.5rem}} .finish .cta{{flex:1}}
.layout{{grid-template-columns:1fr}} .side{{border-right:0;border-bottom:1px solid var(--line)}}
.track{{grid-template-columns:2rem 44px minmax(0,1fr)}} .track .acts{{grid-column:1/-1;justify-content:flex-start}}
.row{{grid-template-columns:72px 1fr}} .row .thumb{{width:72px;height:72px}} .row .go{{display:none}}
}}
</style><header><a class=brand href=/><span class=mark>&#10033;</span> Yoto cards</a><nav>{nav}</nav></header><main>{body}</main>"""
HOUSE_CSS = Path(__file__).with_name("house-style.css").read_text()  # the shared look, kept in its own file

UPLOAD_JS = """<script>
// Every .drop zone has data-url and a file input inside; files can be picked or dropped.
async function up(files, url, zone) {
  const st = zone.querySelector('.st'), bar = zone.querySelector('progress');
  let failed = 0;
  bar.hidden = false;
  for (const f of files) {
    await new Promise(done => {
      const x = new XMLHttpRequest();
      x.open('PUT', url + (url.includes('?') ? '&' : '?') + 'name=' + encodeURIComponent(f.name));
      x.upload.onprogress = e => { bar.value = e.loaded / e.total;
        st.textContent = e.loaded < e.total ? `Uploading ${f.name}` : `Reading ${f.name}…`; };
      x.onload = () => { if (x.status >= 400) { failed++; st.textContent = `${f.name}: ${x.responseText}`; } done(); };
      x.onerror = () => { failed++; st.textContent = `${f.name}: upload failed, check the connection`; done(); };
      x.send(f);
    });
  }
  bar.hidden = true;
  if (!failed) { if (window.afterUpload) { st.textContent = 'Done'; afterUpload(); } else location.reload(); }
}
addEventListener('DOMContentLoaded', () => document.querySelectorAll('.drop').forEach(z => {
  const inp = z.querySelector('input[type=file]');
  inp.onchange = () => up(inp.files, z.dataset.url, z);
  z.ondragover = e => { e.preventDefault(); z.classList.add('over'); };
  z.ondragleave = () => z.classList.remove('over');
  z.ondrop = e => { e.preventDefault(); z.classList.remove('over'); up(e.dataTransfer.files, z.dataset.url, z); };
}));
</script>"""


LIB_JS = """<script>
// Library search, fzf style: letters in order, not necessarily adjacent; word starts and runs score higher.
const box = document.getElementById('q'), hits = document.getElementById('hits'), listing = document.getElementById('listing');
let index = [], sel = 0, shown = [];
fetch('?index=1').then(r => r.json()).then(j => { index = j; if (box.value) find(); });
const esc = t => t.replace(/[&<>"']/g, c => '&#' + c.charCodeAt(0) + ';');
const isSep = c => ' /-_.,()[]'.includes(c);
function score(text, term) {  // one term against one path: [score, positions] or null
  const t = term === term.toLowerCase() ? text.toLowerCase() : text;  // smart case, like fzf
  let i = 0, end = -1;
  for (let k = 0; k < t.length && i < term.length; k++) if (t[k] === term[i] && ++i === term.length) end = k;
  if (end < 0) return null;
  let start = end;  // walk back from the first full match to the tightest start
  for (let j = term.length - 1; j >= 0; start--) if (t[start] === term[j]) { j--; if (j < 0) break; }
  let s = 0, pos = [], prev = -2;
  for (let k = start, j = 0; j < term.length; k++) if (t[k] === term[j]) {
    const boundary = k === 0 || isSep(text[k - 1]) || (text[k - 1] === text[k - 1].toLowerCase() && text[k] !== text[k].toLowerCase());
    s += 16 + (boundary ? (text[k - 1] === '/' || k === 0 ? 10 : 8) : 0) + (prev === k - 1 ? 6 : 0) - (prev >= 0 && prev < k - 1 ? 3 + Math.min(k - prev - 2, 10) : 0);
    pos.push(k); prev = k; j++;
  }
  if (start > text.lastIndexOf('/')) s += 4;  // matched in the file or folder name itself
  return [s, pos];
}
function find() {
  const terms = box.value.trim().split(/ +/).filter(Boolean);
  listing.hidden = !!terms.length; hits.hidden = !terms.length;
  if (!terms.length) return;
  const res = [];
  for (const [p, n] of index) {
    let s = 0, pos = [];
    for (const t of terms) { const m = score(p, t); if (!m) { s = -1; break; } s += m[0]; pos.push(...m[1]); }
    if (s >= 0) res.push([s, p, n, new Set(pos)]);
  }
  res.sort((a, b) => b[0] - a[0] || a[1].length - b[1].length);
  shown = res.slice(0, 50); sel = 0;
  const add = (p, label) => `<form method=post action='?path=${encodeURIComponent(p)}' style='margin:0'><button class='pill sm'>${label}</button></form>`;
  const dir = p => '?dir=' + encodeURIComponent(p);
  hits.innerHTML = shown.map(([, p, n, pos], i) => {
    const name = [...p].map((c, k) => pos.has(k) ? `<mark>${esc(c)}</mark>` : esc(c)).join('');
    return n === null
      ? `<div class='track lib'><span class=n>&#9835;</span><div><a href='${dir(p.split('/').slice(0, -1).join('/'))}'>${name}</a></div><div class=acts>${add(p, 'Add')}</div></div>`
      : `<div class='track lib'><span class=n>&#9656;</span><div><a href='${dir(p)}'>${name}</a><div class='meta muted'>${n} audio file${n === 1 ? '' : 's'}</div></div><div class=acts>${add(p, 'Add all')}</div></div>`;
  }).join('') || `<p class=muted style=padding:1.4rem>${index.length ? 'Nothing matches.' : 'Reading the library…'}</p>`;
  if (res.length > 50) hits.insertAdjacentHTML('beforeend', `<p class='muted sm' style='padding:.8rem 1.4rem'>Best 50 of ${res.length}. Type more to narrow it down.</p>`);
  mark();
}
function mark() {
  hits.querySelectorAll('.track').forEach((r, i) => r.classList.toggle('sel', i === sel));
  hits.querySelectorAll('.track')[sel]?.scrollIntoView({block: 'nearest'});
}
box.oninput = find;
box.onkeydown = e => {
  const rows = hits.querySelectorAll('.track'), k = e.key, c = e.ctrlKey;
  if (k === 'ArrowDown' || (c && (k === 'j' || k === 'n'))) sel = Math.min(sel + 1, rows.length - 1);
  else if (k === 'ArrowUp' || (c && (k === 'k' || k === 'p'))) sel = Math.max(sel - 1, 0);
  else if (k === 'Escape') { box.value = ''; find(); return; }
  else if (k === 'Enter' && rows[sel]) { e.preventDefault(); (c || e.metaKey) ? rows[sel].querySelector('form').submit() : rows[sel].querySelector('a').click(); return; }
  else return;
  e.preventDefault(); mark();
};
addEventListener('keydown', e => { if (e.key === '/' && document.activeElement !== box) { e.preventDefault(); box.focus(); } });
</script>"""


EDITOR_JS = """<script>
// Titles save themselves; the plain form post still works without JS.
addEventListener('DOMContentLoaded', () => {
  const f = document.getElementById('card'), saved = document.getElementById('saved');
  if (!f) return;
  let dirty = 0;
  const warn = e => e.preventDefault();  // only attached while something is unsaved
  f.querySelectorAll('input.t, h1 input').forEach(i => {
    i.addEventListener('input', () => { if (!dirty++) addEventListener('beforeunload', warn); });
    i.addEventListener('change', async () => {
      saved.textContent = 'Saving…';
      const r = await fetch(f.action, {method: 'POST', body: new URLSearchParams(new FormData(f)), redirect: 'manual'})
        .catch(() => null);
      const ok = r && (r.ok || r.type === 'opaqueredirect');
      saved.textContent = ok ? 'Saved' : 'Not saved: check the connection and try again';
      if (ok) { dirty = 0; removeEventListener('beforeunload', warn); }
    });
  });
  // one upload per click
  document.getElementById('finish').addEventListener('submit', e =>
    setTimeout(() => { e.submitter.disabled = true; e.submitter.textContent = 'Starting…'; }));
  f.querySelectorAll('input.t, h1 input').forEach(i => i.addEventListener('keydown', e => {
    if (e.key === 'Enter') { e.preventDefault(); i.blur(); }
  }));
});
// "Split here": cut where the track's player is paused.
function here(b, i) {
  const a = b.closest('.track').querySelector('audio'), at = a.currentTime - parseFloat(a.dataset.start);
  if (!(at > 0.5)) { alert('Play the track and pause it where you want to split, then press Split here.'); return false; }
  b.closest('.track').querySelector('input.at').value = at.toFixed(2);
  return true;
}
</script>"""


def drop(url, accept, text, hint, multiple=True, big=False):
    """A drag-and-drop upload zone (UPLOAD_JS wires it up)."""
    return (f"<label class='drop{' big' if big else ''}' data-url='{url}'><b>{text}</b>{hint}"
            f"<input type=file {'multiple ' if multiple else ''}accept='{accept}'>"
            f"<progress max=1 value=0 hidden></progress><span class=st role=status></span></label>")


AUDIO_ACCEPT = ".m4b,.m4a,.mp3,.aac,audio/*"
GAP = "<span class='pill sm ico' style=visibility:hidden aria-hidden=true>&uarr;</span>"  # keeps row buttons aligned


class App(BaseHTTPRequestHandler):
    key = b""

    # -- plumbing
    def cookie(self, name):
        for part in self.headers.get("Cookie", "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == name:
                return v
        return None

    def user(self):
        if not OIDC_ISSUER:  # no login configured: everyone who can reach the page is the one local user
            return {"sub": "local", "name": ""}
        return unsign(self.cookie("s"), self.key)

    def set_cookie(self, name, value, max_age):
        secure = "; Secure" if BASE_URL.startswith("https") else ""
        self.extra.append(("Set-Cookie", f"{name}={value}; Path=/; HttpOnly; SameSite=Lax; Max-Age={max_age}{secure}"))

    def finish_body(self):
        """Answering before reading an upload makes browsers see a reset and resend it: drain or close instead."""
        n = getattr(self, "unread", 0)
        if n > 64_000_000:
            self.close_connection = True
            self.extra.append(("Connection", "close"))
        while 0 < n <= 64_000_000:
            chunk = self.rfile.read(min(n, 1 << 20))
            if not chunk:
                break
            n -= len(chunk)
        self.unread = 0

    def send(self, body, ctype="text/html; charset=utf-8", code=200, head=""):
        self.finish_body()
        if isinstance(body, str):
            u = self.user()
            home = f"<a href='{html.escape(HOME_URL)}'>Homepage</a>" if HOME_URL else ""
            nav = home + (f"<a href=/>Cards</a><a href=/stats>Stats</a><span class=muted>{html.escape(u['name'])}</span>"
                   f"<a class=pill href=/logout>Log out</a>" if u and OIDC_ISSUER
                   else "<a href=/>Cards</a><a href=/stats>Stats</a>" if u
                   else "<a href=/>Cards</a><a class='pill primary' href=/login>Log in</a>" if OIDC_ISSUER else "")
            body = PAGE.format(body=body, nav=nav, head=head, house=HOUSE_CSS).encode()
        self.send_response(code)
        for h in self.extra:
            self.send_header(*h)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def redirect(self, url):
        self.finish_body()
        self.send_response(303)
        for h in self.extra:
            self.send_header(*h)
        self.send_header("Location", url)
        self.end_headers()

    def form(self):
        n, self.unread = int(self.headers.get("Content-Length") or 0), 0
        return {k: v[0] for k, v in urllib.parse.parse_qs(self.rfile.read(n).decode()).items()}

    def receive(self, dest):
        """Stream a raw request body to dest (PUT uploads)."""
        n = int(self.headers.get("Content-Length") or 0)
        if not 0 < n <= MAX_UPLOAD:
            raise ValueError(f"upload must be 1 byte to {MAX_UPLOAD // 1_000_000} MB")
        part = dest.with_name(dest.name + ".part")
        with open(part, "wb") as f:
            while n:
                chunk = self.rfile.read(min(n, 1 << 20))
                if not chunk:
                    raise ValueError("upload cut off")
                f.write(chunk)
                n -= len(chunk)
                self.unread = n
        part.replace(dest)

    def send_file(self, f, ctype):
        """Serve a file with HTTP Range support (needed for seeking in <audio>)."""
        size = f.stat().st_size
        start, end = 0, size - 1
        m = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m[1] or m[2]):
            start, end = (int(m[1]), int(m[2] or size - 1)) if m[1] else (size - int(m[2]), size - 1)
            end = min(end, size - 1)
        self.send_response(206 if m else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if m:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        with open(f, "rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(left, 1 << 20))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)

    def handle_one_request(self):
        self.extra = []
        super().handle_one_request()

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_PUT(self):
        self.route("PUT")

    def route(self, method):
        self.unread = int(self.headers.get("Content-Length") or 0)
        url = urllib.parse.urlparse(self.path)
        qs = {k: v[0] for k, v in urllib.parse.parse_qs(url.query).items()}
        parts = url.path.strip("/").split("/")
        args = [qs]
        if parts[0] == "p" and len(parts) >= 2:  # /p/<id>[/<action>]
            try:
                args.insert(0, Project(parts[1]))
            except KeyError:
                return self.send("<p>No such card. <a href=/>Back</a></p>", code=404)
            name = f"{method}_p_{parts[2] if len(parts) > 2 else 'index'}"
        else:
            name = f"{method}_{'_'.join(parts) or 'index'}"
        fn = getattr(self, name, None)
        if not fn:
            return self.send("<p>Not found</p>", code=404)
        try:
            fn(*args)
        except Exception as e:
            traceback.print_exc()
            self.send(f"<p class=warn>Error: {html.escape(str(e))}</p>", code=500)

    # -- card list
    def GET_index(self, qs):
        Project.cleanup()
        rows = []
        for p in Project.all():
            total = sum(t["end"] - t["start"] for t in p.tracks)
            n = len(rows)
            art = (f"<img alt='' src=/p/{p.id}/img?f={p.thumb()}>" if p.thumb()
                   else "<span class=blank>&#10033;</span>")
            status = ("<span class=status>empty</span>" if not p.tracks
                      else "<span class='status warn'>needs fixes</span>" if p.problems()
                      else "<span class='status ok'>on Yoto</span>" if p.data.get("card_id")
                      else "<span class=status>not uploaded</span>")
            rows.append(f"<a class=tile href=/p/{p.id} style=--i:{min(n, 12)}><div class=art>{art}{status}</div>"
                        f"<h3>{html.escape(p.data['title'])}</h3>"
                        f"<div class='muted sm'>{tracks_n(len(p.tracks))} · {fmt(total)}</div></a>")
        if not self.user():
            yoto = "<a href=/login>Log in</a> to send cards to Yoto."
        elif Yoto.connected():
            yoto = ("<span class=ok>&#10003;</span> Yoto account connected · <a href=/stats>Stats &amp; players</a>"
                    " · <a href=/yoto/connect>Reconnect</a>")
        else:
            yoto = "<a href=/yoto/connect>Connect your Yoto account</a> to send cards to it."
        steps = ("<div class=steps><div><b>1</b>Add an audiobook or a few audio files. Chapters become tracks.</div>"
                 "<div><b>2</b>Tidy the tracks, pick pixel icons, design the card cover.</div>"
                 "<div><b>3</b>Send it to Yoto, then link it to a blank card in the Yoto app.</div></div>")
        self.send(f"<div class=eyebrow>Your cards</div>"
                  f"<h1>Make Yoto cards <span class=muted>from your own audiobooks</span></h1>"
                  f"<form class=bar method=post action=/new><div><label for=nt>New card</label>"
                  f"<input id=nt name=title placeholder='Title (optional: the first file&rsquo;s title is used)'></div>"
                  f"<button class=cta>Create card</button></form>"
                  f"<p class='muted sm'>{yoto}</p>"
                  f"{'' if rows else steps}"
                  f"<div class=tiles>{''.join(rows)}</div>"
                  f"<p class='muted sm'>Cards untouched for {KEEP_DAYS} days are deleted here (the Yoto playlist stays).</p>")

    def POST_new(self, qs):
        p = Project.create(self.form().get("title", "").strip()[:100])
        self.redirect(f"/p/{p.id}")

    # -- one card
    def GET_p_index(self, p, qs):
        tr = p.tracks
        if qs.get("err"):
            flash = f"<div class='flash err' role=alert>{html.escape(qs['err'])}</div>"
        elif qs.get("done") and p.data.get("undo"):
            flash = (f"<div class=flash role=status><span>{html.escape(qs['done'])}</span>"
                     f"<button class='pill sm' formaction=/p/{p.id}/undo formmethod=post>Undo</button></div>")
        else:
            flash = ""
        rows = []
        for i, t in enumerate(tr):
            ic = t.get("icon")
            src = (ic["url"] if isinstance(ic, dict) and ic.get("url") else f"/p/{p.id}/img?f={ic['file']}"
                   if isinstance(ic, dict) else f"/p/{p.id}/img?f=icon.png" if p.has_cover() else "")
            img = f"<img class=icon alt='' src='{html.escape(src)}'>" if src else "<span class=icon></span>"
            over = t["end"] - t["start"] > MAX_TRACK_S or p.track_bytes(t) > MAX_TRACK_BYTES
            audio = f"/p/{p.id}/audio?src={urllib.parse.quote(t['src'])}#t={t['start']:.2f},{t['end']:.2f}"
            name = html.escape(t["title"])
            btn = lambda op, label, tip, cls="", i=i: (
                f"<button class='pill sm {cls}' title='{tip}' aria-label='{tip}' "
                f"formaction='/p/{p.id}/edit?op={op}&i={i}' formmethod=post>{label}</button>")
            can_merge = (i + 1 < len(tr) and tr[i + 1]["src"] == t["src"]
                         and abs(t["end"] - tr[i + 1]["start"]) <= 0.05)
            rows.append(
                f"<div class=track><span class=n>{i + 1:02d}</span>"
                f"<a href='/p/{p.id}/icons?i={i}' title='Change icon' aria-label='Change the icon of {name}'>{img}</a>"
                f"<div><input class=t name=t{i} value='{name}' aria-label='Title of track {i + 1}'>"
                f"<div class=meta><span class={'warn' if over else 'muted'}>{fmt(t['end'] - t['start'])}"
                f"{' · too long, split it' if over else ''}</span>"
                f"<audio controls preload=none data-start={t['start']:.3f} src='{html.escape(audio)}'></audio></div></div>"
                f"<div class=acts>"
                f"<button class='pill sm' title='Split at the player position' formaction='/p/{p.id}/edit?op=split&i={i}' "
                f"formmethod=post onclick='return here(this,{i})'>Split here</button>"
                f"{btn('up', '&uarr;', 'Move up', 'ico') if i else GAP}{btn('down', '&darr;', 'Move down', 'ico') if i < len(tr) - 1 else GAP}"
                f"<details class=menu><summary class='pill sm ico' aria-label='More actions for {name}'>More &#9662;</summary><div class=pop>"
                f"<div class=splitat><input class=at name=at{i} placeholder=mm:ss aria-label='Split time from the track start'>"
                f"{btn('split', 'Split at time', 'Split at the time on the left')}</div>"
                f"{btn('merge', 'Merge with next', 'Join with the next track') if can_merge else ''}"
                f"{btn('delete', 'Delete track', 'Delete this track', 'danger')}</div></details></div></div>")
        problems = p.problems()
        total = sum(t["end"] - t["start"] for t in tr)
        has_cover = p.has_cover()
        cover = (f"<div class=coverrow><img class=cover alt='Cover' src=/p/{p.id}/img?f=cover.jpg>"
                 f"<img class='icon big' alt='Pixel icon' src=/p/{p.id}/img?f=icon.png title='Pixel icon made from the cover'></div>"
                 if has_cover else "")
        design = (f"<img class=design alt='Card design' src=/p/{p.id}/img?f=design.png&v={int(time.time())}>"
                  if p.has_design() else "")
        if not tr:
            yoto = "<button class=cta disabled>Send to Yoto</button>"
        elif not self.user():
            yoto = "<a class=cta href=/login>Log in to send to Yoto</a>"
        elif not Yoto.connected():
            yoto = "<a class=cta href=/yoto/connect>Connect Yoto</a>"
        elif problems:
            yoto = "<button class=cta disabled title='Fix the problems first'>Send to Yoto</button>"
        else:
            label = "Update on Yoto" if p.data.get("card_id") else "Send to Yoto"
            yoto = f"<button class=cta formaction=/p/{p.id}/upload formmethod=post form=finish>{label}</button>"
        if problems:
            summary = "<b class=warn>Not ready yet</b><ul>" + "".join(f"<li>{html.escape(x)}" for x in problems) + "</ul>"
        elif tr:
            summary = (f"<b>{tracks_n(len(tr))} · {fmt(total)}</b><div class=muted>"
                       f"{'On Yoto: link it to a card in the Yoto app.' if p.data.get('card_id') else 'Fits on one card.'}</div>")
        else:
            summary = "<span class=muted>Add audio to get started.</span>"
        lib = f"<p><a class='pill sm' href=/p/{p.id}/library>Pick from the library &rarr;</a></p>" if LIBRARY else ""
        audio_hint = "m4b, m4a or mp3. Chapters become tracks."
        empty = (drop(f"/p/{p.id}/source", AUDIO_ACCEPT, "Drop an audiobook here", f"or click to choose files. {audio_hint}",
                      big=True) + (f"<p class=muted style='text-align:center'>or <a href=/p/{p.id}/library>pick one "
                                   f"from the library</a></p>" if LIBRARY else ""))
        self.send(
            f"{UPLOAD_JS}{EDITOR_JS}<form id=finish></form>"
            f"<div class=eyebrow><a href=/>Cards</a> / {html.escape(p.data['title'])}</div>"
            f"<form id=card method=post action=/p/{p.id}/save>"
            f"<h1><input name=title value='{html.escape(p.data['title'])}' aria-label='Card title' title='Rename' "
            f"style='all:unset;width:100%'></h1>"
            f"<div class='layout{' has' if tr else ''}'><aside class=side>"
            f"{f'<section><h2>Audio</h2>{drop(f"/p/{p.id}/source", AUDIO_ACCEPT, "Add files", "drop or click")}{lib}</section>' if tr else ''}"
            f"<section><h2>Cover</h2>{cover}"
            f"{drop(f'/p/{p.id}/cover', 'image/*', 'Change picture' if has_cover else 'Add a picture', 'the pixel icon is made from it', multiple=False)}"
            f"</section>"
            f"<section><h2>Card</h2>{design}"
            f"<p><a class='pill primary' href=/p/{p.id}/design>{'Edit' if design else 'Design'} the card cover &rarr;</a></p>"
            f"<p><a class=pill href=/p/{p.id}/label>Print a label &rarr;</a> "
            f"<a class=pill href=/p/{p.id}/download>Download zip</a></p></section>"
            f"<section><button class='pill sm danger' formaction=/p/{p.id}/delete formmethod=post "
            f"onclick=\"return confirm('Delete this card here? This can\\'t be undone. (The Yoto playlist stays.)')\">Delete card</button></section>"
            f"</aside><div class=tracks>{flash}<div class=head{'' if tr else ' hidden'}><span class=muted>{tracks_n(len(tr))} · {fmt(total)} · "
            f"click an icon to change it</span><span id=saved class=muted role=status></span>"
            f"<noscript><button class='pill primary'>Save titles</button></noscript></div>"
            f"{''.join(rows) or empty}</div></div></form>"
            f"<div class=finish><div class=sum>{summary}</div>{yoto}</div>")

    def PUT_p_source(self, p, qs):
        name = safe_name(qs.get("name"))
        if Path(name).suffix not in AUDIO_EXT:
            return self.send(b"only m4b, m4a, mp3 or aac files", "text/plain", 400)
        n, i = name, 1
        while (p.dir / "sources" / n).exists():  # same name uploaded twice: keep both
            n, i = f"{Path(name).stem} ({i}){Path(name).suffix}", i + 1
        dest = p.dir / "sources" / n
        self.receive(dest)
        err = p.add_source(n, dest)
        self.send((err or "ok").encode(), "text/plain", 400 if err else 200)

    def library_denied(self):
        if not LIBRARY:
            self.send("<p>No library folder configured (LIBRARY).</p>", code=404)
        elif OIDC_ISSUER and not self.user():
            self.send("<div class=panel>The library is only for logged-in users. <a href=/login>Log in</a></div>", code=403)
        else:
            return False
        return True

    def GET_p_library(self, p, qs):
        if self.library_denied():
            return
        if qs.get("index"):
            return self.send(json.dumps(lib_index()).encode(), "application/json")
        d = lib_path(qs.get("dir"))
        if not d or not d.is_dir():
            return self.send("<p>No such folder.</p>", code=404)
        rel = lambda f: urllib.parse.quote(str(f.relative_to(LIBRARY)))
        add = lambda f, label: (f"<form method=post action='/p/{p.id}/library?path={rel(f)}' style='margin:0'>"
                                f"<button class='pill sm'>{label}</button></form>")
        rows = []
        for f in sorted(d.iterdir(), key=natural):
            if f.name.startswith("."):
                continue
            if f.is_dir():
                n = len(lib_audio(f))
                if n:
                    rows.append(f"<div class='track lib'><span class=n>&#9656;</span><div><a href='?dir={rel(f)}'>"
                                f"{html.escape(f.name)}</a><div class='meta muted'>{n} audio file{'s' * (n != 1)}</div></div>"
                                f"<div class=acts>{add(f, 'Add all')}</div></div>")
            elif f.suffix.lower() in AUDIO_EXT:
                rows.append(f"<div class='track lib'><span class=n>&#9835;</span><div>{html.escape(f.name)}"
                            f"<div class='meta muted'>{f.stat().st_size / 1e6:.0f} MB</div></div>"
                            f"<div class=acts>{add(f, 'Add')}</div></div>")
        up = (f"<a class=pill href='?dir={rel(d.parent)}'>&larr; Up</a> " if d != LIBRARY else "")
        here = d.relative_to(LIBRARY)
        self.send(f"<div class=eyebrow><a href=/>Cards</a> / <a href=/p/{p.id}>{html.escape(p.data['title'])}</a> / Library</div>"
                  f"<h1>Library <span class=muted>/{html.escape(str(here)) if str(here) != '.' else ''}</span></h1>"
                  f"<p style='display:flex;gap:.5rem;flex-wrap:wrap'>{up}{add(d, 'Add everything in this folder') if d != LIBRARY and lib_audio(d) else ''}</p>"
                  f"<div class='search libq'><input id=q type=search placeholder='Search the whole library' aria-label='Search the whole library' "
                  f"autocomplete=off autofocus></div><p class='muted sm' style='margin:-.5rem 0 1rem'>Type a few letters of the author or title, "
                  f"in order, e.g. <i>hpstone</i>. <kbd>&uarr;</kbd><kbd>&darr;</kbd> to move, <kbd>Enter</kbd> to open, "
                  f"<kbd>Ctrl</kbd>+<kbd>Enter</kbd> to add, <kbd>Esc</kbd> to clear.</p><div class=tracks id=hits hidden></div>"
                  f"<div class=tracks id=listing>{''.join(rows) or '<p class=muted style=padding:1.4rem>No audio here.</p>'}</div>"
                  f"<p class='muted sm'>Files are linked, not copied: the library is only read.</p>{LIB_JS}")

    def POST_p_library(self, p, qs):
        if self.library_denied():
            return
        src = lib_path(qs.get("path"))
        files = lib_audio(src) if src and src != LIBRARY else []
        if not files:
            return self.redirect(f"/p/{p.id}?err=" + urllib.parse.quote("No audio files there."))
        errs = []
        for f in files:
            name = safe_name(f.name)
            n, i = name, 1
            while (p.dir / "sources" / n).exists() or (p.dir / "sources" / n).is_symlink():
                n, i = f"{Path(name).stem} ({i}){Path(name).suffix}", i + 1
            link = p.dir / "sources" / n
            link.symlink_to(f)  # rmtree on delete/cleanup removes the link, never the library file
            errs += [e for e in [p.add_source(n, link)] if e]
        self.redirect(f"/p/{p.id}" + ("?err=" + urllib.parse.quote("; ".join(errs)) if errs else ""))

    def PUT_p_cover(self, p, qs):
        ext = Path(safe_name(qs.get("name"))).suffix
        if ext not in IMAGE_EXT:
            return self.send(b"jpg, png, webp or gif please", "text/plain", 400)
        tmp = p.dir / ("upload" + ext)
        self.receive(tmp)
        try:
            p.set_cover(tmp)
        finally:
            tmp.unlink(missing_ok=True)
        self.send(b"ok", "text/plain")

    def POST_p_save(self, p, qs):
        f = self.form()
        with Project.lock:
            p.data["title"] = f.get("title", p.data["title"]).strip()[:100] or p.data["title"]
            for i, t in enumerate(p.tracks):
                t["title"] = f.get(f"t{i}", t["title"]).strip()[:100] or t["title"]
            p.save()
        self.redirect(f"/p/{p.id}")

    def POST_p_edit(self, p, qs):
        f = self.form()
        i = int(qs.get("i", -1))
        with Project.lock:
            for j, t in enumerate(p.tracks):  # keep unsaved title edits
                t["title"] = f.get(f"t{j}", t["title"]).strip()[:100] or t["title"]
            at = None
            if f.get(f"at{i}"):
                try:
                    at = parse_time(f[f"at{i}"])
                except ValueError:
                    pass
            before = json.loads(json.dumps(p.tracks))
            name = p.tracks[i]["title"] if 0 <= i < len(p.tracks) else ""
            err = p.edit(qs.get("op"), i, at)
            if not err:
                p.data["undo"] = before
            p.save()
        done = {"delete": "Deleted", "split": "Split", "merge": "Merged"}.get(qs.get("op"))
        self.redirect(f"/p/{p.id}" + ("?err=" + urllib.parse.quote(err) if err
                                      else f"?done={urllib.parse.quote(f'{done} “{name}”.')}" if done else ""))

    def POST_p_undo(self, p, qs):
        with Project.lock:
            if p.data.get("undo") is not None:
                p.data["tracks"] = p.data.pop("undo")
                p.save()
        self.redirect(f"/p/{p.id}")

    def GET_p_audio(self, p, qs):
        f = p.dir / "sources" / safe_name(qs.get("src"))
        if qs.get("src") not in p.data["sources"] or not f.exists():
            return self.send("<p>Not found</p>", code=404)
        self.send_file(f, "audio/mpeg" if f.suffix == ".mp3" else "audio/mp4")

    def GET_p_img(self, p, qs):
        name = qs.get("f", "")
        if not re.fullmatch(r"(cover\.jpg|design\.png|icon\.png|icons/[0-9a-f]{8}\.png)", name) or not (p.dir / name).exists():
            return self.send("<p>Not found</p>", code=404)
        self.send((p.dir / name).read_bytes(), "image/png" if name.endswith("png") else "image/jpeg")

    # -- icons
    def GET_p_icons(self, p, qs):
        i = int(qs.get("i", 0))
        if not 0 <= i < len(p.tracks):
            return self.redirect(f"/p/{p.id}")
        t = p.tracks[i]
        q = qs.get("q", t["title"].split(",")[0])
        pick = lambda val, img, title: (f"<a href='#' title='{html.escape(title)}' onclick=\"document.getElementById('v')"
                                        f".value='{html.escape(val)}';document.getElementById('f').submit();return false\">"
                                        f"<img class='icon big' src='{html.escape(img)}'></a>")
        own = pick("cover", f"/p/{p.id}/img?f=icon.png", "From the cover") if p.has_cover() else ""
        lib = "<p class=muted>Log in and connect Yoto to search Yoto's icon library.</p>"
        if self.user() and Yoto.connected():
            hits = search_icons(Yoto.public_icons(), q)
            lib = (f"<form class=search><input type=hidden name=i value={i}><input name=q value='{html.escape(q)}'>"
                   f"<button class='pill primary'>Search</button></form><div class=grid>"
                   + ("".join(pick(json.dumps({"yoto": h["mediaId"], "url": h.get("url")}), h.get("url", ""),
                                   h.get("title", "")) for h in hits) or "<p class=muted>No matches.</p>") + "</div>")
        self.send(f"{UPLOAD_JS}<script>window.afterUpload = () => location.href = '/p/{p.id}';</script>"
                  f"<div class=eyebrow><a href=/>Cards</a> / <a href=/p/{p.id}>"
                  f"{html.escape(p.data['title'])}</a> / icon</div>"
                  f"<h1>Icon for track {i + 1} <span class=muted>{html.escape(t['title'])}</span></h1>"
                  f"<form id=f method=post action='/p/{p.id}/icon?i={i}'><input type=hidden id=v name=v></form>"
                  f"<p><label class=pill><input type=checkbox id=all form=f name=all value=1 onchange=\"document.querySelector('.drop').dataset.url='/p/{p.id}/iconfile?i={i}'+(this.checked?'&all=1':'')\"> use for all tracks</label></p>"
                  f"<div class=panel><h2>From the cover</h2><div class=grid>{own or '<p class=muted>No cover yet.</p>'}"
                  f"</div></div><div class=panel><h2>Your own picture</h2>"
                  f"{drop(f'/p/{p.id}/iconfile?i={i}', 'image/*', 'Choose a picture', 'or drop one here; it&rsquo;s shrunk to 16&times;16 pixels', multiple=False)}</div>"
                  f"<div class=panel><h2>Yoto library</h2>{lib}</div>")

    def set_icon(self, p, i, icon, all_tracks):
        with Project.lock:
            for t in (p.tracks if all_tracks else p.tracks[i:i + 1]):
                t["icon"] = icon
            p.save()

    def POST_p_icon(self, p, qs):
        f = self.form()
        v = f.get("v", "")
        icon = "cover" if v == "cover" else json.loads(v) if v.startswith("{") else None
        if isinstance(icon, dict):
            icon = {"yoto": str(icon.get("yoto", "")), "url": str(icon.get("url", ""))}
            if not re.fullmatch(r"[\w-]+", icon["yoto"]) or not icon["url"].startswith("https://"):
                return self.send("<p>Bad icon</p>", code=400)
        self.set_icon(p, int(qs.get("i", 0)), icon, bool(f.get("all")))
        self.redirect(f"/p/{p.id}")

    def PUT_p_iconfile(self, p, qs):
        ext = Path(safe_name(qs.get("name"))).suffix
        if ext not in IMAGE_EXT:
            return self.send(b"jpg, png, webp or gif please", "text/plain", 400)
        tmp = p.dir / ("iconupload" + ext)
        self.receive(tmp)
        name = f"icons/{secrets.token_hex(4)}.png"
        try:
            pixel_icon(tmp, p.dir / name)
        finally:
            tmp.unlink(missing_ok=True)
        self.set_icon(p, int(qs.get("i", 0)), {"file": name}, bool(qs.get("all")))
        self.send(b"ok", "text/plain")

    # -- card label
    def GET_p_design(self, p, qs):
        js = lambda v: json.dumps(v).replace("</", "<\\/")
        state = p.data.get("design") or {}
        cover = f"/p/{p.id}/img?f=cover.jpg" if p.has_cover() else ""
        icon = f"/p/{p.id}/img?f=icon.png" if p.has_cover() else ""
        w, h = CARD_PX
        to_labels = f"{LABELS_URL}/?yoto=" + urllib.parse.quote(f"{BASE_URL}/p/{p.id}/img?f=design.png", safe="")
        labels_btn = (f"<button class=pill onclick=\"save({html.escape(js(to_labels))})\">Save &amp; print sticker</button>"
                      if LABELS_URL else "")
        opt = lambda k, pairs: "".join(f"<option value={v}>{label}" for v, label in pairs)
        self.send(UPLOAD_JS + f"""<style>
.designer{{display:grid;grid-template-columns:minmax(260px,360px) 1fr;gap:2rem;align-items:start}}
.stage{{position:relative;justify-self:center;width:min(360px,100%)}}
.stage canvas{{width:100%;display:block;border-radius:5.9%/3.7%;box-shadow:0 0 0 1px #ffffff14,0 30px 70px -20px #000,0 0 80px -30px #7fd3c966;cursor:grab;touch-action:none}}
.stage .safe{{position:absolute;inset:4.7% 7.4%;border:1px dashed #fff6;border-radius:4%;pointer-events:none}}
.ctl{{display:grid;grid-template-columns:8rem 1fr;gap:.7rem 1rem;align-items:center}}
.ctl input[type=text],.ctl select{{all:unset;border:1px solid var(--line);border-radius:999px;padding:.35rem .9rem}}
.ctl input[type=range]{{width:100%}} .ctl input[type=color]{{width:3rem;height:2rem;border:0;background:none}}
.swatches{{display:flex;gap:.4rem;flex-wrap:wrap}} .swatches b{{width:1.6rem;height:1.6rem;border-radius:50%;cursor:pointer;
border:1px solid #fff3}} @media (max-width:860px){{.designer{{grid-template-columns:1fr}}}}
</style>
<div class=eyebrow><a href=/>Cards</a> / <a href=/p/{p.id}>{html.escape(p.data['title'])}</a> / design</div>
<h1>Card designer <span class=muted>at real card size</span></h1>
<div class=designer><div class=stage><div style=position:relative><canvas id=c width={w} height={h}></canvas><div class=safe></div></div>
<p class='muted sm'>Drag the picture to move it. Keep text inside the dashed line.</p></div>
<div><div class=panel><div class=ctl>
<span>Picture</span>{drop(f"/p/{p.id}/cover", "image/*", "Choose a picture", "or drop one here", multiple=False)}
<span>Zoom</span><input type=range data-k=zoom min=0.3 max=3 step=0.01>
<span>Background</span><span class=swatches id=sw><input type=color data-k=bg></span>
<span>Title</span><input type=text data-k=title>
<span>Subtitle</span><input type=text data-k=sub placeholder='e.g. the author, or Book 1'>
<span>Font</span><select data-k=font>{opt("font", [("sans", "Clean"), ("serif", "Storybook (serif)"), ("round", "Playful"), ("mono", "Typewriter")])}</select>
<span>Text size</span><input type=range data-k=size min=40 max=180 step=1>
<span>Text colour</span><span class=swatches id=tsw><input type=color data-k=color></span>
<span>Position</span><select data-k=pos>{opt("pos", [("bottom", "Bottom"), ("middle", "Middle"), ("top", "Top")])}</select>
<span>Align</span><select data-k=align>{opt("align", [("center", "Centre"), ("left", "Left")])}</select>
<span>Shade</span><label><input type=checkbox data-k=band> dark fade behind the text</label>
<span>Pixel icon</span><label><input type=checkbox data-k=icon> show the card's icon in a corner</label>
</div></div>
<div class=panel style='display:flex;gap:.6rem;flex-wrap:wrap;align-items:center'>
<label class=pill><input type=checkbox id=asCover {'checked' if p.data.get('cover_design', True) else ''}> also use as the playlist cover in the Yoto app</label>
<button class='pill primary' onclick=save()>Save design</button>
<button class=pill onclick="save('/p/{p.id}/label')">Save &amp; print label</button>
<button class=pill onclick=download()>Download PNG</button>{labels_btn}<span id=msg class='muted sm'></span></div></div></div>
<script>
const C = document.getElementById('c'), X = C.getContext('2d'), W = C.width, H = C.height, M = 48, R = 38;
const S = Object.assign({{zoom: 1, x: 0, y: 0, bg: '#16363e', title: {js(p.data['title'])}, sub: '', font: 'sans',
  size: 76, color: '#ffffff', pos: 'bottom', align: 'center', band: true, icon: false}}, {js(state)});
const FONTS = {{sans: '650 S Inter, "Segoe UI", system-ui, sans-serif', serif: '700 S Georgia, "Times New Roman", serif',
  round: '700 S "Comic Sans MS", "Chalkboard SE", "Comic Neue", cursive', mono: '700 S "Courier New", monospace'}};
const font = s => FONTS[S.font].replace('S', Math.round(s) + 'px');
const img = new Image(), icon = new Image();
img.onload = icon.onload = draw;
if ({js(cover)}) img.src = {js(cover)};
if ({js(icon)}) icon.src = {js(icon)};
window.afterUpload = () => {{ const v = '&v=' + Date.now();
  img.src = '/p/{p.id}/img?f=cover.jpg' + v; icon.src = '/p/{p.id}/img?f=icon.png' + v; }};

function wrap(text, f, max) {{
  X.font = f; const out = [];
  for (const para of text.split('\\n')) {{
    let line = '';
    for (const w of para.split(' ')) {{
      const t = line ? line + ' ' + w : w;
      if (X.measureText(t).width > max && line) {{ out.push(line); line = w; }} else line = t;
    }}
    if (line) out.push(line);
  }}
  return out;
}}
function draw() {{
  X.save(); X.clearRect(0, 0, W, H);
  X.beginPath(); X.roundRect(0, 0, W, H, R); X.clip();
  X.fillStyle = S.bg; X.fillRect(0, 0, W, H);
  if (img.naturalWidth) {{
    const k = Math.max(W / img.naturalWidth, H / img.naturalHeight) * S.zoom;
    const w = img.naturalWidth * k, h = img.naturalHeight * k;
    X.drawImage(img, (W - w) / 2 + S.x, (H - h) / 2 + S.y, w, h);
  }}
  const tl = wrap(S.title, font(S.size), W - 2 * M), sl = S.sub ? wrap(S.sub, font(S.size * .45), W - 2 * M) : [];
  const th = tl.length * S.size * 1.08, sh = sl.length * S.size * .45 * 1.25, bh = th + (sl.length ? sh + S.size * .2 : 0);
  const y0 = S.pos === 'top' ? M + 20 : S.pos === 'middle' ? (H - bh) / 2 : H - M - 20 - bh;
  if (S.band && (tl.length || sl.length)) {{
    let g;
    if (S.pos === 'bottom') {{ g = X.createLinearGradient(0, y0 - 140, 0, H); g.addColorStop(0, '#0000'); g.addColorStop(.45, '#0009'); g.addColorStop(1, '#000c'); X.fillStyle = g; X.fillRect(0, y0 - 140, W, H); }}
    else if (S.pos === 'top') {{ g = X.createLinearGradient(0, 0, 0, y0 + bh + 140); g.addColorStop(0, '#000c'); g.addColorStop(.55, '#0009'); g.addColorStop(1, '#0000'); X.fillStyle = g; X.fillRect(0, 0, W, y0 + bh + 140); }}
    else {{ X.fillStyle = '#0008'; X.fillRect(0, y0 - 40, W, bh + 80); }}
  }}
  X.fillStyle = S.color; X.textBaseline = 'top'; X.textAlign = S.align;
  const tx = S.align === 'center' ? W / 2 : M;
  X.shadowColor = '#0006'; X.shadowBlur = 12;
  X.font = font(S.size); tl.forEach((l, i) => X.fillText(l, tx, y0 + i * S.size * 1.08));
  X.font = font(S.size * .45); X.globalAlpha = .85;
  sl.forEach((l, i) => X.fillText(l, tx, y0 + th + S.size * .2 + i * S.size * .45 * 1.25));
  X.globalAlpha = 1; X.shadowBlur = 0;
  if (S.icon && icon.naturalWidth) {{
    const z = 112, iy = S.pos === 'top' ? H - M - 20 - z : M + 20;
    X.imageSmoothingEnabled = false;
    X.fillStyle = '#0007'; X.beginPath(); X.roundRect(M - 12, iy - 12, z + 24, z + 24, 22); X.fill();
    X.drawImage(icon, M, iy, z, z); X.imageSmoothingEnabled = true;
  }}
  X.restore();
}}
document.querySelectorAll('[data-k]').forEach(el => {{
  const k = el.dataset.k;
  if (el.type === 'checkbox') el.checked = !!S[k]; else el.value = S[k];
  el.addEventListener('input', () => {{ S[k] = el.type === 'checkbox' ? el.checked : el.type === 'range' ? +el.value : el.value; draw(); }});
}});
const swatch = (id, k, colours) => colours.forEach(c => {{
  const b = document.createElement('b'); b.style.background = c; b.title = c;
  b.onclick = () => {{ S[k] = c; document.querySelector('[data-k=' + k + ']').value = c; draw(); }};
  document.getElementById(id).appendChild(b);
}});
swatch('sw', 'bg', ['#16363e', '#0a171b', '#f2b134', '#e86a5b', '#5b8def', '#7ac17a', '#f6efe2']);
swatch('tsw', 'color', ['#ffffff', '#0a171b', '#f2b134', '#ffd9a0', '#bfe6ff']);
let drag = null;
C.addEventListener('pointerdown', e => {{ drag = [e.clientX, e.clientY]; C.setPointerCapture(e.pointerId); C.style.cursor = 'grabbing'; }});
C.addEventListener('pointerup', () => {{ drag = null; C.style.cursor = 'grab'; }});
C.addEventListener('pointermove', e => {{
  if (!drag) return;
  const k = W / C.clientWidth;
  S.x += (e.clientX - drag[0]) * k; S.y += (e.clientY - drag[1]) * k; drag = [e.clientX, e.clientY]; draw();
}});
function save(next) {{
  const msg = document.getElementById('msg'); msg.textContent = 'Saving…';
  C.toBlob(b => fetch('/p/{p.id}/design?cover=' + (document.getElementById('asCover').checked ? 1 : '') +
      '&state=' + encodeURIComponent(JSON.stringify(S)), {{method: 'PUT', body: b}})
    .then(r => r.text().then(t => {{
      if (!r.ok) throw new Error(t);
      msg.textContent = 'Saved.'; if (next) location = next;
    }})).catch(e => msg.textContent = 'Not saved: ' + e.message), 'image/png');
}}
function download() {{
  const a = document.createElement('a'); a.href = C.toDataURL('image/png');
  a.download = (S.title || 'card').replace(/[^\\w -]/g, '') + '.png'; a.click();
}}
draw();
</script>""")

    def PUT_p_design(self, p, qs):
        try:
            state = json.loads(qs.get("state") or "{}")
        except ValueError:
            state = None
        if not isinstance(state, dict) or len(qs.get("state", "")) > 4000:
            return self.send(b"bad design settings", "text/plain", 400)
        tmp = p.dir / "design.upload"
        self.receive(tmp)
        if tmp.stat().st_size > 20_000_000 or tmp.read_bytes()[:8] != b"\x89PNG\r\n\x1a\n":
            tmp.unlink()
            return self.send(b"not a PNG", "text/plain", 400)
        tmp.replace(p.dir / "design.png")
        with Project.lock:
            p.data["design"], p.data["cover_design"] = state, bool(qs.get("cover"))
            p.save()
        self.send(b"ok", "text/plain")

    def GET_p_label(self, p, qs):
        w, h = float(qs.get("w") or 54), float(qs.get("h") or 85.6)
        pos = qs.get("pos") if qs.get("pos") in ("top", "center", "bottom") else "center"
        show = qs.get("title", "1") == "1"
        text = html.escape(qs.get("text") or p.data["title"])
        if p.has_design() and not qs.get("plain"):
            return self.send(
                f"<style>@media print{{header,.no{{display:none}} body{{background:#fff}} main{{padding:0}}}} @page{{margin:10mm}}"
                f".label{{width:{w}mm;height:{h}mm;outline:.2mm dashed #999;outline-offset:1mm}}"
                f".label img{{width:100%;height:100%;display:block}} .no input{{all:unset;border:1px solid var(--line);"
                f"border-radius:999px;padding:.3rem .8rem}}</style>"
                f"<div class=no><div class=eyebrow><a href=/>Cards</a> / <a href=/p/{p.id}>{html.escape(p.data['title'])}"
                f"</a> / label</div><h1>Card label <span class=muted>from your design</span></h1>"
                f"<form class=panel style='display:flex;gap:1rem;flex-wrap:wrap;align-items:center'>"
                f"<span>Size <input name=w value={w} size=4> &times; <input name=h value={h} size=4> mm</span>"
                f"<button class='pill primary'>Update</button><button type=button class=pill onclick=print()>Print</button>"
                f"<a class=pill href=/p/{p.id}/design>Edit design</a><a class=pill href='/p/{p.id}/label?plain=1'>"
                f"Use the plain cover instead</a></form><p class='muted sm'>Choose 100% / \"actual size\" in the print "
                f"dialog and cut along the dashed line. 54 &times; 85.6 mm is a Yoto card; go a little smaller for a "
                f"sticker with a margin.</p></div>"
                f"<div class=label><img src=/p/{p.id}/img?f=design.png&v={int(time.time())}></div>")
        img = (f"<img src=/p/{p.id}/img?f=cover.jpg style='width:100%;height:100%;object-fit:cover;object-position:{pos}'>"
               if p.has_cover() else "")
        sel = lambda v: " selected" if v == pos else ""
        self.send(
            f"<style>@media print{{header,.no{{display:none}} body{{background:#fff}} main{{padding:0}}}} @page{{margin:10mm}}"
            f".label{{position:relative;width:{w}mm;height:{h}mm;outline:.2mm dashed #999;outline-offset:1mm;overflow:hidden;"
            f"border-radius:3mm;background:#16363e}} .lt{{position:absolute;left:0;right:0;bottom:0;padding:3mm;"
            f"font:650 5mm/1.1 Inter,system-ui,sans-serif;color:#fff;background:linear-gradient(transparent,#000a);"
            f"text-align:center}} .no select,.no input:not([type=checkbox]){{all:unset;border:1px solid var(--line);"
            f"border-radius:999px;padding:.3rem .8rem}}</style>"
            f"<div class=no><div class=eyebrow><a href=/>Cards</a> / <a href=/p/{p.id}>{html.escape(p.data['title'])}</a>"
            f" / label</div><h1>Card label <span class=muted>printed at real size</span></h1>"
            f"<form class=panel style='display:flex;gap:1rem;flex-wrap:wrap;align-items:center'>"
            f"<span>Size <input name=w value={w} size=4> &times; <input name=h value={h} size=4> mm</span>"
            f"<span>Picture <select name=pos><option{sel('top')}>top<option{sel('center')}>center"
            f"<option{sel('bottom')}>bottom</select></span>"
            f"<label><input type=checkbox name=title value=1{' checked' if show else ''}> title</label>"
            f"<input name=text value='{text}' size=22><button class='pill primary'>Update</button>"
            f"<button type=button class=pill onclick=print()>Print</button></form>"
            f"<p class='muted sm'>Choose 100% / \"actual size\" in the print dialog and cut along the dashed line. "
            f"The default is a Yoto card (54 &times; 85.6 mm); go a little smaller for a sticker with a margin.</p></div>"
            f"<div class=label>{img}{f'<div class=lt>{text}</div>' if show else ''}</div>")

    # -- finish
    def GET_p_download(self, p, qs):
        if not p.tracks:
            return self.redirect(f"/p/{p.id}")
        work = p.dir / "export"
        work.mkdir(exist_ok=True)
        files = [export_track(p, t, work / f"{i:02d} - {safe_name(t['title'], keep_ext=False)}")
                 for i, t in enumerate(p.tracks, 1)]
        files += [p.dir / f for f in ("cover.jpg", "icon.png") if (p.dir / f).exists()]
        zname = urllib.parse.quote(safe_name(p.data["title"], keep_ext=False) + ".zip")
        self.send_response(200)
        self.send_header("Content-Type", "application/zip")
        self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{zname}")
        self.send_header("Connection", "close")  # no Content-Length: the zip is streamed
        self.end_headers()
        self.close_connection = True
        try:
            with zipfile.ZipFile(self.wfile, "w", zipfile.ZIP_STORED) as z:
                for f in files:
                    z.write(f, f.name)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def POST_p_upload(self, p, qs):
        if not self.user() or not Yoto.connected():
            return self.send("<p>Log in and connect Yoto first.</p>", code=403)
        if p.problems() or not p.tracks:
            return self.redirect(f"/p/{p.id}")
        job = JOBS.get(p.id)
        if not job or job["done"]:
            JOBS[p.id] = {"status": "starting", "done": False, "error": ""}
            threading.Thread(target=upload_job, args=(p,), daemon=True).start()
        self.redirect(f"/p/{p.id}/job")

    def GET_p_job(self, p, qs):
        job = JOBS.get(p.id)
        crumb = (f"<div class=eyebrow><a href=/>Cards</a> / <a href=/p/{p.id}>{html.escape(p.data['title'])}</a>"
                 f" / upload</div>")
        if not job:
            return self.send(f"{crumb}<h1>Nothing running <span class=muted>for this card</span></h1>", code=404)
        if job["error"]:
            return self.send(f"{crumb}<h1>Upload failed</h1><div class=panel><p class=warn>{html.escape(job['error'])}"
                             f"</p></div><a class=pill href=/p/{p.id}>&larr; Back to the card</a>")
        if job["done"]:
            return self.send(f"{crumb}<h1 class=ok>Uploaded <span class=muted>to your Yoto library</span></h1>"
                             f"<div class=panel>To put it on a blank card: Yoto app &rarr; the playlist &rarr; &#8943; "
                             f"&rarr; Link to a card.</div><a class=pill href=/p/{p.id}>&larr; Back to the card</a>")
        self.send(f"{crumb}<h1>Uploading&hellip; <span class=muted>{html.escape(job['status'])}</span></h1>"
                  f"<p class=muted>This page refreshes by itself. You can leave it; the upload keeps going.</p>",
                  head="<meta http-equiv=refresh content=3>")

    def POST_p_delete(self, p, qs):
        if JOBS.get(p.id, {}).get("done") is False:
            return self.redirect(f"/p/{p.id}?err=" + urllib.parse.quote("An upload is running."))
        shutil.rmtree(p.dir)
        self.redirect("/")

    # -- OIDC login
    def GET_stats(self, qs):
        if OIDC_ISSUER and not self.user():
            return self.redirect("/login")
        if not Yoto.connected():
            return self.send("<p><a href=/yoto/connect>Connect your Yoto account</a> to see its stats.</p>")
        cards = [c for c in Yoto.call("GET", "/content/mine").get("cards", []) if not c.get("deleted")]
        media = lambda c: (c.get("metadata") or {}).get("media") or {}
        ours = {p.data.get("card_id"): p for p in Project.all() if p.data.get("card_id")}
        secs, byts = sum(media(c).get("duration") or 0 for c in cards), sum(media(c).get("fileSize") or 0 for c in cards)
        kpi = lambda v, k: f"<div class=panel><b>{v}</b><span class='muted sm'>{k}</span></div>"
        kpis = (kpi(len(cards), "playlists on Yoto") + kpi(f"{secs / 3600:.1f} h", "of audio")
                + kpi(size(byts), "uploaded") + kpi(sum(c.get("cardId") in ours for c in cards), "made here"))

        players = []
        try:
            devices = Yoto.call("GET", "/device-v2/devices/mine").get("devices", [])
        except RuntimeError as e:
            devices = None
            print("stats: devices:", e, flush=True)
        titles = {c.get("cardId"): c.get("title") for c in cards}
        for d in devices or []:
            try:
                st = Yoto.call("GET", f"/device-v2/{d['deviceId']}/status")
            except RuntimeError as e:  # this endpoint is deprecated by Yoto: show what devices/mine gave
                st = {}
                print("stats: status:", e, flush=True)
            bits = []
            if st.get("batteryLevelPercentage") is not None:
                power = {1: "on dock", 2: "on USB-C", 3: "on Qi dock"}.get(st.get("powerSource"), "")
                bits.append(f"<span>Battery {meter(st['batteryLevelPercentage'] / 100, 'battery', warn=False)} "
                            f"{st['batteryLevelPercentage']}%{' charging' if st.get('isCharging') else ''}"
                            f"{', ' + power if power else ''}</span>")
            if st.get("totalDiskSpaceBytes"):
                free, total = st.get("freeDiskSpaceBytes") or 0, st["totalDiskSpaceBytes"]
                bits.append(f"<span>Storage {meter(1 - free / total, 'storage used')} {size(free)} free of {size(total)}</span>")
            if st.get("wifiStrength") is not None:
                bits.append(f"<span>Wi-Fi {st['wifiStrength']} dB</span>")
            if st.get("temperatureCelcius") not in (None, "", "notSupported"):
                bits.append(f"<span>{html.escape(str(st['temperatureCelcius']))} &deg;C</span>")
            if st.get("userVolumePercentage") is not None:
                bits.append(f"<span>Volume {st['userVolumePercentage']}%</span>")
            if st.get("activeCard") and st["activeCard"] != "none":
                bits.append(f"<span>Playing {html.escape(titles.get(st['activeCard']) or 'a Yoto card')}</span>")
            seen = ago(st.get("updatedAt"))
            online = d.get("online", st.get("isOnline"))
            players.append(f"<div class='track stat'><div><b>{html.escape(d.get('name') or 'Player')}</b> "
                           f"<span class='status{' ok' if online else ''}'>{'online' if online else 'offline'}</span>"
                           f"<div class='meta muted'>{''.join(bits) or 'No status reported.'}"
                           f"{f'<span>updated {seen}</span>' if seen else ''}</div></div></div>")
        players = ("<p class=muted style=padding:1.4rem>Yoto didn't allow player info. "
                   "<a href=/yoto/connect>Reconnect Yoto</a> to grant it.</p>" if devices is None
                   else "".join(players) or "<p class=muted style=padding:1.4rem>No players on this account.</p>")

        rows = []
        for c in sorted(cards, key=lambda c: -(media(c).get("fileSize") or 0)):
            m, p = media(c), ours.get(c.get("cardId"))
            sec, b, seen = m.get("duration") or 0, m.get("fileSize") or 0, ago(c.get("updatedAt"))
            name = html.escape(c.get("title") or "Untitled")
            name = f"<a href=/p/{p.id}>{name}</a>" if p else name
            flag = ("<span class=status>empty</span>" if not sec and not m.get("hasStreams")
                    else "<span class='status warn'>nearly full</span>" if max(sec / MAX_CARD_S, b / MAX_CARD_BYTES) >= .9 else "")
            rows.append(f"<div class='track stat'><div>{name} {flag}<div class='meta muted'>"
                        f"<span>{meter(sec / MAX_CARD_S, 'length of the 5 h limit')} {fmt(sec)} of 5 h</span>"
                        f"<span>{meter(b / MAX_CARD_BYTES, 'size of the 500 MB limit')} {size(b)} of 500 MB</span>"
                        f"{f'<span>updated {seen}</span>' if seen else ''}"
                        f"</div></div></div>")
        self.send(f"<div class=eyebrow><a href=/>Cards</a> / Stats</div>"
                  f"<h1>Your Yoto account <span class=muted>at a glance</span></h1>"
                  f"<div class=kpis>{kpis}</div>"
                  f"<h2>Players</h2><div class=tracks>{players}</div>"
                  f"<h2 style=margin-top:2rem>Playlists</h2>"
                  f"<p class='muted sm'>Yoto has no account-wide storage limit, only per card: 5 hours and 500 MB, "
                  f"100 tracks. Bars show how full each playlist is.</p>"
                  f"<div class=tracks>{''.join(rows) or '<p class=muted style=padding:1.4rem>No playlists yet.</p>'}</div>")

    def GET_login(self, qs):
        if not OIDC_ISSUER:
            return self.send("<p>No login provider configured (OIDC_ISSUER).</p>", code=503)
        verifier, challenge = pkce()
        state, nonce = secrets.token_urlsafe(16), secrets.token_urlsafe(16)
        self.set_cookie("o", sign({"state": state, "nonce": nonce, "v": verifier, "exp": time.time() + 600}, self.key), 600)
        self.redirect(oidc_conf()["authorization_endpoint"] + "?" + urllib.parse.urlencode({
            "response_type": "code", "client_id": OIDC_CLIENT_ID, "redirect_uri": BASE_URL + "/auth/callback",
            "scope": "openid profile email", "state": state, "nonce": nonce,
            "code_challenge": challenge, "code_challenge_method": "S256"}))

    def GET_auth_callback(self, qs):
        o = unsign(self.cookie("o"), self.key)
        if not o or qs.get("state") != o["state"] or "code" not in qs:
            return self.send("<p>Login expired or was refused. <a href=/login>Try again</a></p>", code=400)
        basic = base64.b64encode(f"{urllib.parse.quote(OIDC_CLIENT_ID)}:{urllib.parse.quote(OIDC_CLIENT_SECRET)}".encode())
        tok = http("POST", oidc_conf()["token_endpoint"], headers={"Authorization": "Basic " + basic.decode()}, form={
            "grant_type": "authorization_code", "code": qs["code"], "redirect_uri": BASE_URL + "/auth/callback",
            "code_verifier": o["v"]})
        c = check_id_token(jwt_claims(tok["id_token"]), OIDC_ISSUER, OIDC_CLIENT_ID, o["nonce"])
        name = c.get("name") or c.get("preferred_username") or c.get("email") or c["sub"]
        self.set_cookie("o", "", 0)
        self.set_cookie("s", sign({"sub": c["sub"], "name": name, "exp": time.time() + SESSION_DAYS * 86400}, self.key),
                        SESSION_DAYS * 86400)
        self.redirect("/")

    def GET_logout(self, qs):
        self.set_cookie("s", "", 0)
        self.redirect("/")

    # -- Yoto account
    def GET_yoto_connect(self, qs):
        if not self.user():
            return self.redirect("/login")
        if not YOTO_CLIENT_ID:
            return self.send("<p>YOTO_CLIENT_ID is not set.</p>", code=503)
        verifier, challenge = pkce()
        state = secrets.token_urlsafe(16)
        self.set_cookie("y", sign({"state": state, "v": verifier, "exp": time.time() + 600}, self.key), 600)
        self.redirect(YOTO_AUTH + "/authorize?" + urllib.parse.urlencode({
            "audience": YOTO_API, "scope": YOTO_SCOPES, "response_type": "code", "client_id": YOTO_CLIENT_ID,
            "code_challenge": challenge, "code_challenge_method": "S256", "redirect_uri": BASE_URL + "/yoto/callback",
            "state": state}))

    def GET_yoto_callback(self, qs):
        y = unsign(self.cookie("y"), self.key)
        if not self.user() or not y or qs.get("state") != y["state"] or "code" not in qs:
            return self.send("<p>Yoto login expired or was refused. <a href=/yoto/connect>Try again</a></p>", code=400)
        tok = http("POST", YOTO_AUTH + "/oauth/token", form={
            "grant_type": "authorization_code", "client_id": YOTO_CLIENT_ID, "code": qs["code"],
            "code_verifier": y["v"], "redirect_uri": BASE_URL + "/yoto/callback"})
        if not tok.get("refresh_token"):
            return self.send("<p class=warn>Yoto gave no refresh token: is offline_access allowed for the app?</p>", code=400)
        Yoto.save(tok)
        self.set_cookie("y", "", 0)
        self.redirect("/")


def self_check():
    assert sorted(["Track 10", "track 2", "Track 1"], key=natural) == ["Track 1", "track 2", "Track 10"]
    assert plan_tracks([], 90, max_len=100) == [("Part", 0.0, 90)]
    assert plan_tracks([], 90, title="Song", max_len=100)[0][0] == "Song"
    t = plan_tracks([("A", 0, 100), ("B", 100, 250)], 250, max_len=100)
    assert [x[0] for x in t] == ["A", "B, part 1 of 2", "B, part 2 of 2"] and t[-1][2] == 250, t
    # 50 min at 320 kbit/s is 120 MB: must be cut in two for the 100 MB limit even though it's under 60 min
    assert len(plan_tracks([("C", 0, 3000)], 3000, bitrate=320_000)) == 2
    assert tracks_n(1) == "1 track" and tracks_n(2) == "2 tracks"
    assert parse_time("1:02:03") == 3723 and parse_time("12:30") == 750 and parse_time("90") == 90
    assert safe_name("../../etc/passwd") == "passwd" and safe_name("a/b.M4B") == "b.m4b"
    k = b"k" * 32
    assert unsign(sign({"a": 1, "exp": time.time() + 9}, k), k)["a"] == 1
    assert unsign(sign({"a": 1, "exp": time.time() - 1}, k), k) is None
    assert unsign(sign({"a": 1, "exp": time.time() + 9}, k) + "0", k) is None
    good = {"iss": "https://id", "aud": "c", "nonce": "n", "exp": time.time() + 60, "sub": "u"}
    assert check_id_token(good, "https://id", "c", "n")
    for bad in ({"iss": "https://evil"}, {"aud": "x"}, {"nonce": "m"}, {"exp": 1}):
        try:
            check_id_token({**good, **bad}, "https://id", "c", "n")
            raise AssertionError(bad)
        except ValueError:
            pass
    body = build_content("T", [{"title": "One"}], [{"transcodedSha256": "abc", "transcodedInfo": {"channels": 2}}],
                         ["ic"], None, None)
    tr = body["content"]["chapters"][0]["tracks"][0]
    assert tr["trackUrl"] == "yoto:#abc" and tr["channels"] == "stereo" and tr["display"]["icon16x16"] == "yoto:#ic"
    assert "duration" not in tr
    icons = [{"title": "Dragon", "publicTags": ["fantasy"]}, {"title": "Cat", "publicTags": ["animal"]}]
    assert search_icons(icons, "fant") == icons[:1] and search_icons(icons, "") == icons


if __name__ == "__main__":
    self_check()
    if "--check" in sys.argv:
        sys.exit(print("ok"))
    App.key = _key()
    PROJECTS.mkdir(parents=True, exist_ok=True)
    host, port = ENV("HOST", "127.0.0.1"), int(ENV("PORT", "8077"))
    print(f"listening on {host}:{port}  data={DATA}  base={BASE_URL}  "
          f"login={'on' if OIDC_ISSUER else 'off'}  yoto={'connected' if Yoto.connected() else 'not connected'}", flush=True)
    ThreadingHTTPServer((host, port), App).serve_forever()
