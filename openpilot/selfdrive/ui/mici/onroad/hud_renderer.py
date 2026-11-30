import math
import time
import raylib_nb as rl
from dataclasses import dataclass
from openpilot.common.constants import CV
from openpilot.selfdrive.ui.mici.onroad import DIMMED_ICON_ALPHA, glow_highlight_texture
from openpilot.selfdrive.ui.mici.onroad.status import StatusFade, lerp_color
from openpilot.selfdrive.ui.mici.onroad.torque_bar import TorqueBar
from openpilot.selfdrive.ui.ui_state import ui_state, UIStatus, ChestnutState
from openpilot.system.ui.lib.application import gui_app, FontWeight
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget
from openpilot.common.filter_simple import FirstOrderFilter
import numpy as np
from openpilot.system.ui.lib.polygon import draw_polygon


# Constants
SET_SPEED_NA = 255
KM_TO_MILE = 0.621371
CRUISE_DISABLED_CHAR = '–'

SET_SPEED_PERSISTENCE = 2.5  # seconds
FIXED_STEER_RATIO_PARAM = "FixedSteerRatio"
FIXED_STEER_RATIO_ENABLED_PARAM = "FixedSteerRatioEnabled"
FIXED_STEER_RATIO_BASE_PARAM = "FixedSteerRatioBase"
FIXED_STEER_RATIO_REFRESH_INTERVAL = 0.5
STEER_RATIO_STEP = 0.1
STEER_RATIO_ABSOLUTE_MAX = 23.33
STEER_RATIO_MIN_FACTOR = 0.75
STEER_RATIO_MAX_FACTOR = 1.25
STEER_RATIO_MAX_ADJUST_SPEED = 0.1
SPEEDOMETER_LONG_TOUCH_SECONDS = 0.65
SPEEDOMETER_TOUCH_SLOP = 40
WHEEL_SIZE = 52
WHEEL_WHITE = rl.Color(255, 255, 255, 255)
WHEEL_GREEN = rl.Color(0, 255, 64, 255)
WHEEL_ORANGE = rl.Color(255, 115, 0, 255)


SPEAKER_H = 26  # px: narrator voice icon beside the speedometer
SPEAKER_ON = rl.Color(255, 255, 255, 235)
SPEAKER_MUTED = rl.Color(255, 60, 60, 255)


def speaker_polygons(x: float, y: float, h: float) -> list[np.ndarray]:
  """Small speaker (box, cone, two sound waves) with its top-left at (x, y), h tall. Screen coordinates."""
  cy = y + h / 2
  body = np.array([(x, cy - h * 0.18), (x + h * 0.22, cy - h * 0.18), (x + h * 0.50, cy - h * 0.46),
                   (x + h * 0.50, cy + h * 0.46), (x + h * 0.22, cy + h * 0.18), (x, cy + h * 0.18)])
  polys = [body]
  ang = np.linspace(-0.85, 0.85, 12)
  for r in (h * 0.30, h * 0.52):  # sound waves: arc bands centred on the cone
    w = h * 0.09
    outer = np.stack([x + h * 0.50 + (r + w) * np.cos(ang), cy + (r + w) * np.sin(ang)], axis=1)
    inner = np.stack([x + h * 0.50 + r * np.cos(ang[::-1]), cy + r * np.sin(ang[::-1])], axis=1)
    polys.append(np.concatenate([outer, inner]))
  return polys


@dataclass(frozen=True)
class FontSizes:
  current_speed: int = 176
  speed_unit: int = 66
  max_speed: int = 36
  set_speed: int = 112


@dataclass(frozen=True)
class Colors:
  WHITE = rl.WHITE
  WHITE_TRANSLUCENT = rl.Color(255, 255, 255, 200)


FONT_SIZES = FontSizes()
COLORS = Colors()


