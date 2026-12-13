"""Driver-level tests for eco.robots (no hardware, no server).

Everything runs against eco.robots.simulation.SimulatedController, which
answers the real VAL3 line protocol. The framing assertions in
TestVal3Protocol are transcribed from captured traffic with the live Bernina
controller, so they pin the wire format rather than
just the port's self-consistency.
"""

import math
import threading
import time

import numpy as np
import pytest

from eco.robots import (
    DET_AXES,
    SPHERICAL_AXES,
    BerninaRobot,
    MemoryValue,
    RemoteMotionRefused,
    RobotError,
    SimulatedController,
    Val3Error,
    Val3Link,
    Val3ProtocolError,
    cart2sph,
    connect_bernina_robot,
    sph2cart,
)
from eco.robots.protocol import BaseTransport, CancellationToken


@pytest.fixture
def robot():
    r = connect_bernina_robot(simulated=True)
    r.setup()
    r.update()
    return r


@pytest.fixture
def robot_on_sphere(robot):
    """A robot whose tool sits on the detector sphere (r=3000, gamma=90,
    delta=30), so spherical moves take the radial-leg-plus-arc path instead of
    falling back to a single cartesian move."""
    from eco.robots.bernina import CARTESIAN_AXES
    pose = sph2cart(r=3000, gamma=90, delta=30, return_dict=True)
    robot.link.transport.cartesian = [pose[k] for k in CARTESIAN_AXES]
    robot.update()
    return robot


# --------------------------------------------------------------- protocol

class ScriptedTransport(BaseTransport):
    """Replays canned replies so exact framing can be asserted."""

    simulated = True

    def __init__(self, replies):
        self.replies = list(replies)
        self.sent = []
        self._connected = True

    def connect(self):
        self._connected = True

    def close(self):
        self._connected = False

    @property
    def connected(self):
        return self._connected

    def request(self, line, timeout):
        self.sent.append(line)
        return self.replies.pop(0)


class TestVal3Protocol:
    def test_request_framing_matches_the_controller(self):
        # Captured live: TX '000 get_status_fast None\n'
        transport = ScriptedTransport(["000 1|2|3|"])
        link = Val3Link(transport)
        assert link.execute("get_status_fast", "None") == ["1", "2", "3", ""]
        assert transport.sent == ["000 get_status_fast None\n"]

    def test_arguments_join_with_space_then_pipes(self):
        transport = ScriptedTransport(["000 ok"])
        link = Val3Link(transport)
        link.execute("get_movel_interpolation", 0.5, "joint", 0, 1)
        assert transport.sent == ["000 get_movel_interpolation 0.5|joint|0|1\n"]

    def test_message_ids_increment_and_wrap_at_1000(self):
        transport = ScriptedTransport(["%03d x" % (i % 1000) for i in range(1002)])
        link = Val3Link(transport)
        for _ in range(1002):
            link.call("noop")
        assert transport.sent[0].startswith("000 ")
        assert transport.sent[999].startswith("999 ")
        assert transport.sent[1000].startswith("000 ")   # wrapped

    def test_star_separator_raises_the_controller_error(self):
        link = Val3Link(ScriptedTransport(["000*bad symbol"]))
        with pytest.raises(Val3Error, match="bad symbol"):
            link.call("eval nonsense")

    def test_id_mismatch_is_reported_not_a_NameError(self):
        # The original referenced an undefined `start` here, so every desync
        # surfaced as NameError instead of a diagnosable protocol error.
        link = Val3Link(ScriptedTransport(["099 stale"]), retries=0)
        with pytest.raises(Val3ProtocolError, match="does not match request id"):
            link.call("get_var x")

    def test_short_reply_is_rejected(self):
        link = Val3Link(ScriptedTransport(["00"]), retries=0)
        with pytest.raises(Val3ProtocolError, match="too short"):
            link.call("get_var x")

    def test_oversized_frame_is_refused_before_sending(self):
        transport = ScriptedTransport([])
        link = Val3Link(transport)
        with pytest.raises(Val3ProtocolError, match="frame limit"):
            link.call("eval " + "x" * 200)
        assert transport.sent == []

    def test_too_many_parameters_refused(self):
        link = Val3Link(ScriptedTransport([]))
        with pytest.raises(Val3ProtocolError, match="exceeds the limit"):
            link.execute("cmd", *range(21))

    def test_padded_fields_are_stripped(self):
        # The controller pads to fixed width: '105   ', '-0.46  '
        link = Val3Link(ScriptedTransport(["000 20.8   |26.8   |-8.8   |"
                                           "-0.46  |0.46  |0     |"]))
        assert link.get_trsf("f_4mRad.trsf") == [20.8, 26.8, -8.8, -0.46, 0.46, 0.0]

    def test_empty_eval_reply_is_success(self):
        link = Val3Link(ScriptedTransport(["000 "]))
        link.evaluate("tcp_b=isPowered()")     # must not raise


class TestCancellation:
    def test_sleep_is_interruptible(self):
        import threading, time
        token = CancellationToken()
        threading.Timer(0.1, token.cancel).start()
        start = time.time()
        with pytest.raises(Exception):
            token.sleep(10)
        assert time.time() - start < 2.0

    def test_call_refuses_once_cancelled(self):
        link = Val3Link(ScriptedTransport(["000 x"]))
        link.cancellation.cancel()
        with pytest.raises(Exception):
            link.call("noop")


