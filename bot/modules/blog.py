import asyncio
import html as html_lib
import logging
import re
from html.parser import HTMLParser

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import CallbackQueryHandler, ContextTypes

from bot.auth import authorized
from bot.claude_client import (ClaudeError, classify_feedback,
                               propose_articles)
from bot.google_drive import DriveQuotaError
from bot.shopify_client import ShopifyError

logger = logging.getLogger(__name__)

NAME = "blog"
MENU_LABEL = "📝 Blog"

DESIGNS = {
    "jelly": "Silent Jelly",
    "unberuehrt": "Unberührt",
    "poppy": "Poppy Seed Explosion",
    "none": "No specific design",
}


# --- waiting animation ------------------------------------------------------

# Telegram's own animated hourglass. The bot may send custom emoji, verified
# against the live API; the plain ⏳ inside the tag is what non-Premium viewers
# and any client that rejects the entity fall back to, so the line always reads.
SPINNER_EMOJI_ID = "5445284980978621387"
SPINNER_FALLBACK = "⏳"
# Braille frames still carry the motion for that fallback case.
SPINNER_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏"
SPINNER_INTERVAL = 1.2      # Telegram rate-limits edits; ~1s is the safe floor.


def spinner_icon() -> str:
    return (f'<tg-emoji emoji-id="{SPINNER_EMOJI_ID}">'
            f"{SPINNER_FALLBACK}</tg-emoji>")


def eta_line(seconds: int) -> str:
    """How long this step usually takes, so waiting feels finite."""
    minutes = max(1, round(seconds / 60))
    return f"about {minutes} minute{'s' if minutes != 1 else ''}"


class Progress:
    """A status message that spins while a long step runs.

    Telegram has no typing indicator inside a message, so the animation is part
    of the text itself: an animated custom emoji, with a braille frame beside it
    for clients that render only the fallback glyph. `set_label` swaps the stage
    without restarting the spin, and every edit is best-effort — a cosmetic
    failure must never abort an article that took minutes to write.
    """

    def __init__(self, message, prefix: str = "", eta_seconds: int = 0):
        self._message = message
        self._prefix = prefix
        self._eta = eta_seconds
        self._label = ""
        self._frame = 0
        self._task = None
        self._last = None

    def _text(self) -> str:
        spin = SPINNER_FRAMES[self._frame % len(SPINNER_FRAMES)]
        head = " — ".join(p for p in (self._prefix, self._label) if p)
        line = f"{spinner_icon()} {html_lib.escape(head)} {spin}"
        if self._eta:
            line += f"\n<i>Takes {eta_line(self._eta)} — no need to wait here.</i>"
        return line

    async def _tick(self):
        try:
            while True:
                await asyncio.sleep(SPINNER_INTERVAL)
                self._frame += 1
                await self._edit()
        except asyncio.CancelledError:
            raise

    async def _edit(self):
        text = self._text()
        if text == self._last:
            return
        try:
            await self._message.edit_text(text, parse_mode="HTML")
            self._last = text
        except Exception:
            pass        # rate limits and "message is not modified" are harmless

    async def set_label(self, label: str):
        self._label = label
        self._frame += 1
        await self._edit()

    async def __aenter__(self):
        self._task = asyncio.create_task(self._tick())
        return self

    async def __aexit__(self, *exc):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        return False

    async def done(self, text: str, **kwargs):
        """Replace the spinner with a final, static line."""
        try:
            await self._message.edit_text(text, **kwargs)
            self._last = text
        except Exception:
            pass


# --- pure helpers -----------------------------------------------------------

def parse_cb(data: str):
    parts = data.split(":", 2)          # "blog:action[:arg]"
    action = parts[1]
    arg = parts[2] if len(parts) > 2 else None
    return action, arg


def chosen_title(draft: dict) -> str:
    return draft["title_a"] if draft["chosen_title"] == "a" else draft["title_b"]


def md_escape(text: str) -> str:
    """Escape legacy-Markdown specials so dynamic content can't break parse_mode='Markdown'."""
    for ch in ("_", "*", "`", "["):
        text = text.replace(ch, f"\\{ch}")
    return text


def md_link(label: str, url: str) -> str:
    """An inline link. Telegram reads the URL part literally, so an "_" in a
    Google Doc id cannot open an italic entity the way a bare URL does."""
    return f"[{md_escape(label)}]({url.replace(')', '%29')})"


_MD_LINK = re.compile(r"\[([^\]]*)\]\(([^)]*)\)")


def _markdown_to_plain(text: str) -> str:
    """Drop the markup, keep the words — and keep link URLs exactly as they are."""
    def plain(part: str) -> str:
        part = re.sub(r"(?<!\\)[*_`]", "", part)                  # entity markers
        return re.sub(r"\\([_*`\[])", r"\1", part)               # \_ -> _

    out, pos = [], 0
    for m in _MD_LINK.finditer(text):
        out.append(plain(text[pos:m.start()]))
        out.append(f"{plain(m.group(1))}: {m.group(2)}")
        pos = m.end()
    out.append(plain(text[pos:]))
    return "".join(out)


async def send_markdown(send, text: str, **kwargs):
    """Send with legacy Markdown; if Telegram rejects the markup, send it plain.

    A preview the operator never receives stalls the batch behind it, so a
    formatting slip must cost the formatting, not the message.
    """
    from telegram.error import BadRequest
    try:
        return await send(text, parse_mode="Markdown", **kwargs)
    except BadRequest as e:
        if "can't parse entities" not in str(e).lower():
            raise
        logger.warning("Markdown rejected (%s) — resending as plain text", e)
        return await send(_markdown_to_plain(text), **kwargs)


def preview_text(draft: dict, admin_url, issues: list) -> str:
    lines = [
        # Every block is labelled: the reviewer asked "what is this?" about an
        # unlabelled excerpt sitting under an unlabelled title.
        "📰 *Article title:*",
        md_escape(chosen_title(draft)),
        "",
        "📝 *Meta description* (the excerpt Google and the blog index show):",
        md_escape(draft["summary"] or ""),
        "",
        f"Tags: {md_escape(', '.join(draft['tags']))}" if draft["tags"] else "",
        # The link is a URL button under the message, not a Markdown link: a
        # Doc id with "_" (…XY_YEbCUI) sent as a text link would not open.
        "📄 Open it with the button below" if admin_url else "",
        "",
        "Status: draft for review — goes to Shopify after approval",
    ]
    if issues:
        lines += ["", "⚠️ Self-check:"] + [f"• {md_escape(i)}" for i in issues]
    return "\n".join(line for line in lines if line is not None)


class _TelegramHTML(HTMLParser):
    """Convert article HTML (<p>, <h2>, <ul>/<ol>, <strong>…) to Telegram-safe HTML."""

    def __init__(self):
        super().__init__()
        self.out = []
        self._ol_index = None

    def handle_starttag(self, tag, attrs):
        if tag in ("h1", "h2", "h3", "h4"):
            self.out.append("\n\n<b>")
        elif tag == "p":
            self.out.append("\n\n")
        elif tag in ("strong", "b"):
            self.out.append("<b>")
        elif tag in ("em", "i"):
            self.out.append("<i>")
        elif tag == "ol":
            self._ol_index = 1
        elif tag == "li":
            if self._ol_index is None:
                self.out.append("\n• ")
            else:
                self.out.append(f"\n{self._ol_index}. ")
                self._ol_index += 1
        elif tag == "br":
            self.out.append("\n")

    def handle_endtag(self, tag):
        if tag in ("h1", "h2", "h3", "h4"):
            self.out.append("</b>\n")
        elif tag in ("strong", "b"):
            self.out.append("</b>")
        elif tag in ("em", "i"):
            self.out.append("</i>")
        elif tag == "ol":
            self._ol_index = None

    def handle_data(self, data):
        self.out.append(html_lib.escape(data))


def html_to_telegram(body_html: str) -> str:
    parser = _TelegramHTML()
    parser.feed(body_html)
    text = "".join(parser.out)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    while "\n\n\n" in text:
        text = text.replace("\n\n\n", "\n\n")
    return text.strip()


