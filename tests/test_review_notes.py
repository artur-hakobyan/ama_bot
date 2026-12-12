"""Reviewing in the Google Doc: comments and highlights drive the rewrite.

Commenting on the passage itself is more natural than retyping the objection in
Telegram, and the comment carries the exact text it refers to.
"""
import pytest

from bot.google_drive import GoogleDocs, _unescape


class FakeDrive:
    def __init__(self, comments=None, html="", fail=False):
        self._comments = {"comments": comments or []}
        self._html = html
        self._fail = fail

    # --- drive.comments() ---
    def comments(self):
        return self

    def list(self, **kw):
        return self._Exec(self._comments, self._fail)

    # --- drive.files() ---
    def files(self):
        return self

    def export(self, **kw):
        return self._Exec(self._html.encode("utf-8"), self._fail)

    class _Exec:
        def __init__(self, value, fail):
            self._value, self._fail = value, fail

        def execute(self):
            if self._fail:
                raise RuntimeError("Drive unavailable")
            return self._value


def _docs(drive):
    return GoogleDocs(type("G", (), {"_drive": drive})(), "folder")


def test_a_comment_carries_the_passage_it_sits_on():
    drive = FakeDrive(comments=[{
        "content": "Dieser Abschnitt passt nicht rein.",
        "quotedFileContent": {"value": "Melamin-Schaum: Leicht und weit verbreitet"},
    }])
    notes = _docs(drive).review_notes("f")
    assert notes[0]["note"] == "Dieser Abschnitt passt nicht rein."
    assert "Melamin-Schaum" in notes[0]["quote"]
    assert notes[0]["kind"] == "comment"


def test_resolved_comments_are_skipped():
    """Re-applying a resolved comment would undo the fix it asked for."""
    drive = FakeDrive(comments=[
        {"content": "already handled", "resolved": True},
        {"content": "still open"},
    ])
    notes = _docs(drive).review_notes("f")
    assert [n["note"] for n in notes] == ["still open"]


def test_replies_are_part_of_the_instruction():
    drive = FakeDrive(comments=[{
        "content": "Kürzen.",
        "replies": [{"content": "Und den letzten Satz streichen."}],
    }])
    assert "letzten Satz" in _docs(drive).review_notes("f")[0]["note"]


def test_entities_in_quoted_text_are_decoded():
    """Drive returns &#228; for ä; the model must see the real passage."""
    drive = FakeDrive(comments=[{
        "content": "x", "quotedFileContent": {"value": "G&#228;ngige Materialien"}}])
    assert _docs(drive).review_notes("f")[0]["quote"] == "Gängige Materialien"
    assert _unescape("Gr&#246;&#223;e &amp; Form") == "Größe & Form"


def test_a_highlight_is_read_as_its_own_kind():
    """A highlight says "this is wrong" without saying why."""
    html = ('<style>.c7{background-color:#ffff00;font-weight:400}</style>'
            '<body><p><span class="c7">Dieser Satz stimmt nicht.</span></p></body>')
    notes = _docs(FakeDrive(html=html)).review_notes("f")
    highlights = [n for n in notes if n["kind"] == "highlight"]
    assert highlights and highlights[0]["quote"] == "Dieser Satz stimmt nicht."
    assert highlights[0]["note"] == ""


def test_the_page_background_is_not_a_highlight():
    """Every Google export sets background-color:#ffffff on the page."""
    html = ('<style>.c1{background-color:#ffffff}</style>'
            '<body><p><span class="c1">Normaler Text.</span></p></body>')
    assert _docs(FakeDrive(html=html)).review_notes("f") == []


def test_an_empty_comment_is_ignored():
    drive = FakeDrive(comments=[{"content": "   "}])
    assert _docs(drive).review_notes("f") == []


def test_unreadable_comments_are_an_error_not_an_empty_list():
    """Returning [] made a Drive failure read as "No open comments found", so
    the reviewer was told their comments did not exist. The handler reports it."""
    with pytest.raises(RuntimeError):
        _docs(FakeDrive(fail=True)).review_notes("f")


