from memlog import paths


def test_paths_follow_env(memlog_env):
    home, vault = memlog_env
    assert paths.home() == home
    assert paths.vault() == vault
    assert paths.db_path() == home / "memlog.db"
    assert paths.state_dir() == home / "state"


def test_ensure_dirs_creates_layout(memlog_env):
    home, _ = memlog_env
    paths.ensure_dirs()
    for sub in ("state", "logs", "state/allow", "state/meta"):
        assert (home / sub).is_dir()
