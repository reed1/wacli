# wacli architecture

Three processes on two machines, joined by one TCP socket.

```
                              sgtent  (100.97.165.105, reached over Tailscale)
                     ┌───────────────────────────────────────────────┐
    WhatsApp  <──────┤  wacli-server        (Go, systemd --user)     │
    (whatsmeow)      │    messages.db  wacli.db  media/  transcribe  │
                     │    listens on TCP 100.97.165.105:3010         │
                     └────────────────────┬──────────────────────────┘
                                          │  newline-delimited JSON
                                          │  fan-out: every connected
                                          │  client gets every event
      this machine  ┌───────────────────┬─┴───────────────────┐
                    │                   │                     │
             ┌──────┴───────┐   ┌───────┴────────┐   ┌────────┴─────────┐
             │  wacli tui   │   │ wacli-notifier │   │ (ansible deploy  │
             │  (Textual)   │   │ systemd --user │   │  health check)   │
             └──────┬───────┘   └───────┬────────┘   └──────────────────┘
                    │                   │ AF_UNIX
kitty / rofi / mpv  │                   ▼
xclip       ▼          /tmp/rlocal/rworkspaces/sock
```

## Who is who

| Process | Where | Started by | Talks to |
|---|---|---|---|
| `wacli-server` | `sgtent:/home/reed/app/wacli/server` | `wacli-server.service` (systemd user, lingering enabled) | WhatsApp via whatsmeow; listens on `LISTEN_ADDR` |
| `wacli-notifier` | this machine, `notifier/main.py` | `wacli-notifier.service` (systemd user) | server socket; rworkspaces Unix socket |
| `wacli tui` | this machine, `tui/main.py` | you, in a kitty window of class `wacli-tui` | server socket; kitty/rofi/xclip/mpv/xdg-open |
| `wacli send` | this machine, `commands/send.py` | any script wanting to send one message | server socket, for one request/response |
| `wacli changes` | this machine, `commands/changes.py` | you, to see what was edited or deleted lately | server socket, for one request/response; `$PAGER` |

`scripts/print-sgtent-qr.py` SSHes to sgtent to re-pair WhatsApp. `ansible/playbooks/04b_deploy_prod/files/wait_for_wa_connected.py` is copied to the prod host at deploy time and opens the same socket just long enough to see one `connection_state` — it takes `host:port` on argv and deliberately shares no code with the clients here.

## Socket map

| From | To | Type | Address |
|---|---|---|---|
| TUI, notifier, `wacli send`, deploy check | server | TCP | `SERVER_HOST:SERVER_PORT` (`.env`) = `LISTEN_ADDR` on the server |
| notifier | rworkspaces | AF_UNIX | `/tmp/rlocal/rworkspaces/sock` |
| TUI | kitty | kitty remote control | `kitty @ launch`, for the Vim overlay |

The TUI's `.env` and the server's `.env` are different files with different keys: clients read `SERVER_HOST`/`SERVER_PORT`, the server reads `LISTEN_ADDR` (rendered by `ansible/playbooks/04b_deploy_prod/templates/env.j2`).

## The server socket protocol

Newline-delimited JSON in both directions on one long-lived connection. Inbound commands are capped at 32 MiB per line (`maxSocketLine`) so a base64 image fits.

**Server → client.** Most events are `{"type": ..., "data": ...}`, but `response` and `media` are flat — their fields sit at the top level, not under `data`. Clients have to know that.

| `type` | Payload | When |
|---|---|---|
| `connection_state` | `data: {connected, reason?}` | once on accept, then on every WhatsApp link change |
| `entries` | `data: {entries: [{kind, message\|call}]}` | reply to `get_entries` — last 50, oldest first |
| `message` | `data: Message` | a message was stored |
| `message_updated` | `data: Message` | an edit or delete rewrote a stored message |
| `call` | `data: Call` | incoming call offer |
| `response` | `request_id, success, error?` (flat) | ack for `send`/`reply`/`react`/`send_image` |
| `media` | `request_id, seq, data, done, error?` (flat) | 256 KiB base64 chunks answering `get_media` |
| `changes` | `data: {log_starts, changes: [Change], error?}` | reply to `get_changes` — oldest change first |

**Client → server.** Every action but `get_entries` and `get_changes` carries a `request_id` that comes back on the matching `response`.

| `action` | Fields |
|---|---|
| `get_entries` | — |
| `get_changes` | `since` (unix seconds) |
| `get_media` | `request_id`, `filename` |
| `send` | `request_id`, `chat_jid`, `text` |
| `reply` | `request_id`, `chat_jid`, `message_id`, `sender_jid`, `text` |
| `react` | `request_id`, `chat_jid`, `message_id`, `sender_jid`, `text` (empty removes the reaction) |
| `send_image` | `request_id`, `chat_jid`, `image_data` (base64 PNG) |

