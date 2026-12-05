"""the look check: the model files, the vectors an import stores, grouping by them, and the engine's choice."""

import hashlib
import io
import urllib.error

import numpy as np
import pytest

from second_shooter import __main__ as app_main
from second_shooter import evaluate, grouping, importer, looks
from second_shooter.engine import LOOKING_FIRST, NO_MODEL, Engine
from second_shooter.grouping import LOOK_METHOD, Frame, Settings, group_frames, uncertain

from .test_engine import engine, error, ok, pump, sent  # noqa: F401 (engine and sent are fixtures)


def unit(*xs):
    v = np.array(xs, dtype=np.float32)
    return v / np.linalg.norm(v)


def frame(pid, t, look, camera=1):
    return Frame(pid, camera, t, None, 0, pid, look)


def groups_of(members):
    out = {}
    for m in members:
        out.setdefault(m.group_no, []).append(m.photo_id)
    return list(out.values())


# grouping by the model's vectors


def test_look_checks_previous_and_first_frame():
    # each step turns 40 degrees: 0.77 to the previous frame; c is 80 degrees (0.17) from a, the group's first
    a, b, c = unit(1, 0), unit(np.cos(0.7), np.sin(0.7)), unit(np.cos(1.4), np.sin(1.4))
    frames = [frame("a", 0, a), frame("b", 0.5, b), frame("c", 1.0, c)]
    ms = group_frames(frames, LOOK_METHOD)
    assert groups_of(ms) == [["a", "b"], ["c"]]
    assert ms[2].reason == "look_first"
    assert (ms[2].look_prev, ms[2].look_first) == (0.765, 0.170)
    assert groups_of(group_frames(frames, "time")) == [["a", "b", "c"]]
    away = [frame("a", 0, a), frame("b", 0.5, unit(0, 1))]
    assert group_frames(away, LOOK_METHOD)[1].reason == "look_prev"


def test_frames_without_a_vector_join_on_time():
    frames = [frame("a", 0, unit(1, 0)), frame("b", 0.5, None), frame("c", 1.0, unit(0, 1))]
    ms = group_frames(frames, LOOK_METHOD)
    assert ms[1].reason == "joined" and ms[1].look_prev is None
    assert ms[2].reason == "look_first"  # c still has a and its own vector to compare
    assert group_frames(frames, LOOK_METHOD, Settings(min_look=-1.0))[2].reason == "joined"


def test_similarity_near_the_limit_is_a_close_call():
    s = Settings()
    near = unit(np.cos(1.03), np.sin(1.03))  # 0.515 to a
    frames = [frame("a", 0, unit(1, 0)), frame("b", 0.5, near), frame("c", 20.0, unit(1, 0))]
    ms = group_frames(frames, LOOK_METHOD, s)
    assert [m.reason for m in ms] == ["start", "joined", "gap"]
    calls = uncertain(ms, LOOK_METHOD, s)
    assert calls == [("a", "b", "look similarity 0.52/0.52 is near 0.5")]


# the model files


def serve(monkeypatch, files: dict[str, bytes], fail: set[str] = frozenset()):
    """the download as the model's site would answer it; returns the names asked for."""
    asked = []

    def urlopen(url, timeout=None):
        name = url.rsplit("/", 1)[1]
        assert url == looks.URL.format(repo=looks.REPO, revision=looks.REVISION, name=name)
        asked.append(name)
        if name in fail:
            raise urllib.error.URLError("no network")
        return io.BytesIO(files[name])

    monkeypatch.setattr(looks.urllib.request, "urlopen", urlopen)
    return asked


@pytest.fixture
def small_files(monkeypatch, tmp_path):
    """two small files in place of the model's, with their real sizes and checksums."""
    files = {"config.json": b'{"a": 1}', "model.safetensors": bytes(range(256)) * 9000}
    monkeypatch.setattr(looks, "FILES", {n: (len(b), hashlib.sha256(b).hexdigest()) for n, b in files.items()})
    monkeypatch.setenv(looks.MODELS_ENV, str(tmp_path / "models"))
    return files


