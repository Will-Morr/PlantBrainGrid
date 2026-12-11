"""Visualization module using raylib."""

import os
from dataclasses import dataclass
from typing import Optional, Tuple
import math

_MONO_FONT_CANDIDATES = [
    # "/usr/share/fonts/truetype/ubuntu/UbuntuMono-R.ttf",
    # "/usr/share/fonts/truetype/liberation/LiberationMono-Regular.ttf",
    "/usr/share/fonts/truetype/dejavu/DejaVuSansMono.ttf",
    "/usr/share/fonts/truetype/freefont/FreeMono.ttf",
]

try:
    import pyray as rl
    RAYLIB_AVAILABLE = True
except ImportError:
    RAYLIB_AVAILABLE = False

import numpy as np

# Cell type colors (RGB tuples)
CELL_COLORS = {
    0: (50, 50, 50),      # Empty
    1: (139, 69, 19),     # Primary (brown)
    2: (34, 139, 34),     # SmallLeaf (green)
    3: (0, 100, 0),       # BigLeaf (dark green)
    4: (139, 90, 43),     # FiberRoot (sienna)
    5: (255, 220, 50),    # Anther (pollen yellow)
    6: (101, 67, 33),     # Bark (dark brown)
    7: (128, 128, 128),   # Thorn (gray)
    8: (255, 69, 0),      # FireStarter (red-orange)
    9: (110, 55, 90),     # TapRoot (purplish brown)
    10: (255, 200, 50),   # StoreEnergy (gold)
    11: (50, 150, 255),   # StoreWater (blue)
    12: (180, 120, 60),   # StoreNutrients (tan)
    13: (200, 0, 0),      # Haustorium (red)
}

FIRE_COLOR = (255, 100, 0, 200)
SELECTION_COLOR = (255, 255, 0)
BACKGROUND_COLOR = (30, 30, 30)

# Speed caps selectable with ',' (slower) and '.' (faster); None = uncapped
SPEED_LEVELS = [1, 3, 10, 30, 100, 300, 1000, None]

# Plants are drawn cell by cell (with edges, disabled-cell dimming and the
# selection outline) when a tile is at least this many pixels wide; below
# that they come from the tile texture.
DETAILED_PLANTS_MIN_PX = 4

_PALETTE = np.zeros((256, 3), dtype=np.uint8)
for _t, _c in CELL_COLORS.items():
    _PALETTE[_t] = _c


# ─── Resource overlays ───────────────────────────────────────────────────────
#
# One overlay at a time replaces the dark background under the plants. Each
# has a fixed colour scale (values past the top are clipped to the top
# colour). The scales stay dark enough for plant colours to stand out.

def _ramp(stops):
    """256-entry uint8 RGB lookup table from (position 0..1, (r, g, b)) stops."""
    pos = np.array([p for p, _ in stops], dtype=np.float64)
    rgb = np.array([c for _, c in stops], dtype=np.float64)
    x = np.linspace(0.0, 1.0, 256)
    return np.stack([np.interp(x, pos, rgb[:, k]) for k in range(3)], axis=1).round().astype(np.uint8)


_WATER_RAMP = _ramp([(0.0, (12, 14, 22)), (0.35, (16, 42, 92)),
                     (0.7, (24, 84, 150)), (1.0, (60, 140, 210))])
_NUTRIENT_RAMP = _ramp([(0.0, (16, 12, 20)), (0.35, (58, 26, 76)),
                        (0.7, (112, 48, 114)), (1.0, (178, 96, 172))])
_LIGHT_RAMP = _ramp([(0.0, (10, 10, 10)), (0.4, (52, 48, 22)),
                     (0.75, (110, 104, 58)), (1.0, (175, 170, 130))])


def _nice_ceil(v: float) -> float:
    """Smallest of 1, 2, 2.5, 5 x 10^k that is >= v."""
    if v <= 0:
        return 1.0
    e = 10.0 ** math.floor(math.log10(v))
    for m in (1.0, 2.0, 2.5, 5.0, 10.0):
        if m * e >= v * (1 - 1e-9):
            return m * e
    return 10.0 * e


@dataclass(frozen=True)
class Overlay:
    """A resource overlay: which values it shows and its colour scale."""
    key: str          # frame layer or supply_view array
    title: str
    ramp: np.ndarray
    supply: bool = False   # static map (World.supply_view), else from the frame

    def scale(self, cfg, season):
        """(top of the colour scale, unit text, note) for the live config and
        the current season (may be None)."""
        if self.key == "light":
            top = max((s.light_mult for s in cfg.seasons), default=1.0) or 1.0
            mult = season.light_mult if season is not None else 1.0
            return top, "new SmallLeaf's output fraction", (
                f"max({getattr(cfg, 'leaf_min_efficiency', 0.0):g}, 1 - shade/{cfg.small_leaf_shade_zero:g})"
                f" x season light (x{mult:.1f} now)")
        if self.supply:
            if self.key == "water_supply":
                raw = (cfg.water_base + cfg.water_amplitude) * cfg.water_supply_scale
                mult = season.water_mult if season is not None else 1.0
            else:
                raw = (cfg.nutrient_base + cfg.nutrient_amplitude) * cfg.nutrient_supply_scale
                mult = season.nutrient_mult if season is not None else 1.0
            return _nice_ceil(0.75 * raw), "units/tick", f"before the season multiplier (x{mult:.1f} now)"
        return cfg.soil_capacity, "units", f"stored in the tile; over {cfg.soil_capacity:g} = top colour"