**Fan-out.** `entries`, `changes`, `response` and `media` go only to the connection that asked. `message`, `message_updated`, `call` and `connection_state` are broadcast to every entry in `socketConns`. So the TUI and the notifier receive byte-identical event streams — there is no per-client subscription or filtering.

Filtering happens once, server-side, before the row is inserted and broadcast (`server/messages.go`):

- status broadcasts (`@broadcast` JIDs) are dropped unless `INCLUDE_STATUS_MESSAGES=true`
- muted chats are dropped unless the message mentions you, replies to you, or is from you — unless `INCLUDE_MUTED_MESSAGES=true`
- a mention counts whether it names you or is `@all`; WhatsApp's mention-all carries no JID, so `@all` is matched in the text, and a typed `@all` counts too. The message's `mention` is `me`, `all` or empty — naming you wins when a message does both — and the TUI marks them `❗` and `📢` before the sender

## How each client uses the stream

|  | TUI | notifier |
|---|---|---|
| Framing | `asyncio.StreamReader.readline` | blocking `recv` + manual split on `\n` |
| Events consumed | all of them | `message` (skipping `is_from_me`) and `connection_state` |
| Sends commands | yes, all six | never — read-only |
| On disconnect | exits `75` | exits `1` |
| Restarted by | `wacli tui`, after a keypress or 10 min | systemd, after 10s |

Both import `SERVER_ADDR` and `enable_keepalive` from `shared/connection.py`. `wacli send` takes only `SERVER_ADDR`: it opens a connection, sends one command, waits for the ack under a timeout and exits, so it is never idle long enough for keepalive to have anything to say. That module exists because the two clients must agree on where the server is and how aggressively to probe a quiet connection; when they disagreed, one of them silently went stale (below). The notifier and `tui/main.py` are each started directly, so each puts the repo root on `sys.path` to reach it.

## Disconnect handling

A TCP connection whose peer disappears without sending a FIN — server restart, dropped Tailscale route, laptop suspend — stays `ESTABLISHED` on this side forever. Nothing arrives, no error is raised, and a blocking read never returns. `ss -tn` will happily show the socket as healthy on one end while the other end has no record of it at all.

`enable_keepalive` is the only thing that turns that into an error: after 60s idle the kernel probes, and 4 failed probes 15s apart (or an immediate RST from a peer that no longer knows the connection) surfaces as a read error. Detection takes roughly one to two minutes.

Recovery is per-client, and deliberately different:

- **notifier** — exits 1, systemd restarts it 10s later, and it reconnects. Self-healing, no interaction.
- **TUI** — exits `EXIT_DISCONNECTED` (75). A refused connection means sgtent answered but nothing listens on the port, which only lasts once the server has exited with 2, so that message adds a pointer to `rs bump-wm`. `wacli tui` runs the TUI as a child process and treats only that code as "restart": it waits for a keypress or 10 minutes, whichever comes first, and re-runs. A server that is still unreachable makes the new run exit `75` too, so an unattended window retries every 10 minutes until it gets back in. Any other exit code falls through to `pause-if-error`, which holds the window open so the failure can be read. Restarting re-runs `get_entries`, so messages missed while the socket was dead come back.

The TUI does not reconnect in place. Its whole view is built from one `get_entries` snapshot plus the live stream, so a reconnect would have to reconcile the two; a restart gets the same result for free.

> This is what a stale TUI looked like: the notifier kept flagging new messages while the TUI sat on a message list hours out of date. Both were connected to the same broadcast — but the notifier had keepalive and a supervisor, and the TUI had neither.

## Server-side storage

Everything lives in the server's working directory, `/home/reed/app/wacli/server`:

- `wacli.db` — whatsmeow's device/session store. Deleting it means re-pairing. Also opened read-only to answer "is this chat muted?"
- `messages.db` — `messages` and `calls`. Both are capped at a maximum entry count and trimmed back down once they pass it (`maxEntries`/`trimToCount` in `server/main.go`), so this is a rolling window, not an archive.
- `events/` — the event log (below)
- `media/` — images and video, named by content hash and extension. Files belonging to trimmed messages are deleted with them. The TUI never reads this directory; it asks for `get_media` and writes chunks into `/tmp/rlocal/wacli/`, via a `.part` file renamed on completion. Server filenames are stable UUIDs, so `fetch_media` treats an existing local file as a finished download and skips the transfer.

## Yanking an image

