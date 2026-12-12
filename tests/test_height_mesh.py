"""运行时不连接串口，不依赖个人字库。"""
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import kenjoy_server as server
from gcode import GCodeConfig, compensation_range, safe_lift_z, strokes_to_gcode
from layout import Stroke


def mesh():
    return [[0., 0., 0.] for _ in range(5)]


def test_bilinear_interpolation_and_clamped_edges():
    grid = mesh()
    grid[3][1] = 0.4
    cfg = GCodeConfig(machine_w=100, machine_h=100, tilt_y=0.2, z_mesh=grid)
    assert cfg.correction(50, 75) == pytest.approx(.55)
    assert cfg.correction(25, 62.5) == pytest.approx(.225)
    assert cfg.correction(-10, 125) == pytest.approx(.2)
    assert cfg.correction(50, 50) == pytest.approx(.1)


def test_interior_low_point_determines_lift():
    grid = mesh()
    grid[2][1] = -1.5
    cfg = GCodeConfig(tilt_x=.4, z_mesh=grid, z_on=5.75, z_off=4.75)
    assert safe_lift_z(cfg) == pytest.approx(3.45)
    assert "G1 F3500 Z3.45" in strokes_to_gcode([], cfg)


@pytest.mark.parametrize("bad", [[[0]*3]*4, [[None]*3]*5, [[float("nan")]*3]*5, [[1.1]*3]*5])
def test_bad_mesh_and_combined_overflow_rejected(bad):
    with pytest.raises(ValueError):
        GCodeConfig(z_mesh=bad, tilt_x=1)
    assert server._valid_template(dict(paper_w=190, paper_h=263, tilt_x=1, z_mesh=bad))


def test_accept_exact_limit_and_reject_invalid_travel():
    assert compensation_range(2, 0, None) == (0, 2)
    with pytest.raises(ValueError):
        GCodeConfig(z_on=5, z_off=5)
    with pytest.raises(ValueError):
        GCodeConfig(z_on=14.9, dot_x=20, dot_y=10)
    with pytest.raises(ValueError):
        GCodeConfig(tilt_y=-2, z_off=-.5)


def test_cross_grid_ridge_continuously_with_offset_and_flip():
    grid = mesh()
    grid[2] = [.7] * 3
    cfg = GCodeConfig(machine_w=100, machine_h=100, origin=(4, 7), flip_y=True, z_mesh=grid)
    lines = strokes_to_gcode([Stroke([(10, 45), (10, 55)])], cfg)
    assert [line for line in lines if line.startswith("G1 X")] == [
        "G1 X14.00 Y57.00 Z5.70", "G1 X14.00 Y52.00 Z5.56"]


def test_diagonal_curvature_splits_without_lifting():
    grid = mesh()
    grid[1][1] = 2
    cfg = GCodeConfig(machine_w=20, machine_h=40, z_mesh=grid)
    lines = strokes_to_gcode([Stroke([(0, 0), (10, 10)])], cfg)
    moves = [line for line in lines if line.startswith("G1 X")]
    assert "G1 X5.00 Y5.00 Z5.50" in moves
    assert moves[-1] == "G1 X10.00 Y10.00 Z7.00"
    assert len(moves) == lines.index(moves[-1]) - lines.index(moves[0]) + 1


def test_legacy_template_has_no_mesh_and_flat_moves_keep_format():
    assert "G1 X8.00 Y9.00" in strokes_to_gcode([Stroke([(4, 5), (8, 9)])])
    assert safe_lift_z(GCodeConfig(tilt_x=-.4, tilt_y=-.3)) == pytest.approx(-.7)


@pytest.fixture
def scratch():
    with TemporaryDirectory() as tmp:
        yield Path(tmp)


def test_preview_cannot_overwrite_running_job(scratch, monkeypatch):
    monkeypatch.setattr(server, "OUTBOX", scratch)
    monkeypatch.setattr(server, "_job", {"proc": None})
    monkeypatch.setattr(server, "_preview_proc", None)
    with patch.object(server.subprocess, "Popen") as spawn:
        spawn.return_value.poll.return_value = None
        assert server._spawn([], template={"z_on": 5})
        assert not server._spawn([], script=server.CALIBRATE, template={"z_on": 9})
        assert server._spawn(["--dry-run"], preview=True, template={"z_on": 6})
        assert not server._spawn(["--dry-run"], preview=True, template={"z_on": 7})
        assert spawn.call_count == 2
    for name, z in (("live", 5), ("preview", 6)):
        assert json.loads((scratch / f"template-{name}.json").read_text())["z_on"] == z


def test_queue_corruption_is_not_an_empty_queue(scratch, monkeypatch):
    path = scratch / "queue.json"
    monkeypatch.setattr(server, "QUEUE_FILE", path)
    assert server._queue_load() == []
    path.write_text("[{}]")
    with pytest.raises(ValueError):
        server._queue_load()
    assert path.read_text() == "[{}]"
