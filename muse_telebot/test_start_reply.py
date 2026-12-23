# -*- coding: utf-8 -*-
"""Stage D.11.5.1 tests — HTML-aware, entity-safe, UTF-16-safe Telegram /start chunking."""

from __future__ import annotations

import logging

from start_reply import send_chunked_html, split_telegram_html, utf16_len


def test_1_short_and_empty_responses():
    txt = "✅ Bot sẵn sàng.\nLệnh: /start · /help"
    assert split_telegram_html(txt, limit=3900) == [txt]
    assert split_telegram_html("", limit=3900) == []
    assert split_telegram_html("   \n\t ", limit=3900) == []
    res = send_chunked_html(123, "   ", lambda *_a, **_k: (_ for _ in ()).throw(AssertionError("no send")))
    assert res == {"ok": True, "total": 0, "sent": 0, "failed_index": None, "error": ""}


def test_2_response_exceeding_4096_chars():
    lines = [f"• <code>/cmd_{i}</code> — mô tả lệnh số {i} rất chi tiết để test chia tin nhắn" for i in range(120)]
    txt = "\n".join(lines)
    assert utf16_len(txt) > 4096
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) >= 2
    assert all(utf16_len(c) <= 3900 for c in chunks)
    assert "".join(chunks) == txt


def test_3_vietnamese_unicode_and_emoji_utf16_limit():
    # Each emoji counts as 2 UTF-16 code units!
    txt = ("🎉🛠✅ Xin chào tiếng Việt có dấu: ă â đ ê ô ơ ư ế ồ ử ệ.\n" * 120)
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) >= 2
    assert all(utf16_len(c) <= 3900 for c in chunks)
    assert all(utf16_len(c) <= 4096 for c in chunks)


def test_4_nested_html_tags_closed_and_reopened():
    txt = "<b><i>" + ("word " * 1200) + "</i></b>"
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) >= 2
    for c in chunks:
        assert utf16_len(c) <= 3900
        assert c.count("<b>") == c.count("</b>")
        assert c.count("<i>") == c.count("</i>")


def test_5_oversized_pre_block_balanced_and_preserves_indent():
    body = "\n".join([f"    line_{i:04d} = {i}" for i in range(300)])
    txt = f"<pre>{body}</pre>"
    assert utf16_len(txt) > 3900
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) >= 2
    for c in chunks:
        assert utf16_len(c) <= 3900
        assert c.startswith("<pre>") and c.endswith("</pre>")
        assert "    line_" in c


def test_6_long_anchor_link_not_split_inside_tag():
    url = "https://example.com/very/long/path/" + ("seg/" * 30) + "video.mp4"
    txt = ("A" * 3800) + f' <a href="{url}">Download video</a>'
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) == 2
    assert all(utf16_len(c) <= 3900 for c in chunks)
    assert f'<a href="{url}">Download video</a>' in chunks[1]


def test_7_html_entities_never_split():
    txt = "x" * 3897 + "&amp;&lt;&gt;&quot;&#39;"
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) == 2
    assert "&amp;" in chunks[1] or "&amp;" in chunks[0]
    assert not any(c.endswith("&") or c.endswith("&am") or c.endswith("&l") for c in chunks)


def test_8_partial_failure_first_middle_last_no_duplicates(caplog):
    txt = "\n".join([f"Row {i:03d}: " + ("z" * 100) for i in range(100)])
    chunks = split_telegram_html(txt, limit=3900)
    assert len(chunks) >= 3

    for fail_at in (1, 2, len(chunks)):
        sent = []

        def flaky(_cid, body, *, parse_mode, _fail=fail_at):
            assert parse_mode == "HTML"
            if len(sent) + 1 == _fail:
                raise RuntimeError("telegram_error")
            sent.append(body)

        with caplog.at_level(logging.ERROR):
            caplog.clear()
            res = send_chunked_html(123, txt, flaky, limit=3900)
        assert res["ok"] is False
        assert res["sent"] == fail_at - 1
        assert res["failed_index"] == fail_at
        assert len(sent) == fail_at - 1
        assert any(f"chunk {fail_at}/" in r.message for r in caplog.records)
