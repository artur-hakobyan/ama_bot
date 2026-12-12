"""Regressions found in the full audit of 2026-12-13.

Each test names something that was broken or could break on the live bot.
"""
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram.error import BadRequest, NetworkError
from telegram.request import HTTPXRequest

from bot import main
from bot.claude_client import ClaudeClient, ClaudeError
from bot.doc_import import (DocUnreadable, highlighted_passages, merge_body,
                            read_doc, to_blocks)
from bot.house_rules import HouseRules
from bot.keywords import Keyword, KeywordSheetError, LiveKeywordSheet
from bot.modules import blog
from bot.shopify_client import ShopifyError
from bot.telegram_request import ResilientRequest
from tests.test_blog import make_cb_update as _cb
from tests.test_blog import make_ctx, services  # noqa: F401

BODY = ('<h2>Warum</h2><p>Ein <strong>fetter</strong> Satz mit '
        '<a href="https://amawalls.com/x">Link</a>.</p><ul><li>Eins</li>'
        '<li>Zwei</li></ul><p>Ende gut.</p>')


def cb(data, message_id=None):
    u = _cb(data)
    u.effective_user.first_name, u.effective_user.username = "Ann", None
    u.effective_message.reply_text = AsyncMock(
        return_value=SimpleNamespace(edit_text=AsyncMock(), reply_text=AsyncMock()))
    if message_id:
        u.effective_message.message_id = message_id
    u.callback_query.message = u.effective_message
    return u


async def tap(services, data, ctx=None, **kw):  # noqa: F811
    u = cb(data, **kw)
    await blog.callbacks.__wrapped__(u, ctx or make_ctx(services))
    return u


def replies(u):
    return [c.args[0] for c in u.effective_message.reply_text.await_args_list]


def add_doc(services, html, meta="s", title="TA"):  # noqa: F811
    doc = {"html": html, "meta": meta, "title": title, "written": []}

    def write(fid, title, body, *rest):
        doc["html"] = body
        doc["written"].append((body, *rest))
    services.docs = SimpleNamespace(
        read_article=lambda fid: {"title": doc["title"], "meta": doc["meta"],
                                  "blocks": to_blocks(doc["html"])},
        update_draft=write, move_to_approved=lambda fid: None,
        review_notes=lambda fid: [])
    return doc


def keyword_draft(services, body=BODY, **fields):  # noqa: F811
    """An article as the keyword flow leaves it: in a Doc, not in Shopify."""
    did = services.db.create_draft(111, "TA", "TB", body, "s", [])
    services.db.update_draft(did, **{"image_keyword": "absorber", "image_pillar": "P",
                                     "doc_file_id": "f1", "doc_url": "https://doc/1",
                                     "doc_body_html": body, **fields})
    services.db.record_keyword_use("absorber", "P", "focus", did)
    return did


@pytest.fixture(autouse=True)
def no_mockups(monkeypatch):
    monkeypatch.setattr(blog, "_offer_images", AsyncMock())


# --- corrections typed into the Google Doc ------------------------------------

def export(article, title="Titel", meta="Meta text"):
    return (f'<html><head></head><body class="doc"><h1><span>{title}</span></h1>'
            '<p><span style="font-weight:700">Focus Keyword:</span></p>'
            '<p><span style="font-weight:700">Meta-Description:</span>'
            f'<span>&nbsp;{meta}</span></p><hr>{article}<hr>'
            '<h3>Please check</h3><ul><li>20 long words</li></ul></body></html>')


def test_an_untouched_doc_changes_nothing():
    google = ('<h2 style="font-weight:700"><span style="font-weight:700">Warum</span>'
              '</h2><p><span>Ein </span><span style="font-weight:700">fetter</span>'
              '<span> Satz mit </span><span><a href="https://www.google.com/url?q='
              'https://amawalls.com/x&amp;sa=D">Link</a></span><span>.</span></p>'
              '<ul><li><span>Eins</span></li><li><span>Zwei</span></li></ul>'
              '<p><span>Ende gut.</span></p>')
    doc = read_doc(export(google))
    assert doc["title"] == "Titel" and doc["meta"] == "Meta text"
    assert merge_body(BODY, doc["blocks"]) is None


