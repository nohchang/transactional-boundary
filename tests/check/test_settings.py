from txbound.check._settings import load_settings


def test_missing_pyproject_yields_empty_settings(project):
    s = load_settings(project)
    assert s.scan_roots == ()
    assert s.configured_rules() == frozenset()


def test_pyproject_without_section_yields_empty_settings(project, write):
    write("pyproject.toml", '[project]\nname = "app"\n')
    assert load_settings(project).configured_rules() == frozenset()


def test_invalid_utf8_pyproject_yields_empty_settings(project):
    (project / "pyproject.toml").write_bytes(
        b'[tool.txbound.check]\nscan_roots = ["\xff\xfe"]\n'
    )
    assert load_settings(project).configured_rules() == frozenset()


def test_scan_roots_enable_rule_2(project, write):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app/services"]\n')
    s = load_settings(project)
    assert s.scan_roots == ("app/services",)
    assert 2 in s.configured_rules()


def test_model_patterns_enable_rule_3(project, write):
    write(
        "pyproject.toml",
        '[tool.txbound.check]\nmodel_patterns = ["app/**/models"]\n',
    )
    assert 3 in load_settings(project).configured_rules()


def test_session_factories_enable_rule_4(project, write):
    write(
        "pyproject.toml",
        '[tool.txbound.check]\nsession_factories = ["SessionLocal"]\n',
    )
    s = load_settings(project)
    assert s.session_factories == frozenset({"SessionLocal"})
    assert 4 in s.configured_rules()


def test_discovery_roots_default_to_scan_roots(project, write):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app/services"]\n')
    assert load_settings(project).discovery_roots == ("app/services",)


def test_discovery_roots_extend_scan_roots(project, write):
    write(
        "pyproject.toml",
        "[tool.txbound.check]\n"
        'scan_roots = ["app/services"]\n'
        'entrypoint_roots = ["app/api"]\n',
    )
    assert set(load_settings(project).discovery_roots) == {
        "app/services",
        "app/api",
    }


def test_discovery_roots_is_the_union_not_the_entrypoint_key(project, write):
    """``discovery_roots`` is the merge of both root keys, so it must not be
    mistaken for whatever the user wrote under ``entrypoint_roots``."""
    write(
        "pyproject.toml",
        "[tool.txbound.check]\n"
        'scan_roots = ["app/services"]\n'
        'entrypoint_roots = ["app/api"]\n',
    )
    settings = load_settings(project)
    assert settings.scan_roots == ("app/services",)
    assert "app/services" in settings.discovery_roots


def test_extra_write_methods_are_loaded(project, write):
    write(
        "pyproject.toml",
        "[tool.txbound.check]\n"
        'scan_roots = ["app/services"]\n'
        'extra_write_methods = ["update_execute", "insert_execute"]\n',
    )
    assert load_settings(project).extra_write_methods == frozenset(
        {"update_execute", "insert_execute"}
    )


def test_unresolved_allowlist_is_loaded(project, write):
    write(
        "pyproject.toml",
        '[tool.txbound.check]\nunresolved_allowlist = ["conn"]\n',
    )
    assert load_settings(project).unresolved_allowlist == frozenset({"conn"})


def test_unresolved_allowlist_defaults_empty(project, write):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    assert load_settings(project).unresolved_allowlist == frozenset()


def test_all_rules_configured(project, write):
    write(
        "pyproject.toml",
        "[tool.txbound.check]\n"
        'scan_roots = ["app/services"]\n'
        'model_patterns = ["app/models"]\n'
        'session_factories = ["SessionLocal"]\n',
    )
    assert load_settings(project).configured_rules() == frozenset({2, 3, 4})