def chunk_text(text: str, limit: int = 3900) -> list:
    """Split on paragraph boundaries to stay under Telegram's 4096-char cap."""
    chunks = []
    while len(text) > limit:
        cut = text.rfind("\n\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks


async def _send_article_body(msg, body_html: str):
    for chunk in chunk_text(html_to_telegram(body_html)):
        await msg.reply_text(chunk, parse_mode="HTML",
                             disable_web_page_preview=True)


def preview_keyboard(draft_id: str, has_doc: bool = True,
                     url: str = None) -> InlineKeyboardMarkup:
    rows = []
    if url:
        # A URL button is never parsed as Markdown, so the link arrives exactly
        # as stored, whatever characters the Doc id contains.
        label = ("🛒 Open in Shopify admin" if "myshopify.com" in url
                 or "/admin/" in url else "📄 Open the Google Doc")
        rows.append([InlineKeyboardButton(label, url=url)])
    rows.append([InlineKeyboardButton("✅ Publish",
                                      callback_data=f"blog:pub:{draft_id}")])
    if has_doc:
        # Reviewing in the document is more natural than retyping in Telegram:
        # the comment sits on the passage it is about.
        rows.append([InlineKeyboardButton(
            "💬 Apply my comments from the Doc",
            callback_data=f"blog:docnotes:{draft_id}")])
    rows += [
        [InlineKeyboardButton("🔄 Regenerate", callback_data=f"blog:regen:{draft_id}"),
         InlineKeyboardButton("🔀 Title A/B", callback_data=f"blog:title:{draft_id}")],
        [InlineKeyboardButton("✏️ Edit", callback_data=f"blog:editdraft:{draft_id}"),
         InlineKeyboardButton("🗑 Discard", callback_data=f"blog:discard:{draft_id}")],
    ]
    return InlineKeyboardMarkup(rows)


def blog_menu_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🆕 New article", callback_data="blog:new")],
        [InlineKeyboardButton("📊 From keyword sheet", callback_data="blog:pillars")],
        [InlineKeyboardButton("▶️ Run weekly batch now", callback_data="blog:batch")],
        [InlineKeyboardButton("✏️ Edit existing", callback_data="blog:listedit")],
        [InlineKeyboardButton("🗑 Delete existing", callback_data="blog:listdel")],
        [InlineKeyboardButton("⬅️ Back", callback_data="main:menu")],
    ])


def pillar_keyboard(sheet, uses) -> InlineKeyboardMarkup:
    """One row per pillar: its current round and the keywords still open in it."""
    rows = []
    for i, pillar in enumerate(sheet.pillars):
        left = sheet.remaining(pillar, uses)
        if left:
            label = f"{pillar} ({left} left · round {sheet.round_of(pillar, uses)})"
            rows.append([InlineKeyboardButton(label,
                                              callback_data=f"blog:pillar:{i}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="blog:menu")])
    return InlineKeyboardMarkup(rows)


def keyword_confirm_keyboard(pillar_index: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("✍️ Write this article",
                              callback_data=f"blog:writekw:{pillar_index}")],
        [InlineKeyboardButton("⏭ Next keyword",
                              callback_data=f"blog:skipkw:{pillar_index}")],
        [InlineKeyboardButton("⬅️ Back", callback_data="blog:pillars")],
    ])


def design_keyboard() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [[InlineKeyboardButton(label, callback_data=f"blog:design:{slug}")]
         for slug, label in DESIGNS.items()])


def article_gid(num: str) -> str:
    return f"gid://shopify/Article/{num}"


def article_list_keyboard(articles, action_prefix: str) -> InlineKeyboardMarkup:
    rows = []
    for a in articles:
        num = a["id"].rsplit("/", 1)[-1]
        mark = "🟢" if a.get("isPublished") else "📝"
        rows.append([InlineKeyboardButton(
            f"{mark} {a['title'][:40]}", callback_data=f"blog:{action_prefix}:{num}")])
    rows.append([InlineKeyboardButton("⬅️ Back", callback_data="blog:menu")])
    return InlineKeyboardMarkup(rows)


# --- draft creation flow ----------------------------------------------------

async def _create_and_preview(update, context, answers: dict, user_id: int):
    """Claude draft → self-check → Shopify draft article → preview message."""
    services = context.bot_data["services"]
    msg = update.effective_message
    topic = answers.get("topic")
    if not topic:
        await msg.reply_text(
            "⚠️ Original inputs are missing — please start over.",
            reply_markup=blog_menu_keyboard())
        return
    design = answers.get("design", "kein bestimmtes Design")
    status = await msg.reply_text("✍️ Claude is writing the draft …")
    spinner = Progress(status, "✍️ Writing the draft", eta_seconds=120)
    try:
        async with spinner:
            draft_data = await services.claude.draft_article(
                topic, design, answers.get("must", "-"))
            await spinner.set_label("self-check")
            check = await services.claude.self_check(draft_data)
        await spinner.done("✅ Draft written.")
    except ClaudeError as e:
        services.db.log_audit(user_id, "draft", "-", "error", str(e))
        await spinner.done(f"❌ Claude error: {e}")
        return
    draft_id = services.db.create_draft(
        user_id, draft_data["title_a"], draft_data["title_b"],
        draft_data["body_html"], draft_data["summary"], draft_data["tags"])
    if services.config.shopify_enabled:
        try:
            article = await services.shopify.create_article(
                services.config.blog_id, draft_data["title_a"], draft_data["body_html"],
                draft_data["summary"], draft_data["tags"], services.config.author_name)
        except ShopifyError as e:
            services.db.delete_draft(draft_id)
            services.db.log_audit(user_id, "article_create", "-", "error", str(e))
            await msg.reply_text(f"❌ Shopify error: {e}")
            return
        services.db.update_draft(draft_id, shopify_article_gid=article["id"])
        services.db.log_audit(user_id, "article_create", article["id"], "ok",
                              f"draft {draft_id}")
        admin_url = services.shopify.admin_url(article["id"])
    else:
        services.db.log_audit(user_id, "article_create", "-", "ok",
                              f"draft {draft_id} (local only, Shopify off)")
        admin_url = None
    draft = services.db.get_draft(draft_id)
    if admin_url is None:
        await _send_article_body(msg, draft["body_html"])
    await send_markdown(
        msg.reply_text, preview_text(draft, admin_url, check["issues"]),
        reply_markup=preview_keyboard(draft_id, url=admin_url),
        disable_web_page_preview=True)


# --- text-step handling (router calls this) ---------------------------------

async def handle_step(step: str, update: Update, context: ContextTypes.DEFAULT_TYPE):
    services = context.bot_data["services"]
    user_id = update.effective_user.id
    session = services.db.get_session(user_id)
    text = (update.effective_message.text or "").strip()
    ctx = session["context"]

    if step == "blog:topic":
        ctx["topic"] = text
        services.db.set_step(user_id, None, ctx)
        await update.effective_message.reply_text(
            "2/3 — Which design should be featured?",
            reply_markup=design_keyboard())
    elif step == "blog:must":
        ctx["must"] = text
        services.db.set_step(user_id, None, ctx)
        await _create_and_preview(update, context, ctx, user_id)
    elif step == "blog:swaphint":
        services.db.set_step(user_id, None, ctx)
        await _swap_proposal(update, context, ctx.get("batch_id"),
                             ctx.get("swap_index"), text, user_id)
    elif step == "blog:batchfeedback":
        services.db.set_step(user_id, None, ctx)
        await _redo_proposals(update, context, ctx.get("batch_id"), text, user_id)
    elif step == "blog:imagefeedback":
        services.db.set_step(user_id, None, ctx)
        await _image_feedback(update, context, ctx, text, user_id)
    elif step == "blog:editdraft":
        draft_id = ctx.get("draft_id")
        draft = services.db.get_draft(draft_id) if draft_id else None
        services.db.set_step(user_id, None, ctx)
        if draft is None:
            await update.effective_message.reply_text(
                "⚠️ This draft no longer exists.",
                reply_markup=blog_menu_keyboard())
            return
        status = await update.effective_message.reply_text("✍️ Claude is revising …")
        spinner = Progress(status, "✍️ Revising", eta_seconds=60)
        gid = draft.get("shopify_article_gid")
        try:
            async with spinner:
                new_body = await services.claude.revise_article(
                    draft["body_html"], text)
                if gid:
                    await services.shopify.update_article(gid, {"body": new_body})
            await spinner.done("✅ Revised.")
        except (ClaudeError, ShopifyError) as e:
            services.db.log_audit(user_id, "article_edit", gid or "-", "error", str(e))
            await update.effective_message.reply_text(f"❌ Error: {e}")
            return
        services.db.update_draft(draft_id, body_html=new_body)
        services.db.log_audit(user_id, "article_edit", gid or "-", "ok", text[:200])

        # The learning loop: a correction meant as a general rule is remembered
        # for every future article, not just applied to this one.
        if services.rules is not None:
            try:
                verdict = await classify_feedback(services.claude, text)
                if verdict.get("is_general_rule") and verdict.get("rule_text"):
                    rule_en = verdict.get("rule_text_en") or ""
                    services.rules.add(verdict["rule_text"], source=text[:120],
                                       text_en=rule_en)
                    services.db.log_audit(user_id, "rule_added", "-", "ok",
                                          (rule_en or verdict["rule_text"])[:200])
                    de_line = (f"\n_DE (as the writer receives it):_ "
                               f"„{md_escape(verdict['rule_text'])}“") if rule_en else ""
                    await update.effective_message.reply_text(
                        "📌 Saved as a permanent rule for future articles:\n"
                        f"„{md_escape(rule_en or verdict['rule_text'])}“"
                        f"{de_line}\n\n"
                        "Use /rules to review or remove it.",
                        parse_mode="Markdown")
                    # A rule applies to everyone's articles from now on.
                    await notify_team(
                        context, services, user_id,
                        f"📌 *{md_escape(_actor_name(update))}* taught the bot "
                        f"a new rule:\n„{md_escape(rule_en or verdict['rule_text'])}“"
                        "\n\n_It applies to every article from now on. "
                        "Use /rules to review or remove it._")
            except ClaudeError:
                pass  # a failed classification must never block the edit itself
        draft = services.db.get_draft(draft_id)
        admin_url = services.shopify.admin_url(gid) if gid else None
        if admin_url is None:
            await _send_article_body(update.effective_message, draft["body_html"])
        await send_markdown(
            update.effective_message.reply_text, preview_text(draft, admin_url, []),
            reply_markup=preview_keyboard(draft_id, url=admin_url),
            disable_web_page_preview=True)
    elif step == "blog:exttitle":
        gid = ctx.get("article_gid")
        services.db.set_step(user_id, None, ctx)
        try:
            await services.shopify.update_article(gid, {"title": text})
        except ShopifyError as e:
            services.db.log_audit(user_id, "article_edit", gid, "error", str(e))
            await update.effective_message.reply_text(f"❌ Shopify error: {e}")
            return
        services.db.log_audit(user_id, "article_edit", gid, "ok", f"title={text[:80]}")
        await update.effective_message.reply_text("✅ Title changed.",
                                                  reply_markup=blog_menu_keyboard())
    elif step == "blog:extbody":
        gid = ctx.get("article_gid")
        services.db.set_step(user_id, None, ctx)
        status = await update.effective_message.reply_text("✍️ Claude is revising …")
        spinner = Progress(status, "✍️ Revising", eta_seconds=60)
        try:
            async with spinner:
                article = await services.shopify.get_article(gid)
                new_body = await services.claude.revise_article(article["body"], text)
                await services.shopify.update_article(gid, {"body": new_body})
            await spinner.done("✅ Revised.")
        except (ClaudeError, ShopifyError) as e:
            services.db.log_audit(user_id, "article_edit", gid, "error", str(e))
            await spinner.done(f"❌ Error: {e}")
            return
        services.db.log_audit(user_id, "article_edit", gid, "ok", text[:200])
        await update.effective_message.reply_text("✅ Article revised.",
                                                  reply_markup=blog_menu_keyboard())