def test_only_the_corrected_passage_is_taken_from_the_doc():
    html, n = merge_body(BODY, to_blocks(BODY.replace("Ende gut.", "Alles gut.")))
    assert n == 1 and "<p>Alles gut.</p>" in html and "Ende gut" not in html
    assert '<a href="https://amawalls.com/x">Link</a>' in html
    assert "<ul>\n<li>Eins</li>\n<li>Zwei</li>\n</ul>" in html


def test_formatting_and_links_of_a_corrected_passage_survive():
    edited = to_blocks('<p><span style="font-weight:700">Neu</span><span> und '
                       '</span><a href="https://www.google.com/url?q=https://a.de/b'
                       '&amp;sa=D&amp;ust=1">hier</a><sup><a href="#cmnt1">[a]</a>'
                       '</sup></p>')
    assert merge_body("<p>Alt</p>", edited)[0] == \
        '<p><strong>Neu</strong> und <a href="https://a.de/b">hier</a></p>'


def test_a_doc_the_bot_failed_to_update_is_not_a_hand_edit():
    """The Doc still shows v1; taking it over would undo the changes of v2."""
    v1, v2 = "<p>Erste Fassung.</p>", "<p>Zweite Fassung.</p>"
    assert merge_body(v2, to_blocks(v1), written_html=v1) is None
    with pytest.raises(DocUnreadable):
        merge_body(v2, to_blocks("<p>Von Hand.</p>"), written_html=v1)


def test_a_broken_doc_is_refused_rather_than_imported():
    with pytest.raises(DocUnreadable):
        read_doc("<body><p>Nur Text, keine Linien.</p></body>")
    with pytest.raises(DocUnreadable):
        merge_body(BODY, to_blocks("<p>Rest</p>"))


def test_special_formatting_is_never_rewritten():
    table = "<p>Text</p><table><tr><td>A</td><td>B</td></tr></table>"
    assert merge_body(table, to_blocks("<p>Text</p><p>A</p><p>B</p>")) is None
    with pytest.raises(DocUnreadable):
        merge_body(table, to_blocks("<p>Anders</p><p>A</p><p>B</p>"))


def test_highlights_are_found_in_both_export_formats():
    """Google switched from CSS classes to inline styles; none was found since."""
    inline = ('<p><span style="color:#000000;background-color:#ffff00">Stimmt nicht.'
              '</span><span style="background-color:#ffffff">Normal hier</span></p>')
    classes = ('<style>.c7{background-color:#ffff00}</style>'
               '<span class="c1 c7">Auch falsch.</span>')
    assert highlighted_passages(inline) == ["Stimmt nicht."]
    assert highlighted_passages(classes) == ["Auch falsch."]


async def test_publishing_sends_the_text_as_corrected_in_the_doc(services):  # noqa: F811
    did = keyword_draft(services)
    add_doc(services, BODY.replace("Ende gut.", "Korrigiert."), meta="Neue Meta")
    u = await tap(services, f"blog:pub:{did}")
    sent = services.shopify.create_article.await_args.args
    assert "Korrigiert." in sent[2] and "Ende gut" not in sent[2]
    assert sent[3] == "Neue Meta"
    assert any("Took over your corrections" in r for r in replies(u))


async def test_publishing_stops_when_the_doc_cannot_be_read(services):  # noqa: F811
    did = keyword_draft(services)
    add_doc(services, BODY)

    def broken(fid):
        raise RuntimeError("503")
    services.docs.read_article = broken
    u = await tap(services, f"blog:pub:{did}")
    services.shopify.create_article.assert_not_awaited()
    assert "Not published yet" in replies(u)[-1]
    await tap(services, f"blog:pubanyway:{did}")        # the way out
    services.shopify.publish_article.assert_awaited_once()


