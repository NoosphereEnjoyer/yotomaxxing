# Development notes

How the app is built, the conventions it follows, and what the Yoto API does that the docs don't tell you.
The [README](README.md) covers what it does and how to run it.

## Layout

One file, `app.py` (~1,800 lines), Python standard library + the `ffmpeg`/`ffprobe` binaries. No framework, no
JS build, no database. In order:

| Lines (approx.) | What |
|---|---|
| top | config from env, MYO limits (`MAX_*`), card size |
| helpers | `natural` sort, `lib_*` (library: path guard, audio scan, search index), `plan_tracks` (cut chapters to fit limits), `probe`/`ffmpeg`/`export_track`, `pixel_icon`, small formatters |
| `class Project` | one card = `DATA/projects/<12 hex>/`: `project.json`, `sources/` (uploads or symlinks into the library), `icons/`, cover files |
| OIDC + signing | `http()` urllib wrapper (raises `RuntimeError` with status), PKCE, id_token checks, HMAC-signed cookies |
| `class Yoto` | one shared account; token file, refresh (refresh tokens are single-use: always save the new one), `call()`, icon-library cache |
| upload | `upload_audio`, `build_content`, `upload_job` (background thread per card, progress in `JOBS`) |
| `PAGE` | the HTML shell + all CSS. **A `str.format` template: CSS braces are doubled `{{ }}`** |
| `UPLOAD_JS`, `LIB_JS`, `EDITOR_JS` | plain strings (single braces), appended to the pages that need them |
| `class App` | `BaseHTTPRequestHandler`. Routing is by name: `GET /p/<id>/design` → `GET_p_design(p, qs)`, `POST /new` → `POST_new(qs)` |
| `self_check()` | `python3 app.py --check`, runs at image build |

`project.json` keys: `title`, `tracks` (`[{title, src, start, end, icon}]`, seconds into a source file),
`sources` (file → probe info), `card_id` (Yoto cardId once uploaded; re-upload updates it), `undo` (one snapshot of
`tracks`), `design` / `cover_design` (card designer state).

## Conventions

- Keep it one file and stdlib-only. Smallest change that works; no new dependencies.
- Page handlers build HTML with f-strings; everything user- or Yoto-supplied goes through `html.escape`.
  Tests feed `</script><b>x` and `Big <Book>` titles to catch misses.
- Uploads are raw `PUT` bodies streamed to disk (no multipart). `finish_body()` drains unread bodies, otherwise
  browsers see a reset and resend a refused upload.
- Paths from the browser: `safe_name()` for file names, `lib_path()` for library paths (refuses anything that
  resolves outside `LIBRARY`). The library is only ever read; deleting a card removes symlinks, not files.
- Design: dark teal theme from `house-style.css` (inlined at startup), card-shaped tiles, soft phosphor glow (wide bloom + 1 px dark edge on glowing text;
  gradient-clipped text uses `filter: drop-shadow`, never `text-shadow`). Respect `prefers-reduced-motion`.
  New pages reuse `.panel`, `.tracks`/`.track`, `.pill`, `.status`, `.cta`, `.fill` (meter bar).

## Yoto API gotchas (learned the hard way)

- Icon upload (`/media/displayIcons/user/me/upload`) only takes **8-bit RGBA PNG**. Our icons are 16-colour palette
  PNGs on disk; `upload_job` converts each with `ffmpeg -pix_fmt rgba` just before sending.
- Per-card limits only (100 tracks, 60 min / 100 MB per track, 5 h / 500 MB per card); there is no account quota.
- Linking a playlist to a physical card is not in the API (Yoto app → playlist → ⋯ → Link to a card).
- `/content/mine` has no track count; it needs `/content/{cardId}` per card.
- `/device-v2/{id}/status` is marked deprecated by Yoto; the stats page tolerates it failing. Firmware version is
  only in `/config`, which needs the `family:devices:manage` scope (write), so it is not shown.

## Testing

```bash
python3 app.py --check && python3 test_fake.py   # must print ok
```

`test_fake.py` starts fake OIDC + Yoto servers and the app on random-ish ports and drives the whole flow over HTTP.
When you add a Yoto call, add the endpoint to the fake (and make the fake as strict as the real API, like the RGBA
check). There is no browser test in the repo; check UI changes by hand.

## Ideas not done yet

- Paste images (Ctrl+V) into the picture drop zones.
- Merging tracks that come from different source files.
