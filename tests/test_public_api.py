import txbound


def test_public_names():
    assert sorted(txbound.__all__) == [
        "BoundaryError",
        "ConfigurationError",
        "configure",
        "independent_transaction",
        "install_boundary_guard",
        "mark_read_only_entrypoint",
        "transactional",
    ]


def test_all_names_are_importable():
    for name in txbound.__all__:
        assert getattr(txbound, name) is not None


def test_version_is_exposed():
    assert txbound.__version__ == "0.1.0"


def test_no_private_names_in_public_api():
    assert [n for n in txbound.__all__ if n.startswith("_")] == []


def test_sqlalchemy_names_are_not_reexported():
    """Importing txbound must not drag SQLAlchemy's namespace along with it."""
    assert "Session" not in txbound.__all__
    assert not hasattr(txbound, "Session")