# ------------------------------------------------------------- kinematics

class TestKinematics:
    @pytest.mark.parametrize("gamma", [-170, -95, -90, -45, 0, 45, 90, 95, 170])
    @pytest.mark.parametrize("delta", [-89, -45, 0, 45, 89])
    def test_round_trip_preserves_position(self, gamma, delta):
        cart = sph2cart(r=1500.0, gamma=float(gamma), delta=float(delta))
        back = cart2sph(**cart)
        assert back["r"] == pytest.approx(1500.0, abs=1e-9)
        forward = sph2cart(**back)
        for axis in ("x", "y", "z"):
            assert forward[axis] == pytest.approx(cart[axis], abs=1e-6)

    def test_axis_conventions(self):
        # gamma is the horizontal angle in the x/z plane, delta the vertical.
        assert sph2cart(r=1000, gamma=0, delta=0)["z"] == pytest.approx(1000)
        assert sph2cart(r=1000, gamma=90, delta=0)["x"] == pytest.approx(1000)
        assert sph2cart(r=1000, gamma=0, delta=90)["y"] == pytest.approx(1000)

    def test_pole_does_not_raise(self):
        # The original hit `math domain error` / ZeroDivisionError here.
        for gamma in range(-180, 181, 15):
            for delta in (-90.0, -89.99, 89.99, 90.0):
                sph2cart(r=1000.0, gamma=float(gamma), delta=delta)

    def test_delta_pole_snaps_rz_to_gamma(self):
        assert sph2cart(r=1000, gamma=33.0, delta=90.0)["rz"] == pytest.approx(33.0)

    def test_gamma_undefined_on_the_y_axis_needs_a_fallback(self):
        with pytest.raises(ValueError, match="ry_fallback"):
            cart2sph(x=0.0, y=100.0, z=0.0)
        assert cart2sph(x=0.0, y=100.0, z=0.0,
                        ry_fallback=42.0)["gamma"] == pytest.approx(42.0)

    def test_rz_stays_within_a_half_turn(self):
        for gamma in range(-180, 181, 5):
            rz = sph2cart(r=1000.0, gamma=float(gamma), delta=30.0)["rz"]
            assert -180.0 <= rz <= 180.0


# ------------------------------------------------------------------ driver

class TestDriver:
    def test_status_poll_decodes_every_axis(self, robot):
        assert set(robot.joint_pos) == {"j1", "j2", "j3", "j4", "j5", "j6"}
        assert set(robot.cartesian_pos) == {"x", "y", "z", "rx", "ry", "rz"}
        assert set(robot.spherical_pos) == {"r", "gamma", "delta", "rx_det",
                                            "ry_det", "rz_det"}
        assert set(robot.linear_axis_pos) == {"z_lin", "z_lin_fix"}

    def test_working_mode_decoding(self, robot):
        robot._update_working_mode(1, 6)
        assert (robot.working_mode, robot.status) == ("manual", "hold")
        robot._update_working_mode(4, 0)
        assert (robot.working_mode, robot.status) == ("remote", "programmed")
        robot._update_working_mode(99, 0)
        assert robot.working_mode == "invalid"

    def test_state_machine(self, robot):
        robot.settled, robot.empty, robot.current_task = True, True, None
        robot._update_state()
        assert str(robot.state) == "Ready"
        robot.settled = False
        robot._update_state()
        assert str(robot.state) == "Busy"
        robot.settled, robot.empty = True, False
        robot._update_state()
        assert str(robot.state) == "Paused"

    def test_manual_jog_discards_queued_motions(self, robot):
        seen = []
        robot.add_listener(lambda k, v: seen.append(k))
        robot.on_change_status("joint", "hold")
        assert "reset_motion" in seen

    def test_a_brief_jog_between_status_polls_is_caught(self, robot):
        # The controller's jogGuard resets on its own; the server learns of it
        # from the next *fast* poll, even if the operator has already left the
        # jog mode again before any status poll could see it.
        sim = robot.link.transport
        seen = []
        robot.add_listener(lambda k, v: seen.append(v) if k == "reset_motion"
                           else None)
        robot.move_joint(j1=robot.joint_pos["j1"] + 5)
        sim.log.clear()
        sim.status_code = 2          # joint jog ...
        sim.status_code = 6          # ... and out again
        robot.update_fast()
        assert sim.empty, "the stored motion must be gone"
        assert seen == ["Pendant switched to joint jog mode: the controller "
                        "discarded all stored motions."]
        assert not any(a[0].startswith("resetMotion") for c, a in sim.log
                       if c == "eval")   # the controller did it, not the server

    def test_every_entry_into_a_jog_mode_resets(self, robot):
        sim = robot.link.transport
        for status in (3, 6, 4, 5, 2):   # frame, none, tool, point, joint
            robot.move_joint(j1=robot.joint_pos["j1"] + 1)
            sim.status_code = status
            assert sim.empty == (status != 6)
            robot.update_fast()

    def test_the_server_fallback_stands_down_after_a_controller_reset(self,
                                                                     robot):
        sim = robot.link.transport
        seen = []
        robot.add_listener(lambda k, v: seen.append(v) if k == "reset_motion"
                           else None)
        sim.status_code = 3
        sim.log.clear()
        robot.update_env()           # event and mode change in one reply
        assert len(seen) == 1
        assert not any(a[0].startswith("resetMotion") for c, a in sim.log
                       if c == "eval")

    def test_setup_enables_all_motor_groups(self, robot):
        assert sorted(robot.motors) == sorted(
            ["x", "y", "z", "rx", "ry", "rz", "r", "gamma", "delta",
             "rx_det", "ry_det", "rz_det", "j1", "j2", "j3", "j4", "j5", "j6", "z_lin", "z_lin_fix"])

    def test_disabling_a_group_clears_its_destination(self, robot):
        robot.set_motors_enabled(False, ["cartesian"])
        assert robot.motor_groups["cartesian"] == {}
        # The original assigned [] here while treating it as a dict elsewhere.
        assert robot.cartesian_destination is None

    def test_is_in_points_handles_unknown_distances(self, robot):
        robot.get_distance_to_pnts = lambda *p: [None, -1.0, 1.0]
        assert robot.is_in_points("a", "b", "c", tolerance=5) == [None, None, True]

    def test_take_returns_the_broadcast_payload(self, robot):
        payload = robot.take()
        assert "pos" in payload and "mode" in payload and "robot_state" in payload


