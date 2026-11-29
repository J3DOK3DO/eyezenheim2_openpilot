"""GTA VI-style grade for the road camera: vibrant color, teal shadows, warm orange/pink highlights, bloom, vignette.

This was a GLSL fragment shader. raylib now draws on the CPU, where shaders don't run, so the same math is applied
with numpy to the camera's pixels on the screen, right after rl.cpu.nv12 draws the frame and before any overlays:
- the per-pixel part (vibrance, filmic S-curve, split tone, Vice City sky) is baked into a 64^3 RGB lookup table
- bloom (4 diagonal taps 4 px out) and the vignette are computed on the region
"""
from functools import cache

import numpy as np

LUT_BITS = 6  # 64 levels per channel: 4-value steps, no visible banding on the camera image
LUT_SHIFT = 8 - LUT_BITS
BLOOM_TAP = 4  # px, the shader's texel * 4.0
BLOOM_THRESHOLD = 0.62
BLOOM_GAIN = 1.4
BLOOM_TINT = np.array([1.0, 0.72, 0.55], dtype=np.float32)


def _luma(c: np.ndarray) -> np.ndarray:
  return c @ np.array([0.299, 0.587, 0.114], dtype=np.float32)


def _smoothstep(e0: float, e1: float, x: np.ndarray) -> np.ndarray:
  t = np.clip((x - e0) / (e1 - e0), 0.0, 1.0)
  return t * t * (3.0 - 2.0 * t)


def grade_colors(c: np.ndarray) -> np.ndarray:
  """(N, 3) float RGB in 0..1 -> the shader's grade before bloom and vignette (may leave 0..1)"""
  c = c.astype(np.float32)

  # vibrance: lift dull colors (asphalt, foliage, buildings) more than already-saturated ones
  lum = _luma(c)[:, None]
  sat = (c.max(axis=1) - c.min(axis=1))[:, None]
  c = lum + (c - lum) * (1.6 + 0.9 * (1.0 - sat))

  # filmic S-curve for contrast
  c = np.clip(c, 0.0, 1.0)
  c = c + (c * c * (3.0 - 2.0 * c) - c) * 0.7

  # split tone: teal shadows, warm orange/pink highlights (Vice City sunset)
  lum = _luma(c)
  hi = _smoothstep(0.35, 0.95, lum)[:, None]
  lo = (1.0 - _smoothstep(0.05, 0.55, lum))[:, None]
  c = c + np.array([-0.04, 0.06, 0.11], dtype=np.float32) * lo
  c = c + np.array([0.16, 0.05, -0.05], dtype=np.float32) * hi

  # Vice City sky: bright, blue-ish areas pushed toward pink / purple
  sky = (_smoothstep(0.5, 0.85, lum) * _smoothstep(-0.02, 0.08, c[:, 2] - c[:, 0]))[:, None]
  c = c + np.array([0.14, -0.05, 0.05], dtype=np.float32) * sky
  return c  # unclamped, like the shader: it only clamps after bloom and the vignette


@cache
def grade_lut() -> np.ndarray:
  """(64^3, 3) float32: the graded color for each 6-bit RGB, indexed r << 12 | g << 6 | b"""
  levels = (np.arange(1 << LUT_BITS, dtype=np.float32) * (1 << LUT_SHIFT) + (1 << LUT_SHIFT) / 2) / 255.0
  r, g, b = np.meshgrid(levels, levels, levels, indexing='ij')
  return grade_colors(np.stack((r.ravel(), g.ravel(), b.ravel()), axis=1))


@cache
def _vignette(width: int, height: int, x0: float, y0: float, dst_w: float, dst_h: float) -> np.ndarray:
  """(height, width, 1): the shader's 1 - 0.35 * |tc - 0.5|^2 * 2, with tc across the whole camera frame"""
  u = (np.arange(width, dtype=np.float32) + 0.5 + x0) / dst_w - 0.5
  v = (np.arange(height, dtype=np.float32) + 0.5 + y0) / dst_h - 0.5
  return (1.0 - 0.7 * (v[:, None] ** 2 + u[None, :] ** 2))[..., None].astype(np.float32)


def apply(region: np.ndarray, x0: float, y0: float, dst_w: float, dst_h: float) -> None:
  """Grade an (H, W, 4) RGBA uint8 region in place, top row first. (x0, y0) is the region's top left
  relative to the camera frame's on-screen rect, which is dst_w x dst_h (for the vignette)"""
  height, width = region.shape[:2]
  if height == 0 or width == 0:
    return
  rgb = region[..., :3]

  # bloom from the ungraded image: bright areas (sky, sun glare, lights) bleed a warm glow
  pad = np.pad(rgb, ((BLOOM_TAP, BLOOM_TAP), (BLOOM_TAP, BLOOM_TAP), (0, 0)), mode='edge').astype(np.uint16)
  t = 2 * BLOOM_TAP
  taps = pad[t:, t:] + pad[:-t, t:] + pad[t:, :-t] + pad[:-t, :-t]
  bloom = np.maximum(taps.astype(np.float32) * (0.25 / 255.0) - BLOOM_THRESHOLD, 0.0)  # per channel, like the shader
  bloom *= BLOOM_GAIN * BLOOM_TINT

  idx = ((rgb[..., 0].astype(np.int32) >> LUT_SHIFT) << (2 * LUT_BITS) |
         (rgb[..., 1].astype(np.int32) >> LUT_SHIFT) << LUT_BITS |
         (rgb[..., 2].astype(np.int32) >> LUT_SHIFT))
  graded = grade_lut()[idx]
  graded += bloom
  graded *= _vignette(width, height, round(x0, 1), round(y0, 1), round(dst_w, 1), round(dst_h, 1))
  rgb[...] = np.clip(graded * 255.0 + 0.5, 0, 255).astype(np.uint8)
