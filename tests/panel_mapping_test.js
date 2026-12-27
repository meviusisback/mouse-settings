// The panel must send only the edited button mapping key and merge it into its
// optimistic state, never post its whole cached mapping table. Run by
// tests/test_panel_mapping.py (node).
//
// HANCORE's Verify comment on marketplace issue #19578: reopening starts an
// async status refresh, so an edit immediately after opening used to carry the
// pre-open cached table and overwrite unrelated changes made while the panel
// was closed.

const assert = require("assert")
const fs = require("fs")
const path = require("path")

const panelPath = path.join(__dirname, "..", "Panel.qml")
const source = fs.readFileSync(panelPath, "utf8")

function extractFunction(name) {
  const start = source.indexOf("function " + name + "(")
  assert.notStrictEqual(start, -1, "missing function " + name + " in Panel.qml")
  const open = source.indexOf("{", start)
  assert.notStrictEqual(open, -1, "missing body for " + name)
  let depth = 0
  let quote = null
  let escaped = false
  let lineComment = false
  let blockComment = false
  for (let i = open; i < source.length; i++) {
    const c = source[i]
    const next = source[i + 1]
    if (lineComment) {
      if (c === "\n") lineComment = false
      continue
    }
    if (blockComment) {
      if (c === "*" && next === "/") {
        blockComment = false
        i++
      }
      continue
    }
    if (quote) {
      if (escaped) escaped = false
      else if (c === "\\") escaped = true
      else if (c === quote) quote = null
      continue
    }
    if (c === '"' || c === "'" || c === "`") {
      quote = c
      continue
    }
    if (c === "/" && next === "/") {
      lineComment = true
      i++
      continue
    }
    if (c === "/" && next === "*") {
      blockComment = true
      i++
      continue
    }
    if (c === "{") depth++
    else if (c === "}") {
      depth--
      if (depth === 0) return source.slice(start, i + 1)
    }
  }
  throw new Error("unbalanced braces in function " + name)
}

const snippet = [
  extractFunction("updateButtonMapping"),
  extractFunction("applySettings"),
].join("\n")

const root = {
  status: {
    sensitivity: 0.2,
    button_mappings: {
      side_back: "default",
      side_forward: "terminal",
      middle_click: "close_window",
    },
  },
  isSaving: false,
  scriptPath() {
    return "/plugin/mouse_ctl.py"
  },
}
const applyProc = { command: null, running: false }

const api = new Function(
  "root",
  "applyProc",
  snippet + "\nreturn { updateButtonMapping, applySettings }"
)(root, applyProc)
root.applySettings = api.applySettings

api.updateButtonMapping("side_back", "menu")

assert.strictEqual(applyProc.running, true, "saving must start the backend apply")
const payload = JSON.parse(applyProc.command[applyProc.command.length - 1])
assert.deepStrictEqual(
  payload,
  { button_mappings: { side_back: "menu" } },
  "panel must send only the edited mapping key"
)
assert.deepStrictEqual(
  root.status.button_mappings,
  {
    side_back: "menu",
    side_forward: "terminal",
    middle_click: "close_window",
  },
  "optimistic update must merge the edited key without dropping cached keys"
)
assert.strictEqual(root.status.sensitivity, 0.2, "unrelated status fields must stay intact")
