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


def test_runtime_and_menubar_have_no_obsidian_app_coupling():
    """核心与菜单栏不依赖 Obsidian 应用（不读 obsidian.json、不拼 obsidian:// URI）。"""
    menubar = (paths.REPO / "sensors" / "menubar.swift").read_text(encoding="utf-8")
    assert "obsidian://" not in menubar
    assert "obsidian.json" not in menubar
    assert "obsidianHasVault" not in menubar
    for name in ("whitelist.py", "health.py", "paths.py", "audit.py", "cli.py", "doctor.py"):
        text = (paths.REPO / "memlog" / name).read_text(encoding="utf-8")
        assert "obsidian" not in text.lower()