class HudRenderer(Widget):
  def __init__(self):
    super().__init__()
    """Initialize the HUD renderer."""
    self.is_cruise_set: bool = False
    self.is_cruise_available: bool = True
    self.set_speed: float = SET_SPEED_NA
    self.voice_muted: bool | None = None  # narrator voice: None hides the speaker icon (voice off in settings)
    self.speaker_tap_rect: rl.Rectangle | None = None  # where a tap toggles the voice: the speed and the speaker icon
    self.icon_slot = rl.Vector2(0, 0)  # where the next small status icon goes: right of the speaker (blind-spot camera)
    self._set_speed_changed_time: float = 0
    self.speed: float = 0.0
    self.v_ego_cluster_seen: bool = False
    self._engaged: bool = False
    self._chestnut_fade_time: float = 0

    self._can_draw_top_icons = True
    self._show_wheel_critical = False
    self._speedometer_centered = False
    self._speedometer_touch_start: tuple[float, float, float] | None = None
    self._speedometer_touch_toggled = False

    self._font_bold: rl.Font = gui_app.font(FontWeight.BOLD)
    self._font_medium: rl.Font = gui_app.font(FontWeight.MEDIUM)
    self._font_semi_bold: rl.Font = gui_app.font(FontWeight.SEMI_BOLD)
    self._font_display: rl.Font = gui_app.font(FontWeight.DISPLAY)

    self._torque_bar = TorqueBar()

    self._txt_wheel: rl.Texture = gui_app.texture('icons_mici/wheel.png', WHEEL_SIZE, WHEEL_SIZE)
    self._txt_wheel_highlight = glow_highlight_texture('icons_mici/wheel.png', WHEEL_SIZE)
    self._txt_chestnut: rl.Texture = gui_app.texture('icons_mici/chestnut.png', 48, 36)
    self._txt_chestnut_green: rl.Texture = gui_app.texture('icons_mici/chestnut_green.png', 48, 36)
    self._txt_chestnut_orange: rl.Texture = gui_app.texture('icons_mici/chestnut_orange.png', 61, 36)
    self._chestnut_icon: rl.Texture | None = None
    self._status = StatusFade(0.1)
    self._wheel_critical_filter = FirstOrderFilter(0, 0.1, 1 / gui_app.target_fps)
    self._wheel_angle_filter = FirstOrderFilter(0, 0.1, 1 / gui_app.target_fps)

    self._set_speed_alpha_filter = FirstOrderFilter(0.0, 0.1, 1 / gui_app.target_fps)
    self._set_speed_alpha = 0.0
    self._chestnut_alpha_filter = FirstOrderFilter(0.0, 0.1, 1 / gui_app.target_fps)

    try:
      stock_ratio = float(ui_state.sm["carParams"].steerRatio)
    except (AttributeError, TypeError, ValueError):
      stock_ratio = 15.0
    self._stock_steer_ratio = stock_ratio if stock_ratio > 0 else 15.0
    self._fixed_steer_ratio = self._stock_steer_ratio
    self._steer_ratio_base = self._stock_steer_ratio
    self._steer_ratio_enabled = False
    self._fixed_steer_ratio_read_time = 0.0
    self._read_fixed_steer_ratio()

  def steer_ratio_value(self) -> float:
    self._refresh_fixed_steer_ratio()
    return self._fixed_steer_ratio

  def steer_ratio_enabled(self) -> bool:
    self._refresh_fixed_steer_ratio()
    return self._steer_ratio_enabled

  def _refresh_fixed_steer_ratio(self) -> None:
    # Pick up changes made elsewhere (e.g. the sunnylink toggle)
    now = time.monotonic()
    if now - self._fixed_steer_ratio_read_time >= FIXED_STEER_RATIO_REFRESH_INTERVAL:
      self._read_fixed_steer_ratio()

  def steer_ratio_adjustment_allowed(self) -> bool:
    sm = ui_state.sm
    return (sm.valid["carState"] and sm.valid["carControl"] and
            abs(sm["carState"].vEgo) <= STEER_RATIO_MAX_ADJUST_SPEED and
            not sm["carControl"].enabled)

  def _read_fixed_steer_ratio(self) -> None:
    self._fixed_steer_ratio_read_time = time.monotonic()
    value = ui_state.params.get(FIXED_STEER_RATIO_PARAM)
    enabled = ui_state.params.get(FIXED_STEER_RATIO_ENABLED_PARAM)
    base = ui_state.params.get(FIXED_STEER_RATIO_BASE_PARAM)
    if enabled is None:
      enabled = bool(value)  # legacy: stored ratio means enabled
    self._steer_ratio_base = base if base and base > 0 else self._stock_steer_ratio
    ratio = self._steer_ratio_base
    if value:
      try:
        ratio = self._clamp_steer_ratio(float(value))
      except (TypeError, ValueError):
        pass
    self._steer_ratio_enabled = bool(enabled)
    self._fixed_steer_ratio = ratio if self._steer_ratio_enabled else self._stock_steer_ratio

  def _clamp_steer_ratio(self, ratio: float) -> float:
    low = min(self._steer_ratio_base * STEER_RATIO_MIN_FACTOR, STEER_RATIO_ABSOLUTE_MAX)
    high = max(low, min(self._steer_ratio_base * STEER_RATIO_MAX_FACTOR,
                        STEER_RATIO_ABSOLUTE_MAX))
    return max(low, min(ratio, high))

  def toggle_steer_ratio(self) -> None:
    if not self.steer_ratio_adjustment_allowed():
      return
    if self._steer_ratio_enabled:
      ui_state.params.put_bool(FIXED_STEER_RATIO_ENABLED_PARAM, False)
      ui_state.params.remove(FIXED_STEER_RATIO_BASE_PARAM)
      self._steer_ratio_enabled = False
      self._fixed_steer_ratio = self._stock_steer_ratio
    else:
      # Seed from the learned ratio; it also becomes the base for the ±25% window
      sm = ui_state.sm
      learned = float(sm["vehicleParameters"].steerRatio) if sm.valid["vehicleParameters"] else 0.0
      if learned > 0:
        self._steer_ratio_base = round(learned, 1)
        self._fixed_steer_ratio = self._steer_ratio_base
        ui_state.params.put(FIXED_STEER_RATIO_BASE_PARAM, float(self._steer_ratio_base))
        ui_state.params.put(FIXED_STEER_RATIO_PARAM, float(self._fixed_steer_ratio))
      else:
        # No learned ratio yet: controlsd seeds it once one is available
        ui_state.params.remove(FIXED_STEER_RATIO_BASE_PARAM)
      ui_state.params.put_bool(FIXED_STEER_RATIO_ENABLED_PARAM, True)
      self._steer_ratio_enabled = True

  def adjust_steer_ratio(self, direction: str) -> None:
    if not self._steer_ratio_enabled or not self.steer_ratio_adjustment_allowed():
      return
    delta = STEER_RATIO_STEP if direction == "+" else -STEER_RATIO_STEP
    self._fixed_steer_ratio = self._clamp_steer_ratio(
      round(self._fixed_steer_ratio + delta, 1))
    ui_state.params.put(FIXED_STEER_RATIO_PARAM, float(self._fixed_steer_ratio))

  def set_wheel_critical_icon(self, critical: bool):
    """Set the wheel icon to critical or normal state."""
    self._show_wheel_critical = critical

  def set_torque_bar_hidden(self, hidden: bool):
    self._torque_bar.set_hidden(hidden)

  def set_can_draw_top_icons(self, can_draw_top_icons: bool):
    """Set whether to draw the top part of the HUD."""
    self._can_draw_top_icons = can_draw_top_icons

  def drawing_top_icons(self) -> bool:
    # whether we're drawing any top icons currently
    return bool(self._set_speed_alpha > 1e-2)

  def _update_state(self) -> None:
    """Update HUD state based on car state and controls state."""
    sm = ui_state.sm
    if not ui_state.received_since_started("carState"):
      self.is_cruise_set = False
      self.set_speed = SET_SPEED_NA
      self.speed = 0.0
      return

    car_state = sm['carState']

    set_speed = car_state.vCruiseCluster
    engaged = sm['selfdriveState'].enabled
    if (set_speed != self.set_speed and engaged) or (engaged and not self._engaged):
      self._set_speed_changed_time = rl.get_time()
    if engaged != self._engaged:
      self._chestnut_fade_time = rl.get_time() if engaged else 0
    self._engaged = engaged
    self.set_speed = set_speed
    self.is_cruise_set = 0 < self.set_speed < SET_SPEED_NA
    self.is_cruise_available = self.set_speed != -1

    v_ego_cluster = car_state.vEgoCluster
    self.v_ego_cluster_seen = self.v_ego_cluster_seen or v_ego_cluster != 0.0
    v_ego = v_ego_cluster if self.v_ego_cluster_seen else car_state.vEgo
    speed_conversion = CV.MS_TO_KPH if ui_state.is_metric else CV.MS_TO_MPH
    self.speed = max(0.0, v_ego * speed_conversion)

  def _render(self, rect: rl.Rectangle) -> None:
    """Render HUD elements to the screen."""

    self._torque_bar.render(rect)

    self._draw_model_source(rect)

    # Draw speed last so the enlarged readout stays legible over the rest of the HUD.
    self._draw_current_speed(rect)

  def _handle_mouse_press(self, mouse_pos) -> None:
    self._speedometer_touch_start = (rl.get_time(), mouse_pos.x, mouse_pos.y)
    self._speedometer_touch_toggled = False

  def _handle_mouse_event(self, event) -> None:
    if self._speedometer_touch_start is None or not event.left_down or event.left_pressed:
      return
    start_time, start_x, start_y = self._speedometer_touch_start
    moved = (event.pos.x - start_x) ** 2 + (event.pos.y - start_y) ** 2
    if moved > SPEEDOMETER_TOUCH_SLOP ** 2:
      self._speedometer_touch_start = None
      return
    if (not self._speedometer_touch_toggled and
        rl.get_time() - start_time >= SPEEDOMETER_LONG_TOUCH_SECONDS):
      self._speedometer_centered = not self._speedometer_centered
      self._speedometer_touch_toggled = True

  def _handle_mouse_release(self, mouse_pos) -> None:
    self._speedometer_touch_start = None
    self._speedometer_touch_toggled = False
  def render_steering_wheel(self, rect: rl.Rectangle) -> None:
    """Draw the steering wheel centered at the bottom of rect, after render() has updated state."""
    self._draw_steering_wheel(rect)

  def _draw_model_source(self, rect: rl.Rectangle) -> None:
    loading = ui_state.chestnut_state == ChestnutState.LOADING
    if loading:
      icon = self._txt_chestnut
      opacity = 0.35 + 0.65 * (0.5 - 0.5 * math.cos(rl.get_time() * 6.0))
    elif ui_state.chestnut_state in (ChestnutState.UNCOMPILED, ChestnutState.FAILED):
      icon = self._txt_chestnut_orange
      opacity = 1.0
    elif ui_state.chestnut_state == ChestnutState.ACTIVE:
      icon = self._txt_chestnut_green
      opacity = 1.0
    else:
      return

    if icon is not self._chestnut_icon:
      self._chestnut_fade_time = rl.get_time()
      self._chestnut_icon = icon
    visible = loading or rl.get_time() - self._chestnut_fade_time < SET_SPEED_PERSISTENCE
    alpha = self._chestnut_alpha_filter.update(visible)
    if alpha < 1e-2:
      return

    # bottom right corner of the camera view
    pos = rl.Vector2(rect.x + rect.width - 10 - icon.width,
                     rect.y + rect.height - 14 - (self._txt_wheel.height + icon.height) / 2)
    rl.draw_texture_ex(icon, pos, 0.0, 1.0, rl.Color(255, 255, 255, int(255 * opacity * alpha)))

  def _draw_steering_wheel(self, rect: rl.Rectangle) -> None:
    engaged = self._status.weight(UIStatus.ENGAGED) + self._status.weight(UIStatus.LAT_ONLY)
    critical = self._wheel_critical_filter.update(self._show_wheel_critical) * engaged
    status_color = self._status.color({UIStatus.ENGAGED: WHEEL_GREEN, UIStatus.OVERRIDE: WHEEL_WHITE, UIStatus.DISENGAGED: WHEEL_WHITE})
    wheel_color = lerp_color(status_color, WHEEL_ORANGE, critical)
    wheel_txt = self._txt_wheel

    # pos
    pos_x = int(rect.x + rect.width / 2)
    pos_y = int(rect.y + rect.height - 10 - wheel_txt.height / 2)
    # ease between the live angle and rest on ignition changes; carState keeps its last angle once stopped
    rotation = -ui_state.sm['carState'].steeringAngleDeg * self._wheel_angle_filter.update(ui_state.started and ui_state.received_since_started('carState'))

    alpha = 255 * (1 - (1 - DIMMED_ICON_ALPHA) * self._status.weight(UIStatus.DISENGAGED))
    rl.draw_texture_pro(wheel_txt, rl.Rectangle(0, 0, wheel_txt.width, wheel_txt.height),
                        rl.Rectangle(pos_x, pos_y, wheel_txt.width, wheel_txt.height),
                        rl.Vector2(wheel_txt.width / 2, wheel_txt.height / 2), rotation, rl.Color(wheel_color.r, wheel_color.g, wheel_color.b, int(alpha)))
    rl.draw_texture_pro(self._txt_wheel_highlight, rl.Rectangle(0, 0, wheel_txt.width, wheel_txt.height),
                        rl.Rectangle(pos_x, pos_y, wheel_txt.width, wheel_txt.height),
                        rl.Vector2(wheel_txt.width / 2, wheel_txt.height / 2), rotation, rl.Color(255, 255, 255, int(alpha * engaged)))

  def _draw_set_speed(self, rect: rl.Rectangle) -> None:
    """Draw the MAX speed indicator box."""
    alpha = self._set_speed_alpha_filter.update(0 < rl.get_time() - self._set_speed_changed_time < SET_SPEED_PERSISTENCE and self._can_draw_top_icons)
    alpha = self._set_speed_alpha = alpha * (1 - self._status.weight(UIStatus.DISENGAGED))
    if alpha < 1e-2:
      return

    x = rect.x
    y = rect.y

    # draw drop shadow
    circle_radius = 162 // 2
    rl.draw_circle_gradient(rl.Vector2(x + circle_radius, y + circle_radius), circle_radius,
                            rl.Color(0, 0, 0, int(255 / 2 * alpha)), rl.BLANK)

    set_speed_color = rl.Color(255, 255, 255, int(255 * 0.9 * alpha))
    max_color = rl.Color(255, 255, 255, int(255 * 0.9 * alpha))

    set_speed = self.set_speed
    if self.is_cruise_set and not ui_state.is_metric:
      set_speed *= KM_TO_MILE

    set_speed_text = CRUISE_DISABLED_CHAR if not self.is_cruise_set else str(round(set_speed))
    rl.draw_text_ex(
      self._font_display,
      set_speed_text,
      rl.Vector2(x + 13 + 4, y + 3 - 8 - 3 + 4),
      FONT_SIZES.set_speed,
      0,
      set_speed_color,
    )

    max_text = tr("MAX")
    rl.draw_text_ex(
      self._font_semi_bold,
      max_text,
      rl.Vector2(x + 25, y + FONT_SIZES.set_speed - 7 + 4),
      FONT_SIZES.max_speed,
      0,
      max_color,
    )

  def _draw_current_speed(self, rect: rl.Rectangle) -> None:
    """Draw speed in its original position or centered to fill the HUD."""
    speed_text = str(round(self.speed))
    if self._speedometer_centered:
      # Size from the actual text, so two-digit speeds stay inside the HUD.
      reference_size = 1000.0
      measured = measure_text_cached(self._font_display, speed_text, reference_size, 0)
      if measured.x <= 0 or measured.y <= 0:
        return
      font_size = reference_size * min(rect.width * 0.90 / measured.x,
                                       rect.height * 0.88 / measured.y)
      text_size = measure_text_cached(self._font_display, speed_text, font_size, 0)
      text_pos = rl.Vector2(rect.x + (rect.width - text_size.x) / 2,
                            rect.y + (rect.height - text_size.y) / 2)
      rl.draw_rectangle_rec(
        rl.Rectangle(text_pos.x - 18, text_pos.y - 12, text_size.x + 36, text_size.y + 24),
        rl.BLACK,
      )
      rl.draw_text_ex(self._font_display, speed_text,
                      rl.Vector2(text_pos.x + 4, text_pos.y + 4), font_size, 0, rl.BLACK)
      rl.draw_text_ex(self._font_display, speed_text, text_pos, font_size, 0, rl.WHITE)
      self._draw_speaker(rect.x + 14, rect.y + 14)
      self.icon_slot = rl.Vector2(rect.x + 14 + (SPEAKER_H + 10 if self.voice_muted is not None else 0), rect.y + 14)
      pad = 24
      self.speaker_tap_rect = rl.Rectangle(rect.x, rect.y, 14 + SPEAKER_H + pad, 14 + SPEAKER_H + pad)
      return
    rl.draw_text_ex(
      self._font_display,
      speed_text,
      rl.Vector2(rect.x + 17, rect.y - 4),
      FONT_SIZES.set_speed,
      0,
      rl.WHITE,
    )
    # just right of the digits, level with their top
    text = measure_text_cached(self._font_display, speed_text, FONT_SIZES.set_speed, 0)
    icon_x = rect.x + 17 + text.x + 10
    self._draw_speaker(icon_x, rect.y + 22)
    self.icon_slot = rl.Vector2(icon_x + (SPEAKER_H + 10 if self.voice_muted is not None else 0), rect.y + 22)
    # tap area: from the left edge across the digits and the icon, top of the screen down to the bottom of the digits
    self.speaker_tap_rect = rl.Rectangle(rect.x, rect.y, icon_x + SPEAKER_H + 16 - rect.x, text.y - 4)

  def _draw_speaker(self, x: float, y: float) -> None:
    """Narrator voice icon: white while it talks, red while a screen tap has it muted."""
    if self.voice_muted is None:
      return
    screen = rl.Rectangle(0, 0, gui_app.width, gui_app.height)
    color = SPEAKER_MUTED if self.voice_muted else SPEAKER_ON
    for poly in speaker_polygons(x + 1, y + 1, SPEAKER_H):  # shadow so it reads on a bright road
      draw_polygon(screen, poly, color=rl.Color(0, 0, 0, 150))
    for poly in speaker_polygons(x, y, SPEAKER_H):
      draw_polygon(screen, poly, color=color)