# --- keyword-sheet flow -------------------------------------------------------

# Supporting keywords per article: aim for this many, never more than the max.
SUPPORTING_TARGET = 6
SUPPORTING_MIN = 5
SUPPORTING_MAX = 8


def settle_supporting(proposals: list, pool: list) -> list:
    """Keep each proposal's supporting keywords inside the offered pool.

    The pool is the sheet's least-used slice, so a keyword the model invents —
    or a favourite it reaches for again — cannot be tracked or rotated. Within
    one batch no supporting keyword is shared while the pool still has unused
    ones; a proposal left short is topped up from the pool in rotation order.
    """
    canon = {p.strip().lower(): p for p in pool}
    focus = {p.get("keyword", "").strip().lower() for p in proposals}
    taken = set(focus)
    for prop in proposals:
        own = prop.get("keyword", "").strip().lower()
        chosen = []
        for s_kw in prop.get("supporting_keywords") or []:
            key = str(s_kw).strip().lower()
            if key in canon and key not in taken and canon[key] not in chosen:
                chosen.append(canon[key])
        for allow_shared in (False, True):        # unused first, then repeats
            for key, name in canon.items():
                if len(chosen) >= SUPPORTING_MIN:
                    break
                if key == own or key in focus or name in chosen:
                    continue
                if key in taken and not allow_shared:
                    continue
                chosen.append(name)
        chosen = chosen[:SUPPORTING_MAX]
        taken.update(c.lower() for c in chosen)
        prop["supporting_keywords"] = chosen
    return proposals


def _supporting_pool(services, pillar: str, focus: list) -> list:
    if not services.keywords:
        return []
    return services.keywords.supporting_candidates(
        pillar, services.db.keyword_use_counts("supporting"), exclude=set(focus))


def _next_pillar(services):
    """The pillar furthest behind: lowest round, then least of it done.

    Progress is a share of the pillar, so a 13-keyword pillar is not starved
    for months while a 110-keyword one works through its list.
    """
    sheet = services.keywords
    uses = services.db.keyword_use_counts()
    best = None
    for i, pillar in enumerate(sheet.pillars):
        total = len(sheet.ranked(pillar, uses))
        if not total:
            continue
        done = (total - sheet.remaining(pillar, uses)) / total
        key = (sheet.round_of(pillar, uses), done, i)
        if best is None or key < best[0]:
            best = (key, pillar)
    return best[1] if best else None


async def _sync_keyword_marks(services, keywords, user_id: int):
    """Refresh the "Used in blog" cells of these keywords in the live sheet.

    Never fatal: the article is already written and recorded in the database;
    a sheet that cannot be reached only means the marks catch up next time.
    """
    keywords = [k for k in keywords if k]
    if not services.keywords or not keywords:
        return
    marks = services.db.keyword_marks(keywords)
    target = ", ".join(sorted(marks))[:200]
    try:
        rows = await asyncio.to_thread(services.keywords.mark_usage, marks)
    except Exception as e:
        logger.warning("Could not mark keywords in the sheet: %s", e)
        services.db.log_audit(user_id, "keyword_sheet_mark", target, "error",
                              str(e)[:200])
        return
    if rows:
        services.db.log_audit(user_id, "keyword_sheet_mark", target, "ok",
                              f"{rows} rows")


async def _record_keywords(services, user_id: int, draft_id: str, pillar: str,
                           focus: str, supporting: list, title: str):
    """Spend the keywords on this draft, then show it in the sheet."""
    services.db.record_keyword_use(focus, pillar, "focus", draft_id, title)
    for s_kw in supporting:
        services.db.record_keyword_use(s_kw, pillar, "supporting", draft_id, title)
    services.db.log_audit(user_id, "keyword_used", focus, "ok",
                          f"draft {draft_id}; supporting: "
                          + ", ".join(supporting)[:150])
    await _sync_keyword_marks(services, [focus, *supporting], user_id)

async def _write_from_keyword(update, context, pillar: str, kw, user_id: int,
                              proposal: dict = None, batch_id: str = None):
    """Run the three-pass SEO pipeline and file the result as a Shopify draft."""
    services = context.bot_data["services"]
    msg = update.effective_message
    status = await msg.reply_text(f"✍️ Writing \u201e{kw.keyword}\u201c …")
    spinner = Progress(status, f"✍️ \u201e{kw.keyword}\u201c", eta_seconds=210)

    if proposal and proposal.get("supporting_keywords"):
        supporting = proposal["supporting_keywords"][:SUPPORTING_MAX]
    elif services.keywords:
        supporting = services.keywords.supporting_candidates(
            pillar, services.db.keyword_use_counts("supporting"),
            exclude={kw.keyword})[:SUPPORTING_TARGET]
    else:
        supporting = []

    # Only link to articles that are actually live, so links never 404.
    links = []
    if services.config.shopify_enabled:
        try:
            handle, existing = await services.shopify.list_articles(
                services.config.blog_id, first=10)
            links = [(a["title"], f"https://amawalls.com/blogs/{handle}/{a['handle']}")
                     for a in existing if a.get("isPublished")][:6]
        except ShopifyError:
            links = []

    async def progress(label, findings):
        await spinner.set_label(label)

    try:
        async with spinner:
            draft_data, findings = await services.writer.write(
                kw.keyword, pillar, supporting, internal_links=links,
                on_progress=progress)
    except ClaudeError as e:
        services.db.log_audit(user_id, "seo_draft", kw.keyword, "error", str(e))
        await spinner.done(f"❌ \u201e{kw.keyword}\u201c failed: {e}")
        # A failed article used to end the batch silently, abandoning the
        # remaining ones with no way back in. Offer the two ways forward.
        if batch_id:
            await msg.reply_text(
                f"The batch is paused at \u201e{md_escape(kw.keyword)}\u201c.",
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(
                        "🔄 Retry this article",
                        callback_data=f"blog:bretry:{batch_id}")],
                    [InlineKeyboardButton(
                        "⏭ Skip to the next one",
                        callback_data=f"blog:bskip:{batch_id}")],
                ]))
        return
    await spinner.done(f"✅ \u201e{kw.keyword}\u201c written.")

    draft_id = services.db.create_draft(
        user_id, draft_data["title_a"], draft_data["title_b"],
        draft_data["body_html"], draft_data["summary"], draft_data["tags"])
    await _record_keywords(services, user_id, draft_id, pillar, kw.keyword,
                           supporting, draft_data["title_a"])
    ctx = services.db.get_session(user_id)["context"]
    ctx.update({"keyword": kw.keyword, "pillar": pillar})
    if batch_id:
        ctx["batch_id"] = batch_id
    services.db.set_step(user_id, None, ctx)

    # The reviewable copy lives in Google Docs; Shopify only receives the article
    # once the operator approves it (reviewer decision 2026-09-01).
    doc_url = None
    if services.docs:
        try:
            number = services.db.next_article_number()
            doc = services.docs.create_draft(
                number, draft_data["title_a"], draft_data["body_html"],
                draft_data["summary"], kw.keyword, supporting, findings)
            doc_url = doc.get("webViewLink")
            services.db.update_draft(draft_id, doc_url=doc_url,
                                     doc_file_id=doc.get("id"))
            services.db.log_audit(user_id, "doc_created", doc.get("name", ""), "ok",
                                  doc_url or "")
        except DriveQuotaError as e:
            logger.warning("Google Doc draft unavailable: %s", e)
            await msg.reply_text(
                "ℹ️ Google Doc draft skipped — the automation folder is a personal "
                "My Drive folder. Convert it to a Shared Drive to enable this.")
        except Exception as e:
            logger.warning("Google Doc draft failed: %s", e)
    services.db.log_audit(user_id, "seo_draft", kw.keyword, "ok", f"draft {draft_id}")
    admin_url = doc_url

    from bot import style_check
    words = style_check.word_count(draft_data["body_html"])
    density = style_check.keyword_density(draft_data["body_html"], kw.keyword)
    draft = services.db.get_draft(draft_id)

    supporting_line = ""
    if supporting:
        supporting_line = ("\n🏷 Additional Keywords: "
                           + md_escape(", ".join(supporting[:8])))
    header = (f"🔑 Focus Keyword: {md_escape(kw.keyword)}"
              f"{supporting_line}\n"
              f"📊 Keyword density: {density}%  ·  📏 {words} words\n"
              f"📂 {md_escape(pillar)}")

    # Facts the writer was unsure about: a human must verify these before publishing.
    uncertain = draft_data.get("uncertain_facts") or []
    if uncertain:
        header += ("\n\n⚠️ *Please verify:*\n"
                   + "\n".join(f"• {md_escape(str(u))}" for u in uncertain[:6]))
    # Images come after the text is approved: judging both at once splits the
    # reviewer's attention, and a rejected article makes its mockups moot.
    services.db.update_draft(draft_id, image_keyword=kw.keyword,
                             image_pillar=pillar)
    await send_markdown(
        msg.reply_text, header + "\n\n" + preview_text(draft, admin_url, findings),
        reply_markup=preview_keyboard(draft_id, url=admin_url),
        disable_web_page_preview=True)


