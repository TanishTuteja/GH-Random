from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import event
from sqlalchemy.orm import Session, sessionmaker

from app.catalog import discovery_index
from app.catalog.discovery_index import DiscoveryIndex, publish_index
from app.catalog.random_repository import (
    FilterSelectionError,
    RepositoryFilterSelection,
    find_random_active_repository,
    resolve_filter_selection,
)
from app.db.models import CatalogGeneration, GenerationRepository, Repository

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=timezone.utc)


def _repository(
    repository_id: int,
    *,
    language: str = "Python",
    stars: int = 50,
    pushed_at: datetime = NOW - timedelta(days=3),
) -> Repository:
    return Repository(
        github_id=repository_id,
        full_name=f"octo/repository-{repository_id}",
        name=f"repository-{repository_id}",
        owner_login="octo",
        html_url=f"https://github.com/octo/repository-{repository_id}",
        description=None,
        language=language,
        stargazer_count=stars,
        fork_count=1,
        open_issues_count=2,
        is_archived=False,
        is_fork=False,
        github_created_at=NOW - timedelta(days=600),
        github_updated_at=NOW - timedelta(days=1),
        github_pushed_at=pushed_at,
        topics=[],
        first_seen_at=NOW,
        last_seen_at=NOW,
    )


def _selection(pushed_bucket_id: str) -> RepositoryFilterSelection:
    return resolve_filter_selection(
        language_id="python",
        star_bucket_id="0-100",
        pushed_bucket_id=pushed_bucket_id,
    )


