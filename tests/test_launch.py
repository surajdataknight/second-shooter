import os
import sys
import time

import pytest

from second_shooter import __main__ as launcher
from second_shooter.project import DB_NAME


def fake_app(root, electron=True, built=True):
    app = root / "app"
    (app / "src" / "main").mkdir(parents=True)
    (app / "src" / "main" / "index.ts").write_text("")
    if electron:
        dist = app / "node_modules" / "electron" / "dist"
        dist.mkdir(parents=True)
        (dist / "electron.exe").write_text("")
        (app / "node_modules" / "electron" / "path.txt").write_text("electron.exe")
    if built:
        time.sleep(0.02)
        (app / "build" / "src" / "main").mkdir(parents=True)
        (app / "build" / "src" / "main" / "index.js").write_text("")
    return app


def test_window_command(tmp_path):
    app = fake_app(tmp_path)
    cmd = launcher.window_command(tmp_path / "proj", app)
    assert cmd == [
        str(app / "node_modules" / "electron" / "dist" / "electron.exe"), str(app),
        f"--python={sys.executable}", f"--project={(tmp_path / 'proj').resolve()}",
    ]
    assert launcher.window_command(None, app)[-1] == f"--python={sys.executable}"


def test_says_how_to_install_or_build(tmp_path):
    with pytest.raises(launcher.WindowMissing, match="npm ci"):
        launcher.electron_path(fake_app(tmp_path / "a", electron=False))
    with pytest.raises(launcher.WindowMissing, match="npm ci"):
        launcher.check_build(fake_app(tmp_path / "b", built=False))
    app = fake_app(tmp_path / "c")
    time.sleep(0.02)
    (app / "src" / "main" / "index.ts").write_text("// changed")
    with pytest.raises(launcher.WindowMissing, match="npm run build"):
        launcher.check_build(app)


def test_demo_makes_a_shoot_and_starts_the_window(tmp_path, monkeypatch):
    monkeypatch.setattr(launcher, "APP", fake_app(tmp_path))
    monkeypatch.setenv("ELECTRON_RUN_AS_NODE", "1")
    calls = []
    monkeypatch.setattr(launcher.subprocess, "call", lambda cmd, env: calls.append((cmd, env)) or 0)
    assert launcher.main(["--demo", str(tmp_path / "demo")]) == 0
    assert (tmp_path / "demo" / "project" / DB_NAME).exists()
    (cmd, env), = calls
    assert cmd[-1] == f"--project={(tmp_path / 'demo' / 'project').resolve()}"
    assert "ELECTRON_RUN_AS_NODE" not in env and env.get("PATH") == os.environ.get("PATH")


def test_missing_window_stops_before_making_anything(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(launcher, "APP", fake_app(tmp_path, electron=False))
    assert launcher.main(["--demo", str(tmp_path / "demo")]) == 1
    assert "npm ci" in capsys.readouterr().err
    assert not (tmp_path / "demo").exists()