# Room words that can be preferred: they are what the mockup filenames carry.
KNOWN_ROOM_WORDS = ("büro", "buero", "homeoffice", "office", "kanzlei", "praxis",
                    "wohnzimmer", "schlafzimmer", "esszimmer", "flur",
                    "besprechung", "meeting")


def extract_image_words(instruction: str) -> list:
    """Room words the operator named, e.g. "büro" and "homeoffice".

    Only words that appear in the library's filenames are useful — preferring a
    word no mockup carries would silently do nothing.
    """
    low = instruction.lower()
    return [w for w in KNOWN_ROOM_WORDS if w in low]


async def _image_feedback(update, context, ctx: dict, instruction: str,
                          user_id: int):
    """Re-pick the mockups from what the operator asked for, and remember it."""
    services = context.bot_data["services"]
    msg = update.effective_message
    draft_id = ctx.get("draft_id")
    keyword = ctx.get("img_keyword") or ""
    pillar = ctx.get("img_pillar") or ""

    words = extract_image_words(instruction)
    if words and services.rules is not None:
        # Stored on a rule so the preference survives and applies to every later
        # article — the reviewer should not restate it each week.
        rule = services.rules.add(
            f"Bildauswahl: bevorzuge Mockups mit {', '.join(words)} im Dateinamen.",
            source=instruction[:120],
            text_en=(f"Image choice: prefer mockups with "
                     f"{', '.join(words)} in the filename."))
        services.rules.set_image_words(rule, words)
        services.db.log_audit(user_id, "image_pref_added", "-", "ok",
                              ", ".join(words))
        await msg.reply_text(
            "📌 Saved for every future article:\n"
            f"„Prefer images with {md_escape(', '.join(words))} in the title“\n\n"
            "Use /rules to review or remove it.",
            parse_mode="Markdown")
    else:
        services.db.log_audit(user_id, "image_feedback", "-", "ok",
                              instruction[:200])
        await msg.reply_text(
            "📝 Noted. I can only filter mockups by words in their filename — "
            "naming a room (büro, homeoffice, praxis …) is what takes effect.")

    if draft_id:
        await _offer_images(msg, services, draft_id, keyword, pillar, user_id)


async def _show_keyword(query, services, pillar_index: int, offset: int = 0):
    pillar = services.keywords.pillars[pillar_index]
    uses = services.db.keyword_use_counts()
    ranked = services.keywords.ranked(pillar, uses)
    if not ranked:
        await query.edit_message_text(
            f"⚠️ „{pillar}“ has no keywords in the sheet.",
            reply_markup=blog_menu_keyboard())
        return None, None
    kw = ranked[min(offset, len(ranked) - 1)]
    times = uses.get(kw.keyword.lower(), 0)
    sheet = services.keywords
    stats = (f"📈 {kw.volume:,}/month · Competition: {kw.competition or 'unknown'}"
             .replace(",", "."))
    text = (f"📂 *{md_escape(pillar)}* · round {sheet.round_of(pillar, uses)}"
            f" · {sheet.remaining(pillar, uses)} left in this round\n\n"
            f"Next keyword ({offset + 1}/{len(ranked)}):\n"
            f"🔑 *{md_escape(kw.keyword)}*\n{stats}")
    if times:
        text += f"\n_Already used in {times} article(s)._"
    await query.edit_message_text(
        text, reply_markup=keyword_confirm_keyboard(pillar_index),
        parse_mode="Markdown")
    return pillar, kw


# Words the operator asked to favour when choosing a mockup, learned from their
# feedback at the image step and applied to every later article.
IMAGE_PREFS_KEY = "image_prefs"


def _image_prefs(services) -> list:
    """Room words the operator wants favoured, e.g. ["büro", "homeoffice"]."""
    if services.rules is None:
        return []
    words = []
    for rule in services.rules.all():
        for word in (rule.get("image_words") or []):
            if word not in words:
                words.append(word)
    return words


async def _offer_images(msg, services, draft_id: str, keyword: str, pillar: str,
                        user_id: int = None):
    """Show 2-3 matching mockups, or offer to generate one when none fit."""
    from bot.google_drive import image_brief, suggest_images

    if not services.google or not services.config.drive_mockups_folder_id:
        return
    try:
        images = services.images_cached()
        picks = suggest_images(images, [keyword, pillar],
                               prefer=_image_prefs(services),
                               exclude=services.db.used_images())
    except Exception as e:                      # Drive hiccup must not block review
        logger.warning("Image lookup failed: %s", e)
        return

    if not picks:
        await msg.reply_text(
            "🖼 No suitable mockup found in _All Mockups.\n\n"
            f"Suggested image to create:\n_{md_escape(image_brief(keyword, pillar))}_",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton(
                "🎨 Generate an image", callback_data=f"blog:genimg:{draft_id}")]]),
            parse_mode="Markdown")
        return

    from telegram import InputMediaPhoto
    media, buttons = [], []
    for n, pick in enumerate(picks, 1):
        try:
            data = services.google.download(pick["id"])
        except Exception:
            continue
        media.append(InputMediaPhoto(data, caption=f"{n}. {pick['name'][:180]}"))
        buttons.append([InlineKeyboardButton(f"✅ Use image {n}",
                                             callback_data=f"blog:useimg:{draft_id}:{n}")])
    if not media:
        return
    await msg.reply_media_group(media)
    buttons.append([InlineKeyboardButton("🎨 Generate instead",
                                         callback_data=f"blog:genimg:{draft_id}")])
    # Typing here used to reach nothing. The reviewer's instinct is to say what
    # is wrong with the selection, and that instruction should shape every later
    # article, not just be re-picked by hand each week.
    if user_id is not None:
        ctx = services.db.get_session(user_id)["context"]
        ctx["draft_id"] = draft_id
        ctx.update({"img_keyword": keyword, "img_pillar": pillar})
        # The button only carries a position, so the offered files are recorded
        # here; without this the chosen image cannot be identified afterwards
        # and the same mockups keep coming back on the next article.
        ctx["img_offered"] = [{"id": p["id"], "name": p["name"]}
                              for p in picks[:len(media)]]
        services.db.set_step(user_id, "blog:imagefeedback", ctx)
    await msg.reply_text(
        "🖼 Matching mockups — which one for the article?\n\n"
        "💬 _Or write what you want instead — e.g. „always use images with "
        "„büro“ or „homeoffice“ in the title“._",
        reply_markup=InlineKeyboardMarkup(buttons), parse_mode="Markdown")


# --- weekly batch -------------------------------------------------------------

BATCH_SIZE = 3