# ------------------------------------------------------------------ motors

class TestLinearAxis:
    # z_lin goes through comTcp's fixed lin_move/lin_stop commands; the old
    # path called programs through $exec and never sent the MoveAbs edge.

    def test_move_uses_the_lin_move_command(self, robot):
        sim = robot.link.transport
        sim.powered = True
        sim.log.clear()
        robot.motors["z_lin"].move(1200)
        assert sim.log == [("lin_move", ["1200.0"])]
        robot.update_fast()
        assert robot.linear_axis_pos["z_lin"] == pytest.approx(1200)

    @pytest.mark.parametrize("value, powered, reason", [
        (1200, False, "not powered"),
        (4.0, True, "out of range"),
        (3913, True, "out of range"),
    ])
    def test_the_controller_refuses(self, robot, value, powered, reason):
        robot.link.transport.powered = powered
        with pytest.raises(Val3Error, match=reason):
            robot.motors["z_lin"].move(value)

    def test_stored_arm_motions_are_discarded_first(self, robot):
        sim = robot.link.transport
        sim.powered = True
        robot.move_joint(j1=robot.joint_pos["j1"] + 1)
        assert not sim.empty
        robot.motors["z_lin"].move(1200)
        assert sim.empty

    def test_the_tool_rides_along_in_the_lab_frame(self, robot):
        # The base rides on the rail, the frames below f_linearAxis do not:
        # in f_4mRad (nearly parallel to the rail) the tool moves by ~+delta.
        robot.link.transport.powered = True
        before = dict(robot.cartesian_pos)
        robot.motors["z_lin"].move(robot.linear_axis_pos["z_lin"] + 100)
        robot.update_fast()
        assert robot.cartesian_pos["z"] - before["z"] == pytest.approx(100, abs=0.1)
        assert robot.cartesian_pos["x"] - before["x"] == pytest.approx(0, abs=1)
        # The next single-axis move keeps the other axes where the tool is now,
        # not at the setpoints from before the rail move.
        robot.motors["x"].move(before["x"] + 5)
        assert robot.cartesian_destination["z"] == \
            pytest.approx(robot.cartesian_pos["z"])

    def test_stop_uses_the_lin_stop_command(self, robot):
        sim = robot.link.transport
        sim.log.clear()
        robot.motors["z_lin"].stop()
        assert sim.log == [("lin_stop", [])]


