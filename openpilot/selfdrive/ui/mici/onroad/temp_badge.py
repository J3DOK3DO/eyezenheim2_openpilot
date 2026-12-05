"""The comma's temperature at the top right of the driving view: a small thermometer and the hottest reading
(deviceState.maxTempC, the one the fan follows). White while it's fine, orange from WARM_C, red from HOT_C, so an
add-on (the dashcam, the pedestrian check) heating it up shows before openpilot itself complains.
In degrees C, like the comma's own thermal limits (75 and 85 here)."""
import raylib_nb as rl

from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.text_measure import measure_text_cached
from openpilot.system.ui.widgets import Widget

WARM_C, HOT_C = 75.0, 85.0
TEXT_SIZE = 26
MARGIN = 18
WHITE, ORANGE, RED = rl.Color(240, 240, 240, 230), rl.Color(255, 160, 40, 255), rl.Color(255, 70, 60, 255)


def temp_text(temp_c: float) -> str:
  return f"{temp_c:.0f}°C"


def temp_color(temp_c: float) -> rl.Color:
  return RED if temp_c >= HOT_C else ORANGE if temp_c >= WARM_C else WHITE


class TempBadge(Widget):
  left: float | None = None  # where it starts, for the Wi-Fi and upload icons drawn left of it (net_badge.py)

  def _render(self, content: rl.Rectangle) -> None:
    self.left = None
    sm = ui_state.sm
    if not sm.seen['deviceState']:
      return
    temp_c = float(sm['deviceState'].maxTempC)
    if temp_c <= 0:
      return
    text, color = temp_text(temp_c), temp_color(temp_c)
    font = gui_app.font(FontWeight.BOLD)
    size = measure_text_cached(font, text, TEXT_SIZE, 0)
    x = content.x + content.width - MARGIN - size.x
    y = content.y + MARGIN
    # thermometer: a stem and a bulb, left of the number
    tx, stem_h = x - 16, TEXT_SIZE - 8
    self.left = tx - 8
    rl.draw_rectangle_rounded(rl.Rectangle(tx - 3, y + 1, 6, stem_h), 1.0, 4, rl.Color(0, 0, 0, 150))
    rl.draw_rectangle_rounded(rl.Rectangle(tx - 2, y + 2, 4, stem_h - 1), 1.0, 4, color)
    rl.draw_circle(int(tx), int(y + stem_h + 3), 6, rl.Color(0, 0, 0, 150))
    rl.draw_circle(int(tx), int(y + stem_h + 3), 5, color)
    rl.draw_text_ex(font, text, rl.Vector2(x + 1, y + 1), TEXT_SIZE, 0, rl.Color(0, 0, 0, 150))
    rl.draw_text_ex(font, text, rl.Vector2(x, y), TEXT_SIZE, 0, color)
