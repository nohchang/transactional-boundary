import pytest


@pytest.fixture
def project(tmp_path):
    """Root of a throwaway project tree. A real Path — pass it to load_settings()."""
    return tmp_path


@pytest.fixture
def write(project):
    """Write a file into the throwaway project, creating parents as needed."""

    def _write(rel, content):
        path = project / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
        return path

    return _write
