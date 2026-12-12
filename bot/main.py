import logging

from dotenv import load_dotenv
from telegram import BotCommand, Update
from telegram.error import BadRequest, Forbidden, NetworkError
from telegram.ext import (Application, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from bot.auth import is_allowlisted
from bot.claude_client import ClaudeClient, SEOWriter
from bot.config import Config
from bot.db import Database
from bot.house_rules import HouseRules
from bot.keywords import KeywordSheet, KeywordSheetError
from bot.modules import blog
from bot.modules.registry import Services, main_menu_keyboard
from bot.shopify_client import ShopifyClient
from bot.telegram_request import build_request

logging.basicConfig(format="%(asctime)s %(name)s %(levelname)s %(message)s",
                    level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)

MAIN_MENU_TEXT = "AMAwalls Ops — what would you like to do?"


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        if user:
            services.db.log_audit(user.id, "access", "/start", "denied", "not allowlisted")
        return
    # Telegram forbids a bot writing first, so a scheduled batch can only reach
    # someone who has opened the chat. get_session creates the row, which makes
    # "who is reachable?" answerable before Tuesday instead of after it fails.
    services.db.get_session(user.id)
    services.db.log_audit(user.id, "start", "-", "ok", "chat opened")
    await update.effective_message.reply_text(
        MAIN_MENU_TEXT, reply_markup=main_menu_keyboard(context.bot_data["modules"]))


async def text_router(update: Update, context: ContextTypes.DEFAULT_TYPE):
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        if user:
            services.db.log_audit(user.id, "access", "message", "denied", "not allowlisted")
        return
    session = services.db.get_session(user.id)
    step = session["step"]
    if step and ":" in step:
        module_name = step.split(":", 1)[0]
        for mod in context.bot_data["modules"]:
            if mod.NAME == module_name:
                await mod.handle_step(step, update, context)
                return
    # Silence here looked like a dead bot: the operator typed and got nothing.
    await update.effective_message.reply_text(
        "ℹ️ I am not waiting for a text right now. Use the buttons under the "
        "message you want to act on, or pick something here:",
        reply_markup=main_menu_keyboard(context.bot_data["modules"]))


async def stop_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Cancel whatever flow is in progress and return to the main menu."""
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        if user:
            services.db.log_audit(user.id, "access", "/stop", "denied", "not allowlisted")
        return
    services.db.set_step(user.id, None, {})
    services.db.log_audit(user.id, "stop", "-", "ok", "flow cancelled")
    await update.effective_message.reply_text(
        "⏹ Stopped. " + MAIN_MENU_TEXT,
        reply_markup=main_menu_keyboard(context.bot_data["modules"]))


async def rules_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Show the learned house rules; `/rules remove N` deletes one."""
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        if user:
            services.db.log_audit(user.id, "access", "/rules", "denied", "not allowlisted")
        return
    args = context.args if hasattr(context, "args") else []
    rules = services.rules

    if rules is None:
        await update.effective_message.reply_text("No house rules available.")
        return

    if args and args[0].lower() in ("remove", "delete", "del") and len(args) > 1:
        try:
            index = int(args[1])
        except ValueError:
            await update.effective_message.reply_text("Usage: /rules remove 2")
            return
        removed = rules.remove(index)
        if removed:
            shown = removed.get("text_en") or removed["text"]
            services.db.log_audit(user.id, "rule_removed", "-", "ok", shown[:200])
            await update.effective_message.reply_text(
                f"🗑 Removed rule {index}:\n„{shown}“")
        else:
            await update.effective_message.reply_text(f"No rule number {index}.")
        return

    entries = rules.all()
    if not entries:
        await update.effective_message.reply_text(
            "No house rules yet.\n\nWhen you request a change during review, the bot "
            "decides whether it is a lasting rule and saves it here automatically.")
        return
    from bot.modules.blog import chunk_text
    lines = [f"{i}. {r.get('text_en') or r['text']}  (added {r.get('added', '?')})"
             for i, r in enumerate(entries, 1)]
    # Plain text in several messages: 88 rules are five times what Telegram
    # accepts in one, and a "_" in any rule would have broken the markup.
    text = (f"📌 House rules applied to every article ({len(entries)}):\n\n"
            + "\n\n".join(lines)
            + "\n\nRemove one with /rules remove NUMBER, e.g. /rules remove 2")
    for part in chunk_text(text):
        await update.effective_message.reply_text(part)


async def health_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Who the weekly batch can actually reach, and what is waiting."""
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        return
    lines = ["*Weekly batch — who it reaches*", ""]
    for uid in sorted(services.config.allowlist_user_ids):
        started = services.db.has_started(uid)
        mark = "✅" if started else "⚠️"
        note = "" if started else "  — must send /start to the bot once"
        lines.append(f"{mark} `{uid}`{note}")
    unreachable = [u for u in services.config.allowlist_user_ids
                   if not services.db.has_started(u)]
    if unreachable:
        lines += ["", "_Telegram does not let a bot message someone first._"]
    open_batch = services.db.active_batch(user.id)
    lines += ["", f"Open batch: {'yes' if open_batch else 'no'}"]
    lines.append("Next run: Monday 18:00 (Yerevan)")
    await update.effective_message.reply_text("\n".join(lines),
                                              parse_mode="Markdown")


async def team_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """What the whole team is doing — the bot is shared, so the view should be.

    Rules, used keywords and used images are already shared state; this makes
    the work itself visible so two operators do not review the same article.
    """
    from bot.modules.blog import md_escape, send_markdown
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        return
    lines = ["*Team activity*", ""]

    batches = services.db.open_batches()
    if batches:
        lines.append("*In progress*")
        for b in batches:
            who = "you" if b["user_id"] == user.id else f"`{b['user_id']}`"
            done = b["current_index"]
            lines.append(f"• {who}: „{md_escape(b['pillar'])}“ — article "
                         f"{min(done + 1, b['total'])} of {b['total']}")
    else:
        lines.append("_No batch running._")

    pending = services.db.pending_drafts()
    if pending:
        lines += ["", "*Waiting for review*"]
        for d in pending[:6]:
            who = "you" if d["user_id"] == user.id else f"`{d['user_id']}`"
            lines.append(f"• {who}: {md_escape((d['title_a'] or '')[:46])}")

    rules = services.rules.all() if services.rules else []
    lines += ["", f"Shared rules: {len(rules)} · /rules to see them",
              "_Rules, used keywords and used images are shared by everyone._"]
    await send_markdown(update.effective_message.reply_text, "\n".join(lines))


async def noop_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    from bot.modules.blog import answer_quietly
    user = update.effective_user
    if user is None or not is_allowlisted(context.bot_data["services"].config,
                                          user.id):
        return
    await answer_quietly(update.callback_query, "Coming soon 🚧")


async def main_menu_cb(update: Update, context: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    from bot.modules.blog import answer_quietly
    services = context.bot_data["services"]
    user = update.effective_user
    if user is None or not is_allowlisted(services.config, user.id):
        if user:
            services.db.log_audit(user.id, "access", "main:menu", "denied",
                                  "not allowlisted")
        return
    await answer_quietly(query)
    services.db.set_step(user.id, None, {})
    await query.edit_message_text(
        MAIN_MENU_TEXT, reply_markup=main_menu_keyboard(context.bot_data["modules"]))


async def error_handler(update, context):
    err = context.error
    # BadRequest subclasses NetworkError in python-telegram-bot, but it is
    # Telegram rejecting what we sent, not a dropped connection. Only the
    # double tap ("message is not modified") is harmless; anything else — a
    # broken Markdown preview, say — used to vanish as a "network hiccup" and
    # leave the operator with no reply at all.
    if isinstance(err, BadRequest):
        text = str(err).lower()
        if "message is not modified" in text:
            return
        if "query is too old" in text:
            # A tap Telegram expired while the bot was busy; the action itself
            # is handled (see answer_quietly). Nothing for the operator to do.
            logging.getLogger(__name__).info("Late button tap: %s", err)
            return
    elif isinstance(err, NetworkError):
        # Polling drops (Telegram 502s, wifi, VPN) are transient and
        # self-healing: log one line, don't spam the chat or a stack trace.
        logging.getLogger(__name__).warning("Network hiccup: %s", err)
        if not isinstance(update, Update):
            return
        # Someone's tap or message was being handled, and the retries ran out.
        # Their action stopped half-way, so they must hear about it.
        try:
            await update.effective_message.reply_text(
                "⚠️ The connection to Telegram dropped and this step may not be "
                "finished. Please check the last message and try again.")
        except Exception:
            pass
        return
    if isinstance(err, KeywordSheetError):
        logging.getLogger(__name__).warning("Keyword sheet: %s", err)
        if isinstance(update, Update) and update.effective_message:
            try:
                await update.effective_message.reply_text(f"⚠️ {err}")
            except Exception:
                pass
        return
    logging.getLogger(__name__).error("Unhandled error", exc_info=err)
    if isinstance(update, Update) and update.effective_message:
        try:
            await update.effective_message.reply_text(
                "❌ Unexpected error — please try again, or /start to reset.")
        except Exception:
            pass


async def _register_commands(app: Application):
    """Populate Telegram's "/" command menu (shown when the user types a slash)."""
    await app.bot.set_my_commands([
        BotCommand("start", "Unlock / show the main menu"),
        BotCommand("menu", "Show the main menu"),
        BotCommand("stop", "Cancel the current action"),
        BotCommand("rules", "Show or remove learned writing rules"),
        BotCommand("health", "Check who the weekly batch can reach"),
        BotCommand("team", "See what the whole team is working on"),
    ])


async def weekly_batch_job(context: ContextTypes.DEFAULT_TYPE):
    """Monday 18:00 Yerevan: propose the week's articles to every operator."""
    services = context.bot_data["services"]
    log = logging.getLogger(__name__)
    from bot.modules.blog import scheduled_batch
    reached = 0
    for user_id in sorted(services.config.allowlist_user_ids):
        try:
            await scheduled_batch(context, user_id)
            reached += 1
        except Forbidden:
            # The operator blocked the bot or deleted the chat.
            services.db.log_audit(user_id, "weekly_batch", "-", "skipped",
                                  "bot blocked by user")
            log.warning("Weekly batch: %s has blocked the bot — skipped.", user_id)
        except BadRequest as e:
            # Telegram forbids a bot writing first: until the operator presses
            # Start, send_message fails with "Chat not found". That is a setup
            # step the operator must take, not a fault in the run — a stack
            # trace here buried a run that otherwise succeeded for everyone else.
            if "chat not found" in str(e).lower():
                services.db.log_audit(user_id, "weekly_batch", "-", "skipped",
                                      "never pressed Start")
                log.warning(
                    "Weekly batch: %s has never opened the bot, so Telegram "
                    "refuses the message. They must send /start once.", user_id)
            else:
                log.exception("Weekly batch failed for %s", user_id)
        except Exception as e:
            log.exception("Weekly batch failed for %s", user_id)
            services.db.log_audit(user_id, "weekly_batch", "-", "error",
                                  str(e)[:200])
            try:        # they were told "creating proposals…" and then nothing
                await context.bot.send_message(
                    user_id, "❌ The weekly batch could not be prepared. Start it "
                    "yourself with Blog → ▶️ Run weekly batch now.")
            except Exception:
                pass
    if not reached:
        log.error("Weekly batch reached nobody — no operator has started the bot.")


def build_application(services: Services, modules) -> Application:
    app = (Application.builder()
           .token(services.config.telegram_bot_token)
           .request(build_request())
           .post_init(_register_commands)
           .build())
    app.bot_data["services"] = services
    app.bot_data["modules"] = list(modules)
    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("menu", start_cmd))
    app.add_handler(CommandHandler("stop", stop_cmd))
    app.add_handler(CommandHandler("rules", rules_cmd))
    app.add_handler(CommandHandler("health", health_cmd))
    app.add_handler(CommandHandler("team", team_cmd))
    app.add_handler(CallbackQueryHandler(noop_cb, pattern="^noop$"))
    app.add_handler(CallbackQueryHandler(main_menu_cb, pattern="^main:menu$"))
    for mod in modules:
        mod.register(app)
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, text_router))
    app.add_error_handler(error_handler)

    # Weekly run: Monday 18:00 Yerevan (UTC+4, no DST). PTB numbers days from
    # Sunday=0, so 1 is Monday — the day it has always run on.
    if app.job_queue is not None:
        import datetime as _dt
        yerevan = _dt.timezone(_dt.timedelta(hours=4))
        app.job_queue.run_daily(weekly_batch_job,
                                time=_dt.time(18, 0, tzinfo=yerevan),
                                days=(1,),
                                name="weekly_batch",
                                # APScheduler drops a job that fires more than
                                # 1 s late; on 2026-11-23 it was 1.5 s late and
                                # the whole week's batch silently vanished.
                                job_kwargs={"misfire_grace_time": 6 * 3600,
                                            "coalesce": True})
    return app


