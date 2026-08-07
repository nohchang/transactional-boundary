from txbound.check.__main__ import main

COMMITTING_SERVICE = (
    "from sqlalchemy.orm import Session\n"
    "def w(session: Session):\n"
    "    session.commit()\n"
)


def test_clean_project_exits_zero(project, write, capsys, monkeypatch):
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write("app/svc.py", "def read(session):\n    return 1\n")
    monkeypatch.chdir(project)
    assert main([]) == 0
    assert "passed" in capsys.readouterr().out


def test_violation_exits_one(project, write, capsys, monkeypatch):
    write("pyproject.toml", '[tool.txbound.check]\nentrypoint_roots = ["app"]\n')
    write("app/svc.py", COMMITTING_SERVICE)
    monkeypatch.chdir(project)
    assert main([]) == 1
    assert "manual-session-control" in capsys.readouterr().err


def test_unconfigured_project_does_not_report_a_pass(project, write, capsys):
    """With nothing configured, no rule can run — including rules 1, 5, 6 and
    7, which need no other configuration. Printing "passed" there is the
    permanently-green gate this package exists to prevent, so it must exit
    non-zero and say nothing was checked.
    """
    write("pyproject.toml", '[project]\nname = "x"\n')
    write("app/svc.py", COMMITTING_SERVICE)
    assert main(["--root", str(project)]) == 1
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "passed" not in combined
    assert "NOT a pass" in combined
    assert "scan_roots" in combined


def test_list_flag_also_fails_when_nothing_was_scanned(project, write, capsys):
    """--list is the machine-readable gate; it must not go green on a run that
    walked zero files either."""
    write("pyproject.toml", '[project]\nname = "x"\n')
    assert main(["--list", "--root", str(project)]) == 1


def test_unconfigured_rules_are_reported_as_skipped(
    project, write, capsys, monkeypatch
):
    """Rules 2/3/4 stay reported as skipped once the project scans something."""
    write("pyproject.toml", '[tool.txbound.check]\nentrypoint_roots = ["app"]\n')
    write("app/svc.py", "def read(session):\n    return 1\n")
    monkeypatch.chdir(project)
    main([])
    out = capsys.readouterr()
    combined = out.out + out.err
    assert "skipped" in combined
    assert "scan_roots" in combined


def test_fully_configured_project_reports_no_skips(project, write, capsys, monkeypatch):
    write(
        "pyproject.toml",
        "[tool.txbound.check]\n"
        'scan_roots = ["app"]\n'
        'model_patterns = ["app/models"]\n'
        'session_factories = ["SessionLocal"]\n',
    )
    write("app/svc.py", "def read(session):\n    return 1\n")
    monkeypatch.chdir(project)
    main([])
    out = capsys.readouterr()
    assert "skipped" not in (out.out + out.err)


def test_root_flag_targets_another_directory(project, write, capsys):
    """--root must work without chdir — pre-commit runs from the repo root."""
    write("pyproject.toml", '[tool.txbound.check]\nentrypoint_roots = ["app"]\n')
    write("app/svc.py", COMMITTING_SERVICE)
    assert main(["--root", str(project)]) == 1
    assert "manual-session-control" in capsys.readouterr().err


def test_list_flag_prints_one_line_per_violation(project, write, capsys, monkeypatch):
    write("pyproject.toml", '[tool.txbound.check]\nentrypoint_roots = ["app"]\n')
    write("app/svc.py", COMMITTING_SERVICE)
    monkeypatch.chdir(project)
    assert main(["--list"]) == 1
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.strip()]
    assert all("[" in ln for ln in lines)


def test_list_flag_exits_zero_on_a_clean_project(project, write, capsys, monkeypatch):
    """--list must not be a permanently-green CI gate: 0 only when there is
    nothing to list.
    """
    write("pyproject.toml", '[tool.txbound.check]\nscan_roots = ["app"]\n')
    write("app/svc.py", "def read(session):\n    return 1\n")
    monkeypatch.chdir(project)
    assert main(["--list"]) == 0
