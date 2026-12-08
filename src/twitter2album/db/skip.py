from typing import ClassVar

import serde

from .model import Model
from .user import User


@serde.serde
class Skip(Model):
    """
    A post a user asked to skip while importing bookmarks.

    `_id` is the pair `'{user}:{url}'` rather than a generated id. polodb can only
    index a single field, so folding the pair into the primary key is what makes
    "one row per user per post" both guaranteed and a point lookup.
    """

    COLLECTION: ClassVar[str] = "skips"

    @staticmethod
    def key(user: int, url: str) -> str:
        return f"{user}:{url}"

    @classmethod
    def has(cls, user: User, url: str) -> bool:
        return cls.one({"_id": cls.key(user._id, url)}) is not None

    @classmethod
    def add(cls, user: User, url: str):
        cls(_id=cls.key(user._id, url)).save()

    @classmethod
    def remove(cls, user: User, url: str):
        cls(_id=cls.key(user._id, url)).delete()