def test_fetch_checks_each_file_and_keeps_it(monkeypatch, small_files):
    asked = serve(monkeypatch, small_files)
    said = []
    assert not looks.model_ready()
    folder = looks.fetch(said.append)
    assert folder == looks.model_dir() and looks.model_ready()
    assert {p.name: p.read_bytes() for p in folder.iterdir()} == small_files
    assert asked == ["config.json", "model.safetensors"]
    assert said[-1] == "model.safetensors: saved"
    said.clear()
    looks.fetch(said.append)  # a second run downloads nothing
    assert asked == ["config.json", "model.safetensors"]
    assert said == ["config.json: already here", "model.safetensors: already here"]


def test_a_wrong_or_failed_download_keeps_nothing(monkeypatch, small_files):
    bad = dict(small_files, **{"model.safetensors": b"x" * len(small_files["model.safetensors"])})
    serve(monkeypatch, bad)
    with pytest.raises(looks.FetchError, match="did not match its checksum"):
        looks.fetch(lambda s: None)
    assert sorted(p.name for p in looks.model_dir().iterdir()) == ["config.json"]
    assert not looks.model_ready()
    serve(monkeypatch, small_files, fail={"model.safetensors"})
    with pytest.raises(looks.FetchError, match="could not download model.safetensors"):
        looks.fetch(lambda s: None)
    assert sorted(p.name for p in looks.model_dir().iterdir()) == ["config.json"]


def test_get_model_command(monkeypatch, small_files, capsys):
    serve(monkeypatch, small_files)
    monkeypatch.setattr(app_main, "electron_path", lambda: pytest.fail("the window is not needed"))
    assert app_main.main(["--get-model"]) == 0
    assert "done: new projects group by time and look (DINOv2)" in capsys.readouterr().out
    monkeypatch.setattr(looks, "fetch", lambda: (_ for _ in ()).throw(looks.FetchError("no network")))
    assert app_main.main(["--get-model"]) == 1
    assert "stopped: no network" in capsys.readouterr().err


# the import


def test_import_stores_a_vector_per_photo_once(project, shoot, fake_model):
    s = importer.run_import(project)
    conn = project.conn
    present = conn.execute("SELECT COUNT(DISTINCT photo_id) FROM files WHERE status = 'ok'").fetchone()[0]
    assert s.looked == present and grouping.missing_looks(conn) == 0
    rows = conn.execute("SELECT version, length(vector) FROM look_vectors").fetchall()
    assert {tuple(r) for r in rows} == {(looks.VERSION, 64 * 4)}
    calls = fake_model.calls
    again = importer.run_import(project)
    assert again.looked == 0 and fake_model.calls == calls


def test_import_without_the_model_stores_none(project):
    s = importer.run_import(project)
    assert s.status == "done" and s.looked == 0
    assert project.conn.execute("SELECT COUNT(*) FROM look_vectors").fetchone()[0] == 0


def test_an_import_stopped_while_comparing_looks(project, fake_model):
    stop = importer.threading.Event()
    seen = []

    def on_event(kind, data):
        if data.get("stage") == "looks":
            seen.append(data["done"])
            stop.set()

    s = importer.run_import(project, cancel=stop, on_event=on_event)
    assert s.status == "cancelled" and s.looked == 0 and seen == [0]
    assert project.conn.execute("SELECT status FROM import_runs").fetchone()[0] == "cancelled"
    assert importer.run_import(project).looked > 0  # the next run makes them


# the engine


def test_a_new_project_groups_by_look_when_the_model_is_installed(sent, project, fake_model):
    engine = Engine(sent.append)
    try:
        assert engine.method == LOOK_METHOD
        folder = project.folder
        project.close()
        ok(engine.call("open", {"folder": str(folder)}))
        pump(engine)
        stages = [m.get("stage") for m in sent if m.get("kind") == "progress"]
        assert "looks" in stages and stages.index("looks") > stages.index("files")
        sheet = sent[-1]["sheet"]
        assert sheet["method"] == LOOK_METHOD and sheet["look_model"] is True
        looked = [m for m in sheet["members"].values() if m["look_prev"] is not None]
        assert looked and all(isinstance(m["look_first"], float) for m in looked)
        run = engine.project.conn.execute("SELECT method, hash_version FROM grouping_runs WHERE active = 1").fetchone()
        assert tuple(run) == (LOOK_METHOD, looks.VERSION)
    finally:
        engine.shutdown()