async def test_comments_do_not_erase_corrections_in_the_doc(services):  # noqa: F811
    did = keyword_draft(services)
    doc = add_doc(services, BODY.replace("Ende gut.", "Korrigiert."))
    services.docs.review_notes = lambda fid: [
        {"key": "A@1", "quote": "", "note": "Kürzen", "kind": "comment"}]
    services.claude.apply_review_notes = AsyncMock(side_effect=lambda b, n: b)
    await tap(services, f"blog:docnotes:{did}")
    assert "Korrigiert." in services.claude.apply_review_notes.await_args.args[0]
    assert "Korrigiert." in doc["written"][-1][0]
    assert doc["written"][-1][3] == "absorber"      # the header keeps its keyword


# --- buttons that never worked on keyword articles ----------------------------

async def test_title_toggle_works_before_the_article_is_in_shopify(services):  # noqa: F811
    did = keyword_draft(services)
    u = await tap(services, f"blog:title:{did}")
    assert services.db.get_draft(did)["chosen_title"] == "b"
    assert "TB" in u.callback_query.edit_message_text.await_args.args[0]


async def test_discard_asks_first_and_then_works(services):  # noqa: F811
    did = keyword_draft(services)
    u = await tap(services, f"blog:discard:{did}")
    assert services.db.get_draft(did) is not None
    kb = u.effective_message.reply_text.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == f"blog:discardok:{did}"
    await tap(services, f"blog:discardok:{did}")
    assert services.db.get_draft(did) is None
    assert services.db.keyword_use_counts() == {}


@pytest.mark.parametrize("action", ["discard", "discardok", "regen", "title",
                                    "docnotes", "editdraft"])
async def test_old_buttons_cannot_touch_a_live_article(services, action):  # noqa: F811
    """"Discard" on an older preview deleted the published article in one tap."""
    did = keyword_draft(services, status="published", shopify_article_gid="gid://s/9")
    u = await tap(services, f"blog:{action}:{did}")
    services.shopify.delete_article.assert_not_awaited()
    services.shopify.update_article.assert_not_awaited()
    assert "already published" in replies(u)[-1]


async def test_buttons_of_a_deleted_draft_explain_themselves(services):  # noqa: F811
    for action in ("docnotes", "pub", "title", "regen"):
        u = await tap(services, f"blog:{action}:gone")
        assert "no longer exists" in u.callback_query.edit_message_text.await_args.args[0]


def writer(services, **over):  # noqa: F811
    data = {"title_a": "Neu", "title_b": "Neu B", "body_html": "<p>neu</p>",
            "summary": "s", "tags": [], "outline": [], "uncertain_facts": [], **over}
    services.writer = SimpleNamespace(write=AsyncMock(return_value=(data, [])))
    return services.writer.write


async def test_regenerate_replaces_a_keyword_article(services):  # noqa: F811
    did = keyword_draft(services)
    services.db.record_keyword_use("filz", "P", "supporting", did)
    write = writer(services)
    await tap(services, f"blog:regen:{did}")
    assert services.db.get_draft(did) is None
    assert write.await_args.args[0] == "absorber"
    assert write.await_args.args[2] == ["filz"]
    assert services.db.keyword_use_counts() == {"absorber": 1}


async def test_a_failed_regenerate_keeps_the_article(services):  # noqa: F811
    did = keyword_draft(services)
    writer(services)
    services.writer.write.side_effect = ClaudeError("busy")
    u = await tap(services, f"blog:regen:{did}")
    assert services.db.get_draft(did) is not None
    assert "unchanged" in replies(u)[-1]