def proposals_text(proposals: list, pillar: str) -> str:
    lines = [f"📋 *{md_escape(pillar)}* — {len(proposals)} proposals\n"]
    for n, p in enumerate(proposals, 1):
        lines.append(
            f"*{n}. {md_escape(p['title'])}*\n"
            f"🔑 {md_escape(p['keyword'])}\n"
            f"_{md_escape(p.get('value', ''))}_\n"
            + "\n".join(f"  • {md_escape(o)}" for o in p.get("outline", [])[:6]))
    # The buttons are not the only way in: a reviewer's first instinct is to
    # type what they want changed, and that used to reach nothing at all.
    lines.append("💬 _Or just write what you want changed — e.g. „vary the "
                 "topics more, don\'t explain the basics every time“._")
    return "\n\n".join(lines)


def batch_keyboard(batch_id: str, count: int) -> InlineKeyboardMarkup:
    rows = [[InlineKeyboardButton("✅ Approve all & write",
                                  callback_data=f"blog:bstart:{batch_id}")]]
    rows.append([InlineKeyboardButton(f"🔄 Replace #{n}",
                                      callback_data=f"blog:bswap:{batch_id}:{n}")
                 for n in range(1, count + 1)])
    rows.append([InlineKeyboardButton("❌ Cancel",
                                      callback_data=f"blog:bcancel:{batch_id}")])
    return InlineKeyboardMarkup(rows)


async def _swap_proposal(update, context, batch_id, index, instruction: str,
                         user_id: int):
    """Replace one proposal, steered by what the reviewer asked for."""
    services = context.bot_data["services"]
    msg = update.effective_message
    batch = services.db.get_batch(batch_id) if batch_id else None
    if batch is None or index is None:
        await msg.reply_text("⚠️ This batch no longer exists.",
                             reply_markup=blog_menu_keyboard())
        return
    proposals = batch["proposals"]
    guidance = "" if instruction.strip() in ("-", "—") else instruction.strip()

    # Keep the same keyword when the reviewer asked for a different angle: they
    # rejected the treatment, not the search term. Only "-" means "next keyword".
    chosen = {p["keyword"].lower() for p in proposals}
    if guidance:
        picks = [_keyword_for(services, batch["pillar"], proposals[index]["keyword"])]
    else:
        ranked = services.keywords.ranked(
            batch["pillar"], services.db.keyword_use_counts(), exclude=chosen)
        if not ranked:
            await msg.reply_text("⚠️ No further keyword available.",
                                 reply_markup=blog_menu_keyboard())
            return
        picks = ranked[:1]
    if picks[0] is None:
        await msg.reply_text("⚠️ Keyword no longer in the sheet.",
                             reply_markup=blog_menu_keyboard())
        return

    pool = _supporting_pool(services, batch["pillar"],
                            [p["keyword"] for p in proposals] + [picks[0].keyword])
    status = await msg.reply_text("🔄 Creating replacement proposal …")
    spinner = Progress(status, f"🔄 Replacing #{index + 1}", eta_seconds=30)
    try:
        async with spinner:
            new = await propose_articles(
                services.claude, picks, batch["pillar"],
                services.rules.as_prompt_block() if services.rules else "",
                guidance=guidance,
                avoid=[proposals[index]["title"]],
                published=await _published_titles(services),
                brief=_brief(services),
                supporting_pool=pool)
        await spinner.done(f"✅ Proposal #{index + 1} replaced.")
    except ClaudeError as e:
        await spinner.done(f"❌ Claude error: {e}")
        return
    if new:
        proposals[index] = new[0]
        # The others keep theirs; only the new one is fitted around them.
        others = {s_kw.lower() for n, p in enumerate(proposals) if n != index
                  for s_kw in p.get("supporting_keywords", [])}
        settle_supporting([new[0]], [p for p in pool if p.lower() not in others]
                          or pool)
        import json as _json
        services.db.update_batch(batch_id, proposals_json=_json.dumps(proposals))
        services.db.log_audit(user_id, "proposal_replaced", batch_id, "ok",
                              guidance[:200] or "next keyword")
    _await_batch_feedback(services, user_id, batch_id)
    await msg.reply_text(
        proposals_text(proposals, batch["pillar"]),
        reply_markup=batch_keyboard(batch_id, len(proposals)),
        parse_mode="Markdown")


async def _redo_proposals(update, context, batch_id, instruction: str,
                          user_id: int):
    """Re-propose the whole batch from free-text feedback."""
    services = context.bot_data["services"]
    msg = update.effective_message
    batch = services.db.get_batch(batch_id) if batch_id else None
    if batch is None:
        await msg.reply_text("⚠️ This batch no longer exists.",
                             reply_markup=blog_menu_keyboard())
        return
    old = batch["proposals"]
    picks = [k for k in (_keyword_for(services, batch["pillar"], p["keyword"])
                         for p in old) if k is not None]
    if not picks:
        await msg.reply_text("⚠️ Keywords no longer in the sheet.",
                             reply_markup=blog_menu_keyboard())
        return

    pool = _supporting_pool(services, batch["pillar"], [k.keyword for k in picks])
    status = await msg.reply_text("🔄 Rethinking the proposals …")
    spinner = Progress(status, "🔄 Rethinking the proposals", eta_seconds=45)
    try:
        async with spinner:
            new = await propose_articles(
                services.claude, picks, batch["pillar"],
                services.rules.as_prompt_block() if services.rules else "",
                guidance=instruction.strip(),
                avoid=[p["title"] for p in old],
                published=await _published_titles(services),
                brief=_brief(services),
                supporting_pool=pool)
        await spinner.done("✅ New proposals ready.")
    except ClaudeError as e:
        await spinner.done(f"❌ Claude error: {e}")
        return
    if not new:
        await msg.reply_text("❌ No proposals returned — please try again.")
        return
    settle_supporting(new, pool)
    import json as _json
    services.db.update_batch(batch_id, proposals_json=_json.dumps(new))
    services.db.log_audit(user_id, "batch_reproposed", batch_id, "ok",
                          instruction[:200])

    # Feedback on topic choice is a lasting preference, exactly like feedback on
    # a finished article: the reviewer should not have to repeat it every week.
    if services.rules is not None:
        try:
            verdict = await classify_feedback(services.claude, instruction)
            if verdict.get("is_general_rule") and verdict.get("rule_text"):
                rule_en = verdict.get("rule_text_en") or ""
                services.rules.add(verdict["rule_text"], source=instruction[:120],
                                   text_en=rule_en)
                services.db.log_audit(user_id, "rule_added", "-", "ok",
                                      (rule_en or verdict["rule_text"])[:200])
                await msg.reply_text(
                    "📌 Saved as a permanent rule for future batches:\n"
                    f"„{md_escape(rule_en or verdict['rule_text'])}“\n\n"
                    "Use /rules to review or remove it.",
                    parse_mode="Markdown")
        except ClaudeError:
            pass
    _await_batch_feedback(services, user_id, batch_id)
    await msg.reply_text(
        proposals_text(new, batch["pillar"]),
        reply_markup=batch_keyboard(batch_id, len(new)),
        parse_mode="Markdown")


async def notify_team(context, services, actor_id: int, text: str):
    """Tell the other operators what just happened.

    Rules, used keywords and used images are already shared — the learning is
    team-wide. What was missing is visibility: three people worked without
    seeing each other, so two could review the same article or be surprised by
    a rule a colleague taught the bot.

    Best-effort per recipient: someone who never pressed Start cannot be
    messaged, and that must not break the action that triggered this.
    """
    for uid in sorted(services.config.allowlist_user_ids):
        if uid == actor_id:
            continue
        if not services.db.has_started(uid):
            continue
        try:
            await context.bot.send_message(uid, text, parse_mode="Markdown",
                                           disable_web_page_preview=True)
        except Exception as e:
            logger.warning("Could not notify %s: %s", uid, e)


def _actor_name(update) -> str:
    """How a teammate is named in a notification."""
    u = update.effective_user
    if u is None:
        return "Someone"
    return u.first_name or (f"@{u.username}" if u.username else str(u.id))


async def _published_titles(services) -> list:
    """Titles already on the blog, so a proposal can avoid repeating them.

    The workflow asks the bot to "check existing blog post and try to find new
    content ... we do not want to write about the same topic too often".
    """
    if not services.config.shopify_enabled:
        return []
    try:
        _, articles = await services.shopify.list_articles(
            services.config.blog_id, first=50)
        return [a["title"] for a in articles if a.get("title")]
    except ShopifyError as e:
        logger.warning("Could not list published articles: %s", e)
        return []


def _brief(services) -> str:
    """The operator's live brief from Drive, or "" when it is unavailable."""
    if services.prompts is None:
        return ""
    parts = [services.prompts.text("workflow"), services.prompts.text("prompt")]
    return "\n\n".join(p for p in parts if p)