class TestZFix:
    # Z-Fix: the VAL3 task ZFix moves the rail while the arm keeps the tool
    # at its lab pose; started by comTcp zfix_move, reported in tcp_ret.

    @pytest.fixture
    def sim(self, robot):
        sim = robot.link.transport
        sim.powered = True
        sim.zfix_rail_speed = 400.0
        return sim

    def test_move_keeps_the_tool_in_the_lab(self, robot, sim):
        # The frames below f_linearAxis are fixed in the lab: the tool's pose
        # in them stays, only the rail (and the arm's joints) move.
        robot.update()
        before = dict(robot.cartesian_pos)
        z0 = robot.linear_axis_pos["z_lin"]
        sim.log.clear()
        assert robot.zfix_move(z0 + 40) == 1
        assert sim.log[0] == ("zfix_move", [f"{z0 + 40!r}"])
        robot.update()
        assert robot.linear_axis_pos["z_lin"] == pytest.approx(z0 + 40)
        assert robot.linear_axis_pos["z_lin_fix"] == pytest.approx(z0 + 40)
        assert robot.cartesian_pos == pytest.approx(before)
        assert robot.current_task is None
        robot.update_env()
        assert robot.is_ready()

    def test_motor_waits_for_the_task(self, robot, sim):
        z0 = robot.linear_axis_pos["z_lin"]
        robot.motors["z_lin_fix"].moveAsync(z0 - 30)
        assert robot.current_task is None and robot.current_task_ret == 1
        assert robot.linear_axis_pos["z_lin"] == pytest.approx(z0 - 30)

    @pytest.mark.parametrize("value, powered, reason", [
        (1200, False, "not powered"),
        (4.0, True, "out of range"),
    ])
    def test_the_controller_refuses(self, robot, value, powered, reason):
        robot.link.transport.powered = powered
        with pytest.raises(Val3Error, match=reason):
            robot.zfix_move(value)
        assert robot.current_task is None

    def test_stored_motions_are_discarded_first(self, robot, sim):
        # As on the controller: zFixMove resets the queue before it starts.
        robot.move_joint(j1=robot.joint_pos["j1"] + 1)
        assert not sim.empty
        assert robot.zfix_move(robot.linear_axis_pos["z_lin"] + 10) == 1
        assert sim.empty

    def test_arm_motions_are_refused_while_it_runs(self, robot, sim):
        sim.zfix_rail_speed = 5.0
        robot.zfix_move(robot.linear_axis_pos["z_lin"] + 100, sync=False)
        for move in (lambda: robot.motors["x"].move(0),
                     lambda: robot.general_motion(j1=0),
                     lambda: robot.move_spherical(gamma=10),
                     lambda: robot.motors["z_lin"].move(1000)):
            with pytest.raises(RobotError, match="Z-Fix is running"):
                move()
        robot.zfix_stop()

    def test_soft_stop(self, robot, sim):
        sim.zfix_rail_speed = 50.0
        z0 = robot.linear_axis_pos["z_lin"]
        robot.zfix_move(z0 + 100, sync=False)
        time.sleep(0.2)
        robot.motors["z_lin_fix"].stop()
        with pytest.raises(RobotError, match=r"stopped on request.*\(-2\)"):
            robot.wait_zfix(timeout=5)
        robot.update()
        assert z0 < robot.linear_axis_pos["z_lin"] < z0 + 100
        robot.update_env()
        assert robot.is_ready()

    def test_stop_move_aborts_it(self, robot, sim):
        sim.zfix_rail_speed = 50.0
        robot.zfix_move(robot.linear_axis_pos["z_lin"] + 100, sync=False)
        robot.stop()
        with pytest.raises(RobotError, match=r"\(-12\)"):
            robot.wait_zfix(timeout=5)

    def test_stop_task_stops_it_softly_instead_of_killing_it(self, robot, sim):
        sim.zfix_rail_speed = 50.0
        robot.zfix_move(robot.linear_axis_pos["z_lin"] + 100, sync=False)
        sim.log.clear()
        robot.stop_task()
        assert [c for c, a in sim.log] == ["zfix_stop"]

    def test_the_event_ends_it_before_the_environment_poll(self, robot, sim):
        robot.zfix_move(robot.linear_axis_pos["z_lin"] + 4, sync=False)
        time.sleep(0.05)
        robot.update_fast()          # pops zfix_done
        assert robot.current_task is None and robot.current_task_ret == 1

    def test_a_pendant_zfix_is_reported(self, robot, sim):
        seen = []
        robot.add_listener(lambda kind, payload: seen.append((kind, payload)))
        sim.events.append("zfix_stopped -9")
        robot.update_fast()
        assert ("motion", "Z-Fix tool deviation above n_zFixMaxDev (-9)") in seen

    def test_resync_without_anchor_is_refused(self, robot, sim):
        with pytest.raises(RobotError, match=r"\(-10\)"):
            robot.zfix_sync()
        robot.zfix_move(robot.linear_axis_pos["z_lin"] + 4)
        assert robot.zfix_sync() == 1

    def test_power_loss_aborts_it(self, robot, sim):
        sim.zfix_rail_speed = 50.0
        robot.zfix_move(robot.linear_axis_pos["z_lin"] + 100, sync=False)
        sim.powered = False
        with pytest.raises(RobotError, match=r"\(-1\)"):
            robot.wait_zfix(timeout=5)


class TestReachability:
    def test_point_to_joint_returns_the_solution(self, robot):
        sim = robot.link.transport
        sim.log.clear()
        solution = robot.point_to_joint(point="tcp_p")
        assert solution == pytest.approx(sim.joints)
        # The result goes into the last argument, which is what is read back.
        evals = [a[0] for c, a in sim.log if c == "eval"]
        assert evals[0].endswith("tcp_p, tcp_j)")
        assert sim.log[-1] == ("get_jnt", ["tcp_j"])

    def test_point_reachable_starts_from_the_current_joints(self, robot):
        sim = robot.link.transport
        sim.log.clear()
        assert robot.point_reachable("tcp_p_spherical[1]")
        evals = [a[0] for c, a in sim.log if c == "eval"]
        assert evals == ["tcp_b=pointToJoint(t_JF01T03_ver,herej(),"
                         "tcp_p_spherical[1],tcp_j)"]


