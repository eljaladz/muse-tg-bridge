# Telegram rich messages

What Telegram offers for making bot messages richer, what this repo
adopts now, and what it deliberately leaves for later. Sources: the
official Bot API documentation (`core.telegram.org/bots/api`), checked
2026-12-01 (Bot API 10.5). Rich Messages arrived in Bot API 10.2
(July 2026) and were extended in 10.3–10.5.

There are three layers. They stack: start with layer 1, reach for
layer 2 only when plain text with formatting is not enough, and treat
layer 3 as a future option.

## Layer 1 — formatting inside `sendMessage` (adopted now)

`sendMessage` (and `editMessageText`) accept `parse_mode`:

- `HTML`: `<b>`, `<i>`, `<u>`, `<s>`, `<tg-spoiler>`, `<a href="...">`,
  `<code>`, `<pre language="...">`, `<blockquote>`,
  `<blockquote expandable>`. Entities can nest, except inside
  `<pre>` / `<code>`, and blockquotes cannot nest.
- `MarkdownV2`: `*bold*`, `_italic_`, `__underline__`,
  `~strikethrough~`, `||spoiler||`, `` `code` ``, fenced code blocks,
  `>quote`, `[text](url)`. 18 characters must be backslash-escaped,
  which is why HTML is the safer default for generated text.

Use it through the poller scripts:

```bash
python3 scripts/telegram.py send <chat_id> "<b>Done.</b> See <code>main.py</code>" --parse-mode HTML
python3 scripts/telegram.py edit <chat_id> <message_id> "<b>Done.</b>" --parse-mode HTML
```

Rules:

- Escape anything that comes from the user (or from tool output) before
  wrapping it in tags: `&` → `&amp;`, `<` → `&lt;`, `>` → `&gt;`.
  An unescaped `<` in HTML mode makes the whole send fail.
- Keep replies short and scannable: a bold lead line, then the detail;
  `<pre>` for commands and code, `<blockquote>` for quoted text.
- The step-log bubble (see `docs/cron-task.md`) stays plain text with
  no parse mode: one emoji-prefixed action line per step, no markup.
  Formatting there adds noise to a log.
- Link previews still apply: any bare URL in the text gets a preview
  card unless `link_preview_options` disables it (not exposed by the
  scripts yet; a bare URL is usually what you want).

Also available on `sendMessage` without any new code: `reply_markup`
(inline keyboards — callback, URL, copy-text, and other button types),
`message_effect_id` (private chats only), `protect_content`, and
`disable_notification`. The handler already answers `callback_query`
presses; inline buttons on replies are a later step, not a new system.

## Layer 2 — `sendRichMessage` markdown (adopted, for long answers)

`sendRichMessage` takes an `InputRichMessage`: exactly one of `blocks`,
`html`, or `markdown`, plus optional `media` and `is_rtl`. The variant
this bridge uses is `markdown`, and it is the one verified working live:

```json
{"chat_id": 12345, "rich_message": {"markdown": "## Bridge status\n\n| Tool | Cost |\n|---|---|\n| queue | free |"}}
```

It carries up to 32768 UTF-8 characters in one message and parses
standard Markdown server-side — headings, blockquotes, fenced code
blocks, task lists (`- [ ]`), and GFM pipe tables. A table does **not**
need a hand-built JSON `blocks` tree: writing

```
| Tool | Cost |
|---|---|
| queue | free |
```

inside the `markdown` string renders as a real table on clients that
support rich messages. The LLM writes Markdown as it normally would;
`send_smart` picks the transport.

The `blocks` variant is the lower-level form — a document tree, not
decorated text:

| Block | What it renders |
| --- | --- |
| `paragraph`, `heading` (size 1–6) | Text, section headings |
| `pre` (optional `language`) | Code block with syntax highlighting |
| `list` (items with optional checkboxes, ordered labels `1`/`a`/`A`/`i`/`I`) | Bulleted / numbered / checklist |
| `blockquote`, `expandable_blockquote`, `pullquote` | Quotes; the expandable one hides its tail until tapped |
| `table` (`is_bordered`, `is_striped`, `is_compact`) | A real table |
| `details` (`summary` + `blocks`, `is_open`) | Collapsible section |
| `divider`, `footer` | Horizontal rule, small footer text |
| `anchor` / `anchor_link`, `reference` / `reference_link` | In-message links and footnotes |
| `buttons` (1–8 `RichMessageButton` per row: `url`, `callback_data`, `web_app`, `login_url`, `copy_text`, styles `primary` / `success` / `danger` / `link`) | Inline buttons inside the message body |
| `photo`, `video`, `animation`, `audio`, `voice_note`, `document` | Media blocks with captions |
| `collage`, `slideshow` | Grouped media |
| `map` (center + zoom, width/height) | An embedded map |
| `mathematical_expression` (LaTeX) | Rendered math |
| `thinking` | Draft-only placeholder, see layer 3 |

