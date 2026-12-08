// The bar slot's state mark, derived per theme. Run by
// tests/test_active_mark_contrast.py (node), like every other test here.
//
// The derivation is not this repo's: it is the batch reference, ActiveMark.js
// from ente-auth PR #5 at 062144b, copied verbatim. This file asserts that copy
// and its behaviour against the machine's own palettes:
//
//   * the copy is still the reference, byte for byte (a red here means the source
//     moved and the copy has to be re-decided, not patched);
//   * a surface a plugin cannot sample returns the bar ink. That is null, and any
//     alpha below 1: a clear bar draws over the wallpaper and a glassy one blends
//     with it, and the facade exposes neither, so the ink is the only colour
//     adapted to what is really there;
//   * a theme whose raw colour already clears 4.5:1 on its own bar surface gets
//     that colour back unchanged — nothing is nudged for nothing;
//   * every theme whose raw colour is under the floor comes back at or above it,
//     on the line from the accent to the bar ink, with the accent's hue kept, so
//     the mark never turns into another role;
//   * the walk passes over a luminance crossing (accent and ink on opposite sides
//     of the surface), where contrast dips through 1:1 before it rises.
//
// Every palette is a real one: each installed theme's colors.toml plus its
// shell.toml when the theme ships one, generated defaults otherwise — the same
// resolution Commons/Color.qml performs. No chrome literal is asserted here.

const assert = require("assert")
const crypto = require("crypto")
const fs = require("fs")
const path = require("path")
const os = require("os")

// The reference copy this repo carries, and the commit it came from.
const REFERENCE_MD5 = "c4c6d559d66530b883e433e0fd40d825"
const REFERENCE_SOURCE = "ente-auth PR #5 at 062144b"

const FLOOR = 4.5
// The mix travels toward the bar ink, and an ink that is itself tinted carries
// the accent's hue with it. Measured worst across the installed themes is
// printed below; this bound catches a mix that left the hue family.
const HUE_DRIFT_MAX = 15

const ROOT = path.join(__dirname, "..")
const ACTIVE_MARK = path.join(ROOT, "ActiveMark.js")
const THEME_ROOTS = [
  "/usr/share/omarchy/themes",
  path.join(os.homedir(), ".config", "omarchy", "themes")
]

// ActiveMark.js is a .pragma library file and reaches for Qt.rgba; QML's Qt
// object does not exist here.
const Qt = { rgba: (r, g, b, a) => ({ r, g, b, a }) }
const source = fs.readFileSync(ACTIVE_MARK, "utf8")
const body = source.replace(/^\.pragma library\s*$/m, "")
const activeMark = new Function("Qt", body + "; return { derive, contrastRatio, mix, CONTRAST_FLOOR, MIX_STEPS }; ")(Qt)

const PALETTE_DEFAULTS = {
  foreground: "#cacccc",
  background: "#101315",
  accent: "#cacccc",
  urgent: "#a55555",
  muted: "#707880"
}

function hexToColour(hex) {
  const n = parseInt(String(hex).replace("#", ""), 16)
  return { r: ((n >> 16) & 255) / 255, g: ((n >> 8) & 255) / 255, b: (n & 255) / 255, a: 1 }
}

function colourToHex(c) {
  const to = (v) => Math.round(Math.max(0, Math.min(1, v)) * 255).toString(16).padStart(2, "0")
  return "#" + to(c.r) + to(c.g) + to(c.b)
}

function hue(c) {
  const max = Math.max(c.r, c.g, c.b)
  const min = Math.min(c.r, c.g, c.b)
  if (max === min) return 0
  const d = max - min
  let h
  if (max === c.r) h = ((c.g - c.b) / d) % 6
  else if (max === c.g) h = (c.b - c.r) / d + 2
  else h = (c.r - c.g) / d + 4
  return ((h * 60) % 360 + 360) % 360
}

function hueDrift(a, b) {
  const d = Math.abs(hue(a) - hue(b)) % 360
  return Math.min(d, 360 - d)
}

// --- palettes, resolved the way Commons/Color.qml resolves them -----------