class TestPseudoMotors:
    def test_single_axis_write_keeps_the_other_setpoints_live(self, robot):
        robot.last_remote_motion = "spherical"
        for m in robot.motor_groups["spherical"].values():
            m.initialize()
        robot.motors["gamma"].move(robot.spherical_pos["gamma"] + 20)
        target = robot.motors["gamma"].target_pos
        assert target["gamma"] == pytest.approx(robot.spherical_pos["gamma"] + 20)

    def test_second_same_system_write_merges_into_one_move(self, robot):
        seen = []
        robot.add_listener(lambda k, v: seen.append((k, str(v))))
        robot.last_remote_motion = "spherical"
        for m in robot.motor_groups["spherical"].values():
            m.initialize()
        base = dict(robot.spherical_pos)
        robot.motors["gamma"].move(base["gamma"] + 20)
        robot.motors["delta"].move(base["delta"] + 20)
        assert any("Combining 2 motions" in v for k, v in seen if k == "motion")

    def test_merge_does_not_lose_the_setpoints_being_merged(self, robot):
        # Regression: using the full reset_motion() here re-seeds every
        # setpoint from the readback and destroys the merge in progress.
        robot.last_remote_motion = "spherical"
        for m in robot.motor_groups["spherical"].values():
            m.initialize()
        base = dict(robot.spherical_pos)
        robot.motors["gamma"].move(base["gamma"] + 20)
        robot.motors["delta"].move(base["delta"] + 20)
        merged = robot.motors["delta"].target_pos
        assert merged["gamma"] == pytest.approx(base["gamma"] + 20)
        assert merged["delta"] == pytest.approx(base["delta"] + 20)

    def test_switching_coordinate_system_announces_itself(self, robot):
        seen = []
        robot.add_listener(lambda k, v: seen.append((k, str(v))))
        robot.last_remote_motion = "spherical"
        robot.motors["x"].move(robot.cartesian_pos["x"] + 10)
        assert any("changed coordinate system" in v for k, v in seen
                   if k == "motion")

    def test_motors_use_their_own_robot_not_a_global(self, robot):
        other = connect_bernina_robot(simulated=True)
        other.setup(); other.update()
        assert robot.motors["gamma"].robot is robot
        assert other.motors["gamma"].robot is other


# ------------------------------------------------------------------ motion

class TestMotion:
    def test_spherical_move_is_a_radial_leg_plus_an_arc(self, robot_on_sphere):
        robot = robot_on_sphere
        robot.link.transport.log.clear()
        robot.move_spherical(r=2500, gamma=60, delta=10)
        issued = [a[0] for c, a in robot.link.transport.log
                  if c == "eval" and "move" in a[0]]
        assert any("movel(tcp_p_spherical[1]" in s for s in issued)
        assert any("movec(tcp_p_spherical[2], tcp_p_spherical[3]" in s
                   for s in issued)

    def test_simulate_returns_interpolated_poses_and_does_not_move(self, robot):
        robot.link.transport.log.clear()
        poses = robot.move_cartesian(x=2000, simulate=True)
        assert len(poses) == 11 and len(poses[0]) == 6
        assert not any("movel(" in a[0] for c, a in robot.link.transport.log
                       if c == "eval")

    def test_simulation_is_not_blocked_by_the_remote_whitelist(self, robot):
        # `& (~simulate)` in the original was always truthy, so simulating a
        # move in remote mode ran the safety check and returned False.
        robot.working_mode = "remote"
        assert robot.move_cartesian(x=2000, simulate=True) is not False

    def test_general_motion_rejects_mixed_coordinate_systems(self, robot):
        seen = []
        robot.add_listener(lambda k, v: seen.append(str(v)))
        assert robot.general_motion(x=1.0, gamma=2.0) is None
        assert any("No unique coordinate system" in s for s in seen)

    @pytest.mark.parametrize("axis, offset", [("j1", 5.0), ("x", 50.0),
                                              ("gamma", 3.0)])
    def test_sync_move_completes_while_the_poller_runs(self, robot_on_sphere,
                                                       axis, offset):
        # The moves are issued inside link.transaction(); waiting for the end
        # of the move in there locked the poller out, so the state never left
        # BUSY and general_motion() hung until aborted. The gamma case is an
        # arc-only move (radial leg skipped), which must still count as busy.
        from eco.robots.simulation import MOVE_DURATION
        robot = robot_on_sphere
        pos = {**robot.joint_pos, **robot.cartesian_pos, **robot.spherical_pos}
        robot.polling_interval = 0.05
        robot.start_polling()
        try:
            done = threading.Event()
            start = time.time()
            threading.Thread(
                target=lambda: (robot.general_motion(**{axis: pos[axis] + offset}),
                                done.set()),
                daemon=True,
            ).start()
            finished = done.wait(MOVE_DURATION + 5)
            if not finished:
                robot.cancellation.cancel()
            assert finished, f"{axis} move hung with the poller running"
            # ...and it really waited for the move instead of returning early.
            assert time.time() - start >= MOVE_DURATION * 0.8
            assert robot.is_ready()
        finally:
            robot.stop_polling()

    def test_waiting_inside_a_transaction_drives_the_update_itself(self, robot):
        robot.start_polling()
        try:
            with robot.link.transaction():
                robot.move_joint(j1=robot.joint_pos["j1"] + 5)
                robot.wait_end_of_move(timeout=5)
            assert robot.is_ready()
        finally:
            robot.stop_polling()

    def test_general_motion_picks_the_right_system(self, robot):
        assert robot._dispatch_motion({"gamma": 1})[0] == "spherical"
        assert robot._dispatch_motion({"x": 1})[0] == "cartesian"
        assert robot._dispatch_motion({"j4": 1})[0] == "joint"


# ------------------------------------------------------------ remote safety

