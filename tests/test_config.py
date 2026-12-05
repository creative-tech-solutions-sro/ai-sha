"""Config loading: defaults, deep-merge, provider/backbone parsing, precedence."""

from __future__ import annotations

from pathlib import Path

from aisha.config import _deep_merge, find_project_root, load_config


def test_deep_merge_nested_dicts():
    base = {"a": {"x": 1, "y": 2}, "b": 1}
    over = {"a": {"y": 3, "z": 4}, "c": 5}
    out = _deep_merge(base, over)
    assert out == {"a": {"x": 1, "y": 3, "z": 4}, "b": 1, "c": 5}
    # base not mutated
    assert base["a"]["y"] == 2


def test_load_config_uses_defaults(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AISHA_HOME", raising=False)
    root = tmp_path / "empty"
    root.mkdir()
    cfg = load_config(root)
    assert cfg.default_provider == "nvidia_nim"
    assert cfg.default_model == "nvidia/nemotron-3-ultra-550b-a55b"
    assert cfg.approval.mode == "dangerous"
    assert cfg.router["default"] == "native"
    assert cfg.router["code"] == "opencode"


def test_load_config_webui_section(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AISHA_HOME", raising=False)
    monkeypatch.setenv("AISHA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    # defaults
    cfg = load_config(root)
    assert cfg.webui_host == "127.0.0.1"
    assert cfg.webui_port == 8756
    assert cfg.webui_lan is False
    # [webui] table
    (root / "aisha.toml").write_text(
        '[webui]\nlan = true\nhost = "0.0.0.0"\nport = 9000\n')
    cfg = load_config(root)
    assert cfg.webui_lan is True
    assert cfg.webui_host == "0.0.0.0"
    assert cfg.webui_port == 9000


def test_load_config_reads_project_toml(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AISHA_HOME", raising=False)
    monkeypatch.setenv("AISHA_HOME", str(tmp_path / "home"))
    root = tmp_path / "proj"
    root.mkdir()
    (root / "aisha.toml").write_text(
        "\n".join([
            "[core]",
            'default_provider = "groq"',
            'default_model = "llama-3.3-70b-versatile"',
            "max_iterations = 12",
            "",
            "[approval]",
            'mode = "never"',
            "",
            "[providers.nvidia_nim]",
            "enabled = false",
            "",
            "[backbones.hermes]",
            "enabled = true",
            'command = ["hermes"]',
            "",
            "[backbones.hermes.options]",
            'args_template = ["--prompt", "{prompt}"]',
            "",
            "[env]",
            'FOO_TEST_VAR = "bar"',
        ]),
        encoding="utf-8",
    )
    cfg = load_config(root)
    assert cfg.default_provider == "groq"
    assert cfg.default_model == "llama-3.3-70b-versatile"
    assert cfg.max_iterations == 12
    assert cfg.approval.mode == "never"
    assert cfg.providers["nvidia_nim"].enabled is False
    assert cfg.backbones["hermes"].enabled is True
    assert cfg.backbones["hermes"].command == ["hermes"]
    assert cfg.backbones["hermes"].options["args_template"] == ["--prompt", "{prompt}"]
    assert cfg.env["FOO_TEST_VAR"] == "bar"
    # paths still relative to root
    assert cfg.resolve(cfg.bots_dir) == root / "bots"


def test_load_config_home_toml_lower_precedence(tmp_path: Path, monkeypatch):
    home = tmp_path / "home"
    root = tmp_path / "proj"
    home.mkdir()
    root.mkdir()
    monkeypatch.setenv("AISHA_HOME", str(home))
    (home / "aisha.toml").write_text(
        "[core]\ndefault_provider = \"hermes\"\ndefault_model = \"hermes-4-405b\"\n",
        encoding="utf-8",
    )
    (root / "aisha.toml").write_text(
        "[core]\ndefault_provider = \"groq\"\n", encoding="utf-8",
    )
    cfg = load_config(root)
    # project overrides home; home supplies the model not set in project
    assert cfg.default_provider == "groq"
    assert cfg.default_model == "hermes-4-405b"


def test_find_project_root_walks_up(tmp_path: Path):
    root = tmp_path / "proj"
    sub = root / "a" / "b"
    sub.mkdir(parents=True)
    (root / "aisha.toml").write_text("[core]\n", encoding="utf-8")
    found = find_project_root(sub)
    assert found == root


def test_ensure_dirs_creates_layout(cfg):
    cfg.ensure_dirs()
    assert cfg.data_dir.is_dir()
    assert cfg.resolve(cfg.bots_dir).is_dir()
    assert cfg.resolve(cfg.skills_dir).is_dir()
    assert cfg.resolve(cfg.memory_shared_dir).is_dir()


def test_load_dotenv_parses_quotes_and_comments(tmp_path: Path):
    from aisha.config import load_dotenv
    f = tmp_path / ".env"
    f.write_text(
        "# comment\n"
        "FOO=bar\n"
        'BAZ="quoted val"\n'
        "SP='single'\n"
        "EMPTY=\n"
        "this line has no equals\n",
        encoding="utf-8",
    )
    vals = load_dotenv(f)
    assert vals == {"FOO": "bar", "BAZ": "quoted val",
                    "SP": "single", "EMPTY": ""}


def test_load_dotenv_missing_file(tmp_path: Path):
    from aisha.config import load_dotenv
    assert load_dotenv(tmp_path / "nope.env") == {}


def test_load_config_reads_project_dotenv(tmp_path: Path, monkeypatch):
    import os
    monkeypatch.setenv("AISHA_HOME", str(tmp_path / "home"))
    monkeypatch.delenv("AISHA_TEST_DOTKEY", raising=False)
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".env").write_text("AISHA_TEST_DOTKEY=secret123\n",
                               encoding="utf-8")
    try:
        load_config(root)
        assert os.environ.get("AISHA_TEST_DOTKEY") == "secret123"
    finally:
        os.environ.pop("AISHA_TEST_DOTKEY", None)


def test_dotenv_does_not_override_real_env(tmp_path: Path, monkeypatch):
    import os
    monkeypatch.setenv("AISHA_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("AISHA_TEST_DOTKEY", "from-real-env")
    root = tmp_path / "proj"
    root.mkdir()
    (root / ".env").write_text("AISHA_TEST_DOTKEY=from-file\n",
                               encoding="utf-8")
    load_config(root)
    assert os.environ["AISHA_TEST_DOTKEY"] == "from-real-env"
