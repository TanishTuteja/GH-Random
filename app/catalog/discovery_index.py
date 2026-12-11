"""Compact discovery data shared by the crawler and web workers via PostgreSQL."""

from __future__ import annotations

from array import array
from bisect import bisect_left
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from random import randrange
from struct import Struct
from threading import Lock

from sqlalchemy import and_, delete, insert, select
from sqlalchemy.orm import Session

from app.core.filters import STAR_BUCKETS, SUPPORTED_LANGUAGES, PushedBucket
from app.db.models import CatalogGeneration, DiscoveryBatch, GenerationRepository, Repository

# Operation, language, star bucket, UTC microseconds, GitHub ID.
# Language zero covers unknown or missing languages, eligible only for Any.
_ENTRY = Struct(">cBBqq")
_LANGUAGES = {option.github_qualifier: i for i, option in enumerate(SUPPORTED_LANGUAGES, 1)}
# A new filter configuration must never interpret the previous numeric codes.
_FORMAT = sha256(repr((_ENTRY.format, _LANGUAGES, STAR_BUCKETS)).encode()).digest()
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
_MISSING = -(1 << 63)


def _micros(value: datetime | None) -> int:
    if value is None:
        return _MISSING
    return (value - _EPOCH) // timedelta(microseconds=1)


def _entry(language: str | None, stars: int, pushed: datetime | None) -> tuple[int, int, int]:
    bucket = next(
        i
        for i, option in enumerate(STAR_BUCKETS)
        if option.maximum_stars is None or stars <= option.maximum_stars
    )
    return _LANGUAGES.get(language or "", 0), bucket, _micros(pushed)


def publish_index(session: Session, generation_id: int) -> None:
    """Replace all batches in the transaction that activates this generation."""
    session.execute(delete(DiscoveryBatch))
    query = (
        select(
            Repository.github_id,
            Repository.language,
            Repository.stargazer_count,
            Repository.github_pushed_at,
        )
        .join(GenerationRepository)
        .where(GenerationRepository.generation_id == generation_id)
        .order_by(Repository.github_pushed_at.nulls_first(), Repository.github_id)
        .execution_options(yield_per=2048)
    )
    data = bytearray(_FORMAT)
    for github_id, language, stars, pushed in session.execute(query):
        data.extend(_ENTRY.pack(b"+", *_entry(language, stars, pushed), github_id))
        if len(data) >= 256 * 1024:
            session.execute(
                insert(DiscoveryBatch),
                {"generation_id": generation_id, "data": bytes(data)},
            )
            data = bytearray(_FORMAT)
    # An empty batch distinguishes a published empty index from a legacy catalog.
    session.add(DiscoveryBatch(generation_id=generation_id, data=bytes(data)))


def record_filter_changes(
    session: Session, existing: dict[int, Repository], incoming: list[Repository]
) -> None:
    """Record only changed filter keys of members of the still-active catalog."""
    changes = {}
    # Match the crawler's last update if a search page repeats an ID.
    for repo in {item.github_id: item for item in incoming}.values():
        old = existing.get(repo.github_id)
        if old is None:
            continue
        before = _entry(old.language, old.stargazer_count, old.github_pushed_at)
        after = _entry(repo.language, repo.stargazer_count, repo.github_pushed_at)
        if before != after:
            changes[repo.github_id] = (before, after)
    if not changes:
        return
    active_id = session.scalar(
        select(DiscoveryBatch.generation_id)
        .join(CatalogGeneration)
        .where(CatalogGeneration.status == "active")
        .limit(1)
    )
    if active_id is None:
        return
    members = session.scalars(
        select(GenerationRepository.github_id).where(
            GenerationRepository.generation_id == active_id,
            GenerationRepository.github_id.in_(changes.keys()),
        )
    )
    data = bytearray(_FORMAT)
    for github_id in members:
        before, after = changes[github_id]
        data.extend(_ENTRY.pack(b"-", *before, github_id))
        data.extend(_ENTRY.pack(b"+", *after, github_id))
    if len(data) > len(_FORMAT):
        session.add(DiscoveryBatch(generation_id=active_id, data=bytes(data)))