async def test_a_shopify_error_keeps_the_publish_button(services):  # noqa: F811
    did = keyword_draft(services)
    services.shopify.publish_article = AsyncMock(side_effect=ShopifyError("down"))
    u = await tap(services, f"blog:pub:{did}")
    u.callback_query.edit_message_text.assert_not_awaited()
    assert "Press ✅ Publish again" in replies(u)[-1]
    # The retry must push the text again: the article already exists there.
    services.shopify.publish_article = AsyncMock(return_value={"handle": "h"})
    services.db.update_draft(did, body_html="<p>neuer</p>")
    await tap(services, f"blog:pub:{did}")
    services.shopify.create_article.assert_awaited_once()
    assert services.shopify.update_article.await_args.args[1]["body"] == "<p>neuer</p>"


# --- batches ------------------------------------------------------------------

def running_batch(services, n=3):  # noqa: F811
    bid = services.db.create_batch(111, "P", [
        {"keyword": f"k{i}", "title": f"T{i}", "outline": ["Design first"],
         "supporting_keywords": ["s"], "value": "V"} for i in range(n)])
    services.db.update_batch(bid, status="running")
    return bid


async def test_the_batch_goes_on_after_the_session_was_cleared(services):  # noqa: F811
    """Opening any menu empties the session; the batch then never moved again."""
    bid = running_batch(services)
    did = keyword_draft(services, batch_id=bid, batch_index=0)
    services.db.set_step(111, None, {})
    write = writer(services)
    await tap(services, f"blog:pub:{did}")
    assert services.db.get_batch(bid)["current_index"] == 1
    assert write.await_args.args[0] == "k1"


async def test_publishing_an_old_draft_does_not_skip_the_current_one(services):  # noqa: F811
    bid = running_batch(services)
    keyword_draft(services, batch_id=bid, batch_index=0)
    old = keyword_draft(services, image_keyword="früher")
    services.db.set_step(111, None, {"batch_id": bid, "keyword": "k0"})
    await tap(services, f"blog:pub:{old}")
    assert services.db.get_batch(bid)["current_index"] == 0


async def test_discarding_moves_the_batch_on(services):  # noqa: F811
    bid = running_batch(services)
    did = keyword_draft(services, batch_id=bid, batch_index=0)
    write = writer(services)
    await tap(services, f"blog:discardok:{did}")
    assert write.await_args.args[0] == "k1"


async def test_resuming_shows_the_waiting_article_instead_of_rewriting(services):  # noqa: F811
    bid = running_batch(services)
    keyword_draft(services, batch_id=bid, batch_index=0)
    write = writer(services)
    for action in (f"bresume:{bid}", f"bretry:{bid}:0", f"bretry:{bid}"):
        u = await tap(services, f"blog:{action}")
        assert "waiting for your review" in " ".join(replies(u))
    write.assert_not_awaited()


async def test_approving_twice_writes_one_article(services):  # noqa: F811
    bid = services.db.create_batch(111, "P", [{"keyword": "k0", "title": "T"}])
    write = writer(services)
    services.keywords = None
    await tap(services, f"blog:bstart:{bid}")
    await tap(services, f"blog:bstart:{bid}")
    assert write.await_count == 1


async def test_a_queued_second_tap_is_ignored(services, monkeypatch):  # noqa: F811
    runs = AsyncMock()
    monkeypatch.setattr(blog, "_handle_callback", runs)
    ctx = make_ctx(services)
    await tap(services, "blog:writekw:0", ctx, message_id=5)
    await tap(services, "blog:writekw:0", ctx, message_id=5)
    assert runs.await_count == 1
    await tap(services, "blog:writekw:0", ctx, message_id=6)     # another message
    assert runs.await_count == 2


