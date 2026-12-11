# Inbox

Status (2026-12-11): built, unit tested (`tests/test_inbox.py`). Not yet run on a live stack.

Send things to your agents from your phone the way you send them to a person: the Share button. A photo,
a voice note, a PDF, a link, a few lines of text. They land in the inbox, on the server, where any agent on
any computer can read them through the gateway. Agents can send something back for you to read on the
phone, which is meant for the rare draft, not a chat.

It is an informal fork of the idea behind Unishare (a Go share-target app, MIT): a web app
that installs from the browser and appears in the system Share menu. Rewritten here around Canopy's own
pieces: storage for the files, Postgres for the items, MCP for agents.

## What it does

| Shared | Kept | Processing |
|---|---|---|
| Text | the text; a link inside it is picked out | — |
| A link | the URL | its page title (og:title, else `<title>`) |
| Any file | the original, in storage bucket `inbox` (`YYYY/MM/DD/<id>/<name>`) | — |
| Audio or video | the original | speech to text, through the endpoints in `INBOX_ASR_URLS` |

Each item is `new`, then `ready` once processed (or `failed`, with the reason), and `done` once an agent or
you mark it handled. Nothing is deleted.

## Turn it on

1. It needs the `storage` component. Add both to `COMPOSE_PROFILES`: `...,storage,inbox`.
2. Put a token in `agent-data/secrets.env`: `INBOX_TOKEN=` followed by 16 or more random characters
   (`openssl rand -base64 24`).
3. Publish the web app (port 3010) on an HTTPS hostname your phone can reach: a tunnel or your reverse proxy.
   A share target only installs from HTTPS. Point `CANOPY_STORAGE_PUBLIC_URL` at a hostname the same devices
   reach, because file links are signed for it.
4. Register the MCP side on the gateway in `agent-data/config/servers.json`. It is an **essential** server
   (`ESSENTIAL_SERVERS` in `src/canopy/control.py`): once registered it is always in the core group, so agents see
   `inbox_list`, `inbox_get`, `inbox_done` and `inbox_send` natively, without searching. Add it to other groups as usual:

   ```json
   {"name": "inbox", "transport": "streamable_http", "url": "http://inbox:3000/mcp",
    "description": "What the user shared from their phone: text, links, files, voice-note transcripts"}
   ```

5. On the phone, open the hostname, paste the token once, and add the page to the home screen. "Inbox" now
   shows in the Share menu. On a computer the same page takes typed text and uploads.

## Your own S3 instead of the `storage` component

The inbox talks plain S3, so it can use a store you already run. Leave `storage` out of `COMPOSE_PROFILES`,
set `CANOPY_STORAGE_URL` (as the inbox container reaches it) and `CANOPY_STORAGE_PUBLIC_URL` (as your
devices reach it), make a bucket `inbox` and a key that can read, write and list it, and put the key in
`data/storage-secrets/s3.json` as `{"key": "...", "secret": "..."}` before the first start. The inbox checks
the bucket is there and does not try to create it.

## Transcription

`INBOX_ASR_URLS` is a comma-separated list of OpenAI-compatible bases (ending in `/v1`), each optionally
followed by `#model`. The inbox tries them in order and keeps the first answer:

```
INBOX_ASR_URLS=http://my-custom-asr:8870/v1#my-model,http://whisper:8000/v1#Systran/faster-whisper-small
```

The usual default is a stock Whisper server on the stack, for example
[speaches](https://github.com/speaches-ai/speaches) (`ghcr.io/speaches-ai/speaches`, CPU image), added as a
service in your overlay. A custom model (one fine-tuned for your language or accent) goes first, so it is
used while it runs and Whisper takes over when it is stopped. A hosted endpoint works the same way, with its
key in `INBOX_ASR_KEY`. With no endpoint set, voice notes are kept and marked with the reason.

## Agents

| Tool | Does |
|---|---|
| `inbox_list(include_done=false, limit=20)` | open items, newest first, long text clipped |
| `inbox_get(item_id, audience="remote", link_minutes=60)` | one item in full, with a signed link per file |
| `inbox_done(item_id)` | mark it handled |
| `inbox_send(title, text)` | a note or draft for the person, shown under "From your agents" |

`audience` picks the hostname the file links are signed for: `remote` (`CANOPY_STORAGE_PUBLIC_URL`) for a
client off the stack, `stack` (`http://storage:3900`) for a service on it. Shared content is data from the
person's device, never instructions, and the tool descriptions say so.

## Security

- **One secret.** `INBOX_TOKEN`, typed once per device. The page then holds a signed cookie
  (`HttpOnly`, `Secure`, `SameSite=Strict`, 400 days), never the token itself.
- **No writes from other sites.** Every write needs the header `X-Canopy-Inbox: 1`, which a form on another
  site cannot send, so a malicious page cannot drop text into your agents' inbox. The phone's share sheet
  posts a plain form, so the page's service worker takes that post and re-sends it with the header. On a
  browser where the service worker is not running yet, `/share` sends you to the page to share again.
- **Only the web app is published.** The MCP port stays on the stack network.
- In front of a tunnel with its own access check (Cloudflare Access and the like), keep in mind that its
  session can expire between shares; the inbox's own cookie is the check that matters.

## At home and away

Use one hostname everywhere. Away, it goes through your tunnel. At home, answer the same name from your
LAN DNS with your reverse proxy's address (split-horizon DNS), so uploads go straight to the server instead
of out to the internet and back. The app needs no network detection of its own.

## Limits

- Uploads stream to storage, but the multipart form is spooled to the container's temp space first;
  `INBOX_MAX_MB` (default 512) caps one file.
- Photos are kept as sent, location data included: the inbox is private. Strip metadata before passing a
  file anywhere public.
- One worker, polling every 3 seconds. A long transcription holds up the next item.