@dataclass
class _Group:
    timestamps: array[int] = field(default_factory=lambda: array("q"))
    ids: array[int] = field(default_factory=lambda: array("q"))

    def apply(self, operation: bytes, timestamp: int, github_id: int) -> None:
        # The initial load arrives sorted. Only incremental changes need a search.
        if operation == b"+" and (
            not self.ids or (timestamp, github_id) > (self.timestamps[-1], self.ids[-1])
        ):
            self.timestamps.append(timestamp)
            self.ids.append(github_id)
            return
        position = bisect_left(
            range(len(self.ids)),
            (timestamp, github_id),
            key=lambda i: (self.timestamps[i], self.ids[i]),
        )
        if operation == b"-":
            if position == len(self.ids) or self.ids[position] != github_id:
                raise ValueError("Missing discovery index entry")
            del self.timestamps[position]
            del self.ids[position]
        else:
            self.timestamps.insert(position, timestamp)
            self.ids.insert(position, github_id)

    def bounds(self, pushed: PushedBucket, now: datetime) -> tuple[int, int]:
        start, stop = 0, len(self.ids)
        if pushed.maximum_age_days is not None:
            start = bisect_left(
                self.timestamps, _micros(now - timedelta(days=pushed.maximum_age_days))
            )
        if pushed.minimum_age_days is not None:
            start = max(start, bisect_left(self.timestamps, _MISSING + 1))
            stop = bisect_left(
                self.timestamps, _micros(now - timedelta(days=pushed.minimum_age_days))
            )
        return start, stop


class DiscoveryIndex:
    """One worker's cache. Serialize refresh and selection across request threads."""

    def __init__(self) -> None:
        self.lock = Lock()
        self._groups: dict[tuple[int, int], _Group] = {}
        self._reset(None)

    def _reset(self, generation: int | None) -> None:
        self._compatible = True
        self._generation = generation
        self._last_batch = 0
        self._groups.clear()

    def refresh(self, session: Session) -> bool:
        """Read changes and the active generation together using the request snapshot."""
        query = (
            select(
                CatalogGeneration.id.label("generation_id"),
                DiscoveryBatch.id.label("batch_id"),
                DiscoveryBatch.data,
            )
            .outerjoin(
                DiscoveryBatch,
                and_(
                    DiscoveryBatch.generation_id == CatalogGeneration.id,
                    DiscoveryBatch.id > self._last_batch,
                ),
            )
            .where(CatalogGeneration.status == "active")
            .order_by(DiscoveryBatch.id)
            .execution_options(yield_per=4)
        )
        try:
            active = False
            for row in session.execute(query):
                active = True
                if row.generation_id != self._generation:
                    self._reset(row.generation_id)
                if row.batch_id is None:
                    continue
                self._last_batch = row.batch_id
                if not self._compatible or not row.data.startswith(_FORMAT):
                    self._groups.clear()
                    self._compatible = False
                    continue
                entries = memoryview(row.data)[len(_FORMAT) :]
                for operation, language, stars, pushed, github_id in _ENTRY.iter_unpack(entries):
                    key = (language, stars)
                    if key not in self._groups:
                        self._groups[key] = _Group()
                    self._groups[key].apply(operation, pushed, github_id)
        except BaseException:
            # A failed stream must never expose a partially applied change.
            self._reset(None)
            raise
        if not active:
            self._reset(None)
        return self._compatible and self._last_batch != 0

    def choose(
        self,
        language: str,
        stars: int | None,
        pushed: PushedBucket,
        now: datetime,
        excluded: int | None,
    ) -> int | None:
        language_code = _LANGUAGES.get(language)
        spans = []
        total = 0
        for (group_language, group_stars), group in self._groups.items():
            if language_code is not None and language_code != group_language:
                continue
            if stars is not None and stars != group_stars:
                continue
            start, stop = group.bounds(pushed, now)
            if stop > start:
                spans.append((group.ids, start, stop))
                total += stop - start

        def at(offset: int) -> int:
            for ids, start, stop in spans:
                if offset < stop - start:
                    return ids[start + offset]
                offset -= stop - start
            raise IndexError("Discovery offset out of bounds")

        if total == 0:
            return None
        # A single uniform offset weights every repository equally across groups.
        offset = randrange(total)
        chosen = at(offset)
        if total > 1 and chosen == excluded:
            alternative = randrange(total - 1)
            return at(alternative if alternative < offset else alternative + 1)
        return chosen