async def test_a_tap_that_failed_can_be_repeated(services, monkeypatch):  # noqa: F811
    runs = AsyncMock(side_effect=[RuntimeError("x"), None])
    monkeypatch.setattr(blog, "_handle_callback", runs)
    ctx = make_ctx(services)
    with pytest.raises(RuntimeError):
        await tap(services, "blog:writekw:0", ctx, message_id=5)
    await tap(services, "blog:writekw:0", ctx, message_id=5)
    assert runs.await_count == 2


async def test_the_approved_title_and_outline_reach_the_writer(services):  # noqa: F811
    bid = services.db.create_batch(111, "P", [
        {"keyword": "k0", "title": "Freigegebener Titel", "outline": ["Design first"],
         "supporting_keywords": ["s"], "value": "V"}])
    write = writer(services)
    await tap(services, f"blog:bstart:{bid}")
    plan = write.await_args.kwargs["must_include"]
    assert "Freigegebener Titel" in plan and "Design first" in plan


async def test_the_weekly_run_reminds_instead_of_staying_silent(services):  # noqa: F811
    bid = running_batch(services)
    services.keywords = object()
    ctx = make_ctx(services)
    ctx.bot = SimpleNamespace(send_message=AsyncMock())
    await blog.scheduled_batch(ctx, 111)
    kb = ctx.bot.send_message.await_args.kwargs["reply_markup"]
    assert kb.inline_keyboard[0][0].callback_data == f"blog:bresume:{bid}"


async def test_unapproved_proposals_do_not_block_the_weekly_run(services, monkeypatch):  # noqa: F811
    services.db.create_batch(111, "P", [])                  # never approved
    services.keywords = SimpleNamespace(remaining=lambda p, u: 50,
                                        round_of=lambda p, u: 1)
    started = AsyncMock()
    monkeypatch.setattr(blog, "_next_pillar", lambda s: "P")
    monkeypatch.setattr(blog, "_start_batch", started)
    ctx = make_ctx(services)
    ctx.bot = SimpleNamespace(send_message=AsyncMock())
    await blog.scheduled_batch(ctx, 111)
    started.assert_awaited_once()


def test_reworded_keywords_are_tied_back_to_the_sheet():
    picks = [Keyword(k, 1, "", 0, "P") for k in ("absorber büro", "büro akustik")]
    got = blog._pin_keywords([{"keyword": "Absorber im Büro"},
                              {"keyword": "Büro Akustik"}, {"keyword": "extra"}], picks)
    assert [p["keyword"] for p in got] == ["absorber büro", "büro akustik"]


# --- images -------------------------------------------------------------------

async def test_image_trouble_is_swallowed(services, monkeypatch):  # noqa: F811
    monkeypatch.undo()
    monkeypatch.setattr(blog, "_show_images", AsyncMock(side_effect=BadRequest("big")))
    msg = SimpleNamespace(reply_text=AsyncMock())
    await blog._offer_images(msg, services, "d", "k", "p", 111)     # must not raise
    assert "could not be shown" in msg.reply_text.await_args.args[0]


async def test_the_chosen_image_is_the_one_on_the_button(services):  # noqa: F811
    """With photo 1 failing to load, "Use image 2" recorded photo 1 or nothing."""
    did = keyword_draft(services, images_json=json.dumps(
        [{"id": "a", "name": "A.png"}, {"id": "b", "name": "B.png"}]))
    services.db.set_step(111, None, {})             # the session knows nothing
    await tap(services, f"blog:useimg:{did}:2")
    assert services.db.used_images() == {"b"}


# --- message limits -----------------------------------------------------------

def test_long_proposals_fit_into_one_message():
    long = [{"title": "T" * 90, "keyword": "k", "value": "v" * 300,
             "outline": ["o" * 220] * 6} for _ in range(3)]
    text = blog.proposals_text(long, "P")
    assert blog.telegram_len(text) <= 4096
    assert "*3. " in text                           # all three are still there


def test_clip_counts_like_telegram_and_cuts_between_lines():
    text = "\n".join(["📄 *Zeile*"] * 900)
    short = blog.clip(text)
    assert blog.telegram_len(short) <= 4096 and short.count("*") % 2 == 0
    assert blog.clip("kurz") == "kurz"