def test_selects_only_active_repositories_matching_every_filter(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session, session.begin():
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        retired = CatalogGeneration(status="retired", created_at=NOW, activated_at=NOW)
        session.add_all([active, retired])
        session.flush()
        session.add_all(
            [
                _repository(1),
                _repository(2, language="Rust"),
                _repository(3, stars=101),
                _repository(4, pushed_at=NOW - timedelta(days=8)),
                _repository(5),
            ]
        )
        session.flush()
        session.add_all(
            [
                GenerationRepository(
                    generation_id=active.id,
                    github_id=1,
                    last_seen_at=NOW,
                ),
                GenerationRepository(
                    generation_id=active.id,
                    github_id=2,
                    last_seen_at=NOW,
                ),
                GenerationRepository(
                    generation_id=active.id,
                    github_id=3,
                    last_seen_at=NOW,
                ),
                GenerationRepository(
                    generation_id=active.id,
                    github_id=4,
                    last_seen_at=NOW,
                ),
                GenerationRepository(
                    generation_id=retired.id,
                    github_id=5,
                    last_seen_at=NOW,
                ),
            ]
        )

    with session_factory() as session:
        repository = find_random_active_repository(
            session,
            _selection("pushed-within-week"),
            now=NOW,
        )

    assert repository is not None
    assert repository.github_id == 1


def test_pushed_time_boundaries_are_inclusive_at_the_newer_end(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session, session.begin():
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add(active)
        session.flush()
        session.add_all(
            [
                _repository(1, pushed_at=NOW - timedelta(days=7)),
                _repository(2, pushed_at=NOW - timedelta(days=7, seconds=1)),
            ]
        )
        session.flush()
        session.add_all(
            [
                GenerationRepository(
                    generation_id=active.id,
                    github_id=1,
                    last_seen_at=NOW,
                ),
                GenerationRepository(
                    generation_id=active.id,
                    github_id=2,
                    last_seen_at=NOW,
                ),
            ]
        )

    with session_factory() as session:
        within_week = find_random_active_repository(
            session,
            _selection("pushed-within-week"),
            now=NOW,
        )
        one_week_to_month = find_random_active_repository(
            session,
            _selection("pushed-1-week-to-1-month"),
            now=NOW,
        )

    assert within_week is not None
    assert within_week.github_id == 1
    assert one_week_to_month is not None
    assert one_week_to_month.github_id == 2


@pytest.mark.parametrize("filtered", [False, True])
def test_excludes_currently_displayed_repository_when_an_alternative_exists(
    session_factory: sessionmaker[Session],
    filtered: bool,
) -> None:
    with session_factory() as session, session.begin():
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add(active)
        session.flush()
        session.add_all([_repository(1), _repository(2)])
        session.flush()
        session.add_all(
            [
                GenerationRepository(
                    generation_id=active.id,
                    github_id=1,
                    last_seen_at=NOW,
                ),
                GenerationRepository(
                    generation_id=active.id,
                    github_id=2,
                    last_seen_at=NOW,
                ),
            ]
        )

    with session_factory() as session:
        repository = find_random_active_repository(
            session,
            _selection("pushed-within-week") if filtered else _any_selection(),
            now=NOW,
            exclude_github_id=1,
        )

    assert repository is not None
    assert repository.github_id == 2


@pytest.mark.parametrize("filtered", [False, True])
def test_returns_the_current_repository_when_it_is_the_only_match(
    session_factory: sessionmaker[Session],
    filtered: bool,
) -> None:
    with session_factory() as session, session.begin():
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add(active)
        session.flush()
        session.add(_repository(1))
        session.flush()
        session.add(
            GenerationRepository(
                generation_id=active.id,
                github_id=1,
                last_seen_at=NOW,
            )
        )

    with session_factory() as session:
        repository = find_random_active_repository(
            session,
            _selection("pushed-within-week") if filtered else _any_selection(),
            now=NOW,
            exclude_github_id=1,
        )

    assert repository is not None
    assert repository.github_id == 1


def test_any_filters_do_not_limit_the_local_catalog_query(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory() as session, session.begin():
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add(active)
        session.flush()
        session.add(
            _repository(
                1,
                language="Kotlin",
                stars=100_001,
                pushed_at=NOW - timedelta(days=366),
            )
        )
        session.flush()
        session.add(
            GenerationRepository(
                generation_id=active.id,
                github_id=1,
                last_seen_at=NOW,
            )
        )

    with session_factory() as session:
        repository = find_random_active_repository(session, _any_selection(), now=NOW)

    assert repository is not None
    assert repository.github_id == 1


def _any_selection() -> RepositoryFilterSelection:
    return resolve_filter_selection(language_id="any", star_bucket_id="any", pushed_bucket_id="any")


def test_rejects_unknown_filter_identifiers() -> None:
    with pytest.raises(FilterSelectionError, match="Unsupported language"):
        resolve_filter_selection(
            language_id="kotlin",
            star_bucket_id="0-100",
            pushed_bucket_id="pushed-within-week",
        )


def test_cached_discovery_weights_groups_by_size_and_skips_the_previous_offset(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with session_factory.begin() as session:
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add(active)
        missing = _repository(4)
        missing.github_pushed_at = None
        missing.language = None
        session.add_all([_repository(1), _repository(2), _repository(3, language="Go"), missing])
        session.flush()
        session.add_all(
            GenerationRepository(generation_id=active.id, github_id=i, last_seen_at=NOW)
            for i in range(1, 5)
        )
        session.flush()
        publish_index(session, active.id)

    cache = DiscoveryIndex()
    statements: list[str] = []

    def record_sql(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(session_factory.kw["bind"], "before_cursor_execute", record_sql)

    def pick(offset: int, excluded: int | None = None, second: int = 0) -> int:
        draws = iter([(4, offset), (3, second)])

        def draw(size: int) -> int:
            expected, value = next(draws)
            assert size == expected
            return value

        monkeypatch.setattr("app.catalog.discovery_index.randrange", draw)
        with session_factory() as session:
            result = find_random_active_repository(
                session,
                _any_selection(),
                now=NOW,
                index=cache,
                exclude_github_id=excluded,
            )
            assert result is not None
            return result.github_id

    ids = [pick(i) for i in range(4)]
    assert sorted(ids) == [1, 2, 3, 4]
    for position, excluded in enumerate(ids):
        assert {pick(position, excluded, second) for second in range(3)} == set(ids) - {excluded}
    assert all("random()" not in sql and "generation_repositories" not in sql for sql in statements)


def test_index_uses_request_time_and_exact_utc_bounds(
    session_factory: sessionmaker[Session],
) -> None:
    with session_factory.begin() as session:
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add(active)
        repo = _repository(2**40, language="C#", stars=100_001, pushed_at=NOW - timedelta(days=7))
        missing = _repository(2, stars=100_001)
        missing.github_pushed_at = None
        session.add_all([repo, missing])
        session.flush()
        session.add_all(
            GenerationRepository(generation_id=active.id, github_id=i, last_seen_at=NOW)
            for i in (repo.github_id, missing.github_id)
        )
        session.flush()
        publish_index(session, active.id)

    cache = DiscoveryIndex()

    def pick(age: str, now: datetime, language: str = "any") -> int | None:
        filters = resolve_filter_selection(
            language_id=language,
            star_bucket_id="100001-plus",
            pushed_bucket_id=age,
        )
        with session_factory() as session:
            result = find_random_active_repository(
                session,
                filters,
                now=now,
                index=cache,
                exclude_github_id=repo.github_id,
            )
            return result.github_id if result else None

    assert pick("pushed-within-week", NOW, "csharp") == repo.github_id
    later = (NOW + timedelta(microseconds=1)).astimezone(timezone(timedelta(hours=5, minutes=30)))
    assert pick("pushed-within-week", later) is None
    assert pick("pushed-1-week-to-1-month", later) == repo.github_id
    assert pick("pushed-over-1-year", later) is None
    assert pick("any", later) == missing.github_id


def test_cache_refresh_retries_after_an_interrupted_load_and_handles_new_filter_codes(
    session_factory: sessionmaker[Session],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with session_factory.begin() as session:
        active = CatalogGeneration(status="active", created_at=NOW, activated_at=NOW)
        session.add_all([active, _repository(1), _repository(2)])
        session.flush()
        session.add_all(
            GenerationRepository(generation_id=active.id, github_id=i, last_seen_at=NOW)
            for i in (1, 2)
        )
        session.flush()
        publish_index(session, active.id)

    def pick(cache: DiscoveryIndex) -> int:
        with session_factory() as session:
            repo = find_random_active_repository(
                session,
                _any_selection(),
                now=NOW,
                index=cache,
                exclude_github_id=1,
            )
            assert repo is not None
            return repo.github_id

    cache = DiscoveryIndex()
    original = discovery_index._Group.apply

    def interrupt(group, operation, timestamp, github_id):
        if github_id == 2:
            raise RuntimeError("interrupted load")
        original(group, operation, timestamp, github_id)

    with monkeypatch.context() as patch:
        patch.setattr(discovery_index._Group, "apply", interrupt)
        with pytest.raises(RuntimeError, match="interrupted load"):
            pick(cache)
    assert pick(cache) == 2

    # A worker running changed filter definitions uses SQL until the next publication.
    monkeypatch.setattr(discovery_index, "_FORMAT", b"changed")
    changed_cache = DiscoveryIndex()
    assert pick(changed_cache) == 2
    assert pick(changed_cache) == 2