def test_a_comment_has_a_key_that_changes_when_someone_replies():
    c = {"id": "A", "modifiedTime": "t1", "content": "Kürzen."}
    first = _docs(FakeDrive(comments=[c])).review_notes("f")[0]["key"]
    again = _docs(FakeDrive(comments=[dict(c)])).review_notes("f")[0]["key"]
    replied = _docs(FakeDrive(comments=[
        dict(c, modifiedTime="t2", replies=[{"content": "Noch mehr."}])
    ])).review_notes("f")[0]["key"]
    assert first == again != replied


# --- pressing "Apply my comments from the Doc" --------------------------------

from types import SimpleNamespace                                    # noqa: E402
from unittest.mock import AsyncMock                                  # noqa: E402

from bot.claude_client import ClaudeError                            # noqa: E402
from bot.doc_import import to_blocks                                 # noqa: E402
from bot.modules import blog                                         # noqa: E402
from tests.test_blog import make_cb_update, make_ctx, services       # noqa: E402,F401

DOC_URL = "https://docs.google.com/document/d/1_a/edit"


def _note(key, text="Kürzen."):
    return {"key": key, "quote": "x", "note": text, "kind": "comment"}


def _setup(services, notes):
    did = services.db.create_draft(111, "TA", "TB", "<p>alt</p>", "s", [])
    services.db.update_draft(did, doc_file_id="file1", doc_url=DOC_URL)
    doc = {"html": "<p>alt</p>"}

    def write(fid, title, body, *rest):
        doc["html"] = body
    services.docs = SimpleNamespace(
        review_notes=lambda fid: list(notes), update_draft=write,
        read_article=lambda fid: {"title": "TA", "meta": "s",
                                  "blocks": to_blocks(doc["html"])})
    services.claude.apply_review_notes = AsyncMock(return_value="<p>neu</p>")
    return did


async def _press(services, did):
    status = SimpleNamespace(edit_text=AsyncMock())
    u = make_cb_update(f"blog:docnotes:{did}")
    u.effective_message.reply_text = AsyncMock(return_value=status)
    await blog.callbacks.__wrapped__(u, make_ctx(services))
    return status.edit_text.await_args


async def test_a_second_round_applies_only_the_new_comments(services):
    """One article went 10 -> 16 -> 20 notes: each press re-applied them all."""
    notes = [_note("A@1"), _note("B@1")]
    did = _setup(services, notes)
    await _press(services, did)
    notes.append(_note("C@1", "Neu."))
    await _press(services, did)
    rounds = [[n["key"] for n in c.args[1]]
              for c in services.claude.apply_review_notes.await_args_list]
    assert rounds == [["A@1", "B@1"], ["C@1"]]


async def test_already_applied_comments_are_named_as_such(services):
    did = _setup(services, [_note("A@1")])
    await _press(services, did)
    said = await _press(services, did)
    assert services.claude.apply_review_notes.await_count == 1
    assert "already" in said.args[0].lower()


async def test_comments_stay_open_when_the_rewrite_fails(services):
    did = _setup(services, [_note("A@1")])
    services.claude.apply_review_notes = AsyncMock(side_effect=ClaudeError("busy"))
    await _press(services, did)
    services.claude.apply_review_notes = AsyncMock(return_value="<p>neu</p>")
    await _press(services, did)
    assert services.claude.apply_review_notes.await_count == 1    # tried again


async def test_an_empty_doc_says_so_and_links_to_that_very_doc(services):
    did = _setup(services, [])
    said = await _press(services, did)
    assert "no comments" in said.args[0].lower()
    assert said.kwargs["reply_markup"].inline_keyboard[0][0].url == DOC_URL


async def test_a_read_failure_is_not_reported_as_no_comments(services):
    did = _setup(services, [])

    def broken(fid):
        raise RuntimeError("Drive unavailable")
    services.docs.review_notes = broken
    said = await _press(services, did)
    assert "Could not read" in said.args[0]