def main():
    load_dotenv()
    cfg = Config.load()
    services = Services(
        config=cfg,
        db=Database(cfg.db_path),
        shopify=ShopifyClient(cfg.shopify_store_domain, cfg.shopify_admin_token,
                              cfg.shopify_api_version,
                              client_id=cfg.shopify_client_id,
                              client_secret=cfg.shopify_client_secret),
        claude=ClaudeClient(cfg.anthropic_api_key, cfg.claude_model),
    )
    services.rules = HouseRules(cfg.house_rules_path)
    if cfg.google_credentials_path:
        try:
            from bot.google_drive import GoogleClient
            services.google = GoogleClient(cfg.google_credentials_path)
            if cfg.drive_automation_folder_id:
                from bot.google_drive import GoogleDocs, user_credentials
                writer_client = services.google
                # Creating files needs a real user's storage quota: a service
                # account has none on a personal Gmail account.
                if cfg.google_oauth_client_path:
                    try:
                        writer_client = GoogleClient(
                            "", credentials=user_credentials(
                                cfg.google_oauth_client_path,
                                cfg.google_oauth_token_path))
                        logging.getLogger(__name__).info(
                            "Google Docs drafts enabled (user credentials)")
                    except Exception as e:
                        logging.getLogger(__name__).warning(
                            "OAuth unavailable, Docs drafts disabled: %s", e)
                        writer_client = None
                if writer_client is not None:
                    services.docs = GoogleDocs(writer_client,
                                               cfg.drive_automation_folder_id)
            if cfg.prompt_doc_id or cfg.workflow_doc_id:
                # Read the brief from Drive so the operator's edits take effect
                # without a deploy: the .docx was previously transcribed by hand
                # and everything added afterwards was silently ignored.
                from bot.google_drive import LivePrompt
                services.prompts = LivePrompt(services.google, {
                    "prompt": cfg.prompt_doc_id,
                    "workflow": cfg.workflow_doc_id,
                })
                logging.getLogger(__name__).info(
                    "Live brief enabled (Drive documents)")
        except Exception as e:
            logging.getLogger(__name__).warning("Google access unavailable: %s", e)
    services.writer = SEOWriter(
        services.claude, services.rules,
        fix_claude=ClaudeClient(cfg.anthropic_api_key, SEOWriter.FIX_MODEL))
    # The live sheet is authoritative — the operator edits it directly. The local
    # workbook is only a fallback when Google is unreachable.
    if services.google and cfg.keyword_spreadsheet_id:
        try:
            from bot.keywords import LiveKeywordSheet
            services.keywords = LiveKeywordSheet(services.google,
                                                 cfg.keyword_spreadsheet_id)
            logging.getLogger(__name__).info("Using live Google keyword sheet")
        except Exception as e:
            logging.getLogger(__name__).warning("Live sheet unavailable: %s", e)
    if services.keywords is None:
        try:
            services.keywords = KeywordSheet(cfg.keyword_sheet_path)
        except Exception as e:
            logging.getLogger(__name__).warning(
                "Keyword sheet unavailable (%s) — keyword flow disabled", e)
    app = build_application(services, modules=[blog])
    if cfg.transport == "webhook":
        app.run_webhook(listen="0.0.0.0", port=cfg.webhook_port,
                        url_path=cfg.telegram_bot_token,
                        webhook_url=f"{cfg.webhook_url}/{cfg.telegram_bot_token}")
    else:
        app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
