# yotomaxxing

Make your own **Yoto cards** from audio you already have.

[Yoto](https://yotoplay.com) players play audio from cards. A **Make Your Own (MYO)** card is a blank card that you
link to a playlist in your Yoto account. This app is a small web page you run at home that turns your audiobooks and
audio files into such a playlist:

1. Upload an audiobook (`.m4b`) or some audio files (`.m4a`, `.mp3`), or pick them from a folder on your server.
2. Tidy up the tracks: rename, reorder, split, merge, give each one a 16×16 pixel icon.
3. Design a card front and print it as a sticker for the blank card.
4. Press **Send to Yoto**. The playlist appears in your Yoto app, ready to link to a card.

It's one Python file using only the standard library, plus `ffmpeg`. No database, no build step.

| Your cards | A card's tracks |
|---|---|
| ![The home page with three cards](docs/home.png) | ![A card with six chapters, each with its own pixel icon](docs/card.png) |
| **Card designer** | **Library search** |
| ![Designing the card front at real size](docs/designer.png) | ![Finding a book in the library by typing a few letters](docs/library.png) |

*(The books, authors and pictures in these screenshots are made up.)*

## Quick start (on your own computer)

You need [Docker](https://docs.docker.com/get-docker/).

```bash
git clone https://github.com/NoosphereEnjoyer/yotomaxxing.git
cd yotomaxxing
docker build -t yotomaxxing .
docker run --rm -p 8077:8077 -v yotomaxxing-data:/data yotomaxxing
```

Open http://localhost:8077, press **New card** and drop in an audio file. Everything except sending to Yoto works
straight away, including downloading the finished tracks as a zip.

Without Docker: install a recent Python 3 and `ffmpeg`, then run `DATA=./data python3 app.py`.

## Sending cards to Yoto

The app talks to Yoto through Yoto's official developer API, so you need a (free) Yoto developer app once:

1. Sign in at https://dashboard.yoto.dev with your Yoto account and create an application.
   - **Type:** Public Client
   - **Callback URL:** `<the address you open the app at>/yoto/callback`, for example `http://localhost:8077/yoto/callback`
   - **Scopes:** `user:content:view`, `user:content:manage`, `user:icons:manage`, `family:devices:view`,
     `family:device-status:view`, `offline_access`
2. Copy the **client ID** and start the app with it, plus the address you open it at:

   ```bash
   docker run --rm -p 8077:8077 -v yotomaxxing-data:/data \
     -e YOTO_CLIENT_ID=your-client-id -e BASE_URL=http://localhost:8077 yotomaxxing
   ```
3. In the app, click **Connect your Yoto account** and sign in to Yoto.

Now every card has a **Send to Yoto** button. Sending again later updates the same playlist.
To put a playlist on a physical card: Yoto app → the playlist → ⋯ → **Link to a card** (Yoto's API can't do this part).

## Who can use it

There are two ways to run it:

- **No login (the default).** Anyone who can open the page can make cards, use the library and send to the
  connected Yoto account. Fine on a home network; **don't put it on the internet like this.**
- **With a login.** Set the `OIDC_*` variables below to use a single sign-on provider you already run (Pocket ID,
  Authelia, Authentik, Keycloak, ...). Then only logged-in people can pick from the library, see stats and send to
  Yoto. Create a confidential client there with callback `<your address>/auth/callback` and PKCE allowed, and restrict
  who may log in at the provider (for example an allowed group).

Either way, everyone shares the **one** connected Yoto account.

## Running it permanently (Docker Compose)

```yaml
services:
  yotomaxxing:
    build: https://github.com/NoosphereEnjoyer/yotomaxxing.git#main
    user: "1000:1000"
    ports: ["8077:8077"]
    volumes:
      - yotomaxxing-data:/data
      - /path/to/audiobooks:/library:ro     # optional, read-only
    environment:
      BASE_URL: https://yoto.example.com      # the address people open it at
      YOTO_CLIENT_ID: ${YOTO_CLIENT_ID}
      LIBRARY: /library                       # optional
      # optional login:
      # OIDC_ISSUER: https://id.example.com
      # OIDC_CLIENT_ID: ${OIDC_CLIENT_ID}
      # OIDC_CLIENT_SECRET: ${OIDC_CLIENT_SECRET}
    restart: unless-stopped
volumes:
  yotomaxxing-data:
```

Behind a reverse proxy, allow large uploads (audiobooks can be 1–2 GB) and long request times.

## Settings

| Variable | Default | What it does |
|---|---|---|
| `BASE_URL` | `http://127.0.0.1:8077` | The address people open the app at. Used for the Yoto and login callbacks. |
| `YOTO_CLIENT_ID` | empty | From the Yoto developer dashboard. Without it, sending to Yoto is off. |
| `LIBRARY` | empty | A folder of audio to pick from instead of uploading. Mount it read-only; it is never written to. |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | empty | Optional login. Leave empty for no login. |
| `DATA` | `/data` | Where cards, uploads and the Yoto token are kept. |
| `KEEP_DAYS` | `30` | Cards untouched this long are deleted from the app (the Yoto playlist stays). |
| `MAX_UPLOAD_MB` | `2000` | Largest single upload. |
| `HOME_URL` | empty | Optional link back to your dashboard, shown in the top bar. |
| `LABELS_URL` | empty | Optional link to a label-printer page; adds "Save & print sticker" to the card designer. |
| `HOST`, `PORT` | `127.0.0.1`, `8077` | Where it listens. The Docker image sets `HOST=0.0.0.0`. |

`DATA/yoto.json` holds your Yoto login token. Treat it like a password and back up the data volume if you care
about your cards.

## What it can do

- **Upload** `.m4b`, `.m4a` and `.mp3` files by drag and drop. A book's chapters become tracks; files without
  chapters become one track each. Anything too long for Yoto (over 60 min or ~95 MB) is cut into equal parts.
- **Library:** with `LIBRARY` set, a search box finds any book or file fzf-style (type letters in order, e.g.
  `hpstone`). "Add all" on a folder adds its files (CD1/CD2 subfolders included) in natural order.
- **Edit tracks:** rename, reorder, delete, merge neighbouring parts of the same file, split at the playhead or at a
  typed time, undo.
- **Icons:** a 16×16 pixel icon per track from the cover, your own picture, or Yoto's public icon library.
- **Card designer:** the card front at real size (54 × 85.6 mm), with picture, title, font, colours and icon.
  Download as PNG, print it, or use it as the playlist cover.
- **Stats:** your Yoto playlists against the per-card limits, and each player's battery, storage, Wi-Fi and what
  it's playing.
- **Limits:** warns about Yoto's MYO limits (100 tracks, 60 min per track, 5 h per card) and won't send a card over them.

## Development

```bash
python3 app.py --check     # quick self-check (also runs during the Docker build)
python3 test_fake.py       # end-to-end test against fake login and Yoto servers (needs ffmpeg)
```

[DEVELOPMENT.md](DEVELOPMENT.md) explains how the code is laid out and the Yoto API quirks worth knowing.

## Credits

Yoto API details come from https://yoto.dev and the open-source projects
[yoto-up](https://github.com/xkjq/yoto-up) and [yoto-library](https://github.com/steverice/yoto-library).
Not affiliated with Yoto.

## License

MIT, see [LICENSE](LICENSE).