async def test_all_learned_rules_can_be_shown(services, tmp_path):  # noqa: F811
    """88 rules made one message of 20,000 characters: /rules always failed."""
    services.rules = HouseRules(tmp_path / "r.json")
    for i in range(90):
        services.rules.add(f"Regel {i} " + "x" * 200, text_en=f"rule_{i} " + "y" * 200)
    u = cb("x")
    ctx = make_ctx(services)
    ctx.args = []
    await main.rules_cmd(u, ctx)
    parts = replies(u)
    assert len(parts) > 1 and all(blog.telegram_len(p) <= 4096 for p in parts)
    assert "rule_0 " in parts[0] and "rule_89 " in parts[-1]


async def test_the_final_status_line_always_arrives():
    """Flood control on the spinner swallowed "❌ Claude error" as well."""
    m = SimpleNamespace(edit_text=AsyncMock(side_effect=BadRequest("nope")),
                        reply_text=AsyncMock())
    await blog.Progress(m).done("❌ Error")
    assert m.reply_text.await_args.args[0] == "❌ Error"


async def test_typing_outside_a_flow_gets_an_answer(services):  # noqa: F811
    u = cb("x")
    u.effective_message.text = "hallo"
    await main.text_router(u, make_ctx(services))
    assert "not waiting for a text" in replies(u)[0]


async def test_the_main_menu_button_is_gated(services):  # noqa: F811
    u = cb("main:menu")
    u.effective_user.id = 999
    await main.main_menu_cb(u, make_ctx(services))
    u.callback_query.edit_message_text.assert_not_awaited()


# --- Claude -------------------------------------------------------------------

def claude(resp=None, error=None):
    create = AsyncMock(return_value=resp, side_effect=error)
    return ClaudeClient("k", "m", client=SimpleNamespace(
        messages=SimpleNamespace(create=create))), create


def answer(text, stop="end_turn"):
    return SimpleNamespace(stop_reason=stop,
                           content=[SimpleNamespace(type="text", text=text)])


async def test_a_cut_off_rewrite_never_replaces_the_article():
    c, _ = claude(answer("<p>Nur die erste Hälfte", "max_tokens"))
    with pytest.raises(ClaudeError, match="cut off"):
        await c.revise_article("<p>lang</p>", "kürzen")


async def test_a_fenced_answer_is_unwrapped():
    c, _ = claude(answer("```html\n<p>neu</p>\n```"))
    assert await c.revise_article("<p>alt</p>", "x") == "<p>neu</p>"


async def test_an_empty_credit_balance_is_named_and_not_retried():
    err = RuntimeError("Error code: 400 - Your credit balance is too low to access "
                       "the Anthropic API.")
    err.status_code = 400
    c, create = claude(error=err)
    with pytest.raises(ClaudeError, match="Top it up"):
        await c.revise_article("a", "b")
    assert create.await_count == 1


# --- connections --------------------------------------------------------------

def scripted(monkeypatch, *steps):
    calls = []

    async def fake(self, url, *a, **k):
        calls.append(url)
        step = steps[min(len(calls), len(steps)) - 1]
        if isinstance(step, Exception):
            raise step
        return step
    monkeypatch.setattr(HTTPXRequest, "do_request", fake)
    monkeypatch.setattr(ResilientRequest, "BASE_DELAY", 0)
    return calls


async def test_a_dropped_send_is_retried(monkeypatch, caplog):
    calls = scripted(monkeypatch, NetworkError("ReadError"), (502, b""), (200, b"ok"))
    caplog.set_level("INFO")
    got = await ResilientRequest().do_request("https://t/bot123:SECRET/sendMessage", "POST")
    assert got == (200, b"ok") and len(calls) == 3
    assert "SECRET" not in caplog.text              # the URL holds the token


