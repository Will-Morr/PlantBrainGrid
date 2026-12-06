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

WATER_COLOR = (0, 100, 200, 100)
NUTRIENT_COLOR = (139, 69, 19, 100)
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


def _blend(pixels: np.ndarray, color, alpha) -> np.ndarray:
    """Alpha-blend `color` over uint8 RGB `pixels`; alpha is 0-255 (scalar or per pixel)."""
    a = np.asarray(alpha, dtype=np.uint16)
    if a.ndim:
        a = a[:, None]
    c = np.asarray(color, dtype=np.uint16)
    out = (pixels.astype(np.uint16) * (255 - a) + c * a + 127) // 255
    return out.astype(np.uint8)


def compose_tile_image(view, show_water=False, show_nutrients=False,
                       show_plants=True, show_fire=True, terrain=None) -> np.ndarray:
    """Render a World.view() dict to an RGBA image, one pixel per tile.

    Layers, bottom to top: background, water, nutrients, plant cells, fire.
    Overlays are alpha-blended the way the per-tile renderer draws them.
    `terrain` may be an RGB image from an earlier call with the same view
    rectangle and plants and fire off (terrain never changes), which skips
    the first three layers. Returns a C-contiguous uint8 array of shape
    (rows, cols, 4).
    """
    shape = view["water"].shape
    out = np.empty(shape + (4,), dtype=np.uint8)
    out[..., 3] = 255
    rgb = out[..., :3]
    if terrain is not None:
        rgb[...] = terrain
        show_water = show_nutrients = False
    else:
        rgb[...] = BACKGROUND_COLOR

    # Terrain layers cover most tiles, so blend the whole image (alpha 0
    # leaves a pixel unchanged) instead of gathering by mask.
    def terrain_alpha(level):
        return np.clip(level * 100.0, 0.0, 255.0).astype(np.uint16)[..., None]

    if show_water or show_nutrients:
        acc = rgb.astype(np.uint16)
        for on, key, color in ((show_water, "water", (0, 100, 200)),
                               (show_nutrients, "nutrients", (139, 69, 19))):
            if on:
                a = terrain_alpha(view[key])
                acc = (acc * (255 - a) + np.asarray(color, dtype=np.uint16) * a + 127) // 255
        rgb[...] = acc
    if show_plants:
        m = view["plant_id"] != 0
        rgb[m] = _PALETTE[view["cell_type"][m]]
    if show_fire:
        m = view["fire_ticks"] > 0
        if m.any():
            rgb[m] = _blend(rgb[m], FIRE_COLOR[:3], FIRE_COLOR[3])
    return out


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
        self.show_water = False
        self.show_nutrients = False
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
        self._terrain_key = None
        self._terrain_rgb = None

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

        # Toggle overlays
        if rl.is_key_pressed(rl.KEY_ONE):
            self.show_water = not self.show_water
        if rl.is_key_pressed(rl.KEY_TWO):
            self.show_nutrients = not self.show_nutrients
        if rl.is_key_pressed(rl.KEY_THREE):
            self.show_fire = not self.show_fire
        if rl.is_key_pressed(rl.KEY_FOUR):
            self.show_plants = not self.show_plants
        if rl.is_key_pressed(rl.KEY_M):
            self.show_memory = not self.show_memory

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

    def _terrain_for(self, world, x, y, rows, cols, stride=1):
        """Blended water/nutrient layer for every stride-th tile of a rectangle,
        cached (terrain is static)."""
        if not (self.show_water or self.show_nutrients):
            return None
        key = (x, y, rows, cols, stride, self.show_water, self.show_nutrients)
        if key != self._terrain_key:
            t = world.terrain_view(x, y, cols * stride, rows * stride)
            view = {"water": t["water"][::stride, ::stride][:rows, :cols],
                    "nutrients": t["nutrients"][::stride, ::stride][:rows, :cols]}
            rgb = compose_tile_image(
                view, show_water=self.show_water, show_nutrients=self.show_nutrients,
                show_plants=False, show_fire=False)[..., :3]
            # Pad if the rectangle ran past the world edge
            out = np.empty((rows, cols, 3), dtype=np.uint8)
            out[...] = BACKGROUND_COLOR
            out[:rgb.shape[0], :rgb.shape[1]] = rgb
            self._terrain_rgb = out
            self._terrain_key = key
        return self._terrain_rgb

    def render(self, frame, world):
        """Draw one frame published by a SimRunner.

        Reads nothing from the simulation except the world's size and static
        terrain, so it never waits for, or slows down, the simulation.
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
                rows, cols = r1 - r0, c1 - c0
                view = {
                    "plant_id": frame.plant_id[r0:r1, c0:c1],
                    "cell_type": frame.cell_type[r0:r1, c0:c1],
                    "fire_ticks": frame.fire_ticks[r0:r1, c0:c1],
                    "water": np.empty((rows, cols), dtype=np.float32),  # shape only
                }
                wx0, wy0 = frame.x + c0 * st, frame.y + r0 * st
                terrain = self._terrain_for(world, wx0, wy0, rows, cols, st)
                draw_detailed = detailed and st == 1
                image = compose_tile_image(view,
                                           show_plants=self.show_plants and not draw_detailed,
                                           show_fire=self.show_fire and not draw_detailed,
                                           terrain=terrain)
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
        status += "1:Water 2:Nutrients 3:Fire 4:Plants  M:Memory  Space:Pause  N:Step  F:Fullscreen"

        rl.draw_rectangle(0, 0, self.width, 25, rl.Color(0, 0, 0, 180))
        rl.draw_text(status, 10, 5, 16, rl.Color(255, 255, 255, 255))
        if frame is not None and frame.error:
            rl.draw_text(f"Simulation stopped: {frame.error}", 10, 30, 16, rl.Color(255, 80, 80, 255))
        if frame is None:
            return

        self._draw_season_box(frame.season_index)

        snapshot = frame.selected
        if snapshot is not None and snapshot["alive"]:
            self._draw_plant_info(snapshot)
            if self.show_memory:
                mem_bottom = self._draw_memory_panel(snapshot)
                self._draw_trace_panel(mem_bottom + 6, self._trace_lines(snapshot))

    def _draw_season_box(self, season_index):
        """Draw a box showing the current season and its multipliers."""
        try:
            from _plantbraingrid import get_config
        except ImportError:
            return

        cfg = get_config()
        if not cfg.seasons:
            return

        season = cfg.seasons[min(season_index, len(cfg.seasons) - 1)]

        panel_width = 170
        panel_height = 78
        panel_x = self.width - panel_width - 10
        panel_y = self.height - panel_height - 10

        rl.draw_rectangle(panel_x, panel_y, panel_width, panel_height,
                          rl.Color(0, 0, 0, 200))
        rl.draw_rectangle_lines(panel_x, panel_y, panel_width, panel_height,
                                rl.Color(180, 180, 180, 255))

        y = panel_y + 5
        rl.draw_text(f"Season: {season.name}", panel_x + 5, y, 14,
                     rl.Color(255, 255, 255, 255))
        y += 18
        rl.draw_text(f"Light:     x{season.light_mult:.1f}", panel_x + 5, y, 13,
                     rl.Color(255, 255, 100, 255))
        y += 16
        rl.draw_text(f"Water:     x{season.water_mult:.1f}", panel_x + 5, y, 13,
                     rl.Color(100, 150, 255, 255))
        y += 16
        rl.draw_text(f"Nutrients: x{season.nutrient_mult:.1f}", panel_x + 5, y, 13,
                     rl.Color(139, 100, 80, 255))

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

        panel_width = 220
        # Header (id, age, cells, resources) + one row per present cell type
        panel_height = 5 + 20 + 18 * 4 + 8 + 16 * len(present) + 8
        panel_x = self.width - panel_width - 10
        panel_y = 35

        rl.draw_rectangle(panel_x, panel_y, panel_width, panel_height,
                         rl.Color(0, 0, 0, 200))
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
        rl.draw_text(f"Nutrients: {plant['nutrients']:.1f}", panel_x + 5, y, 14, rl.Color(139, 100, 80, 255))
        y += 22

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
                          rl.Color(0, 0, 0, 210))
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
                          rl.Color(0, 0, 0, 210))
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
