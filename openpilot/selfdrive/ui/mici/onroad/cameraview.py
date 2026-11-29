from functools import cache
import numpy as np
import raylib_nb as rl

from openpilot.cereal.visionipc import VisionStreamType
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.ui.mici.onroad import gta_grade
from openpilot.selfdrive.ui.onroad.cameraview import CameraView as BaseCameraView, color_curve
from openpilot.selfdrive.ui.ui_state import ui_state, UIStatus
from openpilot.system.ui.lib.application import gui_app

# the GTA grade works on the camera's own colors, like the shader did: no contrast, gamma or desaturation first
RAW_COLOR = (color_curve(lambda c: c), 1.0)


@cache
def frame_color(engaged: bool, enhance_driver: bool) -> tuple[np.ndarray, float]:
  """20% more contrast and the display's gamma, 20% saturation when engaged. a driver's face brightened"""
  def curve(c):
    c = np.clip((c - 0.5) * 1.2 + 0.5, 0, 1)
    c = c ** (1 / 1.28)
    if enhance_driver:
      c = np.clip((c + 0.15 - 0.5) * 0.88 + 0.5, 0, 1)
      c = (c * c * (3 - 2 * c)) ** 0.8
    return c

  saturation = 0.2 if engaged else 1.0
  return color_curve(curve), saturation


class CameraView(BaseCameraView):
  def __init__(self, name: str, stream_type: VisionStreamType):
    super().__init__(name, stream_type)
    self._enhance_driver = stream_type == VisionStreamType.VISION_STREAM_CABIN
    self._grade_failed = False

  def _stylized(self) -> bool:
    # GTA-style grade on the road cameras when the stylized view is on (never the driver camera)
    return not self._enhance_driver and ui_state.onroad_style == 1 and not self._grade_failed

  def _frame_color(self) -> tuple[np.ndarray, float]:
    if self._stylized():
      return RAW_COLOR
    return frame_color(ui_state.status != UIStatus.DISENGAGED, self._enhance_driver)

  def _render(self, rect: rl.Rectangle):
    super()._render(rect)
    if self.frame and self._stylized():
      try:
        self._apply_grade(rect)
      except Exception:
        cloudlog.exception("GTA grade failed, showing the plain camera")
        self._grade_failed = True

  def _frame_rect(self, rect: rl.Rectangle) -> rl.Rectangle:
    """where super()._render drew the frame, the same math"""
    transform = self._calc_frame_matrix(rect)
    width, height = rect.width * transform[0, 0], rect.height * transform[1, 1]
    return rl.Rectangle(rect.x + (rect.width - width) / 2 + transform[0, 2] * rect.width / 2,
                        rect.y + (rect.height - height) / 2 + transform[1, 2] * rect.height / 2, width, height)

  def _apply_grade(self, rect: rl.Rectangle):
    dst = self._frame_rect(rect)
    scale = gui_app._scale
    screen = rl.cpu.screen()
    screen_h, screen_w = screen.shape[:2]
    # the frame clipped to what's visible: this widget's rect (the scissor) and the screen
    x0 = max(dst.x, rect.x) * scale
    y0 = max(dst.y, rect.y) * scale
    x1 = min(dst.x + dst.width, rect.x + rect.width) * scale
    y1 = min(dst.y + dst.height, rect.y + rect.height) * scale
    ix0, iy0 = max(0, int(round(x0))), max(0, int(round(y0)))
    ix1, iy1 = min(screen_w, int(round(x1))), min(screen_h, int(round(y1)))
    if ix1 <= ix0 or iy1 <= iy0:
      return
    # the screen's rows are bottom up: take the region top row first so the grade sees it as drawn
    region = screen[screen_h - iy1:screen_h - iy0, ix0:ix1][::-1]
    gta_grade.apply(region, ix0 - dst.x * scale, iy0 - dst.y * scale, dst.width * scale, dst.height * scale)
