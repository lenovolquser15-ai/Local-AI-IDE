import threading

from harness import agent as agent_mod
from harness import config as config_mod
from harness import thermal as thermal_mod


def test_goal_rounds_default_is_10():
    assert config_mod.DEFAULTS["goal_rounds"] == 10
    assert config_mod.DEFAULTS["quiet_bg_mode"] is False
    assert config_mod.DEFAULTS["quiet_max_temp"] == 68


def test_quiet_bg_thermal_status_thresholds():
    try:
        thermal_mod.set_simulated_temp(58)
        st_ok = thermal_mod.get_thermal_status({"quiet_bg_mode": True, "quiet_max_temp": 68}, force=True)
        assert st_ok["quiet_mode"] is True
        assert st_ok["status"] == "quiet_ok"
        assert st_ok["throttle_active"] is True
        assert st_ok["quiet_pause_needed"] is False
        assert st_ok["throttle_delay"] > 0

        thermal_mod.set_simulated_temp(65)
        st_warm = thermal_mod.get_thermal_status({"quiet_bg_mode": True, "quiet_max_temp": 68}, force=True)
        assert st_warm["status"] == "quiet_warm"
        assert st_warm["throttle_delay"] >= 0.14
        assert st_warm["quiet_pause_needed"] is False

        thermal_mod.set_simulated_temp(71)
        st_pause = thermal_mod.get_thermal_status({"quiet_bg_mode": True, "quiet_max_temp": 68}, force=True)
        assert st_pause["status"] == "quiet_pause"
        assert st_pause["quiet_pause_needed"] is True
        assert st_pause["quiet_resume_temp"] == 63
    finally:
        thermal_mod.set_simulated_temp(None)


def test_wait_for_quiet_thermal_pauses_and_resumes(monkeypatch):
    events = []

    class DummyBridge:
        def emit(self, ev):
            events.append(ev)

    monkeypatch.setattr(thermal_mod, "_live_cfg", lambda cfg=None: {"quiet_bg_mode": True, "quiet_max_temp": 68})
    # Speed up sleep in wait_for_quiet_thermal
    stop = threading.Event()
    orig_wait = stop.wait
    calls = {"n": 0}

    def fast_wait(sec):
        calls["n"] += 1
        if calls["n"] >= 2:
            thermal_mod.set_simulated_temp(62)  # Cooled below 68 - 5 = 63
        return orig_wait(0.01)

    stop.wait = fast_wait

    try:
        thermal_mod.set_simulated_temp(72)
        paused = thermal_mod.wait_for_quiet_thermal(
            {"quiet_bg_mode": True, "quiet_max_temp": 68},
            bridge=DummyBridge(),
            stop_event=stop,
        )
        assert paused is True
        texts = [e.get("text", "") for e in events]
        assert any("72°C" in t and "68°C" in t for t in texts)
        assert any("Остыло" in t for t in texts)
    finally:
        thermal_mod.set_simulated_temp(None)


def test_goal_rounds_limit_supports_continue_plus_20():
    assert agent_mod._goal_rounds_limit({"objective": "test"}, 10) == 10
    assert agent_mod._goal_rounds_limit({"objective": "test", "rounds": 20, "continue_from": True}, 10) == 20


def test_quiet_max_load_scales_throttling():
    assert config_mod.DEFAULTS["quiet_max_load"] == 40
    try:
        thermal_mod.set_simulated_temp(55)
        st_low = thermal_mod.get_thermal_status(
            {"quiet_bg_mode": True, "quiet_max_temp": 70, "quiet_max_load": 20}, force=True
        )
        st_high = thermal_mod.get_thermal_status(
            {"quiet_bg_mode": True, "quiet_max_temp": 70, "quiet_max_load": 85}, force=True
        )
        assert st_low["quiet_max_load"] == 20
        assert st_high["quiet_max_load"] == 85
        assert st_low["throttle_delay"] > st_high["throttle_delay"]
    finally:
        thermal_mod.set_simulated_temp(None)
