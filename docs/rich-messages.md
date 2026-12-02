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

## Layer 2 — `sendRichMessage` blocks (adopted, for long answers)

`sendRichMessage` takes an `InputRichMessage`: exactly one of `blocks`,
`html`, or `markdown`, plus optional `media` and `is_rtl`. The `blocks`
form is a real document, not decorated text:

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

Use it through the poller scripts with a JSON file holding the
`rich_message` object:

```bash
python3 scripts/telegram.py send-rich <chat_id> rich.json
```

```json
{
  "blocks": [
    {"type": "heading", "size": 2, "text": "Bridge status"},
    {"type": "paragraph", "text": "Revision 7 is live."},
    {"type": "pre", "language": "bash", "text": "python3 scripts/queue.py read"},
    {"type": "details", "summary": "Full log", "blocks": [
      {"type": "paragraph", "text": "..."}
    ]}
  ]
}
```

When to use it: a long answer that needs structure — headings, a
table, a collapsible log, or buttons. When not to: short replies, the
step-log bubble, and anything where a plain message is clearer. A rich
message is one message; it does not replace the two-message shape
(step-log bubble + answer) for multi-step work.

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
a number. Two that are known from the Bot API: message text is capped
(4096 characters for `sendMessage`); rich messages have their own
limits that the docs do not pin down, so keep rich messages short and
split long answers into a second message if a send fails.
