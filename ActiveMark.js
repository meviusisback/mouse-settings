.pragma library

// Active mark colour for a bar widget.
//
// The theme accent is chosen against the theme's own background (theme
// colors.toml), not against the bar it is drawn on, so on a clear or glassy bar
// it can sit within a hair of the surface — Frost's #9bb0c2 over a pale #8a9bab
// strip is 1.28:1, the shown state being the invisible one. The bar ink is the
// one bar colour adapted to what the bar is drawn over (Ui/PluginBarApi.qml:15).
// So the mark keeps the accent's hue and walks it toward the ink until it holds
// the contrast floor on the surface it is actually drawn on.

// The floor a state colour has to hold where it is drawn.
var CONTRAST_FLOOR = 4.5
// Steps from accent to ink. Twenty is finer than the eye reads on a bar slot.
var MIX_STEPS = 20

// WCAG relative luminance, the same formula omarchy-bar-text-color picks the
// clear-bar ink with, so the two agree on what "legible" means.
function channel(value) {
  var c = Number(value)
  if (!isFinite(c)) return 0
  return c <= 0.03928 ? c / 12.92 : Math.pow((c + 0.055) / 1.055, 2.4)
}

function luminance(color) {
  if (!color) return 0
  return 0.2126 * channel(color.r) + 0.7152 * channel(color.g) + 0.0722 * channel(color.b)
}

function contrastRatio(a, b) {
  var la = luminance(a)
  var lb = luminance(b)
  return (Math.max(la, lb) + 0.05) / (Math.min(la, lb) + 0.05)
}

function mix(a, b, t) {
  return Qt.rgba(a.r + (b.r - a.r) * t, a.g + (b.g - a.g) * t, a.b + (b.b - a.b) * t, a.a + (b.a - a.a) * t)
}

// `surface` is the colour behind the slot. A surface with an alpha below 1 is
// not a surface at all: a clear bar draws over the wallpaper and a glassy one
// blends with it, and the facade exposes neither, so no mix can be checked
// against what is really there. The ink is then the answer — it is the colour
// the shell adapted to that surface — and the caller carries the state with a
// shape as well, never by colour alone.
function derive(accent, ink, surface) {
  if (!accent || !ink || !surface || surface.a < 1) return ink
  for (var step = 0; step <= MIX_STEPS; step++) {
    var candidate = mix(accent, ink, step / MIX_STEPS)
    if (contrastRatio(candidate, surface) >= CONTRAST_FLOOR) return candidate
  }
  // Unreachable on a bar the theme draws itself: the walk ends at the ink,
  // which the theme already pairs with its own background.
  return ink
}