def test_without_the_model_a_new_project_groups_by_time(engine, sent, project):
    assert engine.method == "time"
    err = error(engine.call("regroup", {"method": LOOK_METHOD}))
    assert err == {"kind": "info", "message": NO_MODEL, "method": "time"}
    assert engine.method == "time" and looks.GET_MODEL in NO_MODEL
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    pump(engine)
    assert sent[-1]["sheet"]["method"] == "time" and sent[-1]["sheet"]["look_model"] is False


def test_a_project_grouped_by_look_falls_back_to_time_without_the_model(engine, project, monkeypatch):
    importer.run_import(project)
    with monkeypatch.context() as m:
        m.setattr(looks, "model_ready", lambda: True)
        grouping.run_grouping(project.conn, LOOK_METHOD)
    folder = project.folder
    project.close()
    opened = ok(engine.call("open", {"folder": str(folder)}))
    assert opened["sheet"]["method"] == "time"
    pump(engine)


def test_photos_without_vectors_are_compared_before_grouping(engine, sent, project, fake_model):
    folder = project.folder
    project.close()
    ok(engine.call("open", {"folder": str(folder)}))
    pump(engine)
    conn = engine.project.conn
    with conn:
        conn.execute("DELETE FROM look_vectors")  # as if the model came after the import
    runs = conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0]
    assert error(engine.call("regroup", {"method": LOOK_METHOD})) == {"kind": "busy", "message": LOOKING_FIRST}
    assert engine.importing
    pump(engine)
    assert grouping.missing_looks(conn) == 0
    assert conn.execute("SELECT COUNT(*) FROM grouping_runs").fetchone()[0] == runs + 1
    assert conn.execute("SELECT method FROM grouping_runs WHERE active = 1").fetchone()[0] == LOOK_METHOD


# the real model, where --get-model put it


def test_the_installed_model_groups_the_drawn_shoot_like_time_alone(installed_model, tmp_path):
    """on drawn scenes the model scores retakes as alike (0.91-0.99), so it merges and splits what time alone
    does; this checks the whole path: files, vectors, grouping."""
    project, truth, _ = evaluate.prepare(tmp_path)
    try:
        vectors = [looks.from_blob(b) for (b,) in project.conn.execute("SELECT vector FROM look_vectors")]
        assert len(vectors) == len(truth)
        assert all(v.shape == (looks.DIM,) and abs(float(np.linalg.norm(v)) - 1) < 1e-3 for v in vectors)
        assert grouping.missing_looks(project.conn) == 0
        by_look = evaluate.predict(project, LOOK_METHOD, Settings())
        by_time = evaluate.predict(project, "time", Settings())
        assert sorted(map(sorted, groups(by_look))) == sorted(map(sorted, groups(by_time)))
    finally:
        project.close()


def groups(predicted: dict[str, int]) -> list[list[str]]:
    out = {}
    for pid, g in predicted.items():
        out.setdefault(g, []).append(pid)
    return list(out.values())


def test_the_installed_model_runs_with_the_network_blocked(installed_model, monkeypatch):
    import socket

    from PIL import Image

    def refuse(*args, **kwargs):
        raise OSError("the network is blocked in this test")

    monkeypatch.setattr(socket.socket, "connect", refuse)
    monkeypatch.setattr(socket, "create_connection", refuse)
    monkeypatch.setattr(socket, "getaddrinfo", refuse)
    model = looks.Embedder(installed_model)
    a = Image.new("RGB", (320, 213), (120, 90, 60))
    v = model.vectors([a, a.transpose(Image.Transpose.FLIP_LEFT_RIGHT)])
    assert v.shape == (2, looks.DIM) and v.dtype == np.float32
    assert looks.similarity(v[0], v[1]) > 0.9
