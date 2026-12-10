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


MODES = ["water", "water_supply", "nutrients", "nutrient_supply", "light"]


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
            # Zoom in centred on a plant from the latest frame
            f = state["frames"][-1]
            ys, xs = np.nonzero(f.plant_id)
            i = len(ys) // 2
            wx, wy = f.x + xs[i] * f.stride, f.y + ys[i] * f.stride
            self.camera.zoom = 4.0
            scale = self.camera.zoom * self.camera.cell_size
            self.camera.x = wx - self.width / (2 * scale)
            self.camera.y = wy - self.height / (2 * scale)
        elif n == 65:
            self.paused = True               # freeze the population before picking
        elif n == 75:
            # Click the tile at the centre of the screen (a plant's)
            f = state["frames"][-1]
            cx, cy = self.camera.screen_to_world(self.width / 2, self.height / 2)
            ys, xs = np.nonzero(f.plant_id)
            d = (f.x + xs * f.stride - cx) ** 2 + (f.y + ys * f.stride - cy) ** 2
            i = int(np.argmin(d))
            wx, wy = f.x + xs[i] * f.stride, f.y + ys[i] * f.stride
            sx, sy = self.camera.world_to_screen(wx + 0.5, wy + 0.5)
            state["checks"]["picked"] = self.select_plant_at(int(sx), int(sy), f)
            self.show_memory = True
        elif n == 110:
            state["checks"]["zoomed_in"] = plant_fraction(_screen_pixels())
            self.show_memory = False
        # Resource overlays: each mode for a few frames, cursor on screen
        elif 115 <= n < 115 + 8 * len(MODES):
            i, k = divmod(n - 115, 8)
            mode = MODES[i]
            if k == 0:
                while self.overlay != mode:            # the keys' cycles, as pressed
                    if mode == "light":
                        self.overlay = "light"
                    else:
                        self.cycle_overlay(V.WATER_CYCLE if mode.startswith("water")
                                           else V.NUTRIENT_CYCLE)
            self._mouse_tile = self.camera.screen_to_world(self.width / 3, self.height / 2)
            if k == 7:
                px = _screen_pixels()
                f = state["frames"][-1]
                state["checks"][mode] = {
                    "layers": (f.water is not None, f.nutrients is not None, f.light is not None),
                    "probe": f.probe,
                    # Mean colour of the map area, and the legend box (bottom left)
                    "map": px[100:500, 500:900, :3].reshape(-1, 3).mean(axis=0),
                    "legend": px[self.height - 70:self.height - 10, 10:260, :3].std(),
                }

    def should_close(self):
        return state["n"] >= 115 + 8 * len(MODES) + 2

    real_handle_input = V.Visualizer.handle_input
    monkeypatch.setattr(V.Visualizer, "handle_input", scripted_input)
    monkeypatch.setattr(V.Visualizer, "should_close", should_close)
    rl.set_trace_log_level(rl.LOG_WARNING)

    last = V.run_viewer(sim, title="test", paused=True,
                        on_frame=lambda f: state["frames"].append(f))

    frames = state["frames"]
    assert last is not None and last.paused
    assert frames[-1].tick > 20                      # the sim ran while viewed
    assert state["checks"]["running"] > 0.005        # plants were drawn
    assert state["checks"]["zoomed_in"] > 0.01
    picked = state["checks"]["picked"]
    assert picked                                    # a plant was selected...
    assert last.selected is not None and last.selected["id"] == picked
    if last.selected["alive"]:                       # ...and its snapshot arrived
        assert len(last.selected["memory"]) >= 1024
        assert last.selected["cells"]
    # Overlays: stock and light come in the frames only while shown
    checks = state["checks"]
    assert checks["water"]["layers"] == (True, False, False)
    assert checks["nutrients"]["layers"] == (False, True, False)
    assert checks["light"]["layers"] == (False, False, True)
    assert checks["water_supply"]["layers"] == (False, False, False)
    assert checks["nutrient_supply"]["layers"] == (False, False, False)
    for mode in MODES:
        assert checks[mode]["probe"] is not None, mode   # the tile readout's data
        assert checks[mode]["legend"] > 20, mode          # a legend was drawn
    # Each overlay tints the map in its own colour (water blue, nutrients
    # purple, light neutral)
    w, nu = checks["water"]["map"], checks["nutrients"]["map"]
    assert w[2] > w[0] + 20
    assert nu[0] > nu[1] + 10 and nu[2] > nu[1] + 10
    assert not np.allclose(checks["water"]["map"], checks["water_supply"]["map"])
    # The runner stopped with the window; the sim is safe to use again
    tick = sim.tick()
    sim.advance_tick()
    assert sim.tick() == tick + 1