class TestRemoteSafety:
    def test_remote_motion_is_refused_without_a_recording(self, robot):
        robot.working_mode = "remote"
        assert robot.move_spherical(r=2600, gamma=61, delta=11) is False

    def test_refusal_tells_the_operator_what_to_do(self, robot):
        seen = []
        robot.add_listener(lambda k, v: seen.append(str(v)))
        robot.working_mode = "remote"
        robot.move_spherical(r=2600, gamma=61, delta=11)
        assert any("record_motion" in s for s in seen)

    def test_override_permits_everything(self, robot):
        robot.working_mode = "remote"
        robot._set_override_remote_safety(True)
        assert robot.move_spherical(r=2600, gamma=61, delta=11) is not False

    def test_override_cannot_be_switched_on_by_the_public_method(self, robot):
        with pytest.raises(PermissionError, match="password"):
            robot.set_override_remote_safety(True)
        assert robot.override_remote_safety is False
        with pytest.raises(AttributeError):
            robot.override_remote_safety = True
        robot._set_override_remote_safety(True)
        robot.set_override_remote_safety(False)
        assert robot.override_remote_safety is False

    def test_recording_then_replaying_is_allowed(self, robot):
        robot.working_mode = "manual"
        robot.record_motion(gamma=70, delta=15, r=2700)
        path = robot.remote_allowed_recorded()["spherical"]["pos"][-1]
        start = dict(zip(SPHERICAL_AXES, path[0]))
        end = dict(zip(SPHERICAL_AXES, path[-1]))
        assert robot.remote_allowed(start, end, robot.frame_trsf,
                                    robot.tool_trsf, "spherical") is True

    def test_a_target_off_the_recorded_path_is_still_refused(self, robot):
        robot.working_mode = "manual"
        robot.record_motion(gamma=70, delta=15, r=2700)
        path = robot.remote_allowed_recorded()["spherical"]["pos"][-1]
        start = dict(zip(SPHERICAL_AXES, path[0]))
        far = dict(start, gamma=start["gamma"] + 40)
        assert robot.remote_allowed(start, far, robot.frame_trsf,
                                    robot.tool_trsf, "spherical") is False

    def test_a_recording_taken_in_another_frame_does_not_count(self, robot):
        robot.working_mode = "manual"
        robot.record_motion(gamma=70, delta=15, r=2700)
        path = robot.remote_allowed_recorded()["spherical"]["pos"][-1]
        start = dict(zip(SPHERICAL_AXES, path[0]))
        end = dict(zip(SPHERICAL_AXES, path[-1]))
        assert robot.remote_allowed(start, end, [999.0] * 6,
                                    robot.tool_trsf, "spherical") is False

    def test_frame_orientation_is_compared_too(self, robot):
        # The original passed three motion tolerances for six frame
        # components, so a frame differing only in rx/ry/rz still matched.
        robot.working_mode = "manual"
        robot.record_motion(gamma=70, delta=15, r=2700)
        path = robot.remote_allowed_recorded()["spherical"]["pos"][-1]
        start = dict(zip(SPHERICAL_AXES, path[0]))
        end = dict(zip(SPHERICAL_AXES, path[-1]))
        rotated = list(robot.frame_trsf[:3]) + [90.0, 0.0, 0.0]
        assert robot.remote_allowed(start, end, rotated,
                                    robot.tool_trsf, "spherical") is False

    def test_joint_recordings_work(self, robot):
        # The original passed frame_trsf=None for joint motions and then
        # subtracted it from an array: TypeError with a recording present,
        # and an unconditional refusal without one.
        robot.working_mode = "manual"
        robot.record_motion(j1=robot.joint_pos["j1"] - 8)
        path = robot.remote_allowed_recorded()["joint"]["pos"][-1]
        axes = ["j1", "j2", "j3", "j4", "j5", "j6"]
        assert robot.remote_allowed(dict(zip(axes, path[0])),
                                    dict(zip(axes, path[-1])),
                                    None, None, "joint") is True

    def test_recordings_do_not_leak_between_coordinate_systems(self, robot):
        # The original aliased one dict across all three systems, so a
        # spherical recording also registered as cartesian and joint.
        robot.working_mode = "manual"
        robot.record_motion(gamma=70)
        counts = {k: len(v["pos"])
                  for k, v in robot.remote_allowed_recorded().items()}
        assert counts == {"spherical": 1, "cartesian": 0, "joint": 0}

    def test_reset_recorded_motions_by_index(self, robot):
        # The original wrote `.pop[index]`, a TypeError on every call.
        robot.working_mode = "manual"
        robot.record_motion(gamma=70)
        robot.reset_recorded_motions(index=0, motion="spherical")
        assert robot.remote_allowed_recorded()["spherical"]["pos"] == []

    def test_reset_recorded_motions_clears_everything(self, robot):
        robot.working_mode = "manual"
        robot.record_motion(gamma=70)
        robot.reset_recorded_motions()
        assert all(v["pos"] == []
                   for v in robot.remote_allowed_recorded().values())


