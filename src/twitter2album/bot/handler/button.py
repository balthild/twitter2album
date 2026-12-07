from functools import cached_property
from typing import Final
from uuid import uuid4

from loguru import logger
from pyrogram.enums import MessageEntityType, ParseMode
from pyrogram.errors.rpc_error import RPCError
from pyrogram.handlers import CallbackQueryHandler
from pyrogram.types import CallbackQuery, Chat, InlineKeyboardButton, InlineKeyboardMarkup, Message

from twitter2album.api import TweetEx, parse_tweet_id
from twitter2album.bot.context import Context
from twitter2album.const import C
from twitter2album.db.skip import Skip
from twitter2album.db.state import (
    AskingImportAccount,
    AskingImportBatch,
    AskingLoginHandle,
    AskingLoginPlatform,
    AskingLogoutAccount,
    Importing,
)
from twitter2album.error import StateException, UserException

from .base import ContextualHandler, ContextualResponder


class ButtonHandler(ContextualHandler, CallbackQueryHandler):
    def __init__(self, ctx: Context):
        super().__init__(ctx)

    def responder(self, ctx: Context, *args) -> ContextualResponder:
        return ButtonResponder(ctx, *args)


class ButtonResponder(ContextualResponder):
    def __init__(self, ctx: Context, query: CallbackQuery):
        super().__init__(ctx, query.from_user.id)
        self.query: Final = query

    @cached_property
    def message(self) -> Message:
        message = self.query.message
        quoted = message.reply_to_message

        if quoted is None:
            return message

        if message.text == f"album={quoted.id}":
            return quoted

        raise StateException()

    async def notify(self, text: str):
        await self.query.message.reply(text, parse_mode=ParseMode.MARKDOWN)

    async def handle(self):
        if self.skipped(self.message.chat):
            return
        if self.unknown(self.message.chat):
            return

        match self.query.data:
            case "noop":
                await self.query.answer()

            case "manual:silent":
                await self.handle_manual_silent()
            case "manual:caption":
                await self.handle_manual_caption()
            case "manual:forward":
                await self.handle_manual_forward()

            case str(data):
                await self.handle_state(data)

    async def handle_manual_silent(self):
        url = self.extract_source_url()

        await self.message.edit_caption(
            self.html_source(url),
            parse_mode=ParseMode.HTML,
            reply_markup=self.markup_manual(),
        )
        await self.query.answer("Caption silenced")

    async def handle_manual_caption(self):
        url = self.extract_source_url()
        post = await self.get_post(url)

        await self.message.edit_caption(
            self.html_caption(post),
            parse_mode=ParseMode.HTML,
            reply_markup=self.markup_manual(),
        )
        await self.query.answer("Caption rendered")

    async def handle_manual_forward(self):
        target = self.user.forward
        if target is None:
            await self.query.answer()
            raise UserException("No forward target set. Use /forward to choose one")

        url = self.extract_source_url()
        chat = self.message.chat
        album = await self.get_album(self.message)

        await self.bot.forward_messages(target, chat.id, [message.id for message in album])
        self.mark_skipped(url)

        await self.query.answer("Forwarded")
        await self.remove_buttons("Forwarded")

    async def handle_state(self, data: str):
        match self.user.state:
            # auth
            case AskingLoginPlatform() if data.startswith("login:"):
                await self.handle_login_platform(data)
            case AskingLogoutAccount() if data.startswith("logout:"):
                await self.handle_logout_account(data)

            # import
            case AskingImportAccount() if data.startswith("import:account:"):
                await self.handle_import_account(data.removeprefix("import:account:"))
            case AskingImportBatch() as state if data.startswith("import:batch:"):
                await self.handle_import_batch(state, data.removeprefix("import:batch:"))
            case Importing() as state if data.startswith(f"import:{state.rid}:"):
                await self.handle_import_actions(state, data.removeprefix(f"import:{state.rid}:"))

            # leftover buttons from other import batches
            case _ if data.startswith("import:"):
                await self.handle_import_leftover()

            # unknown
            case _:
                raise StateException()

    async def handle_login_platform(self, data: str):
        match data.split(":", 1):
            case ["login", platform] if platform in C.platforms:
                self.user.state = AskingLoginHandle(platform=platform)
                self.user.save()
                await self.query.answer()
                await self.message.edit_text(f"Send your {C.platforms[platform]} handle.")

            case ["login", platform]:
                raise UserException(f"Unknown platform `{platform}`")

            case _:
                raise StateException("/login")

    async def handle_logout_account(self, data: str):
        match data.split(":", 2):
            case ["logout", "twitter", handle]:
                await self.twitter.logout(handle)
                await self.query.answer()
                await self.message.edit_text(f"Logged out of {C.platforms['twitter']} as {handle}")

            case ["logout", "bsky", did] if did in self.user.bsky:
                credentials = self.user.bsky.pop(did)
                self.user.save()
                await self.query.answer()
                await self.message.edit_text(f"Logged out of {C.platforms['bsky']} as {credentials.handle}")

            case _:
                raise StateException("/logout")

    async def handle_import_account(self, handle: str):
        if handle not in await self.twitter.handles():
            raise StateException("/import")

        rid = uuid4().hex
        self.ctx.cache.gen.put(rid, self.twitter.bookmarks_of(handle))

        self.user.state = AskingImportBatch(rid=rid, handle=handle)
        self.user.save()

        await self.query.answer()
        await self.message.edit_text(
            f"Importing bookmarks of {handle}",
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("Normal", callback_data="import:batch:false")],
                [InlineKeyboardButton("Batch", callback_data="import:batch:true")],
            ]),
        )

    async def handle_import_batch(self, state: AskingImportBatch, data: str):
        if data not in ("false", "true"):
            raise StateException("/import")

        batch = data == "true"

        self.user.state = Importing(rid=state.rid, handle=state.handle, batch=batch)
        self.user.save()

        await self.query.answer()
        await self.message.edit_text(
            "\n".join([
                f"Importing bookmarks of {state.handle}",
                f"Batch mode: {batch}",
            ])
        )

        if not batch:
            await self.import_advance(self.message.chat, self.user.state)
            return

        try:
            while True:
                await self.import_advance(self.message.chat, self.user.state)
        except Exception:
            await self.message.reply("Exception occurred, likely due to twitter rate limit.")
            raise

    async def handle_import_actions(self, state: Importing, data: str):
        action, key = data.split(":")

        match action:
            case "silent":
                await self.handle_import_silent(state, key)
            case "caption":
                await self.handle_import_caption(state, key)
            case "skip":
                await self.handle_import_skip(state, key)
            case "unbookmark":
                await self.handle_import_unbookmark(state, key)
            case "commit":
                await self.handle_import_commit(state, key)
            case _:
                raise StateException()

    async def handle_import_silent(self, state: Importing, key: str):
        await self.message.edit_caption(
            self.html_source(state.posts[key].url),
            parse_mode=ParseMode.HTML,
            reply_markup=self.markup_import(state, key),
        )
        await self.query.answer()

    async def handle_import_caption(self, state: Importing, key: str):
        post = await self.get_post(state.posts[key].url)

        await self.message.edit_caption(
            self.html_caption(post),
            parse_mode=ParseMode.HTML,
            reply_markup=self.markup_import(state, key),
        )
        await self.query.answer()

    async def handle_import_skip(self, state: Importing, key: str):
        self.mark_skipped(state.posts[key].url)
        await self.import_finish(self.message.chat, state, key, "Skipped")

    async def handle_import_unbookmark(self, state: Importing, key: str):
        url = state.posts[key].url

        try:
            await self.twitter.remove_bookmark_of(state.handle, parse_tweet_id(url))
        except UserException as e:
            logger.warning("Failed to unbookmark {}: {}", url, e)
            await self.query.answer("Failed to unbookmark", show_alert=True)
        else:
            await self.import_finish(self.message.chat, state, key, "Unbookmarked")

    async def handle_import_commit(self, state: Importing, key: str):
        target = self.user.forward
        if target is None:
            await self.query.answer()
            raise UserException("No forward target set. Use /forward to choose one")

        chat = self.message.chat
        album = await self.get_album(self.message)
        url = state.posts[key].url

        await self.bot.forward_messages(target, chat.id, [message.id for message in album])
        self.mark_skipped(url)

        try:
            await self.twitter.remove_bookmark_of(state.handle, parse_tweet_id(url))
        except UserException:
            await self.query.answer("Forwarded, but failed to unbookmark", show_alert=True)
        else:
            await self.import_finish(chat, state, key, "Forwarded & Unbookmarked")

    async def handle_import_leftover(self):
        await self.query.answer("These buttons are no longer relevant")
        await self.remove_buttons()

    def extract_source_url(self):
        if self.message.caption_entities:
            entity = self.message.caption_entities[-1]
            if entity.type == MessageEntityType.TEXT_LINK:
                start = entity.offset
                end = entity.offset + entity.length
                if self.message.caption[start:end] == "source":
                    return entity.url

        raise UserException("Cannot find post source. Please send the source URL again")

    async def import_advance(self, chat: Chat, state: Importing):
        """
        Send the next bookmark worth showing, passing over the rest.
        """

        generator = self.ctx.cache.gen.get(state.rid)
        if generator is None:
            generator = self.twitter.bookmarks_of(state.handle)
            self.ctx.cache.gen.put(state.rid, generator)

        while True:
            try:
                tweet = await anext(generator)
            except StopAsyncIteration:
                await self.ctx.cache.gen.discard(state.rid)
                self.user.state = None
                self.user.save()
                await self.bot.send_message(chat.id, "No more bookmarks")
                return

            post = TweetEx(tweet)
            url = post.url()

            if self.is_skipped(url):
                continue

            try:
                media = await self.get_media(post)
            except UserException as e:
                # One unrenderable post should not abandon a whole run.
                await self.notify(f"Failed to get media for post {url}\n{e}")
                continue

            if not media:
                continue

            key = str(state.count)
            state.count += 1
            state.posts[key] = Importing.PostInfo(url=url, multi=len(media) > 1)

            self.user.state = state
            self.user.save()

            await self.send_album(chat, post, media, self.markup_import(state, key))

            return

    async def import_finish(self, chat: Chat, state: Importing, key: str, reason: str):
        del state.posts[key]
        self.user.state = state
        self.user.save()

        await self.query.answer(reason)
        await self.remove_buttons(reason)

        # if not state.batch:
        await self.import_advance(chat, state)

    async def get_album(self, message: Message) -> list[Message]:
        """
        The messages forming the album `message` belongs to.

        Telegram gives a single-item album no media group id, so `get_media_group`
        rejects it and the message is the whole album.
        """

        try:
            return await self.bot.get_media_group(message.chat.id, message.id)
        except ValueError:
            return [message]

    async def remove_buttons(self, reason: str | None = None):
        message = self.query.message

        try:
            if reason:
                button = InlineKeyboardButton(f"✅ {reason}", callback_data="noop")
                await message.edit_reply_markup(reply_markup=InlineKeyboardMarkup([[button]]))
            else:
                await message.edit_reply_markup()
        except RPCError as e:
            logger.warning("Failed to remove buttons from message {}: {}", message.id, e)

    def is_skipped(self, url: str) -> bool:
        return Skip.find(self.user._id, url) is not None

    def mark_skipped(self, url: str):
        Skip.add(self.user._id, url)

    def unmark_skipped(self, url: str):
        Skip.remove(self.user._id, url)