def _await_batch_feedback(services, user_id: int, batch_id: str):
    """Let the reviewer answer the proposals by simply typing.

    Without a step set, a typed reply reaches the router and is dropped — the
    reviewer wrote a considered instruction and nothing happened.
    """
    ctx = services.db.get_session(user_id)["context"]
    ctx["batch_id"] = batch_id
    services.db.set_step(user_id, "blog:batchfeedback", ctx)


def _keyword_for(services, pillar: str, keyword: str):
    """Find a keyword row again by name, so a re-proposal keeps its volume data."""
    for k in services.keywords.ranked(pillar, set()):
        if k.keyword.lower() == keyword.lower():
            return k
    return None


async def _start_batch(update, context, user_id: int, pillar: str = None):
    """Pick the next keywords and propose three articles for approval."""
    services = context.bot_data["services"]
    msg = update.effective_message
    if not services.keywords:
        await msg.reply_text("⚠️ Keyword sheet not available.")
        return

    # Not simply the first tab: that sent every manual run to the same pillar.
    pillar = pillar or _next_pillar(services)
    ranked = (services.keywords.ranked(pillar, services.db.keyword_use_counts())
              if pillar else [])
    if not ranked:
        await msg.reply_text("⚠️ The keyword sheet has no keywords to propose.",
                             reply_markup=blog_menu_keyboard())
        return

    # Least-used first, so each batch moves on to keywords without an article.
    picks = ranked[:BATCH_SIZE]
    pool = _supporting_pool(services, pillar, [k.keyword for k in picks])
    status = await msg.reply_text(
        f"📋 Creating {len(picks)} proposals for \u201e{pillar}\u201c …")
    spinner = Progress(status, f"📋 Creating {len(picks)} proposals",
                       eta_seconds=45)
    try:
        async with spinner:
            proposals = await propose_articles(
                services.claude, picks, pillar,
                services.rules.as_prompt_block() if services.rules else "",
                published=await _published_titles(services),
                brief=_brief(services),
                supporting_pool=pool)
    except ClaudeError as e:
        await spinner.done(f"❌ Claude error: {e}")
        return
    if not proposals:
        await spinner.done("❌ No proposals returned — please try again.")
        return
    settle_supporting(proposals, pool)
    await spinner.done(f"✅ {len(proposals)} proposals ready.")

    batch_id = services.db.create_batch(user_id, pillar, proposals)
    services.db.log_audit(user_id, "batch_proposed", pillar, "ok",
                          f"{len(proposals)} proposals")
    _await_batch_feedback(services, user_id, batch_id)
    await status.edit_text(proposals_text(proposals, pillar),
                           reply_markup=batch_keyboard(batch_id, len(proposals)),
                           parse_mode="Markdown")


async def _run_next_in_batch(update, context, batch_id: str, user_id: int):
    """Write the next approved article. Sequential: one at a time, by design —
    the operator should never have two drafts awaiting review."""
    services = context.bot_data["services"]
    batch = services.db.get_batch(batch_id)
    if batch is None:
        return
    proposals = batch["proposals"]
    index = batch["current_index"]

    if index >= len(proposals):
        services.db.update_batch(batch_id, status="done")
        await update.effective_message.reply_text(
            f"🎉 Batch complete — {len(proposals)} articles processed.",
            reply_markup=blog_menu_keyboard())
        return

    proposal = proposals[index]
    kw = _KeywordLike(proposal["keyword"])
    await update.effective_message.reply_text(
        f"✍️ Article {index + 1}/{len(proposals)}: *{md_escape(proposal['title'])}*",
        parse_mode="Markdown")
    services.db.update_batch(batch_id, status="running")
    await _write_from_keyword(update, context, batch["pillar"], kw, user_id,
                              proposal=proposal, batch_id=batch_id)


async def scheduled_batch(context, user_id: int):
    """Weekly entry point. Unlike the button flow there is no message to reply
    to, so it sends a fresh one and picks the pillar with the most keywords left.
    """
    services = context.bot_data["services"]
    if not services.keywords:
        return
    if services.db.active_batch(user_id):
        logger.info("Skipping weekly batch for %s — one is still open", user_id)
        return

    pillar = _next_pillar(services)
    if pillar is None:
        await context.bot.send_message(
            user_id, "⚠️ The keyword sheet is empty — please add keywords.")
        return
    uses = services.db.keyword_use_counts()
    remaining = services.keywords.remaining(pillar, uses)
    round_no = services.keywords.round_of(pillar, uses)

    sent = await context.bot.send_message(
        user_id, f"🗓 Weekly batch: creating proposals for \u201e{pillar}\u201c …")

    class _Shim:                      # gives _start_batch something to reply to
        effective_message = sent

    await _start_batch(_Shim(), context, user_id, pillar)

    if remaining <= BATCH_SIZE:       # this batch closes the round
        await context.bot.send_message(
            user_id,
            f"ℹ️ \u201e{pillar}\u201c finishes round {round_no} with this batch — "
            "after that its keywords start their next round. Add new keywords "
            "to the sheet if you want fresh ones instead.")


class _KeywordLike:
    """Minimal stand-in so batch articles reuse the single-article writer."""

    def __init__(self, keyword: str, volume: int = 0, competition: str = ""):
        self.keyword = keyword
        self.volume = volume
        self.competition = competition


# --- callbacks ---------------------------------------------------------------

async def answer_quietly(query, *args, **kwargs):
    """Acknowledge a button tap, tolerating one Telegram already expired.

    Updates are handled one at a time, so a tap made while an article is being
    written waits minutes; by then Telegram refuses the acknowledgement. That
    refusal used to abort the handler before it did what was asked.
    """
    from telegram.error import BadRequest
    try:
        await query.answer(*args, **kwargs)
    except BadRequest as e:
        if "query is too old" not in str(e).lower() and \
                "query id is invalid" not in str(e).lower():
            raise
        logger.info("Late button tap, acknowledged too late: %s", e)



