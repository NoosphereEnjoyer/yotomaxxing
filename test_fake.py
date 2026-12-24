#!/usr/bin/env python3
"""End-to-end test against a fake OIDC provider and a fake Yoto API (no network, no real accounts).

Makes a test audiobook with ffmpeg, starts app.py, logs in, connects "Yoto", uploads, checks the playlist JSON.
Run: python3 test_fake.py
"""
import base64
import hashlib
import http.cookiejar
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP, FAKE = "http://127.0.0.1:18077", "http://127.0.0.1:18078"
state = {"codes": {}, "refresh": "r0", "uploads": {}, "content": None, "refreshes": 0}


def jwt(claims):
    enc = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
    return f"{enc({'alg': 'none'})}.{enc(claims)}.sig"


class Fake(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, obj, code=200, location=None):
        self.send_response(code)
        if location:
            self.send_header("Location", location)
        body = json.dumps(obj).encode()
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        return self.rfile.read(int(self.headers.get("Content-Length", 0)))

    def do_GET(self):
        u = urllib.parse.urlparse(self.path)
        q = dict(urllib.parse.parse_qsl(u.query))
        if u.path == "/.well-known/openid-configuration":
            return self.reply({"authorization_endpoint": FAKE + "/authorize", "token_endpoint": FAKE + "/token"})
        if u.path in ("/authorize", "/yoto/authorize"):
            code = os.urandom(4).hex()
            state["codes"][code] = q
            return self.reply({}, 302, f"{q['redirect_uri']}?code={code}&state={q['state']}")
        if not self.headers.get("Authorization", "").startswith("Bearer at"):
            return self.reply({"error": "no bearer"}, 401)
        if u.path == "/api/media/displayIcons/user/yoto":
            return self.reply({"displayIcons": [{"mediaId": "dragon1", "title": "Dragon", "publicTags": ["fantasy"],
                                                 "url": "https://icons.example/dragon.png"}]})
        if u.path == "/api/content/mine":
            media = lambda d, b: {"metadata": {"media": {"duration": d, "fileSize": b}}}
            return self.reply({"cards": [
                {"cardId": "card1", "title": "My Card", "updatedAt": "2026-01-01T00:00:00.000Z", **media(180, 3_000_000)},
                {"cardId": "big", "title": "Big <Book>", **media(17_000, 480_000_000)},
                {"cardId": "nil", "title": "Empty one", **media(0, 0)},
                {"cardId": "gone", "title": "Deleted one", "deleted": True, **media(60, 1)}]})
        if u.path == "/api/device-v2/devices/mine":
            if not state.get("device_scope"):  # an old connection without the device scopes
                return self.reply({"error": "insufficient scope"}, 403)
            return self.reply({"devices": [{"deviceId": "d1", "name": "Kitchen", "online": True},
                                           {"deviceId": "d2", "name": "Mini", "online": False}]})
        if u.path == "/api/device-v2/d1/status":
            return self.reply({"batteryLevelPercentage": 95, "isCharging": True, "powerSource": 2,
                               "freeDiskSpaceBytes": 20_000_000_000, "totalDiskSpaceBytes": 32_000_000_000,
                               "wifiStrength": -55, "temperatureCelcius": 31, "userVolumePercentage": 40,
                               "activeCard": "big", "updatedAt": "2026-01-01T00:00:00.000Z"})
        if u.path == "/api/media/transcode/audio/uploadUrl":
            uid = q["sha256"][:8]
            state["uploads"][uid] = {"polls": 0, "sha": q["sha256"]}
            return self.reply({"upload": {"uploadId": uid, "uploadUrl": f"{FAKE}/put/{uid}"}})
        if u.path.startswith("/api/media/upload/"):
            up = state["uploads"][u.path.split("/")[4]]
            up["polls"] += 1
            if up["polls"] < 2:
                return self.reply({"transcode": {}})
            return self.reply({"transcode": {"transcodedSha256": "t" + up["sha"][:6],
                                             "transcodedInfo": {"duration": 60, "fileSize": up["size"], "channels": 1,
                                                                "format": "aac"}}})
        self.reply({}, 404)

    def do_PUT(self):
        uid = self.path.split("/")[-1]
        state["uploads"][uid]["size"] = len(self.body())
        self.reply({})

    def do_POST(self):
        u = urllib.parse.urlparse(self.path)
        if u.path in ("/token", "/yoto/oauth/token"):
            f = dict(urllib.parse.parse_qsl(self.body().decode()))
            if f["grant_type"] == "refresh_token":  # refresh tokens are single use, like Yoto's
                if f["refresh_token"] != state["refresh"]:
                    return self.reply({"error": "invalid_grant"}, 400)
                state["refreshes"] += 1
            else:
                q = state["codes"].pop(f["code"])
                ch = base64.urlsafe_b64encode(hashlib.sha256(f["code_verifier"].encode()).digest()).rstrip(b"=").decode()
                assert ch == q["code_challenge"], "PKCE mismatch"
                if u.path == "/token":
                    assert self.headers["Authorization"] == "Basic " + base64.b64encode(b"cid:csecret").decode()
                    return self.reply({"access_token": "x", "id_token": jwt({
                        "iss": FAKE, "aud": "cid", "nonce": q["nonce"], "exp": time.time() + 60, "sub": "u1",
                        "name": "Test User"})})
            state["refresh"] = "r" + os.urandom(3).hex()
            # expires within the app's 120 s margin, so every API call forces a refresh
            return self.reply({"access_token": "at" + jwt({"exp": time.time() + 60}), "refresh_token": state["refresh"]})
        if not self.headers.get("Authorization", "").startswith("Bearer at"):
            return self.reply({"error": "no bearer"}, 401)
        body = self.body()
        if u.path == "/api/media/displayIcons/user/me/upload":
            assert body[:4] == b"\x89PNG"
            if body[24:26] != b"\x08\x06":  # IHDR bit depth 8, colour type 6 (RGBA), like the real API demands
                return self.reply({"error": {"code": "bad-request",
                                             "message": "PNG Image must be in 24-bit RGBA colour format."}}, 400)
            state.setdefault("icons", []).append(body)
            return self.reply({"displayIcon": {"mediaId": f"icon{len(state['icons'])}"}})
        if u.path == "/api/media/coverImage/user/me/upload":
            state["cover_type"] = self.headers["Content-Type"]
            return self.reply({"coverImage": {"mediaUrl": "https://cover/1"}})
        if u.path == "/api/content":
            state["content"] = json.loads(body)
            return self.reply({"card": {"cardId": "card1"}})
        self.reply({}, 404)