class TestDetectorRotation:
    """rx_det/ry_det/rz_det: rotations about the tool's own axes, on top of
    the pointing orientation, about the tool point."""

    @staticmethod
    def _matrix(pose):
        from eco.robots.kinematics import rotation_matrix
        return np.array(rotation_matrix(pose["rx"], pose["ry"], pose["rz"]))

    @pytest.mark.parametrize("gamma", [-170, -95, -20, 0, 45, 100, 175])
    @pytest.mark.parametrize("delta", [-80, -10, 0, 30, 85])
    def test_round_trip(self, gamma, delta):
        pose = sph2cart(r=2000, gamma=gamma, delta=delta, rx_det=-12,
                        ry_det=7, rz_det=-150)
        back = cart2sph(**pose, with_det=True)
        again = sph2cart(**back)
        assert np.allclose(self._matrix(pose), self._matrix(again), atol=1e-9)
        assert [back[k] for k in ("r", "gamma", "delta")] == pytest.approx(
            [2000, gamma, delta])

    @pytest.mark.parametrize("gamma", [-170, -95, 0, 45, 175])
    def test_zero_rotation_is_the_original_convention(self, gamma):
        plain = sph2cart(r=1500, gamma=gamma, delta=20)
        assert sph2cart(r=1500, gamma=gamma, delta=20, rx_det=0, ry_det=0,
                        rz_det=0) == plain
        back = cart2sph(**plain, with_det=True)
        assert [back[k] for k in DET_AXES] == [0.0, 0.0, 0.0]

    def test_rotations_are_about_the_tool_axes_at_a_fixed_pivot(self):
        base = sph2cart(r=2000, gamma=30, delta=20)
        rolled = sph2cart(r=2000, gamma=30, delta=20, rz_det=40)
        tilted = sph2cart(r=2000, gamma=30, delta=20, rx_det=10)
        m0, mz, mx = (self._matrix(p) for p in (base, rolled, tilted))
        assert np.allclose(m0[:, 2], mz[:, 2])          # rz_det: tool z kept
        assert np.degrees(np.arccos(m0[:, 0] @ mz[:, 0])) == pytest.approx(40)
        assert np.allclose(m0[:, 0], mx[:, 0])          # rx_det: tool x kept
        assert np.degrees(np.arccos(m0[:, 2] @ mx[:, 2])) == pytest.approx(10)
        for pose in (rolled, tilted):
            assert [pose[k] for k in "xyz"] == pytest.approx(
                [base[k] for k in "xyz"])

    def test_detector_rotation_moves_in_place_and_survives_a_gamma_move(
            self, robot_on_sphere):
        robot = robot_on_sphere
        before = dict(robot.get_spherical_pos())
        robot.move_spherical(rx_det=5, rz_det=-20, sync=True)
        now = robot.get_spherical_pos()
        assert [now[k] for k in DET_AXES] == pytest.approx([5, 0, -20], abs=1e-3)
        assert [now[k] for k in ("r", "gamma", "delta")] == pytest.approx(
            [before[k] for k in ("r", "gamma", "delta")])
        robot.move_spherical(gamma=before["gamma"] + 10, sync=True)
        now = robot.get_spherical_pos()
        assert now["gamma"] == pytest.approx(before["gamma"] + 10)
        assert [now[k] for k in DET_AXES] == pytest.approx([5, 0, -20], abs=1e-3)

    def test_detector_motors_exist(self, robot):
        assert {"rx_det", "ry_det", "rz_det"} <= set(robot.motors)


class TestSimulator:
    def test_an_arc_ends_at_its_target_not_its_mid_point(self, robot_on_sphere):
        # The simulator took movec's first argument (the via point) as the
        # target, so simulated arcs stopped half way.
        robot = robot_on_sphere
        robot.move_spherical(gamma=110, sync=True)
        assert robot.get_spherical_pos()["gamma"] == pytest.approx(110)
        robot.move_spherical(gamma=90, sync=True)
        assert robot.get_spherical_pos()["gamma"] == pytest.approx(90)


class TestRemoteSafetyReporting:
    """A refused or incomplete motion must be visible to the caller."""

    def test_general_motion_raises_when_refused(self, robot):
        # Before, general_motion returned True and nothing had moved.
        robot.working_mode = "remote"
        with pytest.raises(RemoteMotionRefused, match="recorded trajectories"):
            robot.general_motion(gamma=61)

    def test_a_motor_write_raises_when_refused(self, robot):
        robot.working_mode = "remote"
        with pytest.raises(RemoteMotionRefused):
            robot.motors["gamma"].move(robot.spherical_pos["gamma"] + 3)

    def test_recording_is_refused_outside_manual_mode(self, robot):
        # Before, record_motion in remote mode was refused by the whitelist
        # and then stored the never-driven path anyway.
        robot.working_mode = "remote"
        with pytest.raises(RobotError, match="manual"):
            robot.record_motion(gamma=70)
        assert robot.remote_allowed_recorded()["spherical"]["pos"] == []

    def test_an_incomplete_recording_is_not_stored(self, robot):
        robot.working_mode = "manual"
        transport = robot.link.transport
        start = list(transport.cartesian)
        original = robot.wait_end_of_move

        def stopped_half_way(*args, **kwargs):
            # The operator let go of the pendant: the arm is back near start.
            transport.cartesian = list(start)
            return original(*args, **kwargs)

        robot.wait_end_of_move = stopped_half_way
        with pytest.raises(RobotError, match="NOT stored"):
            robot.record_motion(gamma=robot.spherical_pos["gamma"] + 10)
        assert robot.remote_allowed_recorded()["spherical"]["pos"] == []

    def test_recording_stores_frame_and_tool_names(self, robot):
        robot.working_mode = "manual"
        robot.record_motion(gamma=70)
        entry = robot.remote_allowed_recorded()["spherical"]
        assert entry["frame_name"] == [robot.frame()]
        assert entry["tool_name"] == [robot.tool()]