OVERLAYS = {
    "water": Overlay("water", "Water stock", _WATER_RAMP),
    "water_supply": Overlay("water_supply", "Water supply", _WATER_RAMP, supply=True),
    "nutrients": Overlay("nutrients", "Nutrient stock", _NUTRIENT_RAMP),
    "nutrient_supply": Overlay("nutrient_supply", "Nutrient supply", _NUTRIENT_RAMP, supply=True),
    "light": Overlay("light", "Light", _LIGHT_RAMP),
}
# Key 1 cycles WATER_CYCLE, key 2 NUTRIENT_CYCLE (None = off); key 5 toggles light
WATER_CYCLE = (None, "water", "water_supply")
NUTRIENT_CYCLE = (None, "nutrients", "nutrient_supply")


def overlay_image(values: np.ndarray, top: float, ramp: np.ndarray,
                  multiplier: float = 1.0) -> np.ndarray:
    """Colour `values * multiplier` on a fixed 0..top scale (clipped) with a
    256-entry ramp; returns uint8 RGB of shape values.shape + (3,)."""
    k = 255.0 * multiplier / top if top > 0 else 0.0
    idx = np.clip(np.asarray(values, dtype=np.float32) * np.float32(k), 0.0, 255.0)
    return ramp[idx.astype(np.uint8)]


def compose_tile_image(view, background=None, show_plants=True, show_fire=True) -> np.ndarray:
    """Render a World.view() or frame dict to an RGBA image, one pixel per tile.

    Layers, bottom to top: `background` (an RGB image of the same shape,
    e.g. an overlay_image(); the dark background colour when None), plant
    cells, fire. Returns a C-contiguous uint8 array of shape (rows, cols, 4).
    """
    shape = view["plant_id"].shape
    out = np.empty(shape + (4,), dtype=np.uint8)
    out[..., 3] = 255
    rgb = out[..., :3]
    if background is not None:
        rgb[...] = background
    else:
        rgb[...] = BACKGROUND_COLOR
    if show_plants:
        m = view["plant_id"] != 0
        rgb[m] = _PALETTE[view["cell_type"][m]]
    if show_fire:
        m = view["fire_ticks"] > 0
        if m.any():
            rgb[m] = _blend(rgb[m], FIRE_COLOR[:3], FIRE_COLOR[3])
    return out


def _blend(pixels: np.ndarray, color, alpha) -> np.ndarray:
    """Alpha-blend `color` over uint8 RGB `pixels`; alpha is 0-255 (scalar or per pixel)."""
    a = np.asarray(alpha, dtype=np.uint16)
    if a.ndim:
        a = a[:, None]
    c = np.asarray(color, dtype=np.uint16)
    out = (pixels.astype(np.uint16) * (255 - a) + c * a + 127) // 255
    return out.astype(np.uint8)