function parseColors(file) {
  const named = {}
  for (const line of fs.readFileSync(file, "utf8").split("\n")) {
    const m = line.match(/^\s*([A-Za-z0-9_-]+)\s*=\s*["']?(#[0-9A-Fa-f]{6})["']?\s*(#.*)?$/)
    if (m) named[m[1]] = m[2]
  }
  return named
}

// Color.qml's shell.toml walker: sections, quoted strings, bare numbers, bare
// role names, inline comments.
function parseShell(file) {
  const parsed = {}
  let section = ""
  for (const raw of fs.readFileSync(file, "utf8").split("\n")) {
    const line = raw.replace(/^\s+|\s+$/g, "")
    if (!line || line.charAt(0) === "#") continue
    const sectionMatch = line.match(/^\[([A-Za-z0-9_-]+)\]\s*(#.*)?$/)
    if (sectionMatch) { section = sectionMatch[1]; continue }
    const kv = line.match(/^([A-Za-z0-9_-]+)\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s#]+))\s*(#.*)?$/)
    if (!kv || !section) continue
    parsed[section + "." + kv[1]] = kv[2] !== undefined ? kv[2] : (kv[3] !== undefined ? kv[3] : kv[4])
  }
  return parsed
}

// Color.qml's flatColor: the first non-angle token, then bare role names.
function resolveToken(token, palette) {
  const first = String(token || "").trim().split(/\s+/).find((t) => !/^-?\d+(?:\.\d+)?deg$/.test(t))
  const role = String(first || "").trim().toLowerCase()
  if (role === "foreground" || role === "text") return palette.foreground
  if (role === "accent") return palette.accent
  if (role === "urgent") return palette.urgent
  if (role === "muted") return palette.muted
  if (role === "background") return palette.background
  if (role === "transparent") return "#000000"
  return first
}

// The [bar] block: theme shell.toml when it ships one, the generated defaults
// otherwise (default/themed/shell.toml.tpl). `transparent` is not a theme key:
// it comes from the bar itself, and a generated [bar] block always paints an
// opaque fill.
function barRoles(themeDir, palette) {
  const shellFile = path.join(themeDir, "shell.toml")
  const shell = fs.existsSync(shellFile) ? parseShell(shellFile) : {}
  const pick = (key, fallback) => (typeof shell[key] === "string" && shell[key].length > 0)
    ? resolveToken(shell[key], palette) : fallback
  const alpha = (key, fallback) => {
    const v = Number(shell[key])
    return isFinite(v) ? Math.max(0, Math.min(1, v)) : fallback
  }
  return {
    background: pick("bar.background", palette.background),
    backgroundAlpha: alpha("bar.background-alpha", 1),
    text: pick("bar.text", palette.foreground),
    active: pick("bar.active", palette.urgent)
  }
}

function themePalette(themeDir) {
  const named = parseColors(path.join(themeDir, "colors.toml"))
  return {
    foreground: named.foreground || named.color7 || PALETTE_DEFAULTS.foreground,
    background: named.background || named.color0 || PALETTE_DEFAULTS.background,
    accent: named.accent || named.color4 || PALETTE_DEFAULTS.accent,
    urgent: named.red || named.color1 || PALETTE_DEFAULTS.urgent,
    muted: named.muted || named.color8 || named.foreground || PALETTE_DEFAULTS.foreground
  }
}

// The colour must come back on the segment from the accent to the ink: the
// derivation is a mix toward the ink, not a role swap.
function onSegment(result, accent, ink) {
  for (const ch of ["r", "g", "b"]) {
    const lo = Math.min(accent[ch], ink[ch]) - 1e-9
    const hi = Math.max(accent[ch], ink[ch]) + 1e-9
    if (result[ch] < lo || result[ch] > hi) return false
  }
  return true
}

// --- the copy is the reference -------------------------------------------

assert.strictEqual(
  crypto.createHash("md5").update(source).digest("hex"), REFERENCE_MD5,
  `ActiveMark.js is no longer the ${REFERENCE_SOURCE} copy. Re-decide the copy against the reference; do not patch the maths here.`
)
assert.ok(/^\.pragma library\s*$/m.test(source), "ActiveMark.js must stay a .pragma library file, as the reference ships it")
assert.strictEqual(activeMark.CONTRAST_FLOOR, FLOOR, `the reference floor is ${FLOOR}:1; the copy says ${activeMark.CONTRAST_FLOOR}`)

// --- a surface that cannot be sampled is not a surface --------------------

{
  const accent = hexToColour("#9bb0c2")
  const ink = hexToColour("#101315")
  const opaque = { r: 0.71, g: 0.62, b: 0.55, a: 1 }
  assert.ok(activeMark.contrastRatio(accent, opaque) < FLOOR, "the unsampled fixtures start under the floor, as a pale bar does")
  const cases = {
    "no surface at all": null,
    "a fully clear bar": { r: 0.71, g: 0.62, b: 0.55, a: 0 },
    "a glassy bar": { r: 0.71, g: 0.62, b: 0.55, a: 0.5 },
    "alpha just under the 0.99 gate": { r: 0.71, g: 0.62, b: 0.55, a: 0.989 }
  }
  for (const [what, surface] of Object.entries(cases)) {
    assert.strictEqual(
      colourToHex(activeMark.derive(accent, ink, surface)), colourToHex(ink),
      `${what}: a surface the plugin cannot sample must hand back the bar ink`
    )
  }
}

// --- the walk passes over a luminance crossing ----------------------------

{
  const surface = { r: 0.5, g: 0.5, b: 0.5, a: 1 }
  const accent = hexToColour("#d0d0d0")
  const ink = hexToColour("#101010")
  assert.ok(activeMark.contrastRatio(accent, surface) < FLOOR, "the crossing fixture must start under the floor")
  const mark = activeMark.derive(accent, ink, surface)
  assert.ok(activeMark.contrastRatio(mark, surface) >= FLOOR, "a crossing after the dip must be found")
  assert.ok(onSegment(mark, accent, ink), "the crossing must stay on the accent-to-ink line")
}

// --- every installed palette ---------------------------------------------

const themes = []
for (const root of THEME_ROOTS) {
  if (!fs.existsSync(root)) continue
  for (const name of fs.readdirSync(root)) {
    const dir = path.join(root, name)
    if (fs.existsSync(path.join(dir, "colors.toml"))) themes.push({ name, dir })
  }
}
assert.ok(themes.length > 0, "no installed theme palettes found: refusing to pass on nothing")

const rows = []
for (const { name, dir } of themes) {
  const palette = themePalette(dir)
  const bar = barRoles(dir, palette)
  const surface = { ...hexToColour(bar.background), a: bar.backgroundAlpha }
  const active = hexToColour(bar.active)
  const ink = hexToColour(bar.text)
  // The caller's rule (Panel.qml): only an opaque, non-clear bar has a surface.
  const sampled = bar.backgroundAlpha >= 0.99
  const before = activeMark.contrastRatio(active, surface)
  const mark = activeMark.derive(active, ink, sampled ? surface : null)
  const after = activeMark.contrastRatio(mark, surface)
  const drift = hueDrift(active, mark)

  if (before >= FLOOR) {
    assert.ok(colourToHex(mark) === colourToHex(active),
      `${name}: ${colourToHex(active)} already clears ${before.toFixed(2)}:1 but was changed to ${colourToHex(mark)}`)
  } else {
    assert.ok(after >= FLOOR - 1e-9,
      `${name}: raw ${colourToHex(active)} sits at ${before.toFixed(2)}:1 and the mark is ${colourToHex(mark)} at ${after.toFixed(2)}:1, under the ${FLOOR}:1 floor`)
    assert.ok(onSegment(mark, active, ink),
      `${name}: ${colourToHex(mark)} is not a mix of ${colourToHex(active)} toward ${colourToHex(ink)}`)
    assert.ok(drift <= HUE_DRIFT_MAX,
      `${name}: the solved mark drifts ${drift.toFixed(1)} degrees of hue, past the ${HUE_DRIFT_MAX} this test allows`)
  }

  rows.push({
    name,
    active: colourToHex(active),
    surface: colourToHex(surface),
    before,
    after: colourToHex(mark),
    afterRatio: after,
    drift
  })
}

// --- report ---------------------------------------------------------------

const failing = rows.filter((r) => r.before < FLOOR)
rows.sort((a, b) => a.before - b.before)
console.log("theme                 bar.active  surface   before  after     after  hue")
for (const r of rows) {
  console.log(
    r.name.padEnd(21),
    r.active,
    r.surface,
    r.before.toFixed(2).padStart(6),
    r.after,
    r.afterRatio.toFixed(2).padStart(6),
    r.drift.toFixed(1).padStart(5),
    r.before < FLOOR ? "under" : ""
  )
}
console.log(
  `state marks readable on every installed theme: ${rows.length} themes, ` +
  `${failing.length} solved up from under ${FLOOR}:1 ` +
  `(${failing.map((r) => r.name).join(", ") || "none"}), ` +
  `worst hue drift ${Math.max(...rows.map((r) => r.drift)).toFixed(1)} degrees, ` +
  `source ${REFERENCE_SOURCE}`
)
