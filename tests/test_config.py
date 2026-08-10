import pytest

from txbound._config import ConfigurationError, configure, get_session_factory, reset


@pytest.fixture(autouse=True)
def _clean():
    reset()
    yield
    reset()


def test_get_before_configure_raises(session_factory):
    with pytest.raises(ConfigurationError, match="txbound.configure"):
        get_session_factory()


def test_configure_then_get(session_factory):
    configure(session_factory=session_factory)
    assert get_session_factory() is session_factory


def test_configure_is_keyword_only(session_factory):
    with pytest.raises(TypeError):
        configure(session_factory)  # type: ignore[misc]


def test_reconfigure_replaces(session_factory):
    configure(session_factory=session_factory)

    def other():
        raise AssertionError("not called")

    configure(session_factory=other)
    assert get_session_factory() is other


def test_configure_rejects_non_callable():
    with pytest.raises(TypeError, match="callable"):
        configure(session_factory="SessionLocal")  # type: ignore[arg-type]


def test_the_async_slot_is_registered_and_read_back():
    from txbound._config import configure, get_async_session_factory, reset

    def factory():
        return "async-session"

    reset()
    configure(async_session_factory=factory)
    assert get_async_session_factory() is factory
    reset()


def test_the_two_slots_do_not_overwrite_each_other():
    """Each call fills the slots it names. A startup that registers the two
    factories in two calls -- which is what a codebase migrating to async
    actually does -- must not lose the first one."""
    from txbound._config import (
        configure,
        get_async_session_factory,
        get_session_factory,
        reset,
    )

    def sync_factory():
        return "sync"

    def async_factory():
        return "async"

    reset()
    configure(session_factory=sync_factory)
    configure(async_session_factory=async_factory)
    assert get_session_factory() is sync_factory
    assert get_async_session_factory() is async_factory
    reset()


def test_configure_with_neither_slot_is_refused():
    """Silently doing nothing here would surface much later, as
    'no session factory registered' from a decorator the caller believed was
    configured."""
    from txbound._config import configure, reset

    reset()
    with pytest.raises(TypeError, match="at least one"):
        configure()


def test_the_missing_async_factory_message_names_the_slot_to_fill():
    from txbound._config import ConfigurationError, get_async_session_factory, reset

    reset()
    with pytest.raises(ConfigurationError, match="async_session_factory"):
        get_async_session_factory()


def test_a_sync_only_setup_still_names_the_sync_slot():
    """The two messages must not converge on a generic one -- a reader with an
    async stack and a missing sync factory needs to be told which of the two
    they forgot."""
    from txbound._config import ConfigurationError, get_session_factory, reset

    reset()
    with pytest.raises(ConfigurationError, match="session_factory=SessionLocal"):
        get_session_factory()


# --------------------------------------------------------------------------- #
# A scoped registry is refused at registration, not at the first call         #
# --------------------------------------------------------------------------- #
def test_a_scoped_session_is_refused_by_configure(session_factory):
    """@independent_transaction's own refusal fires only once something else
    has taken the scoped session, so it depends on ordering: an independent
    transaction that runs first gets a session that looks brand new, commits
    it, closes it, and hands the same object to the request handler after.
    Registration is where the answer does not depend on what ran first."""
    from sqlalchemy.orm import scoped_session

    scoped = scoped_session(session_factory)
    with pytest.raises(ConfigurationError, match="scoped_session"):
        configure(session_factory=scoped)
    scoped.remove()


def test_an_async_scoped_session_is_refused_by_configure():
    import asyncio

    from sqlalchemy.ext.asyncio import async_scoped_session, async_sessionmaker

    scoped = async_scoped_session(async_sessionmaker(), scopefunc=asyncio.current_task)
    with pytest.raises(ConfigurationError, match="async_scoped_session"):
        configure(async_session_factory=scoped)


def test_either_registry_is_refused_in_either_slot(session_factory):
    """A scoped_session in the async slot is wrong for a second reason too, but
    "you registered a scoped registry" is the mistake worth naming first."""
    import asyncio

    from sqlalchemy.ext.asyncio import async_scoped_session, async_sessionmaker
    from sqlalchemy.orm import scoped_session

    scoped = scoped_session(session_factory)
    ascoped = async_scoped_session(
        async_sessionmaker(), scopefunc=asyncio.current_task
    )
    with pytest.raises(ConfigurationError, match="scoped_session"):
        configure(async_session_factory=scoped)
    with pytest.raises(ConfigurationError, match="async_scoped_session"):
        configure(session_factory=ascoped)
    scoped.remove()


def test_the_refusal_names_the_slot_and_the_factory_to_use(session_factory):
    from sqlalchemy.orm import scoped_session

    scoped = scoped_session(session_factory)
    with pytest.raises(ConfigurationError) as exc:
        configure(session_factory=scoped)
    message = str(exc.value)
    scoped.remove()
    assert "session_factory=scoped_session(...)" in message
    assert "txbound.configure(session_factory=sessionmaker(bind=engine))" in message


def test_a_refused_registration_leaves_the_slot_untouched(session_factory):
    """The refusal must not half-register: a startup that catches it and falls
    back must not find the scoped registry installed anyway."""
    from sqlalchemy.orm import scoped_session

    configure(session_factory=session_factory)
    scoped = scoped_session(session_factory)
    with pytest.raises(ConfigurationError):
        configure(session_factory=scoped)
    scoped.remove()
    assert get_session_factory() is session_factory


@pytest.mark.parametrize(
    "factory",
    [
        pytest.param(lambda: None, id="lambda"),
        pytest.param(object, id="class"),
    ],
)
def test_ordinary_factories_are_still_accepted(factory):
    """The check matches two class names by MRO walk, so nothing else can be
    caught by it — including the sessionmaker every correct setup registers."""
    configure(session_factory=factory)
    assert get_session_factory() is factory


def test_a_sessionmaker_is_still_accepted(engine):
    from sqlalchemy.orm import sessionmaker

    maker = sessionmaker(bind=engine)
    configure(session_factory=maker)
    assert get_session_factory() is maker


def test_an_async_sessionmaker_is_still_accepted():
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from txbound._config import get_async_session_factory

    maker = async_sessionmaker()
    configure(async_session_factory=maker)
    assert get_async_session_factory() is maker


def test_a_mock_factory_is_still_accepted():
    """Unit tests register a stand-in. An MRO walk cannot mistake one for a
    scoped registry, and this says so rather than leaving it to be assumed."""
    from unittest.mock import MagicMock

    factory = MagicMock()
    configure(session_factory=factory)
    assert get_session_factory() is factory
