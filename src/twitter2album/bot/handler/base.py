import traceback
from abc import ABC, abstractmethod
from collections.abc import AsyncIterator, Iterator, Sequence
from contextlib import contextmanager
from functools import cached_property
from typing import Final
from urllib.parse import urlparse

from loguru import logger
from PIL import UnidentifiedImageError
from PIL.Image import Image
from PIL.Image import open as open_image
from pyrogram import Client
from pyrogram.enums import ParseMode
from pyrogram.filters import Filter
from pyrogram.handlers.handler import Handler
from pyrogram.types import (
    Chat,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaAnimation,
    InputMediaPhoto,
    InputMediaVideo,
    Message,
)

from twitter2album.api import AbstractPost, BskyClient, TweetEx, TwitterClient
from twitter2album.bot.context import Context
from twitter2album.bot.types import Account
from twitter2album.const import C
from twitter2album.db.skip import Skip
from twitter2album.db.state import Importing
from twitter2album.db.user import User
from twitter2album.error import AbortException, StateException, UserException

type InputMediaAllowed = InputMediaPhoto | InputMediaVideo | InputMediaAnimation
type InputMediaMapped = InputMediaPhoto | InputMediaVideo


class ContextualHandler(ABC, Handler):
    """
    A handler that handles all messages along the whole lifetime of the bot.
    """

    def __init__(self, ctx: Context, filters: Filter | None = None):
        super().__init__(self.handle, filters=filters)  # type: ignore
        self.ctx: Final = ctx

    async def handle(self, bot: Client, *args):
        try:
            responder = self.responder(self.ctx, *args)
            await responder.handle()
        except AbortException:
            return
        except StateException as e:
            responder.user.state = None
            responder.user.save()
            await responder.notify(str(e))
        except UserException as e:
            await responder.notify(str(e))
        except Exception as e:  # noqa: BLE001
            logger.error(str(e))
            traceback.print_exc()
            await responder.notify("Internal Error")

    @abstractmethod
    def responder(self, ctx: Context, *args) -> ContextualResponder: ...


