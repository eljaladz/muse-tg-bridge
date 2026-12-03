#!/usr/bin/env python3
"""Delivery tests: the send_smart ladder, chunking, and file downloads.

Stdlib only. These exercise the Python helpers directly; nothing here
talks to Telegram, so `_token` is patched rather than the URL builder —
the prefix under test must be the real one.
"""
import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SCRIPTS = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPTS))
import tg_client  # noqa: E402

import tg_media  # noqa: E402
import tg_outbound  # noqa: E402
import telegram  # noqa: E402


class TempCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        for patcher in (
            mock.patch.object(tg_outbound, "OUTGOING", self.tmp / "outgoing"),
            mock.patch.object(tg_media, "INCOMING", self.tmp / "incoming"),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)


class ChunkTests(TempCase):
    LONG = "\n\n".join("p%d " % i + "x" * 1200 for i in range(7))
    TABLE = "| Tool | Cost |\n|---|---|\n| queue | free |"

    def test_short_plain_text_uses_send_message(self):
        with mock.patch.object(tg_outbound, "send_message",
                               return_value={"message_id": 1}) as send, \
                mock.patch.object(tg_outbound, "send_rich_message") as rich:
            out = tg_outbound.send_smart(7, "hello")
        self.assertEqual(out["method"], "message")
        self.assertEqual(send.call_count, 1)
        rich.assert_not_called()

    def test_short_text_with_a_table_goes_rich(self):
        with mock.patch.object(tg_outbound, "send_rich_message",
                               return_value={"message_id": 4}) as rich, \
                mock.patch.object(tg_outbound, "send_message") as send:
            out = tg_outbound.send_smart(7, self.TABLE)
        self.assertEqual(out["method"], "rich_message")
        self.assertEqual(rich.call_args.args[1], {"markdown": self.TABLE})
        send.assert_not_called()

    def test_checklist_and_fence_go_rich(self):
        for text in ("- [ ] run the poller", "- [x] done", "```bash\nls\n```"):
            with mock.patch.object(tg_outbound, "send_rich_message",
                                   return_value={"message_id": 5}) as rich:
                out = tg_outbound.send_smart(7, text)
            self.assertEqual(out["method"], "rich_message", text)
            rich.assert_called_once()

    def test_html_text_skips_the_rich_rung(self):
        # HTML tags are not Markdown: a table written for parse_mode HTML
        # must not be shipped to the markdown parser.
        with mock.patch.object(tg_outbound, "send_rich_message") as rich, \
                mock.patch.object(tg_outbound, "send_message",
                                  return_value={"message_id": 1}) as send:
            tg_outbound.send_smart(7, self.TABLE, "HTML")
        rich.assert_not_called()
        # delivered as-is, in the caller's parse mode, not re-wrapped
        self.assertEqual(send.call_args.args[1], self.TABLE)
        self.assertEqual(send.call_args.args[2], "HTML")

    def test_rich_markdown_carries_the_whole_long_text(self):
        with mock.patch.object(tg_outbound, "send_rich_message",
                               return_value={"message_id": 9}) as rich:
            out = tg_outbound.send_smart(7, self.LONG)
        self.assertEqual(out["method"], "rich_message")
        self.assertEqual(out["message"], {"message_id": 9})
        self.assertEqual(rich.call_args.args[1], {"markdown": self.LONG})

    def test_rich_failure_falls_back_to_numbered_chunks(self):
        with mock.patch.object(tg_outbound, "send_rich_message",
                               side_effect=RuntimeError("rich rejected")), \
                mock.patch.object(tg_outbound, "send_message",
                                  return_value={"message_id": 1}) as send, \
                contextlib.redirect_stderr(io.StringIO()) as err:
            out = tg_outbound.send_smart(7, self.LONG)
        self.assertEqual(out["method"], "chunks")
        self.assertGreater(out["count"], 1)
        self.assertEqual(send.call_count, out["count"])
        self.assertIn(f"(1/{out['count']})", send.call_args_list[0].args[1])
        # a swallowed rich failure would otherwise be invisible
        self.assertIn("rich send failed", err.getvalue())

    def test_long_text_splits_on_paragraphs(self):
        chunks = tg_outbound.chunk_text(self.LONG)
        self.assertGreater(len(chunks), 1)
        for i, chunk in enumerate(chunks, 1):
            self.assertLessEqual(len(chunk), tg_outbound.MAX_TEXT)
            self.assertIn(f"({i}/{len(chunks)})", chunk)

    def test_short_text_fits_one_chunk(self):
        self.assertEqual(tg_outbound.chunk_text("hello"), ["hello"])

    def test_html_tags_are_balanced_per_chunk(self):
        text = "<b>" + ("a" * 100 + " ") * 90 + "</b>"
        chunks = tg_outbound.chunk_text(text)
        self.assertGreater(len(chunks), 1)
        for chunk in chunks:
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"))

    def test_oversized_text_falls_back_to_document(self):
        with mock.patch.object(tg_outbound, "send_file",
                               return_value={"message_id": 2}) as send, \
                mock.patch.object(tg_outbound, "send_rich_message") as rich:
            out = tg_outbound.send_smart(7, "x" * 40000)
        self.assertEqual(out["method"], "document")
        self.assertTrue(Path(out["path"]).is_file())
        self.assertLessEqual(len(send.call_args.args[3]), tg_outbound.MAX_CAPTION)
        # above MAX_DOCUMENT there is nothing a rich send could carry
        rich.assert_not_called()

    def test_more_than_eight_chunks_falls_back_to_document(self):
        text = "\n\n".join("y" * 3200 for _ in range(9))
        with mock.patch.object(tg_outbound, "send_rich_message",
                               side_effect=RuntimeError("rich rejected")), \
                mock.patch.object(tg_outbound, "send_file",
                                  return_value={"message_id": 3}) as send, \
                contextlib.redirect_stderr(io.StringIO()):
            out = tg_outbound.send_smart(7, text)
        self.assertEqual(out["method"], "document")
        self.assertTrue(Path(out["path"]).is_file())
        self.assertEqual(send.call_count, 1)

    def test_send_file_truncates_caption(self):
        path = self.tmp / "f.txt"
        path.write_text("x")
        with mock.patch.object(tg_media, "_bot_url", return_value="https://x"), \
                mock.patch.object(telegram.urllib.request, "urlopen") as open_:
            open_.return_value.__enter__.return_value.read.return_value = b'{"ok":true,"result":{}}'
            tg_media.send_file(7, "document", str(path), caption="c" * 5000)
        body = open_.call_args.args[0].data
        self.assertIn(b"c" * 1024, body)
        self.assertNotIn(b"c" * 1025, body)


class DownloadTests(TempCase):
    def _download(self, file_path="documents/file_123.zip"):
        with mock.patch.object(tg_media, "get_file",
                               return_value={"file_path": file_path}), \
                mock.patch.object(tg_client, "_token", return_value="123:ABC"), \
                mock.patch.object(telegram.urllib.request, "urlopen") as open_:
            open_.return_value.__enter__.return_value.read.return_value = b"bytes"
            result = tg_media.download("file-id", 42)
        return open_.call_args.args[0].full_url, result

    def test_download_url_uses_file_bot_prefix(self):
        url, _ = self._download()
        self.assertEqual(
            url,
            "https://api.telegram.org/file/bot123:ABC/documents/file_123.zip")

    def test_download_saves_under_update_id(self):
        _, result = self._download()
        self.assertTrue(result["local_path"].endswith("42_file_123.zip"))
        self.assertEqual(result["file_path"], "documents/file_123.zip")
        self.assertEqual(result["size"], 5)


if __name__ == "__main__":
    unittest.main()
