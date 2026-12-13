"""eco.robots.tool_calibration: recovers a known tool error from spot data."""

from types import SimpleNamespace as NS

import numpy as np
import pytest

from eco.robots import tool_calibration as tcal

TRUTH = dict(h=7.0, axis_pixel=(520.0, 260.0), angle_deg=90.0, mirrored=True,
             beam_offset=(0.3, -0.2))


def test_find_spot_is_subpixel_and_ignores_gaps():
    det = tcal.SimulatedDetector(**TRUTH)
    img = det.image(r=250.0, gamma=0.7, delta=-0.4)
    img[:, 515:517] = np.nan                       # a module gap through it
    s = tcal.find_spot(img)
    col, row = det.spot(r=250.0, gamma=0.7, delta=-0.4)
    assert abs(s["col"] - col) < 0.6 and abs(s["row"] - row) < 0.15


class FakeRobot:
    def __init__(self, det, tool):
        self.pose = {"t_det": 250.0, "gamma": 0.0, "delta": 0.0,
                     "rx_det": 0.0, "ry_det": 0.0, "rz_det": 0.0}
        self.det = det
        self.spherical = NS(**{k: NS(get_current_value=lambda k=k: self.pose[k])
                               for k in self.pose})
        self.config = NS(tool_coordinates=lambda: list(tool))
        self.moves = []

    def move(self, **kw):
        self.moves.append(kw)
        self.pose.update(kw)


class FakeLive:
    def __init__(self, robot):
        self.robot = robot

    def image(self, n):
        p = self.robot.pose
        return self.robot.det.image(r=p["t_det"], gamma=p["gamma"], delta=p["delta"],
                                    rx_det=p["rx_det"], ry_det=p["ry_det"],
                                    rz_det=p["rz_det"])


@pytest.mark.parametrize("tilt_axis", ["rx_det", "ry_det"])
def test_guided_procedure_recovers_the_truth(tilt_axis, capsys):
    tool = [0.0, -266.0, -164.0, -90.0, 0.0, 180.0]
    det = tcal.SimulatedDetector(**TRUTH)
    rob = FakeRobot(det, tool)
    tc = tcal.ToolCalibration(rob, FakeLive(rob))
    s0 = tc.measure_zero()
    axes = tc.gamma_delta_steps(step=1.0)
    assert axes["mirrored"] is True
    assert abs(((axes["angle_deg"] - 90.0) + 180) % 360 - 180) < 0.5
    assert axes["D"] == pytest.approx(250.0 + 7.0, abs=0.5)
    rot = tc.rz_scan([-30, -15, 0, 15, 30], gamma=1.5)
    assert np.allclose(rot["center"], TRUTH["axis_pixel"], atol=0.3)
    tilt = tc.tilt_scan(tilt_axis, [-8, -4, 0, 4, 8])
    assert tilt["h"] == pytest.approx(7.0, abs=0.2)
    out = tc.result(reference=(500.0, 250.0))
    shift = out["shift_tool_axes_mm"]
    # (500,250) is (-20,-10) px from the axis: through M^-1 into tool mm
    expected = np.linalg.inv(det.M) @ np.array([-20.0, -10.0])
    assert np.allclose(shift[:2], expected, atol=0.05)
    assert shift[2] == pytest.approx(7.0, abs=0.2)
    # the beam 0.36 mm off the frame axis shows as S0 - C
    assert "0.36 mm from the tool axis" in capsys.readouterr().out
    assert rob.pose == {"t_det": 250.0, "gamma": 0.0, "delta": 0.0,
                        "rx_det": 0.0, "ry_det": 0.0, "rz_det": 0.0}


def test_corrected_tool_moves_the_point_along_the_tool_axes():
    tool = [0.0, -266.0, -164.0, -90.0, 0.0, 180.0]
    M = np.eye(2) / tcal.PIXEL_MM
    new, shift = tcal.corrected_tool(tool, (100, 100), (100, 100), M, h=10.0)
    T = tcal.trsf_to_matrix(tool)
    expected = T[:3, 3] + T[:3, 2] * 10.0          # along the tool's own z
    assert np.allclose(new[:3], expected, atol=1e-3)
    assert np.allclose(new[3:], tool[3:], atol=1e-6)


def test_tilt_fit_needs_only_small_angles():
    det = tcal.SimulatedDetector(h=3.0, axis_pixel=(300, 200), beam_offset=(0.5, 0.4))
    angles = [-3, 0, 3]
    pts = [det.spot(r=250.0, rx_det=a) for a in angles]
    fit = tcal.fit_tilt("rx_det", angles, pts, (300, 200), det.M)
    assert fit["h"] == pytest.approx(3.0, abs=0.01)