@authorized
async def callbacks(update: Update, context: ContextTypes.DEFAULT_TYPE):
    services = context.bot_data["services"]
    query = update.callback_query
    user_id = update.effective_user.id
    action, arg = parse_cb(query.data)
    await answer_quietly(query)

    if action == "menu":
        services.db.set_step(user_id, None, {})
        await query.edit_message_text("📝 Blog — choose an action:",
                                      reply_markup=blog_menu_keyboard())
        return

    if action == "batch":
        await query.edit_message_text("▶️ Starting weekly batch …")
        await _start_batch(update, context, user_id)
        return

    if action == "bstart":
        batch = services.db.get_batch(arg)
        if batch is None:
            await query.edit_message_text("⚠️ This batch no longer exists.",
                                          reply_markup=blog_menu_keyboard())
            return
        services.db.log_audit(user_id, "batch_approved", arg, "ok", "")
        await notify_team(
            context, services, user_id,
            f"▶️ *{md_escape(_actor_name(update))}* started a batch of "
            f"{len(batch['proposals'])} articles "
            f"(„{md_escape(batch['pillar'])}“).\n"
            "_Leave this one to them to avoid duplicate work._")
        # Approval ends the proposal conversation: a message typed later belongs
        # to the article under review, not to a re-proposal.
        services.db.set_step(user_id, None, {})
        await query.edit_message_text(
            f"✅ Approved — writing {len(batch['proposals'])} articles one after another.")
        await _run_next_in_batch(update, context, arg, user_id)
        return

    if action in ("bretry", "bskip"):
        batch = services.db.get_batch(arg)
        if batch is None:
            await query.edit_message_text("⚠️ This batch no longer exists.",
                                          reply_markup=blog_menu_keyboard())
            return
        if action == "bskip":
            # current_index still points at the failed article, so stepping past
            # it is what "skip" means.
            services.db.update_batch(arg,
                                     current_index=batch["current_index"] + 1)
            services.db.log_audit(user_id, "batch_skip", arg, "ok",
                                  f"index {batch['current_index']}")
            await query.edit_message_text("⏭ Skipped.")
        else:
            services.db.log_audit(user_id, "batch_retry", arg, "ok",
                                  f"index {batch['current_index']}")
            await query.edit_message_text("🔄 Retrying …")
        await _run_next_in_batch(update, context, arg, user_id)
        return

    if action == "bswap":
        parts = (arg or "").split(":")
        batch = services.db.get_batch(parts[0]) if parts else None
        if batch is None or len(parts) < 2:
            await query.edit_message_text("⚠️ This batch no longer exists.",
                                          reply_markup=blog_menu_keyboard())
            return
        n = int(parts[1]) - 1
        proposals = batch["proposals"]
        if not (0 <= n < len(proposals)):
            await query.answer("No such proposal", show_alert=True)
            return
        # Ask what should change first. Regenerating blindly returned a proposal
        # just like the last one, because nothing told the model what was wrong.
        ctx = services.db.get_session(user_id)["context"]
        ctx.update({"batch_id": parts[0], "swap_index": n})
        services.db.set_step(user_id, "blog:swaphint", ctx)
        await query.edit_message_text(
            f"🔄 *Replacing #{n + 1}* — {md_escape(proposals[n]['title'])}\n\n"
            "What should be different? Write it in your own words, for example:\n"
            "• _more about design and choosing a motif_\n"
            "• _do not explain the basics again_\n"
            "• _focus on small offices_\n\n"
            "Or send *-* to just take the next keyword.",
            parse_mode="Markdown")
        return

    if action == "bcancel":
        services.db.update_batch(arg, status="cancelled")
        services.db.log_audit(user_id, "batch_cancelled", arg, "ok", "")
        services.db.set_step(user_id, None, {})
        await query.edit_message_text("❌ Batch cancelled.",
                                      reply_markup=blog_menu_keyboard())
        return

    if action in ("useimg", "genimg"):
        # arg is "draftid" (genimg) or "draftid:n" (useimg)
        parts = (arg or "").split(":")
        draft = services.db.get_draft(parts[0]) if parts else None
        if draft is None:
            await query.edit_message_text("⚠️ This draft no longer exists.",
                                          reply_markup=blog_menu_keyboard())
            return
        if action == "useimg":
            # Mark it used so later articles are offered something else: the
            # library has only eight office mockups, and without this every
            # article was handed the same three.
            chosen = None
            offered = services.db.get_session(user_id)["context"].get(
                "img_offered") or []
            try:
                chosen = offered[int(parts[1]) - 1] if len(parts) > 1 else None
            except (ValueError, IndexError):
                chosen = None
            if chosen:
                services.db.mark_image_used(chosen["id"], chosen["name"],
                                            draft["id"])
                services.db.log_audit(user_id, "image_used", draft["id"], "ok",
                                      chosen["name"][:120])
            # Shopify's article image takes a public URL; Drive links are not
            # publicly served, so the operator attaches it in the admin for now.
            name = f"\n{chosen['name'][:70]}" if chosen else ""
            await query.edit_message_text(
                f"🖼 Image {parts[1] if len(parts) > 1 else ''} noted.{name}\n"
                "Upload it as the featured image in the Shopify admin — "
                "the draft article is already there.")
        else:
            services.db.log_audit(user_id, "image_generate_requested",
                                  draft["id"], "ok", "")
            await query.edit_message_text(
                "🎨 Image generation is not connected yet.\n"
                "The brief above describes the right motif — automatic "
                "generation is the next thing to be built.")
        return

    if action == "pillars":
        if not services.keywords:
            await query.edit_message_text(
                "⚠️ Keyword sheet not available on this installation.",
                reply_markup=blog_menu_keyboard())
            return
        await query.edit_message_text(
            "📊 Choose a pillar topic (keywords still open in the current round):",
            reply_markup=pillar_keyboard(services.keywords,
                                         services.db.keyword_use_counts()))
        return

    if action == "pillar":
        ctx = services.db.get_session(user_id)["context"]
        ctx["kw_offset"] = 0
        services.db.set_step(user_id, None, ctx)
        await _show_keyword(query, services, int(arg), 0)
        return

    if action == "skipkw":
        ctx = services.db.get_session(user_id)["context"]
        offset = int(ctx.get("kw_offset", 0)) + 1
        ctx["kw_offset"] = offset
        services.db.set_step(user_id, None, ctx)
        await _show_keyword(query, services, int(arg), offset)
        return

    if action == "writekw":
        pillar_index = int(arg)
        pillar = services.keywords.pillars[pillar_index]
        ctx = services.db.get_session(user_id)["context"]
        offset = int(ctx.get("kw_offset", 0))
        ranked = services.keywords.ranked(pillar, services.db.keyword_use_counts())
        if not ranked:
            await query.edit_message_text("⚠️ This pillar has no keywords.",
                                          reply_markup=blog_menu_keyboard())
            return
        kw = ranked[min(offset, len(ranked) - 1)]
        await query.edit_message_text(f"🔑 {kw.keyword} — starting …")
        await _write_from_keyword(update, context, pillar, kw, user_id)
        return

    if action == "new":
        services.db.set_step(user_id, "blog:topic", {})
        await query.edit_message_text(
            "1/3 — Which awkward wall situation / topic?")
        return

    if action == "design":
        session = services.db.get_session(user_id)
        ctx = session["context"]
        # The value goes into the German drafting prompt, so "none" maps to
        # its German phrasing even though the button label is English.
        if arg in DESIGNS and arg != "none":
            ctx["design"] = DESIGNS[arg]
        else:
            ctx["design"] = "kein bestimmtes Design"
        services.db.set_step(user_id, "blog:must", ctx)
        await query.edit_message_text(
            "3/3 — Anything that must be included? (\"-\" for none)")
        return

    if action in ("listedit", "listdel"):
        if not services.config.shopify_enabled:
            await query.edit_message_text(
                "📦 Shopify integration will be ready soon — managing existing "
                "store articles will be available then.",
                reply_markup=blog_menu_keyboard())
            return
        try:
            _, articles = await services.shopify.list_articles(
                services.config.blog_id, first=10)
        except ShopifyError as e:
            await query.edit_message_text(f"❌ Shopify error: {e}")
            return
        if not articles:
            await query.edit_message_text("No articles found.",
                                          reply_markup=blog_menu_keyboard())
            return
        prefix = "pickedit" if action == "listedit" else "pickdel"
        verb = "edit" if action == "listedit" else "delete"
        await query.edit_message_text(f"Which article to {verb}?",
                                      reply_markup=article_list_keyboard(articles, prefix))
        return

    if action == "pickedit":
        await query.edit_message_text(
            "What would you like to change?",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Change title",
                                      callback_data=f"blog:exttitle:{arg}")],
                [InlineKeyboardButton("Revise with Claude",
                                      callback_data=f"blog:extbody:{arg}")],
                [InlineKeyboardButton("⬅️ Back", callback_data="blog:listedit")],
            ]))
        return

    if action in ("exttitle", "extbody"):
        session = services.db.get_session(user_id)
        ctx = session["context"]
        ctx["article_gid"] = article_gid(arg)
        services.db.set_step(user_id, f"blog:{action}", ctx)
        prompt = ("✏️ New title?" if action == "exttitle"
                  else "✏️ What should Claude change? (free-form instruction)")
        await query.edit_message_text(prompt)
        return

    if action == "pickdel":
        await query.edit_message_text(
            "⚠️ Really delete? This cannot be undone.",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("🗑 Yes, delete permanently",
                                      callback_data=f"blog:confdel:{arg}")],
                [InlineKeyboardButton("⬅️ Cancel", callback_data="blog:listdel")],
            ]))
        return

    if action == "confdel":
        gid = article_gid(arg)
        try:
            await services.shopify.delete_article(gid)
        except ShopifyError as e:
            services.db.log_audit(user_id, "article_delete", gid, "error", str(e))
            await query.edit_message_text(f"❌ Shopify error: {e}")
            return
        services.db.log_audit(user_id, "article_delete", gid, "ok", "")
        await query.edit_message_text("🗑 Article deleted.",
                                      reply_markup=blog_menu_keyboard())
        return

    # --- draft actions: arg is the draft id ---
    draft = services.db.get_draft(arg) if arg else None
    if action in ("pub", "regen", "title", "editdraft", "discard"):
        needs_gid = action in ("regen", "title", "discard")
        if draft is None or (needs_gid and services.config.shopify_enabled
                             and not draft.get("shopify_article_gid")):
            await query.edit_message_text("⚠️ This draft no longer exists.",
                                          reply_markup=blog_menu_keyboard())
            return
        gid = draft.get("shopify_article_gid")

    if action == "pub":
        # A second tap (or a tap after an error message) must not publish,
        # notify the team and advance the batch all over again.
        if draft.get("status") == "published":
            await query.edit_message_text(
                f"✅ Already published: *{md_escape(chosen_title(draft))}*",
                parse_mode="Markdown")
            return
        # The article was only a Google Doc until now — create it in Shopify,
        # then publish, so nothing reaches the store before approval.
        if not gid and services.config.shopify_enabled:
            try:
                article = await services.shopify.create_article(
                    services.config.blog_id, chosen_title(draft),
                    draft["body_html"], draft["summary"], draft["tags"],
                    services.config.author_name)
                gid = article["id"]
                services.db.update_draft(arg, shopify_article_gid=gid)
                services.db.log_audit(user_id, "article_create", gid, "ok",
                                      f"on approval, draft {arg}")
            except ShopifyError as e:
                services.db.log_audit(user_id, "article_create", "-", "error", str(e))
                await query.edit_message_text(f"❌ Shopify error: {e}")
                return
        if not gid:
            services.db.log_audit(user_id, "publish", "-", "skipped", "Shopify off")
            await update.effective_message.reply_text(
                "📦 Shopify integration will be ready soon — this article will "
                "be published to the store then. For now it stays saved as a "
                "local draft.")
            return
        try:
            title = chosen_title(draft)
            if title != draft["title_a"]:
                await services.shopify.update_article(gid, {"title": title})
            article = await services.shopify.publish_article(gid)
        except ShopifyError as e:
            services.db.log_audit(user_id, "publish", gid, "error", str(e))
            await query.edit_message_text(f"❌ Shopify error: {e}")
            return
        services.db.update_draft(arg, status="published")
        services.db.log_audit(user_id, "publish", gid, "ok", article["handle"])

        # The Drive folder mirrors the review state: an approved article leaves
        # Blog/Draft so what is left there is exactly what still needs review.
        doc_file_id = draft.get("doc_file_id")
        if services.docs is not None and doc_file_id:
            try:
                services.docs.move_to_approved(doc_file_id)
                services.db.log_audit(user_id, "doc_approved", doc_file_id, "ok",
                                      "moved to Blog/Approved")
            except Exception as e:
                logger.warning("Could not move doc to Approved: %s", e)
                services.db.log_audit(user_id, "doc_approved", doc_file_id,
                                      "error", str(e)[:200])

        # The keywords were spent when the draft was written; the sheet now
        # shows the article as published (and under its chosen title).
        await _sync_keyword_marks(services, services.db.keywords_of_draft(arg),
                                  user_id)
        try:
            blog_handle, _ = await services.shopify.list_articles(
                services.config.blog_id, first=1)
            live = services.shopify.live_url(blog_handle, article["handle"])
        except ShopifyError:
            live = services.shopify.admin_url(gid)
        await query.edit_message_text(
            f"✅ Published: *{md_escape(chosen_title(draft))}*\n{live}",
            parse_mode="Markdown")
        await notify_team(
            context, services, user_id,
            f"📢 *{md_escape(_actor_name(update))}* published "
            f"„{md_escape(chosen_title(draft))}“\n{live}")

        # Now the text is settled, offer the mockups. Showing them beside the
        # draft split the reviewer's attention between two decisions, and a
        # rejected article made its images moot.
        await _offer_images(query.message, services, arg,
                            draft.get("image_keyword") or "",
                            draft.get("image_pillar") or "", user_id)

        # Sequential batch: the next article starts only now, so the operator
        # never has two drafts waiting at once.
        ctx = services.db.get_session(user_id)["context"]
        batch_id = ctx.get("batch_id")
        if batch_id:
            batch = services.db.get_batch(batch_id)
            if batch and batch["status"] == "running":
                services.db.update_batch(batch_id,
                                         current_index=batch["current_index"] + 1)
                await _run_next_in_batch(update, context, batch_id, user_id)

    elif action == "docnotes":
        if services.docs is None or not draft.get("doc_file_id"):
            await query.answer("No Google Doc for this draft", show_alert=True)
            return
        status = await query.message.reply_text("💬 Reading your comments …")
        # Measured on a live run: reading the comments then rewriting a
        # 1,300-word article against them took over two minutes. The old
        # one-minute estimate made a normal wait look like a hang.
        spinner = Progress(status, "💬 Applying your comments", eta_seconds=180)
        try:
            found = services.docs.review_notes(draft["doc_file_id"])
        except Exception as e:
            logger.warning("Could not read review notes: %s", e)
            await spinner.done(f"❌ Could not read the document: {e}")
            return
        # Applied comments stay open in the Doc. Without this every press
        # re-applied all of them (10, then 16, then 20 on one article).
        applied = services.db.applied_notes(draft["doc_file_id"])
        notes = [n for n in found if n.get("key") not in applied]
        if not notes:
            if found:
                text = (f"✅ All {len(found)} comment(s) in the Doc were already "
                        "applied.\nAdd a new comment, or reply to an old one, "
                        "and press the button again.")
            else:
                text = ("📄 Google has no comments saved in this Doc.\n\n"
                        "• Open it with the button below and check that your "
                        "comments are there.\n"
                        "• A comment is saved only after you press "
                        "“Comment” / the send arrow.\n"
                        "• Use the Google Docs app or a browser where you are "
                        "signed in.\n\n"
                        "Highlighting a passage also works. Resolved comments "
                        "are skipped.")
            link = draft.get("doc_url")
            await spinner.done(text, reply_markup=InlineKeyboardMarkup(
                [[InlineKeyboardButton("📄 Open the Google Doc", url=link)]])
                if link else None)
            return
        try:
            async with spinner:
                new_body = await services.claude.apply_review_notes(
                    draft["body_html"], notes)
            await spinner.done(f"✅ Applied {len(notes)} comment(s).")
        except ClaudeError as e:
            await spinner.done(f"❌ Claude error: {e}")
            return
        services.db.update_draft(arg, body_html=new_body)
        services.db.mark_notes_applied(
            draft["doc_file_id"], [n["key"] for n in notes if n.get("key")])
        services.db.log_audit(user_id, "doc_notes_applied", arg, "ok",
                              f"{len(notes)} notes")
        from bot import style_check

        # The Doc is the reviewer's copy: leave it showing the corrected text,
        # or the next round would be reviewed against the old version.
        findings = style_check.check(new_body, "", draft["summary"] or "")
        try:
            services.docs.update_draft(draft["doc_file_id"],
                                       chosen_title(draft), new_body,
                                       draft["summary"] or "", findings)
        except Exception as e:
            logger.warning("Could not update the Doc: %s", e)

        # A comment is review feedback like any other: remember what should hold
        # for every future article, so the same note is not needed twice.
        for note in notes:
            text = (note.get("note") or "").strip()
            if not text or services.rules is None:
                continue
            try:
                verdict = await classify_feedback(services.claude, text)
                if verdict.get("is_general_rule") and verdict.get("rule_text"):
                    rule_en = verdict.get("rule_text_en") or ""
                    services.rules.add(verdict["rule_text"], source=text[:120],
                                       text_en=rule_en)
                    services.db.log_audit(user_id, "rule_added", "-", "ok",
                                          (rule_en or verdict["rule_text"])[:200])
                    await query.message.reply_text(
                        "📌 Saved as a permanent rule:\n"
                        f"„{md_escape(rule_en or verdict['rule_text'])}“",
                        parse_mode="Markdown")
            except ClaudeError:
                pass

        draft = services.db.get_draft(arg)
        await send_markdown(
            query.message.reply_text, preview_text(draft, draft.get("doc_url"), findings),
            reply_markup=preview_keyboard(arg, url=draft.get("doc_url")),
            disable_web_page_preview=True)
        return

    elif action == "regen":
        session = services.db.get_session(user_id)
        answers = session["context"]
        if not answers.get("topic"):
            await query.edit_message_text(
                "⚠️ Original inputs are missing — please start over.",
                reply_markup=blog_menu_keyboard())
            return
        if gid:
            try:
                await services.shopify.delete_article(gid)
            except ShopifyError as e:
                services.db.log_audit(user_id, "regen", gid, "error", str(e))
                await query.edit_message_text(f"❌ Shopify error: {e}")
                return
        services.db.delete_draft(arg)
        services.db.log_audit(user_id, "regen", gid or "-", "ok", "old draft deleted")
        await query.edit_message_text("🔄 Old draft deleted.")
        await _create_and_preview(update, context, answers, user_id)

    elif action == "title":
        new_choice = "b" if draft["chosen_title"] == "a" else "a"
        services.db.update_draft(arg, chosen_title=new_choice)
        draft = services.db.get_draft(arg)
        if gid:
            try:
                await services.shopify.update_article(gid, {"title": chosen_title(draft)})
            except ShopifyError as e:
                await query.edit_message_text(f"❌ Shopify error: {e}")
                return
        services.db.log_audit(user_id, "title_toggle", gid or "-", "ok", new_choice)
        # Until approval the article lives only in its Google Doc.
        link = draft.get("doc_url") or (services.shopify.admin_url(gid) if gid else None)
        await send_markdown(
            query.edit_message_text, preview_text(draft, link, []),
            reply_markup=preview_keyboard(arg, url=link),
            disable_web_page_preview=True)

    elif action == "editdraft":
        session = services.db.get_session(user_id)
        ctx = session["context"]
        ctx["draft_id"] = arg
        services.db.set_step(user_id, "blog:editdraft", ctx)
        await query.edit_message_text(
            "✏️ What should Claude change? (free-form instruction)")

    elif action == "discard":
        if gid:
            try:
                await services.shopify.delete_article(gid)
            except ShopifyError as e:
                services.db.log_audit(user_id, "discard", gid, "error", str(e))
                await query.edit_message_text(f"❌ Shopify error: {e}")
                return
        released = services.db.keywords_of_draft(arg)
        services.db.delete_draft(arg)       # gives its keywords back
        services.db.log_audit(user_id, "discard", gid or "-", "ok",
                              f"keywords released: {', '.join(released)}"[:200]
                              if released else "")
        await _sync_keyword_marks(services, released, user_id)
        await query.edit_message_text("🗑 Draft discarded.",
                                      reply_markup=blog_menu_keyboard())


async def show_menu(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await update.effective_message.reply_text("📝 Blog — choose an action:",
                                              reply_markup=blog_menu_keyboard())


def register(app):
    app.add_handler(CallbackQueryHandler(callbacks, pattern=r"^blog:"))
