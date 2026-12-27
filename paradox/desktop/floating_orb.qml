import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Window {
    id: root
    width: 380
    height: chatOpen ? 480 : 220
    x: Math.round((Screen.width - width) / 2)
    y: 10
    visible: true
    color: "transparent"
    flags: Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint

    property string orbMode: backend ? backend.mode : "idle"
    property bool isOnline: backend ? backend.online : false
    property string orbTitle: backend ? backend.title : "PARADOX"
    property string orbCaption: backend ? backend.caption : "Tap to speak"
    property string confirmPrompt: backend ? backend.confirmText : ""
    property bool hasConfirm: confirmPrompt.length > 0
    property bool pillExpanded: backend ? backend.expanded : false
    property bool menuOpen: false
    property bool chatOpen: false
    property real wavePhase: 0.0

    // 60 FPS smooth animation ticker
    FrameAnimation {
        running: true
        onTriggered: {
            var spd = orbMode === "thinking" ? 0.14 : (orbMode === "speaking" ? 0.11 : (orbMode === "listening" ? 0.08 : 0.032))
            wavePhase += spd
            orbCanvas.requestPaint()
        }
    }

    onPillExpandedChanged: {
        if (!pillExpanded) {
            menuOpen = false
            chatOpen = false
            if (backend) backend.setChatOpen(false)
        }
    }

    Connections {
        target: backend
        function onVisibilityRequested(vis) {
            if (vis) {
                root.show()
                root.raise()
            } else {
                root.hide()
            }
        }
    }

    // Dynamic Island Morphing Pill (Idle = 60x60 App-Icon Orb -> Active = 344x58 Pill)
    Rectangle {
        id: island
        anchors.horizontalCenter: parent.horizontalCenter
        y: 8
        width: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? 344 : 60
        height: 60
        radius: 30
        color: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? "#E6081224" : "transparent"
        border.width: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? 1.2 : 0
        border.color: isOnline ? "#8838D8FF" : "#557A9CB8"
        clip: true

        Behavior on width {
            SpringAnimation { spring: 4.2; damping: 0.45; mass: 0.9 }
        }
        Behavior on color {
            ColorAnimation { duration: 180 }
        }

        // Drag window smoothly from pill background
        MouseArea {
            anchors.fill: parent
            acceptedButtons: Qt.LeftButton | Qt.RightButton
            onPressed: (mouse) => {
                if (mouse.button === Qt.RightButton) {
                    if (!pillExpanded && backend) backend.setExpanded(true)
                    menuOpen = !menuOpen
                }
            }
            onPositionChanged: (mouse) => {
                if (mouse.buttons & Qt.LeftButton) {
                    root.startSystemMove()
                }
            }
        }

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? 8 : 0
            anchors.rightMargin: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? 10 : 0
            spacing: 10

            // 60 FPS GPU-Composited Liquid Orb
            Item {
                id: orbWrap
                Layout.preferredWidth: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? 44 : 60
                Layout.preferredHeight: (pillExpanded || menuOpen || chatOpen || hasConfirm) ? 44 : 60
                Layout.alignment: Qt.AlignVCenter

                Behavior on Layout.preferredWidth { NumberAnimation { duration: 180; easing.type: Easing.OutCubic } }
                Behavior on Layout.preferredHeight { NumberAnimation { duration: 180; easing.type: Easing.OutCubic } }

                Canvas {
                    id: orbCanvas
                    anchors.fill: parent
                    renderTarget: Canvas.FramebufferObject
                    onPaint: {
                        var ctx = getContext("2d")
                        var w = width
                        var h = height
                        var cx = w / 2
                        var cy = h / 2
                        ctx.clearRect(0, 0, w, h)

                        var active = (orbMode === "listening" || orbMode === "speaking" || orbMode === "thinking")
                        var pulse = 0.5 + 0.5 * Math.sin(wavePhase * 1.5)
                        var baseR = Math.min(w, h) * (active ? (0.37 + 0.045 * pulse) : (0.36 + 0.02 * pulse))

                        // Outer soft iridescent halo
                        var halo = ctx.createRadialGradient(cx, cy, baseR * 0.25, cx, cy, baseR * 1.32)
                        if (orbMode === "thinking") {
                            halo.addColorStop(0.0, "rgba(130, 140, 255, 0.55)")
                            halo.addColorStop(0.6, "rgba(0, 212, 255, 0.20)")
                        } else if (orbMode === "listening") {
                            halo.addColorStop(0.0, "rgba(0, 240, 255, 0.62)")
                            halo.addColorStop(0.6, "rgba(60, 150, 255, 0.24)")
                        } else {
                            halo.addColorStop(0.0, active ? "rgba(0, 225, 255, 0.55)" : "rgba(0, 212, 255, 0.34)")
                            halo.addColorStop(0.6, "rgba(95, 110, 255, 0.14)")
                        }
                        halo.addColorStop(1.0, "rgba(0, 0, 0, 0.0)")
                        ctx.fillStyle = halo
                        ctx.beginPath()
                        ctx.arc(cx, cy, baseR * 1.32, 0, Math.PI * 2)
                        ctx.fill()

                        // Liquid sphere gradient
                        var sph = ctx.createRadialGradient(cx - baseR * 0.3, cy - baseR * 0.3, baseR * 0.08, cx, cy, baseR)
                        if (orbMode === "thinking") {
                            sph.addColorStop(0.0, "rgba(215, 228, 255, 0.98)")
                            sph.addColorStop(0.55, "rgba(98, 128, 255, 0.92)")
                            sph.addColorStop(1.0, "rgba(18, 36, 110, 0.96)")
                        } else {
                            sph.addColorStop(0.0, "rgba(195, 250, 255, 0.98)")
                            sph.addColorStop(0.55, isOnline ? "rgba(0, 185, 255, 0.92)" : "rgba(90, 130, 175, 0.72)")
                            sph.addColorStop(1.0, "rgba(8, 42, 118, 0.96)")
                        }
                        ctx.fillStyle = sph
                        ctx.beginPath()
                        ctx.arc(cx, cy, baseR, 0, Math.PI * 2)
                        ctx.fill()

                        // Continuous flowing sine-wave inside orb
                        ctx.save()
                        ctx.beginPath()
                        ctx.arc(cx, cy, baseR * 0.86, 0, Math.PI * 2)
                        ctx.clip()
                        var amp = active ? (baseR * 0.24) : (baseR * 0.08)
                        for (var l = 0; l < 2; l++) {
                            ctx.strokeStyle = l === 0 ? "rgba(230, 252, 255, 0.82)" : "rgba(140, 235, 255, 0.45)"
                            ctx.lineWidth = l === 0 ? 1.8 : 1.2
                            ctx.beginPath()
                            for (var px = cx - baseR; px <= cx + baseR; px += 2) {
                                var nx = (px - cx) / Math.max(1, baseR)
                                var py = cy + Math.sin(nx * 3.4 + wavePhase * 2.1 + l * 1.6) * amp * (1.0 - Math.abs(nx) * 0.35)
                                if (px === cx - baseR) ctx.moveTo(px, py)
                                else ctx.lineTo(px, py)
                            }
                            ctx.stroke()
                        }
                        ctx.restore()

                        // Crisp glass specular highlight
                        ctx.fillStyle = "rgba(255, 255, 255, 0.55)"
                        ctx.beginPath()
                        ctx.arc(cx - baseR * 0.32, cy - baseR * 0.32, baseR * 0.17, 0, Math.PI * 2)
                        ctx.fill()
                    }
                }

                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    acceptedButtons: Qt.LeftButton | Qt.RightButton
                    onClicked: (mouse) => {
                        if (mouse.button === Qt.RightButton) {
                            if (!pillExpanded && backend) backend.setExpanded(true)
                            menuOpen = !menuOpen
                        } else if (backend) {
                            backend.toggleMic()
                        }
                    }
                }
            }

            // Center Status & Live Caption (Visible when expanded)
            ColumnLayout {
                visible: pillExpanded || menuOpen || chatOpen || hasConfirm
                Layout.fillWidth: true
                Layout.alignment: Qt.AlignVCenter
                spacing: 1

                Text {
                    text: orbTitle
                    color: "#EEF9FF"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                }
                Text {
                    text: orbCaption
                    color: "#7EE8FF"
                    font.pixelSize: 11
                    elide: Text.ElideRight
                    Layout.fillWidth: true
                }
            }

            // Cleanly Aligned Right Controls: Chat (💬) + Three-Dots (⋯) + Stop/Close (✕)
            Row {
                visible: pillExpanded || menuOpen || chatOpen || hasConfirm
                Layout.alignment: Qt.AlignVCenter
                spacing: 6

                // Chat Box Toggle Button (💬)
                Rectangle {
                    width: 34
                    height: 34
                    radius: 17
                    color: chatOpen ? "#4400D4FF" : (chatBtnMa.containsMouse ? "#28FFFFFF" : "#16FFFFFF")
                    border.width: 1
                    border.color: chatOpen ? "#8800E5FF" : "#2EFFFFFF"

                    Text {
                        anchors.centerIn: parent
                        text: "💬"
                        font.pixelSize: 14
                    }
                    MouseArea {
                        id: chatBtnMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            chatOpen = !chatOpen
                            menuOpen = false
                            if (backend) backend.setChatOpen(chatOpen)
                            if (chatOpen) chatField.forceActiveFocus()
                        }
                    }
                }

                // Three-Dots Button (⋯)
                Rectangle {
                    width: 34
                    height: 34
                    radius: 17
                    color: menuOpen ? "#4400D4FF" : (dotsMa.containsMouse ? "#28FFFFFF" : "#16FFFFFF")
                    border.width: 1
                    border.color: menuOpen ? "#8800E5FF" : "#2EFFFFFF"

                    Text {
                        anchors.centerIn: parent
                        text: "⋯"
                        color: "#EAF9FF"
                        font.pixelSize: 16
                        font.weight: Font.Bold
                    }
                    MouseArea {
                        id: dotsMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: menuOpen = !menuOpen
                    }
                }

                // Stop / Minimize Button
                Rectangle {
                    width: 34
                    height: 34
                    radius: 17
                    color: stopMa.containsMouse ? "#45FF4757" : "#22FF4757"
                    border.width: 1
                    border.color: "#55FF6B81"

                    Text {
                        anchors.centerIn: parent
                        text: (orbMode === "speaking" || orbMode === "listening") ? "■" : "✕"
                        color: "#FF9AA5"
                        font.pixelSize: 11
                        font.weight: Font.Bold
                    }
                    MouseArea {
                        id: stopMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            if (orbMode === "speaking" || orbMode === "listening") {
                                if (backend) backend.stopAll()
                            } else {
                                menuOpen = false
                                chatOpen = false
                                if (backend) {
                                    backend.setChatOpen(false)
                                    backend.setExpanded(false)
                                }
                            }
                        }
                    }
                }

                // Permanent Close / Quit Button (⏻)
                Rectangle {
                    width: 34
                    height: 34
                    radius: 17
                    color: quitHdrMa.containsMouse ? "#55FF4757" : "#22FF4757"
                    border.width: 1
                    border.color: "#66FF6B81"

                    Text {
                        anchors.centerIn: parent
                        text: "⏻"
                        color: "#FFB3BC"
                        font.pixelSize: 13
                        font.weight: Font.Bold
                    }
                    MouseArea {
                        id: quitHdrMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: if (backend) backend.quitOrb()
                    }
                }
            }
        }
    }

    // Sleek Icon-First Action Pill (Revealed by Three-Dots ⋯)
    Rectangle {
        id: actionDock
        anchors.horizontalCenter: parent.horizontalCenter
        y: island.y + island.height + 8
        width: 344
        height: 58
        radius: 29
        color: "#E8081224"
        border.width: 1.1
        border.color: "#6638D8FF"
        visible: opacity > 0.02
        opacity: menuOpen ? 1.0 : 0.0
        scale: menuOpen ? 1.0 : 0.94

        Behavior on opacity { NumberAnimation { duration: 160 } }
        Behavior on scale { NumberAnimation { duration: 160; easing.type: Easing.OutCubic } }

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 12
            anchors.rightMargin: 12
            spacing: 4

            Repeater {
                model: [
                    { icon: "◎", label: "Circle", action: "circle" },
                    { icon: "◈", label: "Scan", action: "scan" },
                    { icon: "💬", label: "Chat", action: "chat" },
                    { icon: "⊞", label: "HUD", action: "hud" },
                    { icon: "⏻", label: "Quit", action: "quit" }
                ]
                delegate: Item {
                    Layout.fillWidth: true
                    Layout.fillHeight: true

                    Rectangle {
                        anchors.centerIn: parent
                        width: 56
                        height: 46
                        radius: 23
                        color: actMa.containsMouse ? "#2800D4FF" : "transparent"

                        Column {
                            anchors.centerIn: parent
                            spacing: 2
                            Text {
                                anchors.horizontalCenter: parent.horizontalCenter
                                text: modelData.icon
                                color: modelData.action === "quit" ? "#FF9AA5" : "#9CEEFF"
                                font.pixelSize: 15
                            }
                            Text {
                                anchors.horizontalCenter: parent.horizontalCenter
                                text: modelData.label
                                color: "#D6F4FF"
                                font.pixelSize: 10
                                font.weight: Font.Medium
                            }
                        }

                        MouseArea {
                            id: actMa
                            anchors.fill: parent
                            hoverEnabled: true
                            cursorShape: Qt.PointingHandCursor
                            onClicked: {
                                var act = modelData.action
                                if (act === "chat") {
                                    chatOpen = !chatOpen
                                    menuOpen = false
                                    if (backend) backend.setChatOpen(chatOpen)
                                    if (chatOpen) chatField.forceActiveFocus()
                                } else {
                                    menuOpen = false
                                    if (!backend) return
                                    if (act === "circle") backend.circleSearch()
                                    else if (act === "scan") backend.scanScreen()
                                    else if (act === "hud") backend.openHud()
                                    else if (act === "quit") backend.quitOrb()
                                }
                            }
                        }
                    }
                }
            }
        }
    }

    // Floating Chat Box Drawer (when Chat is opened)
    Rectangle {
        id: chatDock
        anchors.horizontalCenter: parent.horizontalCenter
        y: (menuOpen ? actionDock.y + actionDock.height : island.y + island.height) + 8
        width: 356
        height: 330
        radius: 20
        color: "#F0081224"
        border.width: 1.1
        border.color: "#7738D8FF"
        visible: chatOpen && !hasConfirm
        clip: true

        function submitChat() {
            var txt = chatField.text.trim()
            if (txt.length > 0 && backend) {
                backend.sendPrompt(txt)
                chatField.text = ""
                chatField.forceActiveFocus()
            }
        }

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: 10
            spacing: 8

            // Chat Header
            RowLayout {
                Layout.fillWidth: true
                spacing: 6

                Text {
                    text: "PARADOX Chat"
                    color: "#B9EEFF"
                    font.pixelSize: 12
                    font.weight: Font.DemiBold
                    Layout.fillWidth: true
                }

                Rectangle {
                    width: 48
                    height: 22
                    radius: 11
                    color: hudLinkMa.containsMouse ? "#2800D4FF" : "#14FFFFFF"
                    Text {
                        anchors.centerIn: parent
                        text: "HUD ↗"
                        color: "#8EEBFF"
                        font.pixelSize: 10
                    }
                    MouseArea {
                        id: hudLinkMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: if (backend) backend.openHud()
                    }
                }

                Rectangle {
                    width: 24
                    height: 22
                    radius: 11
                    color: reloadMa.containsMouse ? "#2800D4FF" : "#14FFFFFF"
                    Text {
                        anchors.centerIn: parent
                        text: "↻"
                        color: "#8EEBFF"
                        font.pixelSize: 12
                    }
                    MouseArea {
                        id: reloadMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: if (backend) backend.loadHistory()
                    }
                }

                Rectangle {
                    width: 24
                    height: 22
                    radius: 11
                    color: closeChatMa.containsMouse ? "#38FF4757" : "#18FF4757"
                    Text {
                        anchors.centerIn: parent
                        text: "✕"
                        color: "#FF9AA5"
                        font.pixelSize: 10
                        font.weight: Font.Bold
                    }
                    MouseArea {
                        id: closeChatMa
                        anchors.fill: parent
                        hoverEnabled: true
                        cursorShape: Qt.PointingHandCursor
                        onClicked: {
                            chatOpen = false
                            if (backend) backend.setChatOpen(false)
                        }
                    }
                }
            }

            // Scrollable Message History
            ListView {
                id: chatList
                Layout.fillWidth: true
                Layout.fillHeight: true
                clip: true
                spacing: 8
                model: backend ? backend.chatMessages : []
                ScrollBar.vertical: ScrollBar { policy: ScrollBar.AsNeeded }

                onCountChanged: Qt.callLater(() => chatList.positionViewAtEnd())

                Connections {
                    target: backend
                    function onChatChanged() {
                        Qt.callLater(() => chatList.positionViewAtEnd())
                    }
                }

                delegate: Item {
                    width: chatList.width
                    height: bubble.height

                    property bool isUser: modelData.role === "user"

                    Text {
                        id: sizer
                        visible: false
                        text: modelData.content || ""
                        font.pixelSize: 12
                    }

                    Rectangle {
                        id: bubble
                        width: Math.min(chatList.width * 0.84, Math.max(56, sizer.implicitWidth + (isUser ? 22 : 42)))
                        height: msgText.implicitHeight + 14
                        anchors.right: isUser ? parent.right : undefined
                        anchors.left: isUser ? undefined : parent.left
                        radius: 14
                        color: isUser ? "#2E00B4E6" : "#CC12223C"
                        border.width: 1
                        border.color: isUser ? "#6600E5FF" : "#3378B8D8"

                        TextEdit {
                            id: msgText
                            x: 10
                            y: 7
                            width: bubble.width - (isUser ? 20 : 38)
                            text: modelData.content || ""
                            color: "#EEF9FF"
                            font.pixelSize: 12
                            wrapMode: TextEdit.Wrap
                            readOnly: true
                            selectByMouse: true
                        }

                        Text {
                            visible: !isUser
                            anchors.top: parent.top
                            anchors.right: parent.right
                            anchors.topMargin: 6
                            anchors.rightMargin: 8
                            text: "⧉"
                            color: copyBubbleMa.containsMouse ? "#00E5FF" : "#6FA6C8"
                            font.pixelSize: 11

                            MouseArea {
                                id: copyBubbleMa
                                anchors.fill: parent
                                anchors.margins: -4
                                hoverEnabled: true
                                cursorShape: Qt.PointingHandCursor
                                onClicked: if (backend) backend.copyText(modelData.content || "")
                            }
                        }
                    }
                }
            }

            // Message Input Bar
            Rectangle {
                Layout.fillWidth: true
                height: 42
                radius: 21
                color: "#18FFFFFF"
                border.width: 1
                border.color: "#4438D8FF"

                RowLayout {
                    anchors.fill: parent
                    anchors.leftMargin: 12
                    anchors.rightMargin: 5
                    spacing: 6

                    TextField {
                        id: chatField
                        Layout.fillWidth: true
                        placeholderText: "Message PARADOX..."
                        placeholderTextColor: "#789BB8"
                        color: "#EEF9FF"
                        font.pixelSize: 12
                        background: Item {}
                        onAccepted: chatDock.submitChat()
                    }

                    Rectangle {
                        width: 32
                        height: 32
                        radius: 16
                        color: "#00D4FF"
                        Text {
                            anchors.centerIn: parent
                            text: "↑"
                            color: "#020A16"
                            font.pixelSize: 14
                            font.weight: Font.Bold
                        }
                        MouseArea {
                            anchors.fill: parent
                            cursorShape: Qt.PointingHandCursor
                            onClicked: chatDock.submitChat()
                        }
                    }
                }
            }
        }
    }

    // Confirmation Pill (Approve / Cancel)
    Rectangle {
        anchors.horizontalCenter: parent.horizontalCenter
        y: (menuOpen ? actionDock.y + actionDock.height : island.y + island.height) + 8
        width: 344
        height: 52
        radius: 26
        color: "#F0081224"
        border.width: 1.2
        border.color: "#88FFBD4A"
        visible: hasConfirm

        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: 14
            anchors.rightMargin: 10
            spacing: 8

            Text {
                Layout.fillWidth: true
                text: confirmPrompt
                color: "#FFF1D0"
                font.pixelSize: 11
                elide: Text.ElideRight
            }

            Rectangle {
                width: 64
                height: 30
                radius: 15
                color: "#222ED573"
                border.width: 1
                border.color: "#772ED573"
                Text {
                    anchors.centerIn: parent
                    text: "Approve"
                    color: "#8BFFB8"
                    font.pixelSize: 11
                    font.weight: Font.DemiBold
                }
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: if (backend) backend.confirmDecision(true)
                }
            }

            Rectangle {
                width: 58
                height: 30
                radius: 15
                color: "#22FF4757"
                border.width: 1
                border.color: "#77FF4757"
                Text {
                    anchors.centerIn: parent
                    text: "Cancel"
                    color: "#FF9AA5"
                    font.pixelSize: 11
                    font.weight: Font.DemiBold
                }
                MouseArea {
                    anchors.fill: parent
                    cursorShape: Qt.PointingHandCursor
                    onClicked: if (backend) backend.confirmDecision(false)
                }
            }
        }
    }
}
