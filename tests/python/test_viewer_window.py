"""End-to-end viewer test: the real run_viewer() window with scripted input.

Needs a display; run it on a virtual one so no window opens on the desktop:

    tools/headless_display.sh pytest tests/python/test_viewer_window.py
"""

import os

import pytest

try:
    import _plantbraingrid as pbg
    import numpy as np
    from plantbraingrid import visualization as V
    AVAILABLE = V.RAYLIB_AVAILABLE
except ImportError:
    AVAILABLE = False

pytestmark = [
    pytest.mark.skipif(not AVAILABLE, reason="bindings or raylib not available"),
    pytest.mark.skipif(not os.environ.get("DISPLAY"),
                       reason="no display (use tools/headless_display.sh)"),
]


def _screen_pixels():
    import pyray as rl
    img = rl.load_image_from_screen()
    data = rl.ffi.buffer(img.data, img.width * img.height * 4)
    arr = np.frombuffer(data, dtype=np.uint8).reshape(img.height, img.width, 4).copy()
    rl.unload_image(img)
    return arr


def test_run_viewer_end_to_end(monkeypatch):
    import pyray as rl

    sim = pbg.Simulation(256, 256, 5)
    sim.set_thread_count(4)
    sim.enable_auto_spawn(True, 600)
    sim.run(20)

    state = {"n": 0, "frames": [], "checks": {}}

    def plant_fraction(pixels):
        rgb = pixels[30:, :, :3].astype(int)
        return (np.abs(rgb - np.array(V.BACKGROUND_COLOR)).sum(axis=2) > 30).mean()

    def scripted_input(self):
        real_handle_input(self)
        state["n"] += 1
        n = state["n"]
        if n == 3:
            self.paused = False
        elif n == 40:
            state["checks"]["running"] = plant_fraction(_screen_pixels())
            self.camera.zoom = 4.0
            self.camera.x = self.camera.y = 100
        elif n == 70:
            f = state["frames"][-1]
            ys, xs = np.nonzero(f.plant_id)
            wx, wy = f.x + xs[0] * f.stride, f.y + ys[0] * f.stride
            sx, sy = self.camera.world_to_screen(wx + 0.5, wy + 0.5)
            state["checks"]["picked"] = self.select_plant_at(int(sx), int(sy), f)
            self.show_memory = True
            self.paused = True
        elif n == 110:
            state["checks"]["zoomed_in"] = plant_fraction(_screen_pixels())

    def should_close(self):
        return state["n"] >= 120

    real_handle_input = V.Visualizer.handle_input
    monkeypatch.setattr(V.Visualizer, "handle_input", scripted_input)
    monkeypatch.setattr(V.Visualizer, "should_close", should_close)
    rl.set_trace_log_level(rl.LOG_WARNING)

    last = V.run_viewer(sim, title="test", paused=True,
                        on_frame=lambda f: state["frames"].append(f))

    frames = state["frames"]
    assert last is not None and last.paused
    assert frames[-1].tick > 20                      # the sim ran while viewed
    assert state["checks"]["running"] > 0.02         # plants were drawn
    assert state["checks"]["zoomed_in"] > 0.05
    picked = state["checks"]["picked"]
    assert picked                                    # a plant was selected...
    assert last.selected is not None and last.selected["id"] == picked
    assert len(last.selected["memory"]) >= 1024      # ...and its snapshot arrived
    # The runner stopped with the window; the sim is safe to use again
    tick = sim.tick()
    sim.advance_tick()
    assert sim.tick() == tick + 1