Rich text inside blocks (`RichText`) adds `subscript`,
`superscript`, `marked`, `date_time`, `text_mention`, `mention`,
`hashtag`, `cashtag`, `bot_command`, `email_address`,
`phone_number`, `bank_card_number`, `ton_address`, and custom emoji.

An earlier version of this document showed a hand-written `blocks`
payload for a heading, a `pre`, and a `details` section. That payload
was rejected live with `RICH_MESSAGE_CONTENT_REQUIRED` — the shape as
authored was not accepted — which is why the bridge does not use
`blocks` for model output. Reach for it only with a payload verified
against the live API; otherwise express the same thing in Markdown.

### The delivery ladder in `send_smart`

`scripts/telegram.py send` picks the transport by size and content:

| Text | Transport |
| --- | --- |
| ≤ 4000 characters, no Markdown that needs the rich parser | one `sendMessage` |
| ≤ 4000 characters with a GFM table, task list, or code fence | `sendRichMessage` `{"markdown": ...}` |
| 4001–32768 characters | `sendRichMessage` `{"markdown": ...}` — one message, no `(1/N)` parts |
| rich send rejected (rate limit, unsupported client, API error) | paragraph-aware chunks of ≤ 4000 through `sendMessage`, suffixed `(i/N)`, up to 8 |
| > 32768 characters, or more than 8 chunks | written to `files/outgoing/<unix_ts>_reply.md` and sent as a document |

A failed rich send logs `rich send failed` to stderr and continues down
the ladder; it never fails the turn. `parse_mode=HTML` skips the rich
rung, because HTML tags are not Markdown.

Use it through the poller scripts — `send` applies the ladder itself:

```bash
python3 scripts/telegram.py send <chat_id> "<text>"
```

For a hand-built rich payload, `send-rich` takes a JSON file holding the
`rich_message` object (`{"markdown": "..."}` or a verified `blocks`
tree):

```bash
python3 scripts/telegram.py send-rich <chat_id> rich.json
```

When not to: short plain replies, the step-log bubble, and anything
where a plain message is clearer. A rich message is one message; it does
not replace the two-message shape (step-log bubble + answer) for
multi-step work.

## Layer 3 — `sendRichMessageDraft` streaming (not adopted)

`sendRichMessageDraft` streams a partial rich message while it is being
generated: same `draft_id` animates in place, `can_stop` shows the user
a stop button (the bot gets a `stopped_message_generation` update),
and the `thinking` block renders a "Thinking…" placeholder. But the
draft is ephemeral — a 30-second preview — and the bot must still call
`sendRichMessage` with the complete message to persist it.

Not adopted because the poller is a once-a-minute agent task, not a
live streaming process: it composes the reply in full, then sends it
once. The step-log bubble plus the 2-second typing loop already cover
the "show work while thinking" need within that constraint. Revisit if
the poller ever becomes a long-lived process.

## Not adopted

| Feature | Why not |
| --- | --- |
| HTML widgets (`sendWidget`, Bot API 10.4) | Private chats only, needs client support, and is a Mini-App-sized system for a text bridge. |
| Ephemeral messages (Bot API 10.3) | Messages visible only to one user in a group; the bridge answers the owner's DM. |
| `sendMessageDraft` (plain-text streaming) | Same reason as layer 3: no live streaming sender. |

## Limits the docs do not state

When a platform limit is unknown, this repo says so instead of quoting
a number. Known from the Bot API: `sendMessage` text is capped at 4096
characters, and the `markdown` variant of `InputRichMessage` takes up
to 32768 UTF-8 characters. Beyond that the rich API's own per-block and
per-media ceilings are not documented here; the delivery ladder falls
back to chunks and then to a `.md` document rather than guessing them.