def compose_detailed_image(view, base, cell_px, show_plants=True, show_fire=True) -> np.ndarray:
    """Upscale a compose_tile_image() result to cell_px pixels per tile, then
    draw plant cells (with a gap on each edge not shared with the same plant)
    and fire on top. Reads only the view, so needs no sim access."""
    rows, cols = base.shape[:2]
    out = np.repeat(np.repeat(base, cell_px, 0), cell_px, 1)
    rgb = out.reshape(rows, cell_px, cols, cell_px, 4)[..., :3]
    if show_plants:
        pid = view["plant_id"]
        same_l = np.zeros(pid.shape, bool); same_l[:, 1:] = pid[:, 1:] == pid[:, :-1]
        same_r = np.zeros(pid.shape, bool); same_r[:, :-1] = same_l[:, 1:]
        same_t = np.zeros(pid.shape, bool); same_t[1:] = pid[1:] == pid[:-1]
        same_b = np.zeros(pid.shape, bool); same_b[:-1] = same_t[1:]
        inset = max(1, cell_px // 6)
        k = np.arange(cell_px)
        lo, hi = k < inset, k >= cell_px - inset
        # Axes: (tile row, pixel row in tile, tile col, pixel col in tile)
        gap = ((lo[None, None, None, :] & ~same_l[:, None, :, None]) |
               (hi[None, None, None, :] & ~same_r[:, None, :, None]) |
               (lo[None, :, None, None] & ~same_t[:, None, :, None]) |
               (hi[None, :, None, None] & ~same_b[:, None, :, None]))
        paint = (pid != 0)[:, None, :, None] & ~gap
        np.copyto(rgb, _PALETTE[view["cell_type"]][:, None, :, None, :], where=paint[..., None])
    if show_fire:
        fire = view["fire_ticks"] > 0
        if fire.any():
            m = np.broadcast_to(fire[:, None, :, None], rgb.shape[:4])
            rgb[m] = _blend(rgb[m], FIRE_COLOR[:3], FIRE_COLOR[3])
    return out


def _config():
    from _plantbraingrid import get_config
    return get_config()


def _season(season_index):
    """The SeasonDef for a frame's season index, or None without seasons."""
    try:
        seasons = _config().seasons
    except ImportError:
        return None
    if not seasons:
        return None
    return seasons[min(season_index, len(seasons) - 1)]


@dataclass
class Camera:
    """2D camera for pan/zoom.

    World coordinates are integers (grid cells).
    Screen coordinates are pixels.
    Relationship:  screen = (world - camera) * zoom * cell_size
    """
    x: float = 0.0
    y: float = 0.0
    zoom: float = 1.0
    cell_size: int = 8  # pixels per world cell at zoom=1

    def world_to_screen(self, world_x: float, world_y: float) -> Tuple[float, float]:
        """Convert world grid coordinates to screen pixel coordinates."""
        scale = self.zoom * self.cell_size
        screen_x = (world_x - self.x) * scale
        screen_y = (world_y - self.y) * scale
        return screen_x, screen_y

    def screen_to_world(self, screen_x: float, screen_y: float) -> Tuple[int, int]:
        """Convert screen pixel coordinates to world grid coordinates (integer)."""
        scale = self.zoom * self.cell_size
        world_x = int(screen_x / scale + self.x)
        world_y = int(screen_y / scale + self.y)
        return world_x, world_y

    def screen_to_world_f(self, screen_x: float, screen_y: float) -> Tuple[float, float]:
        """Convert screen pixel coordinates to world coordinates (float, for zoom pivot)."""
        scale = self.zoom * self.cell_size
        world_x = screen_x / scale + self.x
        world_y = screen_y / scale + self.y
        return world_x, world_y


class Visualizer:
    """Main visualization class."""

    def __init__(self, width: int = 1280, height: int = 720, title: str = "PlantBrainGrid"):
        if not RAYLIB_AVAILABLE:
            raise ImportError("raylib/pyray is required for visualization. Install with: pip install raylib")

        self.width = width
        self.height = height
        self.title = title
        self.camera = Camera()
        self.selected_plant_id: Optional[int] = None
        # Resource overlay: None or a key of OVERLAYS
        self.overlay: Optional[str] = None
        self.show_fire = True
        self.show_plants = True
        self.show_memory = False
        self.paused = False
        self.step_one = False   # True for exactly one frame when N is pressed
        # Simulation speed cap in ticks per second; None = as fast as possible
        self.speed_index = len(SPEED_LEVELS) - 1
        self._initialized = False
        self._mono_font = None
        self._trace_key = None
        self._trace_history: list = []   # list of (ip: int, name: str)
        self._tile_texture = None
        self._tile_texture_size = (0, 0)
        self._supply_key = None
        self._supply_rgb = None
        self._mouse_tile: Optional[Tuple[int, int]] = None

    def initialize(self, fullscreen: bool = False):
        """Initialize raylib window."""
        if self._initialized:
            return
        rl.set_config_flags(rl.FLAG_WINDOW_RESIZABLE)
        rl.init_window(self.width, self.height, self.title)
        if fullscreen:
            rl.toggle_borderless_windowed()
        rl.set_target_fps(60)
        self._initialized = True
        for path in _MONO_FONT_CANDIDATES:
            if os.path.exists(path):
                self._mono_font = rl.load_font_ex(path, 12, None, 0)
                break

    def close(self):
        """Close raylib window."""
        if self._initialized:
            if self._tile_texture is not None:
                rl.unload_texture(self._tile_texture)
                self._tile_texture = None
            if self._mono_font is not None:
                rl.unload_font(self._mono_font)
                self._mono_font = None
            rl.close_window()
            self._initialized = False

    def should_close(self) -> bool:
        """Check if window should close."""
        return rl.window_should_close()

    def _apply_zoom(self, factor: float, pivot_screen_x: float, pivot_screen_y: float):
        """Zoom by factor, keeping the world point under pivot_screen fixed."""
        wx, wy = self.camera.screen_to_world_f(pivot_screen_x, pivot_screen_y)
        self.camera.zoom = max(0.1, min(20.0, self.camera.zoom * factor))
        scale = self.camera.zoom * self.camera.cell_size
        self.camera.x = wx - pivot_screen_x / scale
        self.camera.y = wy - pivot_screen_y / scale

    def handle_input(self):
        """Handle keyboard and mouse input."""
        # Pan with arrow keys or WASD (in world-cell units)
        pan_speed = 5.0 / self.camera.zoom
        if rl.is_key_down(rl.KEY_LEFT) or rl.is_key_down(rl.KEY_A):
            self.camera.x -= pan_speed
        if rl.is_key_down(rl.KEY_RIGHT) or rl.is_key_down(rl.KEY_D):
            self.camera.x += pan_speed
        if rl.is_key_down(rl.KEY_UP) or rl.is_key_down(rl.KEY_W):
            self.camera.y -= pan_speed
        if rl.is_key_down(rl.KEY_DOWN) or rl.is_key_down(rl.KEY_S):
            self.camera.y += pan_speed

        # Mouse-wheel zoom: pivot around the cursor
        wheel = rl.get_mouse_wheel_move()
        if wheel != 0:
            factor = 1.1 if wheel > 0 else (1.0 / 1.1)
            mx = float(rl.get_mouse_x())
            my = float(rl.get_mouse_y())
            self._apply_zoom(factor, mx, my)

        # Keyboard zoom: pivot around screen centre
        center_x, center_y = self.width / 2.0, self.height / 2.0
        if rl.is_key_pressed(rl.KEY_EQUAL) or rl.is_key_pressed(rl.KEY_KP_ADD):
            self._apply_zoom(1.2, center_x, center_y)
        if rl.is_key_pressed(rl.KEY_MINUS) or rl.is_key_pressed(rl.KEY_KP_SUBTRACT):
            self._apply_zoom(1.0 / 1.2, center_x, center_y)

        # Resource overlay (one at a time)
        if rl.is_key_pressed(rl.KEY_ONE):
            self.cycle_overlay(WATER_CYCLE)
        if rl.is_key_pressed(rl.KEY_TWO):
            self.cycle_overlay(NUTRIENT_CYCLE)
        if rl.is_key_pressed(rl.KEY_FIVE):
            self.overlay = None if self.overlay == "light" else "light"
        if rl.is_key_pressed(rl.KEY_THREE):
            self.show_fire = not self.show_fire
        if rl.is_key_pressed(rl.KEY_FOUR):
            self.show_plants = not self.show_plants
        if rl.is_key_pressed(rl.KEY_M):
            self.show_memory = not self.show_memory

        mx, my = rl.get_mouse_x(), rl.get_mouse_y()
        inside = 0 <= mx < self.width and 25 < my < self.height
        self._mouse_tile = self.camera.screen_to_world(mx, my) if inside else None

        # Speed cap
        if rl.is_key_pressed(rl.KEY_COMMA):
            self.speed_index = max(0, self.speed_index - 1)
        if rl.is_key_pressed(rl.KEY_PERIOD):
            self.speed_index = min(len(SPEED_LEVELS) - 1, self.speed_index + 1)

        # Pause / step
        if rl.is_key_pressed(rl.KEY_SPACE):
            self.paused = not self.paused
        self.step_one = rl.is_key_pressed(rl.KEY_N)

        # Fullscreen toggle
        # Borderless rather than exclusive fullscreen: mode switching is unreliable under XWayland
        if rl.is_key_pressed(rl.KEY_F):
            rl.toggle_borderless_windowed()

        # Deselect
        if rl.is_key_pressed(rl.KEY_ESCAPE):
            self.selected_plant_id = None

    def cycle_overlay(self, cycle):
        """Step to the next overlay of `cycle` (from another overlay or off:
        its first mode after off)."""
        if self.overlay in cycle:
            self.overlay = cycle[(cycle.index(self.overlay) + 1) % len(cycle)]
        else:
            self.overlay = cycle[1]

    def wanted_layers(self) -> dict:
        """Frame layers the current overlay needs (SimRunner.set_layers)."""
        return {"water": self.overlay == "water",
                "nutrients": self.overlay == "nutrients",
                "light": self.overlay == "light"}

    def probe_tile(self):
        """Tile to read out under the cursor (SimRunner.set_probe), or None
        when no overlay is on."""
        return self._mouse_tile if self.overlay is not None else None

    def _trace_lines(self, snapshot):
        """Format the selected plant's recent instructions, cached per frame."""
        from plantbraingrid.brain_viewer import (OPCODES, NUM_OPCODES,
                                                  decode_instruction,
                                                  format_instruction)
        key = (snapshot["id"], len(snapshot["trace"]),
               snapshot["trace"][-1] if snapshot["trace"] else None, snapshot["memory"])
        if key == self._trace_key:
            return self._trace_history
        mem = snapshot["memory"]
        lines = []
        for ip, opcode in snapshot["trace"]:
            result = decode_instruction(mem, ip)
            if result is not None:
                name, args, _ = result
                formatted = format_instruction(name, args)
            else:
                op = opcode % NUM_OPCODES
                formatted = OPCODES.get(op, (f"UNK({op:02X})",))[0]
            lines.append((ip, formatted))
        self._trace_key = key
        self._trace_history = lines
        return lines

    def _draw_tile_texture(self, image: np.ndarray, screen_x: float, screen_y: float,
                           scale: float):
        """Upload an RGBA tile image and draw it with each tile scale px wide."""
        rows, cols = image.shape[:2]
        if rows == 0 or cols == 0:
            return
        if self._tile_texture_size != (cols, rows):
            if self._tile_texture is not None:
                rl.unload_texture(self._tile_texture)
            blank = rl.gen_image_color(cols, rows, rl.BLANK)
            self._tile_texture = rl.load_texture_from_image(blank)
            rl.unload_image(blank)
            self._tile_texture_size = (cols, rows)
        buffer = rl.ffi.from_buffer(image)
        rl.update_texture(self._tile_texture, rl.ffi.cast("void *", buffer))
        rl.draw_texture_pro(self._tile_texture,
                            rl.Rectangle(0, 0, cols, rows),
                            rl.Rectangle(screen_x, screen_y, cols * scale, rows * scale),
                            rl.Vector2(0, 0), 0.0, rl.WHITE)

    @property
    def max_ticks_per_second(self) -> float:
        """Current speed cap for the runner (0 = uncapped)."""
        return SPEED_LEVELS[self.speed_index] or 0.0

    def visible_rect(self, world, margin: float = 0.15):
        """Viewport (x, y, w, h, stride) to request from the runner: the
        visible tiles plus a margin, so panning does not expose missing edges
        while the next frame is on its way. When a tile is smaller than a
        pixel, stride > 1 samples every stride-th tile, so a frame never holds
        many more tiles than the screen has pixels."""
        scale = self.camera.zoom * self.camera.cell_size
        stride = max(1, math.ceil(1.0 / scale - 1e-9))
        vis_w = self.width / scale
        vis_h = self.height / scale
        mx, my = int(vis_w * margin) + 2, int(vis_h * margin) + 2
        x0 = max(0, int(self.camera.x) - mx)
        y0 = max(0, int(self.camera.y) - my)
        x1 = min(world.width(), int(self.camera.x + vis_w) + 2 + mx)
        y1 = min(world.height(), int(self.camera.y + vis_h) + 2 + my)
        return x0, y0, max(0, x1 - x0), max(0, y1 - y0), stride

    def _supply_for(self, world, x, y, rows, cols, stride=1):
        """Coloured supply overlay for every stride-th tile of a rectangle,
        cached (supply is static). World.supply_view is safe while the
        runner ticks."""
        ov = OVERLAYS[self.overlay]
        key = (self.overlay, x, y, rows, cols, stride)
        if key != self._supply_key:
            top = ov.scale(_config(), None)[0]
            values = world.supply_view(x, y, cols * stride, rows * stride, stride)[ov.key]
            out = np.empty((rows, cols, 3), dtype=np.uint8)
            out[...] = overlay_image(np.zeros(1, np.float32), top, ov.ramp)[0]
            # The rectangle may run past the world edge
            out[:values.shape[0], :values.shape[1]] = overlay_image(values, top, ov.ramp)
            self._supply_rgb = out
            self._supply_key = key
        return self._supply_rgb

    def _overlay_for(self, frame, world, r0, r1, c0, c1):
        """RGB background for the visible part of a frame, or None."""
        if self.overlay is None:
            return None
        ov = OVERLAYS[self.overlay]
        st = frame.stride
        if ov.supply:
            return self._supply_for(world, frame.x + c0 * st, frame.y + r0 * st,
                                    r1 - r0, c1 - c0, st)
        values = getattr(frame, ov.key)
        if values is None:     # requested; arrives with the next frame
            return None
        season = _season(frame.season_index)
        top = ov.scale(_config(), season)[0]
        mult = season.light_mult if (ov.key == "light" and season is not None) else 1.0
        return overlay_image(values[r0:r1, c0:c1], top, ov.ramp, mult)

    def render(self, frame, world):
        """Draw one frame published by a SimRunner.

        Reads nothing from the simulation except the world's size and the
        static supply maps, so it never waits for, or slows down, the
        simulation.
        """
        # Sync every frame so fullscreen toggle and resize are always reflected
        self.width = rl.get_render_width()
        self.height = rl.get_render_height()

        scale = self.camera.zoom * self.camera.cell_size
        cell_px = max(1, int(scale))
        detailed = cell_px >= DETAILED_PLANTS_MIN_PX

        rl.begin_drawing()
        rl.clear_background(rl.Color(*BACKGROUND_COLOR, 255))

        if frame is not None and frame.width > 0 and frame.height > 0:
            # Only the part of the frame that is on screen gets composed.
            # Array index (r, c) is tile (frame.x + c*stride, frame.y + r*stride).
            st = frame.stride
            c0 = max(0, (int(self.camera.x) - frame.x) // st)
            r0 = max(0, (int(self.camera.y) - frame.y) // st)
            c1 = min(frame.plant_id.shape[1],
                     (int(self.camera.x + self.width / scale) + 2 - frame.x) // st + 1)
            r1 = min(frame.plant_id.shape[0],
                     (int(self.camera.y + self.height / scale) + 2 - frame.y) // st + 1)
            if c1 > c0 and r1 > r0:
                view = {
                    "plant_id": frame.plant_id[r0:r1, c0:c1],
                    "cell_type": frame.cell_type[r0:r1, c0:c1],
                    "fire_ticks": frame.fire_ticks[r0:r1, c0:c1],
                }
                wx0, wy0 = frame.x + c0 * st, frame.y + r0 * st
                background = self._overlay_for(frame, world, r0, r1, c0, c1)
                draw_detailed = detailed and st == 1
                image = compose_tile_image(view, background=background,
                                           show_plants=self.show_plants and not draw_detailed,
                                           show_fire=self.show_fire and not draw_detailed)
                tile_scale = scale * st
                if draw_detailed:
                    image = compose_detailed_image(view, image, cell_px,
                                                   show_plants=self.show_plants,
                                                   show_fire=self.show_fire)
                    tile_scale = scale / cell_px
                sx0, sy0 = self.camera.world_to_screen(wx0, wy0)
                self._draw_tile_texture(image, sx0, sy0, tile_scale)

        snapshot = frame.selected if frame is not None else None
        if snapshot is not None and snapshot["alive"]:
            outline = rl.Color(255, 255, 0, 240)
            for _type, x, y, _enabled in snapshot["cells"]:
                sx, sy = self.camera.world_to_screen(x, y)
                rl.draw_rectangle_lines(int(sx), int(sy), cell_px, cell_px, outline)

        self._draw_ui(frame)
        rl.end_drawing()

    def _draw_mono(self, text: str, x: int, y: int, size: int, color):
        """Draw text using the loaded monospaced font, or fall back to the default font."""
        if self._mono_font is not None:
            rl.draw_text_ex(self._mono_font, text,
                            rl.Vector2(float(x), float(y)),
                            float(size), 0.0, color)
        else:
            rl.draw_text(text, x, y, size, color)

    def _draw_ui(self, frame):
        """Draw UI overlay."""
        if frame is None:
            status = "Starting...  "
        else:
            status = f"Tick: {frame.tick}  Plants: {frame.plant_count}  "
            if not frame.paused:
                status += f"{frame.ticks_per_second:.0f} ticks/s  "
            cap = SPEED_LEVELS[self.speed_index]
            status += f"Cap: {cap if cap else 'none'} (,/.)  "
        status += f"Zoom: {self.camera.zoom:.1f}x  "
        if self.paused:
            status += "[PAUSED]  "
        status += ("1:Water 2:Nutrients 5:Light 3:Fire 4:Plants  M:Memory  Space:Pause  "
                   "N:Step  F:Fullscreen")

        rl.draw_rectangle(0, 0, self.width, 25, rl.Color(0, 0, 0, 180))
        rl.draw_text(status, 10, 5, 16, rl.Color(255, 255, 255, 255))
        if frame is not None and frame.error:
            rl.draw_text(f"Simulation stopped: {frame.error}", 10, 30, 16, rl.Color(255, 80, 80, 255))
        if frame is None:
            return

        self._draw_season_box(frame.season_index)
        if self.overlay is not None:
            top = self._draw_legend(frame)
            self._draw_tile_readout(frame, top)

        snapshot = frame.selected
        if snapshot is not None and snapshot["alive"]:
            self._draw_plant_info(snapshot)
            if self.show_memory:
                mem_bottom = self._draw_memory_panel(snapshot)
                self._draw_trace_panel(mem_bottom + 6, self._trace_lines(snapshot))

    def _draw_legend(self, frame) -> int:
        """Colour scale of the current overlay, bottom left; returns its top y."""
        ov = OVERLAYS[self.overlay]
        season = _season(frame.season_index)
        top, unit, note = ov.scale(_config(), season)
        pw, ph = 250, 66
        px, py = 10, self.height - ph - 10
        rl.draw_rectangle(px, py, pw, ph, rl.Color(0, 0, 0, 230))
        rl.draw_rectangle_lines(px, py, pw, ph, rl.Color(180, 180, 180, 255))
        title = f"{ov.title}  ({unit})"
        rl.draw_text(title, px + 6, py + 5, 14, rl.Color(255, 255, 255, 255))
        bx, by, bw, bh = px + 8, py + 23, pw - 16, 12
        steps = 48
        for i in range(steps):
            c = ov.ramp[int(i * 255 / (steps - 1))]
            x0 = bx + bw * i // steps
            x1 = bx + bw * (i + 1) // steps
            rl.draw_rectangle(x0, by, x1 - x0, bh, rl.Color(int(c[0]), int(c[1]), int(c[2]), 255))
        rl.draw_rectangle_lines(bx, by, bw, bh, rl.Color(120, 120, 120, 255))
        label = rl.Color(220, 220, 220, 255)
        def fmt(v):
            return f"{v:.3g}"
        top_text = fmt(top) + ("+" if ov.key != "light" else "")
        rl.draw_text("0", bx, by + bh + 2, 12, label)
        mid = fmt(top / 2)
        rl.draw_text(mid, bx + bw // 2 - rl.measure_text(mid, 12) // 2, by + bh + 2, 12, label)
        rl.draw_text(top_text, bx + bw - rl.measure_text(top_text, 12), by + bh + 2, 12, label)
        rl.draw_text(note, px + 6, py + ph - 14, 11, rl.Color(170, 170, 170, 255))
        return py

    def _draw_tile_readout(self, frame, bottom: int):
        """Soil and light of the tile under the cursor (Frame.probe), above
        the legend."""
        p = frame.probe
        if p is None:
            return
        season = _season(frame.season_index)
        wm = season.water_mult if season is not None else 1.0
        nm = season.nutrient_mult if season is not None else 1.0
        lm = season.light_mult if season is not None else 1.0
        lines = [f"Tile ({p['x']}, {p['y']})"]
        if p["plant_id"]:
            try:
                from _plantbraingrid import CellType
                name = CellType(p["cell_type"]).name
            except (ImportError, ValueError):
                name = str(p["cell_type"])
            lines[0] += f"  plant #{p['plant_id']} {name}"
        lines.append(f"Water:     {p['water']:6.1f}  supply {p['water_supply']:.3f}/t (x{wm:.1f})")
        lines.append(f"Nutrients: {p['nutrients']:6.1f}  supply {p['nutrient_supply']:.3f}/t (x{nm:.1f})")
        if "shade" in p:
            lines.append(f"Shade:     {p['shade']:4d} pts  small {p['light']:.2f}  "
                         f"big {p['big_leaf_light']:.2f}  (x{lm:.1f} light)")
        else:
            lines.append(f"Light:     {p['light']:.2f} x {lm:.1f} = {p['light'] * lm:.2f}")
        pw, ph = 340, 8 + 16 * len(lines)
        px, py = 10, bottom - ph - 6
        rl.draw_rectangle(px, py, pw, ph, rl.Color(0, 0, 0, 230))
        rl.draw_rectangle_lines(px, py, pw, ph, rl.Color(180, 180, 180, 255))
        colors = [(255, 255, 255), (110, 170, 255), (215, 140, 210), (230, 225, 150)]
        for i, (line, c) in enumerate(zip(lines, colors)):
            self._draw_mono(line, px + 6, py + 4 + 16 * i, 13, rl.Color(*c, 255))

    def _draw_season_box(self, season_index):
        """Draw a box showing the current season and its multipliers."""
        season = _season(season_index)
        if season is None:
            return

        panel_width = 200
        panel_height = 78
        panel_x = self.width - panel_width - 10
        panel_y = self.height - panel_height - 10

        rl.draw_rectangle(panel_x, panel_y, panel_width, panel_height,
                          rl.Color(0, 0, 0, 230))
        rl.draw_rectangle_lines(panel_x, panel_y, panel_width, panel_height,
                                rl.Color(180, 180, 180, 255))

        y = panel_y + 5
        rl.draw_text(f"Season: {season.name}", panel_x + 5, y, 14,
                     rl.Color(255, 255, 255, 255))
        y += 18
        rl.draw_text(f"Light:            x{season.light_mult:.1f}", panel_x + 5, y, 13,
                     rl.Color(255, 255, 100, 255))
        y += 16
        rl.draw_text(f"Water supply:     x{season.water_mult:.1f}", panel_x + 5, y, 13,
                     rl.Color(100, 150, 255, 255))
        y += 16
        rl.draw_text(f"Nutrient supply:  x{season.nutrient_mult:.1f}", panel_x + 5, y, 13,
                     rl.Color(200, 130, 200, 255))

    def _draw_plant_info(self, plant):
        """Draw info panel for the selected plant (a frame's snapshot dict)."""
        try:
            from _plantbraingrid import CellType
        except ImportError:
            return

        # Count each cell type
        type_counts = {}
        for t, _x, _y, _enabled in plant["cells"]:
            t = CellType(t)
            type_counts[t] = type_counts.get(t, 0) + 1

        cell_type_names = [
            (CellType.Primary,       "Primary",        (180, 100, 40)),
            (CellType.SmallLeaf,     "SmallLeaf",      (34, 139, 34)),
            (CellType.BigLeaf,       "BigLeaf",        (0, 100, 0)),
            (CellType.FiberRoot,     "FiberRoot",      (139, 90, 43)),
            (CellType.TapRoot,       "TapRoot",        (110, 55, 90)),
            (CellType.Anther,        "Anther",          (255, 220, 50)),
            (CellType.Bark,          "Bark",            (101, 67, 33)),
            (CellType.Thorn,         "Thorn",          (128, 128, 128)),
            (CellType.FireStarter,   "FireStarter",    (255, 69, 0)),
            (CellType.StoreEnergy,   "StoreEnergy",    (255, 200, 50)),
            (CellType.StoreWater,    "StoreWater",     (50, 150, 255)),
            (CellType.StoreNutrients,"StoreNutrients", (180, 120, 60)),
            (CellType.Haustorium,    "Haustorium",     (200, 0, 0)),
        ]
        present = [(name, color, type_counts[ct]) for ct, name, color in cell_type_names if ct in type_counts]

        # Environment, from the cells' cached shade and exposure
        env_lines = []
        leaf_light = [v for v in plant.get("cell_light", []) if v is not None]
        if leaf_light:
            shaded = sum(1 for v in leaf_light if v < 1.0)
            env_lines.append(f"Leaf light: {sum(leaf_light) / len(leaf_light):.2f}, "
                             f"{shaded}/{len(leaf_light)} shaded")
            leaf_shade = [v for v in plant.get("cell_shade", []) if v is not None]
            if leaf_shade:
                env_lines.append(f"Leaf shade: {sum(leaf_shade) / len(leaf_shade):.1f} pts "
                                 f"(max {max(leaf_shade)})")
        factors = plant.get("cell_water_factor", [])
        if factors:
            env_lines.append(f"Water upkeep: x{sum(factors) / len(factors):.2f} (open sides)")

        panel_width = 240
        # Header (id, age, cells, resources) + environment + one row per present cell type
        panel_height = 5 + 20 + 18 * 4 + 8 + 16 * len(env_lines) + 16 * len(present) + 8
        panel_x = self.width - panel_width - 10
        panel_y = 35

        rl.draw_rectangle(panel_x, panel_y, panel_width, panel_height,
                         rl.Color(0, 0, 0, 230))
        rl.draw_rectangle_lines(panel_x, panel_y, panel_width, panel_height,
                               rl.Color(255, 255, 0, 255))

        y = panel_y + 5
        rl.draw_text(f"Plant #{plant['id']}", panel_x + 5, y, 16, rl.Color(255, 255, 255, 255))
        y += 20
        rl.draw_text(f"Age: {plant['age']}  Cells: {len(plant['cells'])}", panel_x + 5, y, 14, rl.Color(200, 200, 200, 255))
        y += 18
        rl.draw_text(f"Energy:    {plant['energy']:.1f}", panel_x + 5, y, 14, rl.Color(255, 255, 100, 255))
        y += 18
        rl.draw_text(f"Water:     {plant['water']:.1f}", panel_x + 5, y, 14, rl.Color(100, 150, 255, 255))
        y += 18
        rl.draw_text(f"Nutrients: {plant['nutrients']:.1f}", panel_x + 5, y, 14, rl.Color(200, 130, 200, 255))
        y += 22
        for line in env_lines:
            rl.draw_text(line, panel_x + 5, y, 13, rl.Color(220, 220, 170, 255))
            y += 16

        rl.draw_text("Cell types:", panel_x + 5, y, 13, rl.Color(180, 180, 180, 255))
        y += 16
        for name, color, count in present:
            rl.draw_text(f"  {name}: {count}", panel_x + 5, y, 13,
                        rl.Color(color[0], color[1], color[2], 255))
            y += 16

    def _draw_memory_panel(self, plant):
        """Draw a hex-dump panel of the selected plant's brain memory."""
        mem = plant["memory"]
        ip = plant["ip"]
        halted = plant["halted"]

        font_size = 14
        row_height = 14
        bytes_per_row = 16
        visible_rows = 32
        panel_width = 420   # "XXXX: XX XX ... [XX] ... XX" × 16 at font_size=12
        panel_x = 10
        panel_y = 35
        header_height = 18

        total_rows = (len(mem) + bytes_per_row - 1) // bytes_per_row
        ip_row = ip // bytes_per_row

        # Keep the IP row within the visible window (one-third from top)
        start_row = max(0, ip_row - visible_rows // 3)
        start_row = min(start_row, max(0, total_rows - visible_rows))
        end_row = min(total_rows, start_row + visible_rows)

        panel_height = header_height + 4 + row_height * (end_row - start_row) + 4

        rl.draw_rectangle(panel_x, panel_y, panel_width, panel_height,
                          rl.Color(0, 0, 0, 230))
        rl.draw_rectangle_lines(panel_x, panel_y, panel_width, panel_height,
                                rl.Color(80, 180, 80, 255))

        # Header
        ip_label = "HALTED" if halted else f"IP=0x{ip:04X}"
        header = f"Brain memory  {ip_label}  ({len(mem)} bytes)"
        self._draw_mono(header, panel_x + 5, panel_y + 4, font_size,
                        rl.Color(100, 255, 100, 255))

        y = panel_y + header_height + 2
        for row in range(start_row, end_row):
            offset = row * bytes_per_row
            is_ip_row = (row == ip_row)

            if is_ip_row:
                rl.draw_rectangle(panel_x + 1, y, panel_width - 2, row_height,
                                  rl.Color(60, 60, 0, 255))

            # Build hex string for this row
            parts = [f"{offset:04X}: "]
            for col in range(bytes_per_row):
                if col == 8:
                    parts.append(" ")
                idx = offset + col
                if idx < len(mem):
                    byte = mem[idx]
                    if idx == ip:
                        parts.append(f"[{byte:02X}]")
                    else:
                        parts.append(f"{byte:02X} ")
                else:
                    parts.append("   ")

            line = "".join(parts)
            color = (rl.Color(255, 255, 80, 255) if is_ip_row
                     else rl.Color(160, 220, 160, 255))
            self._draw_mono(line, panel_x + 5, y, font_size, color)
            y += row_height

        # Scroll indicator if there are rows outside the visible window
        if total_rows > visible_rows:
            shown_pct = f"rows {start_row*16:#06x}–{(end_row-1)*16+15:#06x}"
            self._draw_mono(shown_pct, panel_x + 5, y + 1, font_size,
                            rl.Color(100, 140, 100, 255))

        return panel_y + panel_height

    def _draw_trace_panel(self, top_y: int, trace):
        """Draw execution trace below the memory panel (newest instruction at bottom)."""
        if not trace:
            return

        font_size = 12
        row_height = 14
        panel_width = 420   # same width as memory panel
        panel_x = 10
        panel_y = top_y
        header_height = 18

        # How many rows fit between top_y and the bottom of the screen
        available_px = self.height - panel_y - 4
        visible_rows = max(1, (available_px - header_height - 8) // row_height)

        history = trace[-visible_rows:]
        n_rows = len(history)
        panel_height = header_height + 4 + row_height * n_rows + 4

        rl.draw_rectangle(panel_x, panel_y, panel_width, panel_height,
                          rl.Color(0, 0, 0, 230))
        rl.draw_rectangle_lines(panel_x, panel_y, panel_width, panel_height,
                                rl.Color(80, 180, 80, 255))

        total = len(trace)
        header = f"Trace  ({total} steps)"
        self._draw_mono(header, panel_x + 5, panel_y + 4, font_size,
                        rl.Color(100, 255, 100, 255))

        y = panel_y + header_height + 2
        for i, (ip, formatted) in enumerate(history):
            is_last = (i == n_rows - 1)
            if is_last:
                rl.draw_rectangle(panel_x + 1, y, panel_width - 2, row_height,
                                  rl.Color(60, 60, 0, 255))
            line = f"{ip:04X}  {formatted}"
            color = (rl.Color(255, 255, 80, 255) if is_last
                     else rl.Color(160, 220, 160, 255))
            self._draw_mono(line, panel_x + 5, y, font_size, color)
            y += row_height

        if total > visible_rows:
            note = f"(+{total - visible_rows} earlier)"
            self._draw_mono(note, panel_x + 5, y + 1, font_size,
                            rl.Color(100, 140, 100, 255))

    def select_plant_at(self, screen_x: int, screen_y: int, frame) -> Optional[int]:
        """Select the plant whose cell is under a screen position, read from a
        frame (tiles outside the frame select nothing)."""
        world_x, world_y = self.camera.screen_to_world(screen_x, screen_y)
        self.selected_plant_id = None
        if frame is not None and frame.x <= world_x < frame.x + frame.width \
                and frame.y <= world_y < frame.y + frame.height:
            c = (world_x - frame.x) // frame.stride
            r = (world_y - frame.y) // frame.stride
            pid = int(frame.plant_id[r, c])
            self.selected_plant_id = pid or None
        return self.selected_plant_id


def run_viewer(sim, title: str = "PlantBrainGrid", fullscreen: bool = False,
               paused: bool = True, autosave_every: int = 0,
               autosave_dir: str = "sim_backup", center=None, on_frame=None,
               max_ticks_per_second: float = 0.0):
    """Open a window and run `sim` on a SimRunner until the window closes.

    The simulation ticks on its own C++ thread at full speed (or capped at
    max_ticks_per_second); the window draws the latest published frame at up
    to 60 fps. Neither waits for the other. `on_frame(frame)` is called for
    each new frame (for logging). Returns the last frame seen.
    """
    from _plantbraingrid import SimRunner

    world = sim.world()
    vis = Visualizer(1280, 720, title)
    vis.initialize(fullscreen=fullscreen)
    cx, cy = center if center is not None else (world.width() // 2, world.height() // 2)
    scale = vis.camera.zoom * vis.camera.cell_size
    vis.camera.x = cx - vis.width / (2 * scale)
    vis.camera.y = cy - vis.height / (2 * scale)
    vis.paused = paused
    if max_ticks_per_second > 0:
        vis.speed_index = min(range(len(SPEED_LEVELS) - 1),
                              key=lambda i: abs(SPEED_LEVELS[i] - max_ticks_per_second))

    runner = SimRunner(sim)
    runner.set_paused(paused)
    speed = vis.max_ticks_per_second
    runner.set_max_ticks_per_second(speed)
    if autosave_every > 0:
        runner.set_autosave(autosave_every, autosave_dir)
    runner.set_viewport(*vis.visible_rect(world))
    runner.start()

    frame = None
    last_sequence = -1
    was_paused = paused
    try:
        while not vis.should_close():
            vis.handle_input()
            if vis.paused != was_paused:
                runner.set_paused(vis.paused)
                was_paused = vis.paused
            if vis.step_one:
                runner.step(1)
            if vis.max_ticks_per_second != speed:
                speed = vis.max_ticks_per_second
                runner.set_max_ticks_per_second(speed)
            if rl.is_mouse_button_pressed(rl.MOUSE_BUTTON_LEFT) and rl.get_mouse_y() > 25:
                vis.select_plant_at(rl.get_mouse_x(), rl.get_mouse_y(), frame)
            runner.set_selected(vis.selected_plant_id or 0)
            runner.set_viewport(*vis.visible_rect(world))
            runner.set_layers(**vis.wanted_layers())
            probe = vis.probe_tile()
            runner.set_probe(*(probe if probe is not None else (-1, -1)))

            latest = runner.latest_frame()
            if latest is not None:
                frame = latest
                if on_frame is not None and frame.sequence != last_sequence:
                    on_frame(frame)
                last_sequence = frame.sequence
            vis.render(frame, world)
    finally:
        runner.stop()
        vis.close()
    return frame
