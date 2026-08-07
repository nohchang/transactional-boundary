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
