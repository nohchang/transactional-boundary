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


def test_version_is_exposed_and_matches_the_package_metadata():
    """``__version__`` and the version hatchling built the distribution with
    must agree.

    Asserted against the installed metadata rather than a literal. A literal
    has to be edited every release, and it only ever restates what the file
    already says -- it cannot catch the mistake that actually happens, which
    is bumping ``pyproject.toml`` and forgetting ``__init__.py`` (or the
    reverse). Then ``pip show`` and ``txbound.__version__`` disagree and the
    release workflow's tag check passes anyway, because it reads the built
    artifact, not this constant.
    """
    from importlib.metadata import version

    assert txbound.__version__ == version("transactional-boundary")


def test_no_private_names_in_public_api():
    assert [n for n in txbound.__all__ if n.startswith("_")] == []


def test_sqlalchemy_names_are_not_reexported():
    """Importing txbound must not drag SQLAlchemy's namespace along with it."""
    assert "Session" not in txbound.__all__
    assert not hasattr(txbound, "Session")


def test_the_async_module_exports_exactly_two_names():
    import txbound.asyncio

    assert sorted(txbound.asyncio.__all__) == [
        "independent_transaction",
        "transactional",
    ]


def test_the_root_package_did_not_grow_async_names():
    """The two worlds stay in separate namespaces on purpose: inside each one
    the vocabulary is still 'two decorators x one flag', with nothing to
    remember about which is which."""
    assert "async_transactional" not in txbound.__all__
    assert not hasattr(txbound, "async_transactional")


def test_importing_the_async_module_does_not_shadow_the_standard_library():
    """``txbound/asyncio/`` is a package named after a stdlib module. Python 3
    resolves ``import asyncio`` absolutely, so this holds -- but it is exactly
    the kind of thing that is obvious until it is not."""
    import asyncio

    import txbound.asyncio

    assert asyncio is not txbound.asyncio
    assert asyncio.__name__ == "asyncio"