class TestRemoteSafetyDocsExample:
    """The example in docs/robot_remote_safety.md, run as written."""

    def test_docs_example(self):
        import re
        from pathlib import Path
        page = (Path(__file__).parents[1] / "docs"
                / "robot_remote_safety.md").read_text()
        code = re.search(r"```python\n(from eco.robots import.*?)```", page,
                         re.S).group(1)
        namespace = {}
        exec(compile(code, "robot_remote_safety.md", "exec"), namespace)
        robot, gamma = namespace["robot"], namespace["gamma"]
        assert robot.working_mode == "remote"
        # Moved to gamma + 5, refused gamma + 20.
        assert robot.get_spherical_pos()["gamma"] == pytest.approx(gamma + 5)


class TestRemoteSafetyMatching:
    @staticmethod
    def _store(robot, path, motion="spherical", tool_name=None):
        entry = {"frame": [list(robot.frame_trsf)], "tool": [list(robot.tool_trsf)],
                 "pos": [path], "frame_name": [robot.frame()],
                 "tool_name": [tool_name or robot.tool()]}
        recorded = robot.remote_allowed_recorded()
        recorded[motion] = entry
        robot.remote_allowed_recorded(recorded)

    def _allowed(self, robot, start, target, **kwargs):
        return robot.remote_allowed(start, target, robot.frame_trsf,
                                    robot.tool_trsf, "spherical",
                                    frame_name=robot.frame(),
                                    tool_name=kwargs.get("tool", robot.tool()))

    def test_gamma_is_compared_across_plus_minus_180(self, robot):
        path = [[2000, g, 10, 0, 0, 0] for g in np.arange(170, 190.5, 0.5)]
        self._store(robot, path)       # recorded as 170 ... 190
        start = dict(zip(SPHERICAL_AXES, [2000, 172, 10, 0, 0, 0]))
        target = dict(start, gamma=-175)  # == 185
        assert self._allowed(robot, start, target) is True

    def test_another_tool_with_the_same_trsf_does_not_count(self, robot):
        path = [[2000, g, 10, 0, 0, 0] for g in np.arange(0, 20.5, 0.5)]
        self._store(robot, path, tool_name="t_some_other_tool")
        start = dict(zip(SPHERICAL_AXES, [2000, 2, 10, 0, 0, 0]))
        assert self._allowed(robot, start, dict(start, gamma=18)) is False

    def test_an_old_three_column_recording_covers_only_zero_rotation(self, robot):
        path = [[2000, g, 10] for g in np.arange(0, 20.5, 0.5)]
        self._store(robot, path)
        start = dict(zip(SPHERICAL_AXES, [2000, 2, 10, 0, 0, 0]))
        assert self._allowed(robot, start, dict(start, gamma=18)) is True
        rotated = dict(start, rz_det=30)
        assert self._allowed(robot, rotated, dict(rotated, gamma=18)) is False

    def test_a_deltas_file_without_detector_axes_still_works(self, robot):
        robot.remote_allowed_deltas({"spherical": {"r": 50.0, "gamma": 1.0,
                                                   "delta": 1.0}})
        path = [[2000, g, 10, 0, 0, 0] for g in np.arange(0, 20.5, 0.5)]
        self._store(robot, path)
        start = dict(zip(SPHERICAL_AXES, [2000, 2, 10, 0, 0, 0]))
        assert self._allowed(robot, start, dict(start, gamma=18)) is True

    def test_a_queued_motion_is_checked_from_where_it_will_start(self, robot):
        robot.working_mode = "remote"
        robot.empty = False
        robot._queued_end = ("joint", dict(robot.joint_pos))
        assert robot.move_spherical(gamma=robot.spherical_pos["gamma"] + 1) is False
        assert "still queued" in robot.last_refusal
        robot.empty = True     # the controller reports the queue drained
        robot.move_spherical(gamma=robot.spherical_pos["gamma"] + 1)
        assert "still queued" not in robot.last_refusal


# ------------------------------------------------------------- persistence

class TestPersistence:
    def test_simulated_robots_do_not_touch_the_shared_files(self):
        r = connect_bernina_robot(simulated=True)
        assert isinstance(r.frame, MemoryValue)

    def test_write_on_change_only(self, tmp_path):
        from eco.robots.persistence import JsonValue
        value = JsonValue(name="frame", default_value="f_4mRad",
                          base_path=tmp_path)
        assert value.set_if_changed("f_4mRad") is False   # no rewrite
        assert value.set_if_changed("f_2mRad") is True

    def test_writes_are_atomic(self, tmp_path):
        from eco.robots.persistence import JsonValue
        value = JsonValue(name="v", default_value=1, base_path=tmp_path)
        value.write_value({"big": list(range(1000))})
        # No temp files left behind, and the file parses.
        assert value.get_current_value()["big"][-1] == 999
        assert [p.name for p in tmp_path.iterdir()] == ["v"]


# ---------------------------------------------------------- frame/tool tree

class TestFrameToolTree:
    def test_builtin_tree_matches_the_example_tree_file(self):
        # FRAME_HIERARCHY is the fallback without a tree_file; it must not
        # drift from the tree the server is deployed with.
        import json
        from pathlib import Path

        from eco.robots import FRAME_HIERARCHY, tree
        example = (Path(__file__).parents[1] / "eco" / "bernina_robot_server"
                   / "example_config" / "frame_tool_tree.json")
        assert tree.from_chains(FRAME_HIERARCHY) == json.loads(example.read_text())

    def test_default_tool_is_in_the_builtin_tree(self, robot):
        from eco.robots import tree
        assert robot.get_tool() == "t_JF01T03_ver"
        assert "t_JF01T03_ver" in tree.names(robot.tree, "tools")