def main():
    tmp = Path(tempfile.mkdtemp())
    meta = tmp / "meta.txt"
    meta.write_text(";FFMETADATA1\ntitle=Test Book\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=60000\ntitle=One\n"
                    "[CHAPTER]\nTIMEBASE=1/1000\nSTART=60000\nEND=120000\ntitle=Two\n")
    run = lambda *a: subprocess.run(["ffmpeg", "-y", "-v", "error", *map(str, a)], check=True)
    run("-f", "lavfi", "-i", "sine=d=120", "-i", meta, "-map_metadata", 1, "-map_chapters", 1, "-c:a", "aac",
        "-f", "mp4", tmp / "a.m4b")
    run("-f", "lavfi", "-i", "testsrc=s=200x200", "-frames:v", 1, tmp / "c.jpg")
    run("-i", tmp / "a.m4b", "-i", tmp / "c.jpg", "-map", 0, "-map", 1, "-c", "copy", "-disposition:v:0", "attached_pic",
        "-f", "mp4", tmp / "Test Book.m4b")
    run("-f", "lavfi", "-i", "sine=d=20:frequency=880", "-c:a", "libmp3lame", tmp / "song.mp3")
    lib = tmp / "library" / "Some Author" / "Long Book"
    (lib / "CD1").mkdir(parents=True)
    (lib / "CD2").mkdir()
    for f in ("CD1/Track 2.mp3", "CD1/Track 10.mp3", "CD2/Track 1.mp3"):
        run("-f", "lavfi", "-i", "sine=d=5", "-c:a", "libmp3lame", lib / f)
    (tmp / "outside.mp3").write_bytes((tmp / "song.mp3").read_bytes())
    run("-f", "lavfi", "-i", "color=red:s=64x64", "-frames:v", 1, tmp / "red.png")

    threading.Thread(target=ThreadingHTTPServer(("127.0.0.1", 18078), Fake).serve_forever, daemon=True).start()
    env = {**os.environ, "DATA": str(tmp / "data"), "BASE_URL": APP, "PORT": "18077",
           "OIDC_ISSUER": FAKE, "OIDC_CLIENT_ID": "cid", "OIDC_CLIENT_SECRET": "csecret", "YOTO_CLIENT_ID": "ycid",
           "YOTO_AUTH": FAKE + "/yoto", "YOTO_API": FAKE + "/api", "LIBRARY": str(tmp / "library"), "LABELS_URL": "https://labels.example/"}
    app = subprocess.Popen([sys.executable, Path(__file__).with_name("app.py")], env=env)
    try:
        time.sleep(1)
        op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def req(path, data=None, method=None, headers=None):
            r = urllib.request.Request(APP + path, data=data, method=method, headers=headers or {})
            return op.open(r).read()

        get = lambda path, data=None: req(path, data).decode()
        put = lambda path, f: req(path, Path(f).read_bytes(), "PUT").decode()
        post = lambda path, form: get(path, urllib.parse.urlencode(form).encode())

        # new card, upload a chaptered m4b with cover and an mp3 without chapters
        page = post("/new", {"title": ""})
        pid = page.split("/p/")[1][:12]
        P = f"/p/{pid}"
        assert put(f"{P}/source?name=Test%20Book.m4b", tmp / "Test Book.m4b") == "ok"
        assert put(f"{P}/source?name=song.mp3", tmp / "song.mp3") == "ok"
        try:
            req(f"{P}/source?name=evil.m4b", b"not audio", "PUT")
            raise AssertionError("junk accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 400
        page = get(P)
        assert "value='Test Book'" in page and "3 tracks" in page, page   # title from the first file
        assert "value='One'" in page and "value='Two'" in page and "value='song'" in page

        # edits: split track 1 at 0:20, merge it back, move song to the top, rename, delete
        page = post(f"{P}/edit?op=split&i=0", {"at0": "0:20"})
        assert "4 tracks" in page and "One (2)" in page
        page = post(f"{P}/edit?op=merge&i=0", {})
        assert "3 tracks" in page and "One (2)" not in page
        page = post(f"{P}/edit?op=delete&i=2", {})
        assert "2 tracks" in page and "Deleted “song”." in page and "/undo" in page
        page = post(f"{P}/undo", {})
        assert "3 tracks" in page and "value='song'" in page
        assert "merged" in post(f"{P}/edit?op=merge&i=1", {}).lower()          # Two + song: different files
        page = post(f"{P}/edit?op=up&i=2", {})
        page = post(f"{P}/edit?op=up&i=1", {})
        assert page.index("value='song'") < page.index("value='One'")
        page = post(f"{P}/save", {"title": "My Card", "t0": "Song", "t1": "One", "t2": "Two"})
        assert "value='My Card'" in page and "value='Song'" in page
        assert "Split time must be inside" in post(f"{P}/edit?op=split&i=0", {"at0": "9:99:99"})

        # icons: Yoto library needs login; own image works without
        assert "connect Yoto to search" in get(f"{P}/icons?i=0")
        assert put(f"{P}/iconfile?i=0&name=red.png", tmp / "red.png") == "ok"
        assert "/img?f=icons/" in get(P)

        # audio preview supports ranges; cover replace; label page
        r = urllib.request.urlopen(urllib.request.Request(APP + f"{P}/audio?src=song.mp3", headers={"Range": "bytes=0-99"}))
        assert r.status == 206 and len(r.read()) == 100
        assert put(f"{P}/cover?name=red.png", tmp / "red.png") == "ok"
        assert "width:54.0mm" in get(f"{P}/label") and "width:50.0mm" in get(f"{P}/label?w=50&h=80")

        # cover designer: page, save a design (PNG + settings), label then prints the design
        assert "<canvas id=c width=638 height=1011>" in get(f"{P}/design")
        # sticker button: saves, then opens the label printer page with this design to import
        assert (f"save(&quot;https://labels.example/?yoto=http%3A%2F%2F127.0.0.1%3A18077{P.replace('/', '%2F')}%2Fimg%3Ff%3Ddesign.png&quot;)"
                in get(f"{P}/design"))
        for page in (get(P), get(f"{P}/design"), get(f"{P}/icons?i=0")):   # every upload goes through a drop zone
            assert "class='drop" in page and "up(this" not in page
        st = urllib.parse.quote(json.dumps({"title": "</script><b>x", "pos": "top"}))
        try:
            req(f"{P}/design?state={st}", b"GIF89a", "PUT")
            raise AssertionError("non-PNG design accepted")
        except urllib.error.HTTPError as e:
            assert e.code == 400
        assert req(f"{P}/design?cover=1&state={st}", (tmp / "red.png").read_bytes(), "PUT") == b"ok"
        page = get(f"{P}/design")
        assert '"pos": "top"' in page and "</script><b>" not in page   # settings come back, safely escaped
        assert "from your design" in get(f"{P}/label") and "img?f=design.png" in get(f"{P}/label")
        assert "img?f=design.png" in get("/") and "Edit the card cover" in get(P)

        # zip download, no login
        z = urllib.request.urlopen(APP + f"{P}/download").read()
        assert z[:2] == b"PK" and b"01 - Song.mp3" in z and b"02 - One.m4a" in z and b"cover.jpg" in z

        # login, connect Yoto, pick a library icon for track 2, upload
        assert "Log in to send to Yoto" in get(P)
        try:
            get(f"{P}/library")
            raise AssertionError("library open without login")
        except urllib.error.HTTPError as e:
            assert e.code == 403
        assert "Test User" in get("/login")
        assert "Yoto account connected" in get("/yoto/connect")

        # library: a second card from a folder of mp3s, in natural order, linked not copied
        L = "/p/" + post("/new", {"title": ""}).split("/p/")[1][:12]
        assert f"href={L}/library" in get(L)
        assert "Some Author" in get(f"{L}/library")
        idx = json.loads(get(f"{L}/library?index=1"))  # the search box's index: folders with counts, then files
        assert ["Some Author/Long Book", 3] in idx and ["Some Author/Long Book/CD1/Track 10.mp3", None] in idx, idx
        assert "id=q" in get(f"{L}/library?dir=Some%20Author")
        page = get(f"{L}/library?dir=Some%20Author")
        assert "Long Book" in page and "3 audio files" in page
        page = post(f"{L}/library?path=Some%20Author/Long%20Book", {})
        vals = [v for v in page.split("value='")[2:5]]
        assert [v.split("'")[0] for v in vals] == ["Track 2", "Track 10", "Track 1"], vals
        assert all(f.is_symlink() for f in (tmp / "data/projects" / L[3:] / "sources").iterdir())
        for bad in ("../outside.mp3", "/etc/passwd", ""):
            assert "No audio files there" in post(f"{L}/library?path={urllib.parse.quote(bad)}", {}), bad
        try:
            get(f"{L}/library?dir=..")
            raise AssertionError("library escape")
        except urllib.error.HTTPError as e:
            assert e.code == 404
        post(f"{L}/delete", {})
        assert (lib / "CD1/Track 2.mp3").exists()  # deleting the card leaves the library alone
        assert "dragon.png" in get(f"{P}/icons?i=1&q=fant")
        post(f"{P}/icon?i=1", {"v": json.dumps({"yoto": "dragon1", "url": "https://icons.example/dragon.png"})})
        page = get(f"{P}/upload", b"")
        for _ in range(60):
            if "Uploading" not in page:
                break
            time.sleep(1)
            page = get(f"{P}/job")
        assert "Uploaded" in page, page
        c = state["content"]
        assert c["title"] == "My Card" and c["metadata"]["cover"]["imageL"] == "https://cover/1"
        assert state["cover_type"] == "image/png"  # the design went up as the playlist cover
        page = get("/stats")  # account stats: deleted cards left out, own cards linked, players need the new scopes
        assert "Reconnect Yoto</a> to grant it" in page and "Deleted one" not in page, page
        assert ">3</b>" in page and "4.8 h" in page and "483 MB" in page and ">1</b><span class='muted sm'>made here" in page
        assert f"<a href={P}>My Card</a>" in page and "Big &lt;Book&gt;" in page and "nearly full" in page
        assert "<span class=status>empty</span>" in page
        state["device_scope"] = True
        page = get("/stats")
        assert "Kitchen" in page and "95% charging, on USB-C" in page and "20.0 GB free of 32.0 GB" in page, page
        assert "Playing Big &lt;Book&gt;" in page and "Mini" in page and "No status reported" in page
        assert page.count("class='fill hot'") == 2  # the nearly full card's two bars, not the 95 % battery
        chs = c["content"]["chapters"]
        assert [ch["title"] for ch in chs] == ["Song", "One", "Two"]
        icons = [ch["display"]["icon16x16"] for ch in chs]
        assert icons[1] == "yoto:#dragon1" and icons[0] != icons[2] and all(i.startswith("yoto:#icon") for i in icons[::2])
        assert len(state["icons"]) == 2  # own icon + cover icon, each uploaded once
        assert chs[0]["tracks"][0]["trackUrl"].startswith("yoto:#t")
        assert state["refreshes"] >= 2, "refresh token rotation was not exercised"

        # uploading again updates the same playlist
        assert "Update on Yoto" in get(P)
        get(f"{P}/upload", b"")
        for _ in range(60):
            if "Uploaded" in get(f"{P}/job"):
                break
            time.sleep(1)
        assert state["content"]["cardId"] == "card1"

        # path tricks are refused
        for bad in ("/p/../../etc", f"{P}/img?f=../project.json", f"{P}/audio?src=../project.json"):
            try:
                urllib.request.urlopen(APP + bad)
                raise AssertionError(bad)
            except urllib.error.HTTPError as e:
                assert e.code == 404, (bad, e.code)
        post(f"{P}/delete", {})
        assert "My Card" not in get("/")
        # without OIDC: no login, the one local user can connect Yoto
        env2 = {k: v for k, v in env.items() if not k.startswith("OIDC_")}
        app2 = subprocess.Popen([sys.executable, Path(__file__).with_name("app.py")],
                                env={**env2, "PORT": "18076", "DATA": str(tmp / "data2"), "BASE_URL": "http://127.0.0.1:18076"})
        try:
            time.sleep(1)
            home = urllib.request.urlopen("http://127.0.0.1:18076/").read().decode()
            assert "Log in" not in home and "Log out" not in home and "/yoto/connect" in home, home
        finally:
            app2.terminate()
        print("ok")
    finally:
        app.terminate()


if __name__ == "__main__":
    main()