class ContextualResponder(ABC):
    """
    A handler for a specific incoming message.
    """

    def __init__(self, ctx: Context, sender: int):
        self.ctx: Final = ctx
        self.config: Final = ctx.config
        self.http: Final = ctx.http
        self.bot: Final = ctx.bot
        self.sender: Final = sender

    @cached_property
    def user(self) -> User:
        return User.resolve(self.sender)

    @cached_property
    def twitter(self) -> TwitterClient:
        return TwitterClient(self.user._id)

    @cached_property
    def bsky(self) -> BskyClient:
        return BskyClient(self.user._id)

    @abstractmethod
    async def notify(self, text: str): ...

    @abstractmethod
    async def handle(self): ...

    def skipped(self, chat: Chat) -> bool:
        return chat.id == self.user.forward

    def unknown(self, chat: Chat) -> bool:
        return chat.id not in self.config.telegram.allow_chats

    async def accounts(self) -> Sequence[Account]:
        accounts = []

        for handle in await self.twitter.handles():
            accounts.append(Account("twitter", handle, handle))

        for did, credentials in self.user.bsky.items():
            accounts.append(Account("bsky", credentials.handle, did))

        return accounts

    async def get_post(self, url: str) -> AbstractPost:
        @self.ctx.cache.disk.memoize_async(name="t2a:web:post")
        async def fetch(url: str) -> AbstractPost:
            parsed = urlparse(url)
            if parsed.netloc in C.domains.twitter:
                await self.twitter.authenticate()
                return await self.twitter.get_tweet_ex(parsed)
            elif parsed.netloc in C.domains.bsky:
                await self.bsky.authenticate()
                return await self.bsky.get_post_ex(parsed)
            else:
                raise UserException("Unrecognized URL")

        return await fetch(url)

    async def get_media(self, post: AbstractPost) -> list[InputMediaAllowed]:
        media = []
        for photo in post.photos():
            media.append(InputMediaPhoto(photo))
        for video in post.videos():
            media.append(InputMediaVideo(video))
        for gif in post.gifs():
            media.append(InputMediaAnimation(gif))

        return media

    def map_media(self, media: list[InputMediaAllowed]) -> Iterator[InputMediaMapped]:
        for item in media:
            if isinstance(item, InputMediaAnimation):
                yield InputMediaVideo(item.media, disable_content_type_detection=True)
            else:
                yield item

    async def fetch_images(self, post: AbstractPost) -> AsyncIterator[Image]:
        @self.ctx.cache.disk.memoize_async(name="t2a:web:media")
        async def fetch(url: str) -> bytes:
            response = await self.http.get(url)
            if response.status // 100 != 2:
                raise UserException(f"{response.status} {response.reason} while fetching {url}")
            return await response.read()

        for url in post.photos():
            try:
                yield open_image(await fetch(url))
            except UnidentifiedImageError:
                raise UserException(f"Failed to decode image data from {url}")

    async def send_album(
        self,
        chat: Chat,
        post: AbstractPost,
        media: list[InputMediaAllowed],
        markup: InlineKeyboardMarkup = None,  # type: ignore
    ) -> list[Message]:
        match media:
            case [InputMediaPhoto() as photo]:
                message = await self.bot.send_photo(
                    chat.id,
                    photo,
                    reply_markup=markup,
                    caption=self.html_caption(post),
                    parse_mode=ParseMode.HTML,
                )

                if message is None:
                    raise UserException("Failed to send media")
                return [message]

            case [InputMediaVideo() as video]:
                message = await self.bot.send_video(
                    chat.id,
                    video.media,
                    reply_markup=markup,
                    caption=self.html_caption(post),
                    parse_mode=ParseMode.HTML,
                )

                if message is None:
                    raise UserException("Failed to send media")
                return [message]

            case [InputMediaAnimation() as gif]:
                message = await self.bot.send_animation(
                    chat.id,
                    gif.media,
                    reply_markup=markup,
                    caption=self.html_caption(post),
                    parse_mode=ParseMode.HTML,
                )

                if message is None:
                    raise UserException("Failed to send media")
                return [message]

            case [*media]:
                media[0].caption = self.html_caption(post)
                media[0].parse_mode = ParseMode.HTML

                album = await self.bot.send_media_group(chat.id, [*self.map_media(media)])

                reply = await album[0].reply(f"album={album[0].id}", quote=True)
                await reply.edit_reply_markup(markup)

                if not album:
                    raise UserException("Failed to send media")
                return album

    @contextmanager
    def import_update(self, state: Importing):
        """
        WARNING: do not `await` during update.
        """

        if state is not self.user.state:
            raise UserException("Invalid state.")

        fresh = User.resolve(self.user._id)
        if not isinstance(fresh.state, Importing):
            raise UserException("Invalid state.")
        if fresh.state.rid != state.rid:
            raise UserException("Invalid state.")

        state.count = fresh.state.count
        state.posts = fresh.state.posts

        yield

        self.user.save()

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

            if state.batch and post.multi():
                continue

            if Skip.has(self.user, url):
                await self.notify(f"Skipping {url}")
                continue

            try:
                media = await self.get_media(post)
            except UserException as e:
                # One unrenderable post should not abandon a whole run.
                await self.notify(f"Failed to get media for post {url}\n{e}")
                continue

            if not media:
                continue

            with self.import_update(state):
                key = str(state.count)
                state.count += 1
                state.posts[key] = Importing.PostInfo(url=url, multi=len(media) > 1)

            await self.send_album(chat, post, media, self.markup_import(state, key))

            return

    async def import_batch(self, chat: Chat, state: Importing):
        for _ in range(50):
            await self.import_advance(chat, state)

        await self.notify("Paused on batch size of 50. You can /continue or /cancel")

    def markup_manual(self):
        return InlineKeyboardMarkup([
            [
                InlineKeyboardButton("Silent", callback_data="manual:silent"),
                InlineKeyboardButton("Caption", callback_data="manual:caption"),
            ],
            [
                InlineKeyboardButton("Forward", callback_data="manual:forward"),
            ],
        ])

    def markup_import(self, state: Importing, key: str) -> InlineKeyboardMarkup:
        def buttons() -> Iterator[list[InlineKeyboardButton]]:
            def data(action: str) -> str:
                return f"import:{state.rid}:{action}:{key}"

            if state.posts[key].multi:
                yield [
                    InlineKeyboardButton("Pick", switch_inline_query_current_chat=f"/pick {key} "),
                    InlineKeyboardButton("Combine (TODO)", callback_data="noop"),
                ]

            yield [
                InlineKeyboardButton("Silent", callback_data=data("silent")),
                InlineKeyboardButton("Caption", callback_data=data("caption")),
            ]
            yield [
                InlineKeyboardButton("Skip", callback_data=data("skip")),
                InlineKeyboardButton("Unbookmark", callback_data=data("unbookmark")),
            ]
            yield [
                InlineKeyboardButton("Forward & Unbookmark", callback_data=data("commit")),
            ]

        return InlineKeyboardMarkup([*buttons()])

    def html_caption(self, post: AbstractPost) -> str:
        source = self.html_source(post.url())
        content = post.render()
        sep = "\n" if "\n" in content else " "

        return f"{content}{sep}{source}".strip()

    def html_source(self, url: str) -> str:
        return f'<a href="{url}">source</a>'