async def test_flood_control_is_waited_out(monkeypatch):
    monkeypatch.setattr(ResilientRequest, "_retry_after", staticmethod(lambda p: 0))
    calls = scripted(monkeypatch, (429, b"{}"), (200, b"ok"))
    assert (await ResilientRequest().do_request("u/x", "POST"))[0] == 200
    assert len(calls) == 2


async def test_an_edit_that_changes_nothing_counts_as_done(monkeypatch):
    """A retried edit had already arrived; the error then aborted the handler."""
    scripted(monkeypatch, (400, b'{"description":"Bad Request: message is not modified"}'))
    assert (await ResilientRequest().do_request("u/x", "POST"))[0] == 200


async def test_other_rejections_pass_through_at_once(monkeypatch):
    calls = scripted(monkeypatch, (400, b'{"description":"chat not found"}'))
    assert (await ResilientRequest().do_request("u/x", "POST"))[0] == 400
    assert len(calls) == 1


# --- keyword sheet and rules --------------------------------------------------

class Sheets:
    def __init__(self):
        self.fail = False

    def _check(self):
        if self.fail:
            raise OSError("connection reset")

    def sheet_tabs(self, sid):
        self._check()
        return ["P", "Notizen"]

    def sheet_values(self, sid, tab):
        self._check()
        return ([["Keyword", "Avg. monthly searches"], ["alpha", "10"]] if tab == "P"
                else [["Nur eine Notiz"], ["nicht als Keyword nehmen"]])


def test_a_notes_tab_is_not_a_source_of_keywords():
    sheet = LiveKeywordSheet(Sheets(), "s")
    assert [k.keyword for k in sheet.keywords("P")] == ["alpha"]
    assert sheet.keywords("Notizen") == []


def test_the_last_known_rows_bridge_a_google_outage():
    g = Sheets()
    sheet = LiveKeywordSheet(g, "s", cache_seconds=-1)
    sheet.pillars, sheet.keywords("P")
    g.fail = True
    assert sheet.pillars == ["P", "Notizen"]
    assert [k.keyword for k in sheet.keywords("P")] == ["alpha"]
    with pytest.raises(KeywordSheetError):          # marks need exact rows
        sheet.mark_usage({"alpha": {"focus": "x", "supporting": ""}})
    with pytest.raises(KeywordSheetError):
        LiveKeywordSheet(g, "s").pillars


def test_damaged_rules_are_kept_aside_and_not_overwritten(tmp_path):
    path = tmp_path / "rules.json"
    path.write_text('[{"text": "wertvoll", "added"')
    rules = HouseRules(path)
    rules.add("neu")
    assert "wertvoll" in (tmp_path / "rules.corrupt.json").read_text()
    assert [r["text"] for r in HouseRules(path).all()] == ["neu"]


def test_the_same_rule_is_learned_once(tmp_path):
    rules = HouseRules(tmp_path / "r.json")
    rules.add("Schreibe du.")
    rules.add("schreibe du. ")
    assert len(rules.all()) == 1


async def test_a_late_publish_of_an_earlier_step_does_not_skip_ahead(services):  # noqa: F811
    """Article 1 was skipped, article 2 is under review; publishing 1 after all
    must not push the batch past 2."""
    bid = running_batch(services)
    first = keyword_draft(services, batch_id=bid, batch_index=0)
    services.db.update_batch(bid, current_index=1)
    await tap(services, f"blog:pub:{first}")
    assert services.db.get_batch(bid)["current_index"] == 1


async def test_an_oversized_preview_still_arrives_with_its_buttons():
    send = AsyncMock()
    await blog.send_markdown(send, "\n".join(["• Punkt"] * 2000), reply_markup="kb")
    assert blog.telegram_len(send.await_args.args[0]) <= 4096
    assert send.await_args.kwargs["reply_markup"] == "kb"
