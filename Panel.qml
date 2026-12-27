import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Commons as Commons
import qs.Ui
import "Model.js" as Model
import "ActiveMark.js" as ActiveMark

Panel {
  id: root
  moduleName: "meviusisback.mouse-settings"
  ipcTarget: "meviusisback.mouse-settings"
  manageIpc: false

  implicitWidth: button.implicitWidth
  implicitHeight: button.implicitHeight

  readonly property color foreground: bar ? bar.foreground : Commons.Color.foreground
  readonly property color dim: Qt.darker(foreground, 1.55)
  readonly property color urgent: bar ? bar.urgent : Commons.Color.urgent
  readonly property string fontFamily: bar ? bar.fontFamily : Style.font.family
  readonly property color accent: Commons.Color.accent

  // Colours. The slot draws with the bar's own ink, never the theme text: the
  // inherited Ui/WidgetButton.qml:12 default binds foreground to
  // bar.barForeground, the one bar colour adapted to what the bar is drawn over
  // (Ui/PluginBarApi.qml:15). This file only owns the state mark.
  readonly property color barInk: bar ? bar.barForeground : Commons.Color.foreground
  readonly property color barAccent: bar ? bar.urgent : Commons.Color.urgent

  // What the slot is drawn on, as far as the facade can tell. Two cases hide
  // here and they are not one. A CLEAR bar is detectable — the shell sets
  // transparent for background "none" (plugins/bar/Bar.qml:841), or a fill is
  // configured below full alpha — and leaves no nameable surface, so the mark
  // keeps the ink. A GLASSY bar is not detectable at all: Bar.qml:845 keeps it a
  // separate flag and :126/:2172 paint it at min(alpha, 0.35) while the facade
  // still reports the theme's opaque background, so the tint is computed against
  // a colour the bar never paints. Copied with the derivation from ente-auth
  // (BarWidget.qml:37-38 at 062144b): the surface rule is half the reference;
  // ActiveMark.derive is the other half.
  readonly property color barSurface:
    bar && !bar.transparent && bar.background.a >= 0.99 ? bar.background : "transparent"

  // The state mark: the theme's bar-active colour is chosen against the theme
  // background, so on a pale bar it can sit under 4.5:1 and the selected widget
  // is the one that vanishes. ActiveMark.derive keeps its hue where it clears and
  // otherwise walks it toward the bar ink until it does. Source: ente-auth PR #5
  // at 062144b, ActiveMark.js, copied verbatim.
  readonly property color activeInk: ActiveMark.derive(root.barAccent, root.barInk, root.barSurface)
  // The bar's Precision mark follows Hyprland's own accel_profile, read by
  // accelProbeProc below with a ~6 ms `hyprctl getoption`, not the panel's
  // status poll (which now runs only while the popup is up). A profile changed
  // outside the popup — the documented `mouse_ctl.py toggle-accel` and
  // `apply` CLI paths — still flips the mark within one 3 s tick, which is what
  // the old always-on status poll gave it. Seeded from the startup status so
  // the mark is right before the first probe returns.
  property string barAccelProfile: (root.status && root.status.accel_profile) ? root.status.accel_profile : "adaptive"
  readonly property bool precisionActive: barAccelProfile === "flat"

  property var status: ({
    devices: [],
    primaryDevice: "Standard Mouse",
    sensitivity: 0.0,
    accel_profile: "adaptive",
    is_flat: false,
    follow_mouse: 1,
    natural_scroll: false,
    left_handed: false,
    scroll_factor: 1.0,
    middle_drag_scroll: false,
    mouse_refocus: true,
    button_mappings: {
      side_back: "default",
      side_forward: "default",
      middle_click: "default",
      super_left: "move_window",
      super_right: "resize_window",
      super_wheel: "workspace_scroll"
    }
  })

  property string activeTab: "motion" // "motion" | "scrolling" | "buttons"
  property bool isSaving: false
  property string lastActionNote: ""
  property string lastErrorDetail: ""  // data.error / data.path from a refused save, PlainText

  function noteError(data) {
    // Surface backend refusal details: data.error and data.path, rendered
    // as PlainText wherever lastErrorDetail is bound.
    var msg = (data && data.error) ? String(data.error) : "Unknown error"
    if (data && data.path) msg += " (" + String(data.path) + ")"
    root.lastErrorDetail = msg
    root.lastActionNote = data && data.partial_save ? "Partial save" : "Error"
  }

  function clearError() {
    root.lastErrorDetail = ""
  }

  function scriptPath() {
    return Qt.resolvedUrl("mouse_ctl.py").toString().replace(/^file:\/\//, "")
  }

  function fetchStatus() {
    if (!statusProc.running) statusProc.running = true
  }

  function updateButtonMapping(key, nextVal) {
    // Send only the edited key. The backend merges it into the freshly read
    // bindings file under its lock, so stale cached mappings from before the
    // panel opened cannot revert unrelated changes made while it was closed.
    var change = {}
    change[key] = nextVal
    root.applySettings({ button_mappings: change })
  }

  function applySettings(newValues) {
    var updated = {}
    for (var k in root.status) updated[k] = root.status[k]
    for (var n in newValues) {
      if (n === "button_mappings" && newValues[n] && typeof newValues[n] === "object") {
        // Optimistically merge a partial mapping edit; the backend status
        // refresh after the save confirms the other cached mappings.
        var merged = {}
        if (root.status && root.status.button_mappings) {
          for (var m in root.status.button_mappings) merged[m] = root.status.button_mappings[m]
        }
        for (var changed in newValues[n]) merged[changed] = newValues[n][changed]
        updated[n] = merged
      } else {
        updated[n] = newValues[n]
      }
    }
    root.status = updated
    root.isSaving = true
    applyProc.command = ["python3", root.scriptPath(), "apply", "--json-data", JSON.stringify(newValues)]
    applyProc.running = true
  }

  property double lastToggleMs: 0

  function toggleAccelMode() {
    var now = Date.now()
    if (now - lastToggleMs < 300) return
    lastToggleMs = now
    if (!toggleAccelProc.running) toggleAccelProc.running = true
  }

  property double lastSimMs: 0

  function simLabel(name) {
    if (name === "left") return "Left Btn"
    if (name === "right") return "Right Btn"
    if (name === "middle") return "Middle Btn (274)"
    if (name === "side_back") return "Side Btn 1 (Bck / 275)"
    if (name === "side_forward") return "Side Btn 2 (Fwd / 276)"
    return name
  }

  function simulateButton(name) {
    var now = Date.now()
    if (now - lastSimMs < 300) return
    lastSimMs = now
    simulateProc.command = ["python3", root.scriptPath(), "simulate-button", "--button", name]
    if (!simulateProc.running) simulateProc.running = true
  }
  function toggleNaturalScroll() {
    toggleScrollProc.running = true
  }

  function resetDefaults() {
    resetProc.running = true
  }

  function openConfigEditor() {
    configEditorProc.running = true
  }

  // Poll while the popup is up, and refresh the moment it opens.
  //
  // The poll used to run non-stop, every 3 s, whether or not anyone could see
  // it: each tick spawns python3 and then `upower -e` (plus `upower -i` per
  // battery device), tens of thousands of short-lived processes a day. That is
  // what made a rare race inside upower's own shutdown reachable (one occurrence
  // seen: SIGABRT in exit() while its GDBus thread was still in fclose()).
  // Everything the status poll feeds — device list, settings, battery — is
  // shown inside the popup. The bar slot draws the icon, the Precision mark
  // (kept fresh by accelProbeProc, not by this poll) and a tooltip whose
  // wording lives in Model.js; the tooltip shows the reading from the last
  // status poll (shell start, the last time the panel was open, or the last
  // change applied from the panel).
  Timer {
    interval: 3000
    running: root.opened
    repeat: true
    onTriggered: root.fetchStatus()
  }

  onOpenedChanged: {
    if (opened) root.fetchStatus()
  }

  // Keeps the always-visible Precision mark in step with Hyprland while the
  // popup is closed: one tiny hyprctl read per tick instead of a python3 +
  // upower status poll. Errors leave the previous reading in place.
  Timer {
    interval: 3000
    running: true
    repeat: true
    onTriggered: {
      if (!accelProbeProc.running) accelProbeProc.running = true
    }
  }

  Process {
    id: accelProbeProc
    command: ["hyprctl", "getoption", "input:accel_profile", "-j"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var option = null
        try {
          option = JSON.parse(text || "")
        } catch (e) {
          option = null
        }
        // A transient hyprctl failure leaves the previous reading in place.
        if (option && typeof option.str === "string" && option.str !== "")
          root.barAccelProfile = option.str
      }
    }
  }

  IpcHandler {
    enabled: true
    target: root.ipcTarget
    function open(): void { root.open() }
    function close(): void { root.close() }
    function show(): void { root.open() }
    function hide(): void { root.close() }
    function toggle(): void { root.toggle() }
    function toggleAccel(): void { root.toggleAccelMode() }
  }

  // Processes for background commands
  Process {
    id: statusProc
    running: true
    command: ["python3", root.scriptPath(), "status"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var output = text || ""
        try {
          var data = JSON.parse(output)
          root.status = data
        } catch (e) {
          // ignore transient parse error
        }
      }
    }
  }

  Process {
    id: applyProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        root.isSaving = false
        var output = text || ""
        try {
          var data = JSON.parse(output)
          if (data.success === true) {
            root.lastErrorDetail = ""
            root.lastActionNote = data.durable === false ? "Saved (not durable)" : "Saved"
          } else {
            root.noteError(data)
          }
        } catch (e) {
          root.noteError({ error: "no valid response from backend" })
        }
        // Reconcile the optimistic root.status write in applySettings with what
        // the backend and Hyprland actually hold now that the save finished.
        root.fetchStatus()
        clearNoteTimer.restart()
      }
    }
    stderr: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        if (text.trim() !== "") {
          root.isSaving = false
          root.noteError({ error: text.trim() })
          clearNoteTimer.restart()
        }
      }
    }
  }

  Process {
    id: toggleAccelProc
    command: ["python3", root.scriptPath(), "toggle-accel"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          var data = JSON.parse(text || "{}")
          if (data.success !== true) {
            root.noteError(data)
          }
        } catch (e) {
          root.noteError({ error: "no valid response from backend" })
        }
        root.fetchStatus()
        clearNoteTimer.restart()
      }
    }
  }

  Process {
    id: toggleScrollProc
    command: ["python3", root.scriptPath(), "toggle-natural-scroll"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          var data = JSON.parse(text || "{}")
          if (data.success !== true) {
            root.noteError(data)
          }
        } catch (e) {
          root.noteError({ error: "no valid response from backend" })
        }
        root.fetchStatus()
        clearNoteTimer.restart()
      }
    }
  }

  Process {
    id: resetProc
    command: ["python3", root.scriptPath(), "reset-defaults"]
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        try {
          var data = JSON.parse(text || "{}")
          if (data.success !== true) {
            root.noteError(data)  // partial_save handled inside noteError
          }
        } catch (e) {
          root.noteError({ error: "no valid response from backend" })
        }
        root.fetchStatus()
        clearNoteTimer.restart()
      }
    }
  }

  Process {
    id: simulateProc
    stdout: StdioCollector {
      waitForEnd: true
      onStreamFinished: {
        var output = text || ""
        try {
          var data = JSON.parse(output)
          if (data.success) {
            testBox.clickCount += 1
            testBox.testMsg = "Simulated " + root.simLabel(data.button) + " (#" + testBox.clickCount + ")"
            root.lastActionNote = "Sent"
          } else {
            root.lastActionNote = "Sim N/A"
          }
        } catch (e) {
          root.lastActionNote = "Sim N/A"
        }
        clearNoteTimer.restart()
      }
    }
  }

  Process {
    id: configEditorProc
    command: ["omarchy-launch-config-editor", Quickshell.env("HOME") + "/.config/hypr/input.lua"]
  }

  Timer {
    id: clearNoteTimer
    interval: 2000
    onTriggered: {
      root.lastActionNote = ""
      root.lastErrorDetail = ""
    }
  }

  // Top Bar Icon Button
  BarIconButton {
    id: button
    anchors.fill: parent
    bar: root.bar
    text: "󰍽"
    tooltipText: Model.getTooltipText(root.status)
    active: root.precisionActive
    activeColor: root.activeInk
    onPressed: function(buttonCode) {
      if (buttonCode === Qt.RightButton) {
        root.toggleAccelMode()
      } else {
        root.toggle()
      }
    }
  }

  // The bar's own open-panel mark (plugins/bar/Bar.qml:3344-3371): a rounded dash
  // on the slot's inner edge, the vocabulary the bar already uses for a module
  // whose panel is up. Same geometry, drawn in the derived mark colour — and it is
  // a shape, so "Precision" still reads where colour cannot carry it: on a clear
  // bar the mark keeps the bar ink, and on a glassy one the tint is computed
  // against a colour the bar never paints.
  Rectangle {
    id: activeMarkDash

    readonly property int inset: Style.space(2)

    visible: opacity > 0
    opacity: root.precisionActive ? 0.9 : 0
    color: root.activeInk
    radius: Math.min(width, height) / 2
    width: root.bar && root.bar.vertical
      ? Style.space(2)
      : Math.max(Style.space(10), Math.round(root.width * 0.55))
    height: root.bar && root.bar.vertical
      ? Math.max(Style.space(10), Math.round(root.height * 0.55))
      : Style.space(2)
    x: root.bar && root.bar.vertical
      ? (root.bar.position === "left" ? parent.width - width - inset : inset)
      : Math.floor((parent.width - width) / 2)
    y: root.bar && root.bar.vertical
      ? Math.floor((parent.height - height) / 2)
      : (root.bar && root.bar.position === "top" ? parent.height - height - inset : inset)
    z: 50

    Behavior on opacity {
      NumberAnimation { duration: Style.duration(120) }
    }
  }

  // Popup Settings Panel
  PopupCard {
    id: popup
    anchorItem: button
    bar: root.bar
    owner: root
    open: root.opened
    contentWidth: Style.space(380)
    contentHeight: Style.space(660)

    ColumnLayout {
      anchors.fill: parent
      spacing: Style.space(12)

      // Header Row
      RowLayout {
        Layout.fillWidth: true
        spacing: Style.space(14)

        Text {
          text: "󰍽"
          color: root.foreground
          font.family: root.fontFamily
          font.pixelSize: Style.space(32)
          Layout.alignment: Qt.AlignVCenter
        }

        ColumnLayout {
          Layout.fillWidth: true
          Layout.alignment: Qt.AlignVCenter
          spacing: Style.space(2)

          Text {
            text: "Mouse & Pointer"
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.title
            font.bold: true
          }

          Text {
            text: Model.formatDeviceName(root.status.primaryDevice) + Model.formatBattery(root.status.battery, false)
            textFormat: Text.PlainText
            color: root.dim
            font.family: root.fontFamily
            font.pixelSize: Style.font.caption
            elide: Text.ElideRight
            Layout.fillWidth: true
          }
        }

        // Open config file in text editor
        BorderSurface {
          implicitWidth: Style.space(32)
          implicitHeight: Style.space(32)
          radius: Style.cornerRadius
          color: editHover.hovered ? Style.normalFillFor(root.foreground, root.accent) : "transparent"
          borderSpec: Border.controlSpec("normal", root.foreground, root.accent)
          Layout.alignment: Qt.AlignVCenter

          Text {
            anchors.centerIn: parent
            text: "󰒓"
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.body
          }

          MouseArea {
            id: editHover
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.openConfigEditor()
          }
        }
      }

      // Tab Navigation (Motion, Scrolling, Buttons)
      BorderSurface {
        Layout.fillWidth: true
        implicitHeight: Style.space(36)
        radius: Style.cornerRadius
        color: Style.normalFillFor(root.foreground, root.accent)

        RowLayout {
          anchors.fill: parent
          spacing: Style.space(2)

          // Tab 1: Motion
          BorderSurface {
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: Style.cornerRadius
            color: root.activeTab === "motion" ? Style.selectedFillFor(root.foreground, root.accent) : "transparent"

            RowLayout {
              anchors.centerIn: parent
              spacing: Style.space(6)

              Text {
                text: "󰍽"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
              }
              Text {
                text: "Motion"
                color: root.activeTab === "motion" ? root.foreground : root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: root.activeTab === "motion"
              }
            }

            MouseArea {
              anchors.fill: parent
              cursorShape: Qt.PointingHandCursor
              onClicked: root.activeTab = "motion"
            }
          }

          // Tab 2: Scrolling
          BorderSurface {
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: Style.cornerRadius
            color: root.activeTab === "scrolling" ? Style.selectedFillFor(root.foreground, root.accent) : "transparent"

            RowLayout {
              anchors.centerIn: parent
              spacing: Style.space(6)

              Text {
                text: "󱕒"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
              }
              Text {
                text: "Scrolling"
                color: root.activeTab === "scrolling" ? root.foreground : root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: root.activeTab === "scrolling"
              }
            }

            MouseArea {
              anchors.fill: parent
              cursorShape: Qt.PointingHandCursor
              onClicked: root.activeTab = "scrolling"
            }
          }

          // Tab 3: Buttons
          BorderSurface {
            Layout.fillWidth: true
            Layout.fillHeight: true
            radius: Style.cornerRadius
            color: root.activeTab === "buttons" ? Style.selectedFillFor(root.foreground, root.accent) : "transparent"

            RowLayout {
              anchors.centerIn: parent
              spacing: Style.space(6)

              Text {
                text: "󰒋"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
              }
              Text {
                text: "Buttons"
                color: root.activeTab === "buttons" ? root.foreground : root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: root.activeTab === "buttons"
              }
            }

            MouseArea {
              anchors.fill: parent
              cursorShape: Qt.PointingHandCursor
              onClicked: root.activeTab = "buttons"
            }
          }
        }
      }

      PanelSeparator {
        Layout.fillWidth: true
      }

      // Tab Content Area
      Item {
        Layout.fillWidth: true
        Layout.fillHeight: true

        // TAB 1: MOTION & SPEED
        ColumnLayout {
          anchors.fill: parent
          visible: root.activeTab === "motion"
          spacing: Style.space(12)

          // Cursor Speed Section
          ColumnLayout {
            Layout.fillWidth: true
            spacing: Style.space(6)

            RowLayout {
              Layout.fillWidth: true
              Text {
                text: "Cursor Speed"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.subtitle
                font.bold: true
              }
              Item { Layout.fillWidth: true }
              Text {
                text: Model.formatSpeed(root.status.sensitivity)
                color: Commons.Color.accent
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
            }

            RowLayout {
              Layout.fillWidth: true
              spacing: Style.space(8)

              Text {
                text: "🐢"
                font.pixelSize: Style.font.body
                Layout.alignment: Qt.AlignVCenter
              }

              PanelSlider {
                Layout.fillWidth: true
                bar: root.bar
                minimum: -1.0
                maximum: 1.0
                step: 0.05
                value: root.status.sensitivity
                onReleased: function(v) {
                  root.applySettings({ sensitivity: Math.round(v * 100) / 100 })
                }
              }

              Text {
                text: "🚀"
                font.pixelSize: Style.font.body
                Layout.alignment: Qt.AlignVCenter
              }
            }
          }

          // Acceleration / Precision Style
          ColumnLayout {
            Layout.fillWidth: true
            spacing: Style.space(6)

            Text {
              text: "Pointer Movement Style"
              color: root.foreground
              font.family: root.fontFamily
              font.pixelSize: Style.font.subtitle
              font.bold: true
            }

            RowLayout {
              Layout.fillWidth: true
              spacing: Style.space(8)

              // Card: Flat / Raw 1:1
              BorderSurface {
                Layout.fillWidth: true
                implicitHeight: Style.space(64)
                radius: Style.cornerRadius
                color: root.status.accel_profile === "flat" ? Style.selectedFillFor(root.foreground, root.accent) : Style.normalFillFor(root.foreground, root.accent)
                borderSpec: Border.controlSpec(root.status.accel_profile === "flat" ? "selected" : "normal", root.foreground, root.accent)

                ColumnLayout {
                  anchors.centerIn: parent
                  spacing: 2

                  RowLayout {
                    spacing: 4
                    Text { text: "󰓅"; color: root.foreground; font.family: root.fontFamily }
                    Text { text: "Precision (1:1)"; color: root.foreground; font.bold: true; font.family: root.fontFamily; font.pixelSize: Style.font.caption }
                  }
                  Text { text: "Gaming & Design"; color: root.dim; font.pixelSize: Style.space(9); font.family: root.fontFamily }
                }

                MouseArea {
                  anchors.fill: parent
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.applySettings({ accel_profile: "flat" })
                }
              }

              // Card: Adaptive
              BorderSurface {
                Layout.fillWidth: true
                implicitHeight: Style.space(64)
                radius: Style.cornerRadius
                color: root.status.accel_profile !== "flat" ? Style.selectedFillFor(root.foreground, root.accent) : Style.normalFillFor(root.foreground, root.accent)
                borderSpec: Border.controlSpec(root.status.accel_profile !== "flat" ? "selected" : "normal", root.foreground, root.accent)

                ColumnLayout {
                  anchors.centerIn: parent
                  spacing: 2

                  RowLayout {
                    spacing: 4
                    Text { text: "📈"; font.pixelSize: Style.font.caption }
                    Text { text: "Dynamic"; color: root.foreground; font.bold: true; font.family: root.fontFamily; font.pixelSize: Style.font.caption }
                  }
                  Text { text: "Adaptive Speed"; color: root.dim; font.pixelSize: Style.space(9); font.family: root.fontFamily }
                }

                MouseArea {
                  anchors.fill: parent
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.applySettings({ accel_profile: "adaptive" })
                }
              }
            }
          }

          // Left Handed Mode
          Toggle {
            Layout.fillWidth: true
            label: "Left-Handed Mode"
            description: "Swap primary and secondary mouse btns"
            checked: root.status.left_handed
            onClicked: root.applySettings({ left_handed: !root.status.left_handed })
          }

          Item { Layout.fillHeight: true }
        }

        // TAB 2: SCROLLING & BEHAVIOR
        ColumnLayout {
          anchors.fill: parent
          visible: root.activeTab === "scrolling"
          spacing: Style.space(12)

          // Natural Scrolling Toggle
          Toggle {
            Layout.fillWidth: true
            label: "Natural (Mobile) Scrolling"
            description: "Wheel down scrolls content down (touchpad/macOS style)"
            checked: root.status.natural_scroll
            onClicked: root.applySettings({ natural_scroll: !root.status.natural_scroll })
          }

          Toggle {
            Layout.fillWidth: true
            label: "Middle-Click Drag to Scroll"
            description: "Hold the middle button and move the mouse to scroll"
            checked: root.status.middle_drag_scroll === true
            enabled: !root.isSaving
            onClicked: root.applySettings({ middle_drag_scroll: !root.status.middle_drag_scroll })
          }

          // Scroll Speed Slider
          ColumnLayout {
            Layout.fillWidth: true
            spacing: Style.space(6)

            RowLayout {
              Layout.fillWidth: true
              Text {
                text: "Scroll Speed Multiplier"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.subtitle
                font.bold: true
              }
              Item { Layout.fillWidth: true }
              Text {
                text: Model.formatScrollSpeed(root.status.scroll_factor)
                color: Commons.Color.accent
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
            }

            RowLayout {
              Layout.fillWidth: true
              spacing: Style.space(8)

              Text { text: "🐌"; font.pixelSize: Style.font.body; Layout.alignment: Qt.AlignVCenter }

              PanelSlider {
                Layout.fillWidth: true
                bar: root.bar
                minimum: 0.2
                maximum: 8.0
                step: 0.2
                value: root.status.scroll_factor
                onReleased: function(v) {
                  root.applySettings({ scroll_factor: Math.round(v * 10) / 10 })
                }
              }

              Text { text: "⚡"; font.pixelSize: Style.font.body; Layout.alignment: Qt.AlignVCenter }
            }
          }

          // Focus Follows Mouse Toggle
          Toggle {
            Layout.fillWidth: true
            label: "Focus Follows Cursor"
            description: "Moving mouse over a window immediately activates it"
            checked: root.status.follow_mouse > 0
            onClicked: root.applySettings({ follow_mouse: root.status.follow_mouse > 0 ? 0 : 1 })
          }

          // Auto-refocus on close
          Toggle {
            Layout.fillWidth: true
            label: "Auto-Refocus on App Close"
            description: "Refocus window under cursor when an app closes"
            checked: root.status.mouse_refocus
            onClicked: root.applySettings({ mouse_refocus: !root.status.mouse_refocus })
          }

          Item { Layout.fillHeight: true }
        }

        // TAB 3: BUTTON MAPPINGS WITH DROPDOWN MENUS
        ColumnLayout {
          anchors.fill: parent
          visible: root.activeTab === "buttons"
          spacing: Style.space(10)

          Text {
            text: "Mouse Btn Mapping"
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }

          // Side Button 1 (Back / 275) Dropdown Row
          Item {
            Layout.fillWidth: true
            implicitHeight: Style.spacing.controlHeight

            Column {
              anchors.left: parent.left
              anchors.verticalCenter: parent.verticalCenter
              spacing: 1

              Text {
                text: "󰍽 Side Btn 1 (Bck)"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
              Text {
                text: "Physical btn 275"
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.space(9)
              }
            }

            Dropdown {
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              width: Style.space(180)
              showLabel: false
              value: root.status.button_mappings ? root.status.button_mappings.side_back : "default"
              options: Model.sideBackOptions()
              onChanged: function(val) {
                root.updateButtonMapping("side_back", val)
              }
            }
          }

          // Side Button 2 (Forward / 276) Dropdown Row
          Item {
            Layout.fillWidth: true
            implicitHeight: Style.spacing.controlHeight

            Column {
              anchors.left: parent.left
              anchors.verticalCenter: parent.verticalCenter
              spacing: 1

              Text {
                text: "󰍽 Side Btn 2 (Fwd)"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
              Text {
                text: "Physical btn 276"
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.space(9)
              }
            }

            Dropdown {
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              width: Style.space(180)
              showLabel: false
              value: root.status.button_mappings ? root.status.button_mappings.side_forward : "default"
              options: Model.sideForwardOptions()
              onChanged: function(val) {
                root.updateButtonMapping("side_forward", val)
              }
            }
          }

          // Middle Click (274) Dropdown Row
          Item {
            Layout.fillWidth: true
            implicitHeight: Style.spacing.controlHeight

            Column {
              anchors.left: parent.left
              anchors.verticalCenter: parent.verticalCenter
              spacing: 1

              Text {
                text: "󰍽 Middle Btn (Wheel)"
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
              }
              Text {
                text: "Physical btn 274"
                color: root.dim
                font.family: root.fontFamily
                font.pixelSize: Style.space(9)
              }
            }

            Dropdown {
              anchors.right: parent.right
              anchors.verticalCenter: parent.verticalCenter
              width: Style.space(180)
              showLabel: false
              value: root.status.button_mappings ? root.status.button_mappings.middle_click : "default"
              options: Model.middleClickOptions()
              onChanged: function(val) {
                root.updateButtonMapping("middle_click", val)
              }
            }
          }
          PanelSeparator {
            Layout.fillWidth: true
          }

          // Modifier Gestures Toggles
          Toggle {
            Layout.fillWidth: true
            label: "Super + Left Drag: Move Window"
            checked: root.status.button_mappings ? (root.status.button_mappings.super_left !== "disabled") : true
            onClicked: {
              var cur = root.status.button_mappings ? root.status.button_mappings.super_left : "move_window"
              root.updateButtonMapping("super_left", cur === "disabled" ? "move_window" : "disabled")
            }
          }

          Toggle {
            Layout.fillWidth: true
            label: "Super + Right Drag: Resize Window"
            checked: root.status.button_mappings ? (root.status.button_mappings.super_right !== "disabled") : true
            onClicked: {
              var cur = root.status.button_mappings ? root.status.button_mappings.super_right : "resize_window"
              root.updateButtonMapping("super_right", cur === "disabled" ? "resize_window" : "disabled")
            }
          }

          Toggle {
            Layout.fillWidth: true
            label: "Super + Scroll: Switch Workspaces"
            checked: root.status.button_mappings ? (root.status.button_mappings.super_wheel !== "disabled") : true
            onClicked: {
              var cur = root.status.button_mappings ? root.status.button_mappings.super_wheel : "workspace_scroll"
              root.updateButtonMapping("super_wheel", cur === "disabled" ? "workspace_scroll" : "disabled")
            }
          }

          // Simulate Button Press Row
          Text {
            text: "Simulate Button Press"
            color: root.foreground
            font.family: root.fontFamily
            font.pixelSize: Style.font.subtitle
            font.bold: true
          }

          RowLayout {
            Layout.fillWidth: true
            spacing: Style.space(8)

            Repeater {
              model: Model.simulateButtons()

              delegate: BorderSurface {
                Layout.fillWidth: true
                implicitHeight: Style.space(44)
                radius: Style.cornerRadius
                color: simArea.containsMouse ? Style.selectedFillFor(root.foreground, root.accent) : "transparent"
                borderSpec: Border.controlSpec(simArea.containsMouse ? "hover-cursor" : "normal", root.foreground, root.accent)

                Text {
                  anchors.centerIn: parent
                  text: modelData.label
                  color: root.foreground
                  font.family: root.fontFamily
                  font.pixelSize: Style.font.caption
                  font.bold: true
                }

                MouseArea {
                  id: simArea
                  anchors.fill: parent
                  hoverEnabled: true
                  cursorShape: Qt.PointingHandCursor
                  onClicked: root.simulateButton(modelData.value)
                }
              }
            }
          }

          PanelSeparator {
            Layout.fillWidth: true
          }

          // Interactive Testing Box
          BorderSurface {
            id: testBox
            Layout.fillWidth: true
            implicitHeight: Style.space(42)
            radius: Style.cornerRadius
            color: testArea.containsMouse ? Style.selectedFillFor(root.foreground, root.accent) : Style.normalFillFor(root.foreground, root.accent)
            borderSpec: Border.controlSpec(testArea.containsMouse ? "hover-cursor" : "normal", root.foreground, root.accent)

            property string testMsg: "Click or scroll here to test btns"
            property int clickCount: 0

            RowLayout {
              anchors.centerIn: parent
              spacing: Style.space(8)

              Text {
                text: "󰛤"
                color: Commons.Color.accent
                font.family: root.fontFamily
                font.pixelSize: Style.font.body
                Layout.alignment: Qt.AlignVCenter
              }

              Text {
                text: testBox.testMsg
                textFormat: Text.PlainText
                color: root.foreground
                font.family: root.fontFamily
                font.pixelSize: Style.font.caption
                font.bold: true
                Layout.alignment: Qt.AlignVCenter
              }
            }

            MouseArea {
              id: testArea
              anchors.fill: parent
              hoverEnabled: true
              acceptedButtons: Qt.LeftButton | Qt.RightButton | Qt.MiddleButton | Qt.BackButton | Qt.ForwardButton
              cursorShape: Qt.PointingHandCursor

              onClicked: function(mouse) {
                testBox.clickCount += 1
                var bName = "Left Btn"
                if (mouse.button === Qt.RightButton) bName = "Right Btn"
                else if (mouse.button === Qt.MiddleButton) bName = "Middle Btn (274)"
                else if (mouse.button === Qt.BackButton) bName = "Side Btn 1 (Bck / 275)"
                else if (mouse.button === Qt.ForwardButton) bName = "Side Btn 2 (Fwd / 276)"
                testBox.testMsg = bName + " detected! (#" + testBox.clickCount + ")"
              }

              onWheel: function(wheel) {
                var dir = wheel.angleDelta.y > 0 ? "Up" : "Down"
                testBox.testMsg = "Scrolled " + dir + " (Delta: " + wheel.angleDelta.y + ")"
              }
            }
          }
        }
      }

      PanelSeparator {
        Layout.fillWidth: true
      }

      // Footer Row: Reset & Live Status
      RowLayout {
        Layout.fillWidth: true
        spacing: Style.space(8)

        BorderSurface {
          implicitHeight: Style.space(28)
          implicitWidth: Style.space(120)
          radius: Style.cornerRadius
          color: resetHover.hovered ? Style.selectedFillFor(root.foreground, root.urgent) : "transparent"
          borderSpec: Border.controlSpec("normal", root.foreground, root.accent)
          Layout.alignment: Qt.AlignVCenter

          RowLayout {
            anchors.centerIn: parent
            spacing: 4

            Text { text: "󰁯"; color: resetHover.hovered ? root.urgent : root.foreground; font.family: root.fontFamily }
            Text { text: "Reset Defaults"; color: resetHover.hovered ? root.urgent : root.foreground; font.family: root.fontFamily; font.pixelSize: Style.font.caption }
          }

          MouseArea {
            id: resetHover
            anchors.fill: parent
            hoverEnabled: true
            cursorShape: Qt.PointingHandCursor
            onClicked: root.resetDefaults()
          }
        }

        Item { Layout.fillWidth: true }

        Text {
          text: root.isSaving ? "Saving…" : (root.lastActionNote ? "✓ " + root.lastActionNote : "Live in Hyprland")
          color: root.isSaving ? Commons.Color.accent : (root.lastActionNote.indexOf("Error") === 0 || root.lastActionNote === "Failed" || root.lastActionNote === "Partial save" ? root.urgent : root.dim)
          font.family: root.fontFamily
          font.pixelSize: Style.font.caption
          Layout.alignment: Qt.AlignVCenter
        }
      }

      // Refusal detail (data.error / data.path), rendered as PlainText
      Text {
        visible: root.lastErrorDetail !== ""
        text: root.lastErrorDetail
        textFormat: Text.PlainText
        color: root.urgent
        font.family: root.fontFamily
        font.pixelSize: Style.font.caption
        Layout.fillWidth: true
        wrapMode: Text.Wrap
        Layout.alignment: Qt.AlignVCenter
      }
    }
  }
}