`y` on an image message with text opens a rofi dmenu offering **Copy image** or **Copy text**. If the text is empty or whitespace, it copies the image directly and shows a “Copied image” notification. Copy image downloads the media if needed, converts it to PNG, and passes the image bytes to `xclip -selection clipboard -t image/png -i`, so image paste targets (including `wacli` image sending) can read it. Copy text copies the message caption. Cancelling leaves the clipboard unchanged. Other messages, including videos, copy text directly.

- voice notes — `$TMPDIR/wacli-voice`, not configurable: they are scratch files, deleted after 5 days. `TRANSCRIPTION_SCRIPT` transcribes them — only in one-to-one chats, never in groups — and the text is written back onto the message row, which then goes out as `message_updated`.

## The event log

Every event whatsmeow hands `handleEvent` is appended, verbatim, to `events/<day>.jsonl` in the server's working directory — one JSON object per line, before any filtering. Seven filenames cycle (`mon.jsonl` … `sun.jsonl`) and the first write of a day truncates the file it lands in, so the log carries the past week and stops there. Which day an existing file belongs to is read from its mtime, not remembered in the process, so a restart part-way through a day appends rather than wiping what is already recorded.

Two kinds of record share the stream:

| `kind` | `event` | `data` |
|---|---|---|
| `event` | the Go type, e.g. `*events.Message` | the event as whatsmeow delivered it |
| `verdict` | — | what `handleMessage` made of a message event |

A payload `encoding/json` cannot encode lands anyway, with `marshal_error` and a `%+v` `dump` in place of `data`.

The verdict is the diagnostic half. One is written for every message event, whatever became of it, and it holds the inputs each filtering rule reads — `my_jid`/`my_lid`, `addressing_mode`, `context_info_found`, `mentioned_jid`, `group_mentions`, `participant`, `is_muted`, `is_archived` — beside the `decision` they produced (`stored`, `edit applied`, or the reason it was dropped). So a message that never reached the TUI names the rule that dropped it and the values that rule saw, without replaying the stream.

```
ssh sgtent jq -c 'select(.kind=="verdict")' app/wacli/server/events/mon.jsonl
ssh sgtent jq -c 'select(.kind=="verdict" and .data.decision!="stored")' app/wacli/server/events/mon.jsonl
ssh sgtent jq -c 'select(.event=="*events.Message")' app/wacli/server/events/mon.jsonl
```

`message_fields` names the fields the payload actually set, which is how a mention arriving on a message type `getContextInfo` does not reach shows up as `context_info_found: false` next to a populated field list.

`get_changes` reads the same log to answer "what was edited or deleted since then?". It reads every file on each request — the log is a few tens of MB — and joins each edit and revoke to the message it targets. Payloads go back through protojson rather than `encoding/json`, because a protobuf oneof is written as a nested Go field name that `encoding/json` cannot read back. The original's text comes from the log when it is there, from `messages.db` when it predates the log (`source: store`), and is `missing` when neither has it; status deletions are left out. `log_starts` is the oldest record, so `wacli changes` can say when the window reaches further back than the log does — which a `7d` window always will, by up to a day, since the first write of a day empties that day's file from a week ago.

[digging-the-event-log.md](digging-the-event-log.md) has the procedure for tracing one message back through it — deletions, the UTC/WIB offset that decides which day's file to open, and resolving a chat or sender name.

## Operations

```
ansible-playbook -i ansible/inventory.yaml ansible/playbooks/04b_deploy_prod/main.yaml --tags push-server
ansible-playbook -i ansible/inventory.yaml ansible/playbooks/04c_deploy_local/main.yaml --tags push-notifier
rs bump-wm                                 # bump whatsmeow, commit, deploy the server, restart the notifier
python scripts/print-sgtent-qr.py          # re-pair WhatsApp
wacli send <chat_jid> 'text'               # send one message; "-" reads stdin
wacli changes 5h                           # edits and deletions in the last 5h, at most 7d
ssh sgtent journalctl --user -u wacli-server -f
journalctl --user -u wacli-notifier -f
tail -f /tmp/rlocal/wacli/wacli.log        # TUI event log
ssh sgtent tail -f app/wacli/server/events/$(date +%a | tr A-Z a-z).jsonl   # server event log
```

The prod playbook ends by running `wait_for_wa_connected.py` against `LISTEN_ADDR`, so a deploy fails loudly if the server comes back up without a working WhatsApp link. `wacli-server.service` sets `RestartPreventExitStatus=2`, which is the exit code the server uses for a permanent WhatsApp failure — the kind a restart cannot fix. The common one is `Client outdated (405)`: WhatsApp no longer accepts the client version baked into whatsmeow, and `rs bump-wm` (`scripts/rscripts/bump-wm`) is the fix. A logged-out device needs re-pairing instead.
