from __future__ import annotations

import json
import logging
import sys
import time
import threading
from dataclasses import dataclass, asdict, field
from pathlib import Path
from typing import Any, List, Optional, Sequence, Literal, cast

import mido
from pythonosc.dispatcher import Dispatcher
from pythonosc.osc_server import ThreadingOSCUDPServer
from pythonosc import udp_client
from PySide6 import QtCore, QtGui, QtWidgets
from test_gui import (
    LogWidget as TestLogWidget,
    MidiMonitor as TestMidiMonitor,
    MidiTestPanel,
    OscListener as TestOscListener,
    OscTestPanel,
)

# Check if MIDI backend is available
MIDI_AVAILABLE = True
try:
    # Test if we can access MIDI functions
    mido.get_input_names()  # type: ignore[attr-defined]
except Exception:
    MIDI_AVAILABLE = False

APP_NAME = "OSC & MIDI Monitor and Manipulator v1.2.0"
# Pastel clay color palette
STATUS_IDLE = "#3a3a3a"
STATUS_ACTIVE = "#c4a57b"  # Warm clay
STATUS_ERROR = "#d4978d"   # Terracotta

# Set up logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)


@dataclass
class OscToMidiMapping:
    osc_path: str
    message_type: Literal["note", "cc"]
    channel: int
    note: int = 60
    velocity: int = 100
    cc: int = 1


@dataclass
class MidiToOscMapping:
    message_type: Literal["note_on", "note_off", "cc"]
    channel: int
    note: Optional[int] = None
    velocity: Optional[int] = None
    cc: Optional[int] = None
    osc_path: str = "/"
    osc_args: List[Any] = field(default_factory=list)


@dataclass
class PresetData:
    osc_to_midi: List[OscToMidiMapping] = field(default_factory=list)
    midi_to_osc: List[MidiToOscMapping] = field(default_factory=list)


class EventBridge(QtCore.QObject):
    osc_message_received = QtCore.Signal(str, list, str)
    midi_message_received = QtCore.Signal(str, object)


class StatusIndicator(QtWidgets.QLabel):
    def __init__(self, diameter: int = 16, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._diameter = diameter
        self.setFixedSize(diameter, diameter)
        self.set_color(STATUS_IDLE)
        # Add tooltip for better UX
        self.setToolTip("Status: Idle")

    def set_color(self, color: str) -> None:
        radius = self._diameter // 2
        self.setStyleSheet(f"""
            border-radius: {radius}px;
            background: qradialgradient(cx:0.5, cy:0.5, radius:0.5,
                fx:0.3, fy:0.3, stop:0 {color}, stop:1 rgba(0,0,0,0.8));
            border: 1px solid rgba(255, 255, 255, 0.1);
        """)
        # Update tooltip based on color
        if color == STATUS_ACTIVE:
            self.setToolTip("Status: Active")
        elif color == STATUS_ERROR:
            self.setToolTip("Status: Error/Disconnected")
        else:
            self.setToolTip("Status: Idle")


class MonitorPanel(QtWidgets.QWidget):
    def __init__(self, parent: Optional["MainWindow"] = None) -> None:
        super().__init__(parent)
        self.setObjectName("monitorPanel")
        self._parent = parent
        self.midi_monitor: Optional[TestMidiMonitor] = None
        self.osc_listener: Optional[TestOscListener] = None
        self.auto_send_timer = QtCore.QTimer(self)

        self._build_ui()
        self._connect_signals()
        self.refresh_midi_monitor_ports()

    def _build_ui(self) -> None:
        main_layout = QtWidgets.QVBoxLayout(self)
        main_layout.setContentsMargins(0, 0, 0, 0)

        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)

        left_widget = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left_widget)
        left_layout.setContentsMargins(0, 0, 0, 0)

        self.midi_panel = MidiTestPanel()
        self.osc_panel = OscTestPanel()
        left_layout.addWidget(self.midi_panel)
        left_layout.addWidget(self.osc_panel)
        left_layout.addStretch()

        right_widget = QtWidgets.QWidget()
        right_layout = QtWidgets.QVBoxLayout(right_widget)
        right_layout.setContentsMargins(0, 0, 0, 0)

        monitor_controls = QtWidgets.QGroupBox("Monitor Settings")
        monitor_layout = QtWidgets.QGridLayout(monitor_controls)
        monitor_layout.addWidget(QtWidgets.QLabel("MIDI Input:"), 0, 0)
        self.midi_monitor_combo = QtWidgets.QComboBox()
        self.midi_monitor_refresh = QtWidgets.QPushButton("↻")
        self.midi_monitor_refresh.setMaximumWidth(30)
        monitor_layout.addWidget(self.midi_monitor_combo, 0, 1)
        monitor_layout.addWidget(self.midi_monitor_refresh, 0, 2)

        self.midi_monitor_toggle = QtWidgets.QPushButton("Start MIDI Monitor")
        self.midi_monitor_toggle.setCheckable(True)
        monitor_layout.addWidget(self.midi_monitor_toggle, 0, 3)

        monitor_layout.addWidget(QtWidgets.QLabel("OSC Listen Port:"), 1, 0)
        self.osc_listen_port = QtWidgets.QSpinBox()
        self.osc_listen_port.setRange(1, 65535)
        self.osc_listen_port.setValue(8000)
        monitor_layout.addWidget(self.osc_listen_port, 1, 1)

        self.osc_listener_toggle = QtWidgets.QPushButton("Start OSC Listener")
        self.osc_listener_toggle.setCheckable(True)
        monitor_layout.addWidget(self.osc_listener_toggle, 1, 3)

        right_layout.addWidget(monitor_controls)

        log_tabs = QtWidgets.QTabWidget()
        self.midi_sent_log = TestLogWidget("MIDI Sent")
        self.midi_recv_log = TestLogWidget("MIDI Received")
        self.osc_sent_log = TestLogWidget("OSC Sent")
        self.osc_recv_log = TestLogWidget("OSC Received")

        log_tabs.addTab(self.midi_sent_log, "MIDI Sent")
        log_tabs.addTab(self.midi_recv_log, "MIDI Received")
        log_tabs.addTab(self.osc_sent_log, "OSC Sent")
        log_tabs.addTab(self.osc_recv_log, "OSC Received")

        right_layout.addWidget(log_tabs, 1)

        splitter.addWidget(left_widget)
        splitter.addWidget(right_widget)
        splitter.setSizes([420, 780])
        main_layout.addWidget(splitter)

    def _connect_signals(self) -> None:
        self.midi_panel.refresh_btn.clicked.connect(self.midi_panel.refresh_midi_ports)
        self.midi_panel.note_on_btn.clicked.connect(self._send_note_on)
        self.midi_panel.note_off_btn.clicked.connect(self._send_note_off)
        self.midi_panel.note_pulse_btn.clicked.connect(self._send_note_pulse)
        self.midi_panel.cc_send_btn.clicked.connect(self._send_cc)
        self.midi_panel.chord_btn.clicked.connect(self._send_chord)
        self.midi_panel.scale_btn.clicked.connect(self._send_scale)
        self.midi_panel.random_btn.clicked.connect(self._send_random)

        self.osc_panel.send_osc_btn.clicked.connect(self._send_custom_osc)
        self.osc_panel.osc_note_btn.clicked.connect(lambda: self._send_preset_osc("/test/note", [60, 100]))
        self.osc_panel.osc_cc_btn.clicked.connect(lambda: self._send_preset_osc("/test/cc", [1, 64]))
        self.osc_panel.osc_fader_btn.clicked.connect(lambda: self._send_preset_osc("/test/fader", [0.75]))
        self.osc_panel.osc_trigger_btn.clicked.connect(lambda: self._send_preset_osc("/test/trigger", []))
        self.osc_panel.auto_send_btn.toggled.connect(self._toggle_auto_send)

        self.midi_monitor_refresh.clicked.connect(self.refresh_midi_monitor_ports)
        self.midi_monitor_toggle.toggled.connect(self._toggle_midi_monitor)
        self.osc_listener_toggle.toggled.connect(self._toggle_osc_listener)
        self.auto_send_timer.timeout.connect(self._auto_send_tick)

    def append_osc(self, line: str) -> None:
        self.osc_recv_log.append(line, "#ffaa00")

    def append_midi(self, line: str) -> None:
        if " input:" in line:
            self.midi_recv_log.append(line, "#ffaa00")
        else:
            self.midi_sent_log.append(line, "#00ff88")

    def refresh_midi_monitor_ports(self) -> None:
        current = self.midi_monitor_combo.currentText()
        self.midi_monitor_combo.clear()
        if not MIDI_AVAILABLE:
            self.midi_monitor_combo.addItem("(MIDI not available)")
            return
        try:
            inputs = mido.get_input_names()  # type: ignore[attr-defined]
            if not inputs:
                self.midi_monitor_combo.addItem("(No MIDI inputs)")
            else:
                self.midi_monitor_combo.addItems(inputs)
                if current in inputs:
                    self.midi_monitor_combo.setCurrentText(current)
        except Exception as exc:  # noqa: BLE001
            self.midi_monitor_combo.addItem(f"Error: {exc}")

    def _send_note_on(self) -> None:
        channel = self.midi_panel.note_channel.value() - 1
        note = self.midi_panel.note_number.value()
        velocity = self.midi_panel.note_velocity.value()
        msg = mido.Message("note_on", channel=channel, note=note, velocity=velocity)
        if self.midi_panel.send_message(msg):
            self.midi_sent_log.append(f"Ch{channel + 1} Note ON: {note} Vel: {velocity}", "#00ff88")

    def _send_note_off(self) -> None:
        channel = self.midi_panel.note_channel.value() - 1
        note = self.midi_panel.note_number.value()
        msg = mido.Message("note_off", channel=channel, note=note, velocity=0)
        if self.midi_panel.send_message(msg):
            self.midi_sent_log.append(f"Ch{channel + 1} Note OFF: {note}", "#ff8800")

    def _send_note_pulse(self) -> None:
        self._send_note_on()
        QtCore.QTimer.singleShot(200, self._send_note_off)

    def _send_cc(self) -> None:
        channel = self.midi_panel.cc_channel.value() - 1
        cc = self.midi_panel.cc_number.value()
        value = self.midi_panel.cc_value.value()
        msg = mido.Message("control_change", channel=channel, control=cc, value=value)
        if self.midi_panel.send_message(msg):
            self.midi_sent_log.append(f"Ch{channel + 1} CC{cc}: {value}", "#00aaff")

    def _send_chord(self) -> None:
        threading.Thread(target=self._send_chord_thread, daemon=True).start()

    def _send_chord_thread(self) -> None:
        channel = self.midi_panel.note_channel.value() - 1
        notes = [60, 64, 67]
        for note in notes:
            msg = mido.Message("note_on", channel=channel, note=note, velocity=80)
            if self.midi_panel.send_message(msg):
                self.midi_sent_log.append(f"Chord: Ch{channel + 1} Note ON: {note}", "#ff00ff")
            time.sleep(0.05)
        time.sleep(0.8)
        for note in notes:
            msg = mido.Message("note_off", channel=channel, note=note, velocity=0)
            self.midi_panel.send_message(msg)
            self.midi_sent_log.append(f"Chord: Ch{channel + 1} Note OFF: {note}", "#ff00ff")
            time.sleep(0.05)

    def _send_scale(self) -> None:
        threading.Thread(target=self._send_scale_thread, daemon=True).start()

    def _send_scale_thread(self) -> None:
        channel = self.midi_panel.note_channel.value() - 1
        scale = [60, 62, 64, 65, 67, 69, 71, 72]
        for note in scale:
            on_msg = mido.Message("note_on", channel=channel, note=note, velocity=70)
            if self.midi_panel.send_message(on_msg):
                self.midi_sent_log.append(f"Scale: Ch{channel + 1} Note: {note}", "#ffff00")
            time.sleep(0.15)
            off_msg = mido.Message("note_off", channel=channel, note=note, velocity=0)
            self.midi_panel.send_message(off_msg)
            time.sleep(0.05)

    def _send_random(self) -> None:
        threading.Thread(target=self._send_random_thread, daemon=True).start()

    def _send_random_thread(self) -> None:
        import random

        channel = self.midi_panel.note_channel.value() - 1
        for _ in range(10):
            note = random.randint(48, 84)
            velocity = random.randint(40, 100)
            on_msg = mido.Message("note_on", channel=channel, note=note, velocity=velocity)
            if self.midi_panel.send_message(on_msg):
                self.midi_sent_log.append(
                    f"Random: Ch{channel + 1} Note: {note} Vel: {velocity}",
                    "#ff0088",
                )
            time.sleep(0.1)
            off_msg = mido.Message("note_off", channel=channel, note=note, velocity=0)
            self.midi_panel.send_message(off_msg)
            time.sleep(0.05)

    def _send_custom_osc(self) -> None:
        path = self.osc_panel.osc_path.text()
        args = self.osc_panel.parse_args(self.osc_panel.osc_args.text())
        try:
            client = self.osc_panel.get_client()
            client.send_message(path, args)
            self.osc_sent_log.append(f"{path} {args}", "#00ff88")
        except Exception as exc:  # noqa: BLE001
            self.osc_sent_log.append(f"Error: {exc}", "#ff0000")

    def _send_preset_osc(self, path: str, args: List[Any]) -> None:
        try:
            client = self.osc_panel.get_client()
            client.send_message(path, args)
            self.osc_sent_log.append(f"{path} {args}", "#00aaff")
        except Exception as exc:  # noqa: BLE001
            self.osc_sent_log.append(f"Error: {exc}", "#ff0000")

    def _toggle_auto_send(self, checked: bool) -> None:
        if checked:
            interval = self.osc_panel.auto_interval.value()
            self.auto_send_timer.start(interval)
            self.osc_panel.auto_send_btn.setText("Stop Auto-Send")
        else:
            self.auto_send_timer.stop()
            self.osc_panel.auto_send_btn.setText("Start Auto-Send")

    def _auto_send_tick(self) -> None:
        import random

        paths = ["/test/note", "/test/cc", "/test/fader"]
        path = random.choice(paths)
        if path == "/test/note":
            args = [random.randint(48, 72), random.randint(60, 100)]
        elif path == "/test/cc":
            args = [random.randint(1, 10), random.randint(0, 127)]
        else:
            args = [random.random()]

        try:
            client = self.osc_panel.get_client()
            client.send_message(path, args)
            self.osc_sent_log.append(f"Auto: {path} {args}", "#888888")
        except Exception:  # noqa: BLE001
            pass

    def _toggle_midi_monitor(self, checked: bool) -> None:
        if checked:
            port_name = self.midi_monitor_combo.currentText()
            if port_name and not port_name.startswith("("):
                self.midi_monitor = TestMidiMonitor(port_name)
                self.midi_monitor.message_received.connect(self._on_midi_received)
                self.midi_monitor.start()
                self.midi_monitor_toggle.setText("Stop MIDI Monitor")
                self.midi_recv_log.indicator.set_active(True)
                return
            self.midi_monitor_toggle.setChecked(False)
            return

        if self.midi_monitor:
            self.midi_monitor.stop()
            self.midi_monitor = None
        self.midi_monitor_toggle.setText("Start MIDI Monitor")
        self.midi_recv_log.indicator.set_active(False)

    def _toggle_osc_listener(self, checked: bool) -> None:
        if checked:
            port = self.osc_listen_port.value()
            self.osc_listener = TestOscListener("0.0.0.0", port)
            self.osc_listener.message_received.connect(self._on_osc_received)
            self.osc_listener.start()
            self.osc_listener_toggle.setText("Stop OSC Listener")
            self.osc_recv_log.indicator.set_active(True)
            return

        if self.osc_listener:
            self.osc_listener.stop()
            self.osc_listener = None
        self.osc_listener_toggle.setText("Start OSC Listener")
        self.osc_recv_log.indicator.set_active(False)

    @QtCore.Slot(object)
    def _on_midi_received(self, msg: mido.Message) -> None:
        self.midi_recv_log.append(str(msg), "#ffaa00")

    @QtCore.Slot(str, list)
    def _on_osc_received(self, path: str, args: List[Any]) -> None:
        self.osc_recv_log.append(f"{path} {args}", "#ffaa00")

    def shutdown(self) -> None:
        self.auto_send_timer.stop()
        if self.midi_monitor:
            self.midi_monitor.stop()
            self.midi_monitor = None
        if self.osc_listener:
            self.osc_listener.stop()
            self.osc_listener = None
        midi_output = getattr(self.midi_panel, "midi_output", None)
        if midi_output is not None:
            midi_output.close()


class MappingDialog(QtWidgets.QDialog):
    osc_capture_requested = QtCore.Signal(object)
    midi_capture_requested = QtCore.Signal(object)

    def __init__(
        self,
        parent: Optional[QtWidgets.QWidget] = None,
        *,
        osc_mapping: Optional[OscToMidiMapping] = None,
        midi_mapping: Optional[MidiToOscMapping] = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Mapping")
        self._result: Optional[tuple[str, Any]] = None

        self.tabs = QtWidgets.QTabWidget()
        self.osc_tab = QtWidgets.QWidget()
        self.midi_tab = QtWidgets.QWidget()
        self.tabs.addTab(self.osc_tab, "OSC -> MIDI")
        self.tabs.addTab(self.midi_tab, "MIDI -> OSC")

        self._build_osc_tab(osc_mapping)
        self._build_midi_tab(midi_mapping)

        buttons = QtWidgets.QDialogButtonBox(
            QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel
        )
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self.reject)

        layout = QtWidgets.QVBoxLayout(self)
        layout.addWidget(self.tabs)
        layout.addWidget(buttons)

        if midi_mapping and not osc_mapping:
            self.tabs.setCurrentWidget(self.midi_tab)
        elif osc_mapping and not midi_mapping:
            self.tabs.setCurrentWidget(self.osc_tab)

    def _build_osc_tab(self, mapping: Optional[OscToMidiMapping]) -> None:
        layout = QtWidgets.QFormLayout(self.osc_tab)

        self.osc_path_edit = QtWidgets.QLineEdit(mapping.osc_path if mapping else "/")
        self.osc_type_combo = QtWidgets.QComboBox()
        self.osc_type_combo.addItems(["note", "cc"])
        if mapping:
            idx = self.osc_type_combo.findText(mapping.message_type)
            if idx >= 0:
                self.osc_type_combo.setCurrentIndex(idx)
        self.osc_channel_spin = QtWidgets.QSpinBox()
        self.osc_channel_spin.setRange(1, 16)
        self.osc_channel_spin.setValue((mapping.channel if mapping else 0) + 1)

        self.osc_note_spin = QtWidgets.QSpinBox()
        self.osc_note_spin.setRange(0, 127)
        self.osc_note_spin.setValue(mapping.note if mapping else 60)

        self.osc_velocity_spin = QtWidgets.QSpinBox()
        self.osc_velocity_spin.setRange(0, 127)
        self.osc_velocity_spin.setValue(mapping.velocity if mapping else 100)

        self.osc_cc_spin = QtWidgets.QSpinBox()
        self.osc_cc_spin.setRange(0, 127)
        self.osc_cc_spin.setValue(mapping.cc if mapping else 1)

        capture_btn = QtWidgets.QPushButton("Capture OSC")
        capture_btn.clicked.connect(lambda: self.osc_capture_requested.emit(self))

        layout.addRow("OSC Path", self.osc_path_edit)
        layout.addRow("Type", self.osc_type_combo)
        layout.addRow("Channel", self.osc_channel_spin)
        layout.addRow("Note (note messages)", self.osc_note_spin)
        layout.addRow("Velocity (note messages)", self.osc_velocity_spin)
        layout.addRow("CC (CC messages)", self.osc_cc_spin)
        layout.addRow(capture_btn)

        self.osc_type_combo.currentTextChanged.connect(self._update_osc_visibility)
        self._update_osc_visibility(self.osc_type_combo.currentText())

    def _update_osc_visibility(self, message_type: str) -> None:
        is_note = message_type == "note"
        self.osc_note_spin.setEnabled(is_note)
        self.osc_velocity_spin.setEnabled(is_note)
        self.osc_cc_spin.setEnabled(not is_note)

    def _build_midi_tab(self, mapping: Optional[MidiToOscMapping]) -> None:
        layout = QtWidgets.QFormLayout(self.midi_tab)

        self.midi_type_combo = QtWidgets.QComboBox()
        self.midi_type_combo.addItems(["note_on", "note_off", "cc"])
        if mapping:
            idx = self.midi_type_combo.findText(mapping.message_type)
            if idx >= 0:
                self.midi_type_combo.setCurrentIndex(idx)

        self.midi_channel_spin = QtWidgets.QSpinBox()
        self.midi_channel_spin.setRange(1, 16)
        self.midi_channel_spin.setValue((mapping.channel if mapping else 0) + 1)

        self.note_number_spin = QtWidgets.QSpinBox()
        self.note_number_spin.setRange(0, 127)
        self.note_number_spin.setValue(mapping.note if mapping and mapping.note is not None else 60)

        self.velocity_spin = QtWidgets.QSpinBox()
        self.velocity_spin.setRange(0, 127)
        self.velocity_spin.setValue(mapping.velocity if mapping and mapping.velocity is not None else 100)

        self.cc_number_spin = QtWidgets.QSpinBox()
        self.cc_number_spin.setRange(0, 127)
        self.cc_number_spin.setValue(mapping.cc if mapping and mapping.cc is not None else 1)

        self.osc_path_midi_edit = QtWidgets.QLineEdit(mapping.osc_path if mapping else "/")
        args_text = ", ".join(str(arg) for arg in (mapping.osc_args if mapping else []))
        self.osc_args_edit = QtWidgets.QLineEdit(args_text)

        capture_btn = QtWidgets.QPushButton("Capture MIDI")
        capture_btn.clicked.connect(lambda: self.midi_capture_requested.emit(self))

        layout.addRow("MIDI Type", self.midi_type_combo)
        layout.addRow("Channel", self.midi_channel_spin)
        layout.addRow("Note", self.note_number_spin)
        layout.addRow("Velocity", self.velocity_spin)
        layout.addRow("CC", self.cc_number_spin)
        layout.addRow("OSC Path", self.osc_path_midi_edit)
        layout.addRow("OSC Arguments", self.osc_args_edit)
        layout.addRow(capture_btn)

        self.midi_type_combo.currentTextChanged.connect(self._update_midi_visibility)
        self._update_midi_visibility(self.midi_type_combo.currentText())

    def _update_midi_visibility(self, message_type: str) -> None:
        is_cc = message_type == "cc"
        self.note_number_spin.setEnabled(not is_cc)
        self.velocity_spin.setEnabled(message_type != "cc")
        self.cc_number_spin.setEnabled(is_cc)

    def apply_captured_osc(self, osc_path: str, args: Sequence[Any]) -> None:
        self.tabs.setCurrentWidget(self.osc_tab)
        if osc_path:
            self.osc_path_edit.setText(osc_path)
        if args:
            first = args[0]
            if isinstance(first, (int, float)):
                if self.osc_type_combo.currentText() == "cc":
                    self.osc_cc_spin.setValue(max(0, min(127, int(first))))
                else:
                    self.osc_note_spin.setValue(max(0, min(127, int(first))))

    def apply_captured_midi(self, message: Any) -> None:
        self.tabs.setCurrentWidget(self.midi_tab)
        msg_type = getattr(message, "type", "note_on")
        idx = self.midi_type_combo.findText(msg_type)
        if idx >= 0:
            self.midi_type_combo.setCurrentIndex(idx)
        self.midi_channel_spin.setValue(getattr(message, "channel", 0) + 1)
        if hasattr(message, "note") and message.note is not None:
            self.note_number_spin.setValue(message.note)
        if hasattr(message, "velocity") and message.velocity is not None:
            self.velocity_spin.setValue(message.velocity)
        if hasattr(message, "control") and message.control is not None:
            self.cc_number_spin.setValue(message.control)

    def _on_accept(self) -> None:
        if self.tabs.currentWidget() is self.osc_tab:
            mapping = self._build_osc_mapping()
            if mapping:
                self._result = ("osc_to_midi", mapping)
                self.accept()
        else:
            mapping = self._build_midi_mapping()
            if mapping:
                self._result = ("midi_to_osc", mapping)
                self.accept()

    def _build_osc_mapping(self) -> Optional[OscToMidiMapping]:
        osc_path = self.osc_path_edit.text().strip()
        if not osc_path:
            QtWidgets.QMessageBox.warning(self, "Validation", "OSC path is required.")
            return None
        if not osc_path.startswith('/'):
            QtWidgets.QMessageBox.warning(self, "Validation", "OSC path must start with '/'.")
            return None
        message_type_str = self.osc_type_combo.currentText()
        # Ensure type safety
        if message_type_str not in ["note", "cc"]:
            QtWidgets.QMessageBox.warning(self, "Validation", "Invalid message type.")
            return None
        message_type = cast(Literal["note", "cc"], message_type_str)
        channel = self.osc_channel_spin.value() - 1
        note = self.osc_note_spin.value()
        velocity = self.osc_velocity_spin.value()
        cc = self.osc_cc_spin.value()
        return OscToMidiMapping(
            osc_path=osc_path,
            message_type=message_type,
            channel=channel,
            note=note,
            velocity=velocity,
            cc=cc,
        )

    def _build_midi_mapping(self) -> Optional[MidiToOscMapping]:
        osc_path = self.osc_path_midi_edit.text().strip()
        if not osc_path:
            QtWidgets.QMessageBox.warning(self, "Validation", "OSC path is required.")
            return None
        if not osc_path.startswith('/'):
            QtWidgets.QMessageBox.warning(self, "Validation", "OSC path must start with '/'.")
            return None
        message_type_str = self.midi_type_combo.currentText()
        # Ensure type safety
        if message_type_str not in ["note_on", "note_off", "cc"]:
            QtWidgets.QMessageBox.warning(self, "Validation", "Invalid message type.")
            return None
        message_type = cast(Literal["note_on", "note_off", "cc"], message_type_str)
        channel = self.midi_channel_spin.value() - 1
        note = self.note_number_spin.value() if message_type_str != "cc" else None
        velocity = self.velocity_spin.value() if message_type_str != "cc" else None
        cc = self.cc_number_spin.value() if message_type_str == "cc" else None
        osc_args = self._parse_osc_args(self.osc_args_edit.text())
        return MidiToOscMapping(
            message_type=message_type,
            channel=channel,
            note=note,
            velocity=velocity,
            cc=cc,
            osc_path=osc_path,
            osc_args=osc_args,
        )

    @staticmethod
    def _parse_osc_args(arg_text: str) -> List[Any]:
        args: List[Any] = []
        for raw in [part.strip() for part in arg_text.split(",") if part.strip()]:
            lower = raw.lower()
            if lower in {"true", "false"}:
                args.append(lower == "true")
            else:
                try:
                    if "." in raw:
                        args.append(float(raw))
                    else:
                        args.append(int(raw))
                except ValueError:
                    args.append(raw)
        return args

    def result(self) -> Optional[tuple[str, Any]]:
        return self._result


class MidiCaptureDialog(QtWidgets.QDialog):
    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Capture MIDI")
        self._captured: Optional[mido.Message] = None
        layout = QtWidgets.QVBoxLayout(self)
        label = QtWidgets.QLabel("Send a MIDI message to capture parameters.")
        label.setWordWrap(True)
        layout.addWidget(label)
        self._status = QtWidgets.QLabel("Waiting for MIDI...")
        layout.addWidget(self._status)
        cancel = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        cancel.rejected.connect(self.reject)
        layout.addWidget(cancel)

    def capture(self, worker: "MidiWorker") -> Optional[mido.Message]:
        worker.midi_captured.connect(self._on_captured, QtCore.Qt.ConnectionType.QueuedConnection)
        self.exec()
        worker.midi_captured.disconnect(self._on_captured)
        return self._captured

    @QtCore.Slot(object)
    def _on_captured(self, message: mido.Message) -> None:
        self._captured = message
        self._status.setText(str(message))
        QtCore.QTimer.singleShot(150, self.accept)


class OscCaptureDialog(QtWidgets.QDialog):
    def __init__(self, event_bridge: EventBridge, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Capture OSC")
        self._event_bridge = event_bridge
        self._captured: Optional[tuple[str, list[Any]]] = None

        layout = QtWidgets.QVBoxLayout(self)
        label = QtWidgets.QLabel("Trigger an OSC message to capture its path and arguments.")
        label.setWordWrap(True)
        layout.addWidget(label)
        self._status = QtWidgets.QLabel("Waiting for OSC...")
        layout.addWidget(self._status)
        cancel = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        cancel.rejected.connect(self.reject)
        layout.addWidget(cancel)

    def capture(self) -> Optional[tuple[str, list[Any]]]:
        self._event_bridge.osc_message_received.connect(self._on_osc)
        self.exec()
        self._event_bridge.osc_message_received.disconnect(self._on_osc)
        return self._captured

    @QtCore.Slot(str, list, str)
    def _on_osc(self, path: str, args: list[Any], host: str) -> None:
        self._captured = (path, args)
        self._status.setText(f"{path} {args}")
        QtCore.QTimer.singleShot(150, self.accept)


class PresetManager:
    def __init__(self, preset_path: Path) -> None:
        self._path = preset_path
        self._ensure_directory()

    def _ensure_directory(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)

    def load(self) -> PresetData:
        if not self._path.exists():
            return PresetData()
        try:
            with self._path.open("r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, json.JSONDecodeError):
            return PresetData()
        osc_list = [OscToMidiMapping(**item) for item in raw.get("osc_to_midi", [])]
        midi_list = [MidiToOscMapping(**item) for item in raw.get("midi_to_osc", [])]
        return PresetData(osc_to_midi=osc_list, midi_to_osc=midi_list)

    def save(self, data: PresetData) -> None:
        payload = {
            "osc_to_midi": [asdict(item) for item in data.osc_to_midi],
            "midi_to_osc": [asdict(item) for item in data.midi_to_osc],
        }
        try:
            with self._path.open("w", encoding="utf-8") as fh:
                json.dump(payload, fh, indent=2)
        except OSError as exc:
            QtWidgets.QMessageBox.critical(None, APP_NAME, f"Failed to save presets: {exc}")


class MidiWorker(QtCore.QThread):
    midi_captured = QtCore.Signal(object)
    midi_raw_received = QtCore.Signal(object)

    def __init__(self, event_bridge: EventBridge, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._event_bridge = event_bridge
        self._lock = threading.Lock()
        self._running = False
        self._input_port: Optional[mido.ports.BaseInput] = None
        self._output_port: Optional[mido.ports.BaseOutput] = None
        self.midi_raw_received.connect(self._emit_midi_message, QtCore.Qt.ConnectionType.QueuedConnection)

    @QtCore.Slot(object)
    def _emit_midi_message(self, message: mido.Message) -> None:
        self._event_bridge.midi_message_received.emit("input", message)

    def run(self) -> None:  # pragma: no cover - thread loop
        self._running = True
        while self._running:
            time.sleep(0.1)

    def stop(self) -> None:
        self._running = False
        self.wait(500)
        with self._lock:
            if self._input_port:
                self._input_port.close()
                self._input_port = None
            if self._output_port:
                self._output_port.close()
                self._output_port = None

    def set_input(self, name: Optional[str]) -> None:
        if not MIDI_AVAILABLE:
            return
        with self._lock:
            if self._input_port:
                self._input_port.close()
                self._input_port = None
            if name:
                try:
                    self._input_port = mido.open_input(name, callback=self._forward_midi)  # type: ignore[attr-defined]
                except IOError as exc:
                    logger.error(f"Unable to open MIDI input '{name}': {exc}")
                    QtWidgets.QMessageBox.critical(None, APP_NAME, f"Unable to open MIDI input '{name}': {exc}")

    def set_output(self, name: Optional[str]) -> None:
        if not MIDI_AVAILABLE:
            return
        with self._lock:
            if self._output_port:
                self._output_port.close()
                self._output_port = None
            if name:
                try:
                    self._output_port = mido.open_output(name)  # type: ignore[attr-defined]
                except IOError as exc:
                    logger.error(f"Unable to open MIDI output '{name}': {exc}")
                    QtWidgets.QMessageBox.critical(None, APP_NAME, f"Unable to open MIDI output '{name}': {exc}")

    def send_message(self, message: mido.Message) -> None:
        if not MIDI_AVAILABLE:
            return
        with self._lock:
            if self._output_port:
                self._output_port.send(message)

    def _forward_midi(self, message: mido.Message) -> None:
        self.midi_captured.emit(message)
        self.midi_raw_received.emit(message)


class OscServerThread(QtCore.QThread):
    server_state_changed = QtCore.Signal(bool)
    error_occurred = QtCore.Signal(str)

    def __init__(self, bind_ip: str, port: int, event_bridge: EventBridge, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._bind_ip = bind_ip
        self._port = port
        self._event_bridge = event_bridge
        self._server: Optional[ThreadingOSCUDPServer] = None
        self._stop_requested = False

    def run(self) -> None:  # pragma: no cover - thread loop
        dispatcher = Dispatcher()
        dispatcher.map("/*", self._handle_message, needs_reply_address=True)
        try:
            self._server = ThreadingOSCUDPServer((self._bind_ip, self._port), dispatcher)
        except OSError as exc:
            # Propagate error back to UI thread and reset running state
            self.error_occurred.emit(str(exc))
            self.server_state_changed.emit(False)
            return
        self.server_state_changed.emit(True)
        try:
            self._server.serve_forever()
        finally:
            # Only signal an unexpected stop; deliberate stops are handled by _stop_server
            if not self._stop_requested:
                self.server_state_changed.emit(False)

    def stop(self) -> None:
        self._stop_requested = True
        if self._server:
            self._server.shutdown()
            self._server.server_close()  # Release the socket immediately so the port is free
            self._server = None
        self.wait(3000)

    def _handle_message(self, address: str, *args: Any) -> None:
        payload = list(args)
        host = self._bind_ip

        # With needs_reply_address=True, pythonosc prepends the client address
        # as the first argument, so check payload[0] (not the last item)
        if payload:
            first_item = payload[0]
            if (
                isinstance(first_item, tuple)
                and len(first_item) == 2
                and isinstance(first_item[0], str)
                and isinstance(first_item[1], int)
            ):
                client_host, client_port = first_item
                host = f"{client_host}:{client_port}"
                payload.pop(0)

        self._event_bridge.osc_message_received.emit(address, payload, host)


class MappingTableModel(QtCore.QAbstractTableModel):
    HEADERS = ["Source", "Destination", "Details"]

    def __init__(self, data: List[Any], *, mapping_type: Literal["osc", "midi"], parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._data = data
        self._mapping_type = mapping_type

    def rowCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self._data)

    def columnCount(self, parent: QtCore.QModelIndex = QtCore.QModelIndex()) -> int:  # type: ignore[override]
        return 0 if parent.isValid() else len(self.HEADERS)

    def data(self, index: QtCore.QModelIndex, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if not index.isValid() or role not in (QtCore.Qt.ItemDataRole.DisplayRole, QtCore.Qt.ItemDataRole.ToolTipRole):
            return None
        mapping = self._data[index.row()]
        if self._mapping_type == "osc":
            if index.column() == 0:
                return mapping.osc_path
            if index.column() == 1:
                return f"MIDI {mapping.message_type.upper()}"
            if index.column() == 2:
                if mapping.message_type == "note":
                    return f"Ch {mapping.channel + 1} | Note {mapping.note} Vel {mapping.velocity}"
                return f"Ch {mapping.channel + 1} | CC {mapping.cc}"
        else:
            if index.column() == 0:
                return f"MIDI {mapping.message_type.upper()}"
            if index.column() == 1:
                return mapping.osc_path
            if index.column() == 2:
                parts = []
                if mapping.note is not None:
                    parts.append(f"Note {mapping.note}")
                if mapping.cc is not None:
                    parts.append(f"CC {mapping.cc}")
                if mapping.velocity is not None:
                    parts.append(f"Vel {mapping.velocity}")
                arg_preview = ", ".join(str(arg) for arg in mapping.osc_args)
                detail = " ".join(parts) if parts else ""
                return f"Ch {mapping.channel + 1} | {detail} | Args [{arg_preview}]".strip()
        return None

    def headerData(self, section: int, orientation: QtCore.Qt.Orientation, role: int = QtCore.Qt.ItemDataRole.DisplayRole) -> Any:  # type: ignore[override]
        if orientation == QtCore.Qt.Orientation.Horizontal and role == QtCore.Qt.ItemDataRole.DisplayRole:
            return self.HEADERS[section]
        return None

    def add_mapping(self, mapping: Any) -> None:
        self.beginInsertRows(QtCore.QModelIndex(), len(self._data), len(self._data))
        self._data.append(mapping)
        self.endInsertRows()

    def remove_mapping(self, row: int) -> None:
        if 0 <= row < len(self._data):
            self.beginRemoveRows(QtCore.QModelIndex(), row, row)
            self._data.pop(row)
            self.endRemoveRows()

    def set_data(self, data: List[Any]) -> None:
        self.beginResetModel()
        self._data = data
        self.endResetModel()

    def mapping_at(self, row: int) -> Any:
        if 0 <= row < len(self._data):
            return self._data[row]
        raise IndexError(row)


def apply_dark_theme(app: QtWidgets.QApplication) -> None:
    app.setStyle("Fusion")
    palette = QtGui.QPalette()
    # Dark base colors
    palette.setColor(QtGui.QPalette.ColorRole.Window, QtGui.QColor(10, 14, 23))
    palette.setColor(QtGui.QPalette.ColorRole.WindowText, QtGui.QColor(224, 224, 224))
    palette.setColor(QtGui.QPalette.ColorRole.Base, QtGui.QColor(8, 10, 17))
    palette.setColor(QtGui.QPalette.ColorRole.AlternateBase, QtGui.QColor(15, 20, 30))
    palette.setColor(QtGui.QPalette.ColorRole.ToolTipBase, QtGui.QColor(18, 20, 32))
    palette.setColor(QtGui.QPalette.ColorRole.ToolTipText, QtGui.QColor(224, 224, 224))
    palette.setColor(QtGui.QPalette.ColorRole.Text, QtGui.QColor(224, 224, 224))
    palette.setColor(QtGui.QPalette.ColorRole.Button, QtGui.QColor(42, 63, 95))
    palette.setColor(QtGui.QPalette.ColorRole.ButtonText, QtGui.QColor(224, 224, 224))
    # Pastel clay highlight colors
    palette.setColor(QtGui.QPalette.ColorRole.Highlight, QtGui.QColor(196, 165, 123))  # Warm clay
    palette.setColor(QtGui.QPalette.ColorRole.HighlightedText, QtGui.QColor(255, 255, 255))
    app.setPalette(palette)
    app.setStyleSheet(
        """
        QMainWindow {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                stop:0 #0a0e17, stop:1 #151922);
        }
        QWidget { 
            color: #e0e0e0; 
            background-color: #0a0e17;
            font-family: 'Segoe UI', Arial, sans-serif;
            font-size: 9pt;
        }
        QLabel {
            background: transparent;
            border: none;
        }
        QPushButton {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #2a3f5f, stop:1 #1a2535);
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 6px;
            padding: 5px 12px;
            color: #e0e0e0;
            font-weight: bold;
        }
        QPushButton:hover {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #3a5f8f, stop:1 #2a3f5f);
            border-color: rgba(196, 165, 123, 0.5);
        }
        QPushButton:pressed {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #1a2535, stop:1 #2a3f5f);
        }
        QLineEdit, QSpinBox, QComboBox {
            background: rgba(15, 20, 30, 0.8);
            border: 1px solid rgba(196, 165, 123, 0.2);
            border-radius: 5px;
            padding: 4px;
            color: #e0e0e0;
            selection-background-color: rgba(196, 165, 123, 0.4);
            selection-color: #ffffff;
        }
        QLineEdit:focus, QSpinBox:focus, QComboBox:focus {
            border-color: #c4a57b;
            background: rgba(20, 25, 35, 1);
        }
        QPlainTextEdit {
            background: rgba(10, 15, 20, 0.95);
            border: 1px solid rgba(196, 165, 123, 0.2);
            border-radius: 6px;
            padding: 6px;
            color: #cccccc;
            font-family: 'Consolas', 'Courier New', monospace;
            font-size: 8pt;
            min-height: 60px;
            selection-background-color: rgba(196, 165, 123, 0.4);
            selection-color: #ffffff;
        }
        QComboBox::drop-down,
        QSpinBox::down-button,
        QSpinBox::up-button {
            border: none;
            background: transparent;
        }
        QComboBox QAbstractItemView {
            background: #0a0e15;
            border: 1px solid rgba(196, 165, 123, 0.3);
            selection-background-color: rgba(196, 165, 123, 0.4);
            selection-color: #ffffff;
        }
        QHeaderView::section {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #1a2535, stop:1 #0f121a);
            color: #e0e0e0;
            padding: 6px;
            border: 1px solid rgba(196, 165, 123, 0.2);
        }
        QTableView {
            gridline-color: rgba(196, 165, 123, 0.1);
            border: 1px solid rgba(196, 165, 123, 0.2);
            border-radius: 10px;
            background: rgba(15, 20, 30, 0.6);
            selection-background-color: rgba(196, 165, 123, 0.3);
        }
        QTableView::item:selected {
            background-color: rgba(196, 165, 123, 0.4);
        }
        QScrollBar:vertical {
            background: rgba(20, 25, 35, 0.5);
            width: 10px;
            border-radius: 5px;
            margin: 4px;
        }
        QScrollBar::handle:vertical {
            background: rgba(196, 165, 123, 0.4);
            border-radius: 5px;
            min-height: 25px;
        }
        QScrollBar::handle:vertical:hover {
            background: rgba(196, 165, 123, 0.6);
        }
        QScrollBar::add-line:vertical,
        QScrollBar::sub-line:vertical {
            height: 0;
        }
        QFrame#statusHeader {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                stop:0 rgba(30, 35, 45, 0.9), stop:1 rgba(20, 25, 35, 0.9));
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 12px;
            padding: 10px 16px;
        }
        QLabel#headerTitle {
            font-size: 16px;
            font-weight: 700;
            color: #e8d5c4;
            background: transparent;
            border: none;
        }
        QLabel#supportLabel {
            color: #d4c4b8;
            font-size: 11px;
            padding: 3px 12px;
            background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                stop:0 rgba(196, 165, 123, 0.3),
                stop:1 rgba(186, 145, 103, 0.25));
            border-radius: 10px;
            border: 1px solid rgba(196, 165, 123, 0.4);
        }
        QLabel#headerSubtitle { 
            color: rgba(204, 195, 185, 0.78); 
            font-size: 10px;
            background: transparent;
            border: none;
        }
        QFrame#statusChip {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 rgba(30, 35, 45, 0.8), stop:1 rgba(20, 25, 35, 0.8));
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 14px;
            padding: 2px 10px;
        }
        QLabel#statusChipLabel { 
            color: rgba(220, 210, 200, 0.9); 
            font-size: 9px; 
            letter-spacing: 0.4px;
            background: transparent;
            border: none;
        }
        QFrame#cardFrame {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 rgba(30, 35, 45, 0.9), stop:1 rgba(20, 25, 35, 0.9));
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 12px;
            padding: 6px;
        }
        QFrame#cardColumn { 
            background-color: transparent; 
        }
        QLabel, QLabel#cardTitle { 
            font-size: 14px; 
            font-weight: 600; 
            color: #e8d5c4;
            background: transparent;
            border: none;
        }
        QLabel#cardSubtitle { 
            color: rgba(204, 195, 185, 0.9); 
            font-size: 11px;
            background: transparent;
            border: none;
        }
        QLabel#captionLabel { 
            color: rgba(186, 176, 166, 0.85); 
            font-size: 10px;
            background: transparent;
            border: none;
        }
        QTabWidget#mappingTabs::pane {
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 10px;
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 rgba(15, 20, 30, 0.8), stop:1 rgba(10, 15, 20, 0.8));
            padding: 8px;
        }
        QTabBar::tab {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 rgba(30, 35, 45, 0.8), stop:1 rgba(20, 25, 35, 0.8));
            padding: 6px 12px;
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 6px;
            margin-right: 3px;
            color: rgba(224, 214, 204, 0.88);
        }
        QTabBar::tab:selected {
            background: qlineargradient(x1:0, y1:0, x2:1, y2:1,
                stop:0 rgba(196, 165, 123, 0.7), stop:1 rgba(176, 145, 103, 0.7));
            color: #ffffff;
            border: 1px solid rgba(196, 165, 123, 0.6);
            font-weight: bold;
        }
        QTabBar::tab:hover:!selected {
            background: rgba(196, 165, 123, 0.2);
        }
        QTabBar::tab:first { 
            border-top-left-radius: 6px; 
            border-bottom-left-radius: 6px; 
        }
        QTabBar::tab:last { 
            border-top-right-radius: 6px; 
            border-bottom-right-radius: 6px; 
        }
        QListView, QTreeView {
            border: none;
            background-color: transparent;
            selection-background-color: rgba(196, 165, 123, 0.3);
            selection-color: #ffffff;
        }
        QSplitter::handle {
            background: rgba(196, 165, 123, 0.2);
            width: 2px;
        }
        QSplitter::handle:horizontal {
            width: 2px;
        }
        QToolBar {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 rgba(30, 35, 45, 0.9), stop:1 rgba(20, 25, 35, 0.9));
            border: 1px solid rgba(196, 165, 123, 0.3);
            padding: 4px 10px;
            border-radius: 10px;
        }
        QToolButton {
            background: transparent;
            color: rgba(224, 214, 204, 0.88);
            margin: 0 4px;
            padding: 6px 12px;
            border-radius: 8px;
        }
        QToolButton:hover {
            background: rgba(196, 165, 123, 0.25);
        }
        QToolTip {
            color: #ffffff;
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #2a3545, stop:1 #1a2535);
            border: 1px solid rgba(196, 165, 123, 0.5);
            border-radius: 6px;
            padding: 6px 10px;
        }
        QGroupBox {
            background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 rgba(30, 35, 45, 0.9), stop:1 rgba(20, 25, 35, 0.9));
            border: 1px solid rgba(196, 165, 123, 0.3);
            border-radius: 10px;
            margin-top: 10px;
            padding-top: 10px;
            font-weight: bold;
            color: #c4a57b;
        }
        QGroupBox::title {
            subcontrol-origin: margin;
            left: 10px;
            padding: 2px 8px;
            background: rgba(196, 165, 123, 0.2);
            border-radius: 5px;
        }
        """.strip()
    )


class MainWindow(QtWidgets.QMainWindow):
    POLL_INTERVAL_MS = 160

    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(APP_NAME)
        self.resize(680, 720)

        self.event_bridge = EventBridge()
        self.midi_worker = MidiWorker(self.event_bridge)
        self.midi_worker.start()

        self.osc_thread: Optional[OscServerThread] = None
        self.osc_client: Optional[udp_client.SimpleUDPClient] = None

        preset_dir_str = QtCore.QStandardPaths.writableLocation(
            QtCore.QStandardPaths.StandardLocation.AppConfigLocation
        )
        if not preset_dir_str:
            preset_dir = Path.home() / ".osc_midi_bridge"
        else:
            preset_dir = Path(preset_dir_str)
            if preset_dir.name:
                invalid_chars = '<>:"/\\|?*'
                sanitized_name = "".join("_" if ch in invalid_chars else ch for ch in preset_dir.name).strip()
                if not sanitized_name:
                    sanitized_name = "osc_midi_bridge"
                if sanitized_name != preset_dir.name:
                    preset_dir = preset_dir.with_name(sanitized_name)
        self.preset_path = preset_dir / "presets.json"
        self.preset_manager = PresetManager(self.preset_path)
        self.preset_data = self.preset_manager.load()

        # Pre-create status indicators so they can be reused across the UI
        indicator_size = 14
        self.osc_server_status = StatusIndicator(indicator_size)
        self.osc_in_status = StatusIndicator(indicator_size)
        self.osc_out_status = StatusIndicator(indicator_size)
        self.midi_in_status = StatusIndicator(indicator_size)
        self.midi_out_status = StatusIndicator(indicator_size)

        self._build_ui()
        
        self._osc_in_reset_timer = QtCore.QTimer(self)
        self._osc_in_reset_timer.setSingleShot(True)
        self._osc_in_reset_timer.timeout.connect(lambda: self.osc_in_status.set_color(STATUS_IDLE))
        
        self._osc_out_reset_timer = QtCore.QTimer(self)
        self._osc_out_reset_timer.setSingleShot(True)
        self._osc_out_reset_timer.timeout.connect(lambda: self.osc_out_status.set_color(STATUS_IDLE))
        
        self._midi_in_reset_timer = QtCore.QTimer(self)
        self._midi_in_reset_timer.setSingleShot(True)
        self._midi_in_reset_timer.timeout.connect(lambda: self.midi_in_status.set_color(STATUS_IDLE))
        
        self._midi_out_reset_timer = QtCore.QTimer(self)
        self._midi_out_reset_timer.setSingleShot(True)
        self._midi_out_reset_timer.timeout.connect(lambda: self.midi_out_status.set_color(STATUS_IDLE))

        self._connect_signals()
        self._refresh_midi_ports()
        self._load_presets()

    def _build_ui(self) -> None:
        central = QtWidgets.QWidget()
        root_layout = QtWidgets.QVBoxLayout(central)
        root_layout.setContentsMargins(16, 16, 16, 16)
        root_layout.setSpacing(12)

        root_layout.addWidget(self._build_status_header())
        self.main_tabs = QtWidgets.QTabWidget()
        self.converter_tab = QtWidgets.QWidget()
        converter_layout = QtWidgets.QVBoxLayout(self.converter_tab)
        converter_layout.setContentsMargins(0, 0, 0, 0)
        converter_layout.addWidget(self._build_body_splitter(), 1)
        self.monitor_panel = MonitorPanel(self)
        self.main_tabs.addTab(self.converter_tab, "Converter")
        self.main_tabs.addTab(self.monitor_panel, "Monitor")
        root_layout.addWidget(self.main_tabs, 1)

        self.setCentralWidget(central)

    def _build_status_header(self) -> QtWidgets.QWidget:
        header = QtWidgets.QFrame()
        header.setObjectName("statusHeader")
        layout = QtWidgets.QHBoxLayout(header)
        layout.setContentsMargins(12, 6, 12, 6)
        layout.setSpacing(12)

        title_row = QtWidgets.QHBoxLayout()
        title_row.setContentsMargins(0, 0, 0, 0)
        title_row.setSpacing(12)
        title_row.setAlignment(QtCore.Qt.AlignmentFlag.AlignVCenter)

        title = QtWidgets.QLabel(APP_NAME)
        title.setObjectName("headerTitle")
        title_row.addWidget(title)

        support_label = QtWidgets.QLabel("Support: dev@gregorylandon.com")
        support_label.setObjectName("supportLabel")
        support_label.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Fixed, QtWidgets.QSizePolicy.Policy.Preferred
        )
        title_row.addWidget(support_label)

        layout.addLayout(title_row)
        layout.addStretch(1)

        chips_container = QtWidgets.QHBoxLayout()
        chips_container.setContentsMargins(0, 0, 0, 0)
        chips_container.setSpacing(6)
        chips_container.setAlignment(QtCore.Qt.AlignmentFlag.AlignVCenter)

        chips_container.addWidget(self._build_status_chip(self.osc_server_status, "OSC Server"))
        chips_container.addWidget(self._build_status_chip(self.osc_in_status, "OSC In"))
        chips_container.addWidget(self._build_status_chip(self.osc_out_status, "OSC Out"))
        chips_container.addWidget(self._build_status_chip(self.midi_in_status, "MIDI In"))
        chips_container.addWidget(self._build_status_chip(self.midi_out_status, "MIDI Out"))

        layout.addLayout(chips_container)

        return header

    def _build_status_chip(self, indicator: StatusIndicator, label: str) -> QtWidgets.QWidget:
        chip = QtWidgets.QFrame()
        chip.setObjectName("statusChip")
        chip_layout = QtWidgets.QHBoxLayout(chip)
        chip_layout.setContentsMargins(8, 2, 10, 2)
        chip_layout.setSpacing(4)
        chip_layout.addWidget(indicator)
        text = QtWidgets.QLabel(label)
        text.setObjectName("statusChipLabel")
        chip_layout.addWidget(text)
        return chip

    def _build_body_splitter(self) -> QtWidgets.QSplitter:
        splitter = QtWidgets.QSplitter(QtCore.Qt.Orientation.Horizontal)
        splitter.setChildrenCollapsible(False)
        splitter.addWidget(self._build_connection_panel())
        splitter.addWidget(self._build_mapping_panel())
        splitter.setSizes([360, 720])
        return splitter

    def _build_connection_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QFrame()
        panel.setObjectName("cardColumn")
        column_layout = QtWidgets.QVBoxLayout(panel)
        column_layout.setContentsMargins(12, 12, 12, 12)
        column_layout.setSpacing(12)

        connection_card = self._build_connection_card()
        midi_card = self._build_midi_card()
        connection_card.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Fixed
        )
        midi_card.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Fixed
        )

        column_layout.addWidget(connection_card)
        column_layout.addWidget(midi_card)
        column_layout.addStretch(1)

        panel.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Expanding
        )
        return panel

    def _build_mapping_panel(self) -> QtWidgets.QWidget:
        panel = QtWidgets.QFrame()
        panel.setObjectName("cardColumn")
        layout = QtWidgets.QVBoxLayout(panel)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(12)

        self.mapping_tabs = QtWidgets.QTabWidget()
        self.mapping_tabs.setObjectName("mappingTabs")
        self.mapping_tabs.addTab(self._build_osc_tab(), "OSC -> MIDI")
        self.mapping_tabs.addTab(self._build_midi_tab(), "MIDI -> OSC")

        layout.addWidget(self.mapping_tabs)
        layout.addWidget(self._build_preset_card())

        return panel

    def _build_connection_card(self) -> QtWidgets.QWidget:
        card = QtWidgets.QFrame()
        card.setObjectName("cardFrame")
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        title = QtWidgets.QLabel("OSC Server")
        title.setObjectName("cardTitle")
        layout.addWidget(title)

        subtitle = QtWidgets.QLabel("Configure Server & Client settings")
        subtitle.setObjectName("cardSubtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        form = QtWidgets.QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(8)

        self.bind_ip_edit = QtWidgets.QLineEdit("0.0.0.0")
        self.bind_port_spin = QtWidgets.QSpinBox()
        self.bind_port_spin.setRange(1, 65535)
        self.bind_port_spin.setValue(9000)

        self.target_host_edit = QtWidgets.QLineEdit("127.0.0.1")
        self.target_port_spin = QtWidgets.QSpinBox()
        self.target_port_spin.setRange(1, 65535)
        self.target_port_spin.setValue(8000)

        form.addWidget(QtWidgets.QLabel("Bind Address"), 0, 0)
        form.addWidget(self.bind_ip_edit, 0, 1)
        form.addWidget(QtWidgets.QLabel("Port"), 0, 2)
        form.addWidget(self.bind_port_spin, 0, 3)

        form.addWidget(QtWidgets.QLabel("Target Host"), 1, 0)
        form.addWidget(self.target_host_edit, 1, 1)
        form.addWidget(QtWidgets.QLabel("Port"), 1, 2)
        form.addWidget(self.target_port_spin, 1, 3)

        layout.addLayout(form)

        button_row = QtWidgets.QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)

        self.start_button = QtWidgets.QPushButton("Start OSC Server")
        self.stop_button = QtWidgets.QPushButton("Stop")
        self.stop_button.setEnabled(False)

        button_row.addWidget(self.start_button)
        button_row.addWidget(self.stop_button)
        button_row.addStretch(1)

        layout.addLayout(button_row)

        return card

    def _build_midi_card(self) -> QtWidgets.QWidget:
        card = QtWidgets.QFrame()
        card.setObjectName("cardFrame")
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        title = QtWidgets.QLabel("MIDI Routing")
        title.setObjectName("cardTitle")
        layout.addWidget(title)

        subtitle = QtWidgets.QLabel("Select MIDI devices and channel")
        subtitle.setObjectName("cardSubtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        form = QtWidgets.QGridLayout()
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(8)

        self.midi_in_combo = QtWidgets.QComboBox()
        self.midi_out_combo = QtWidgets.QComboBox()

        self.midi_in_channel_combo = QtWidgets.QComboBox()
        self.midi_in_channel_combo.addItem("All Channels")
        for channel in range(1, 17):
            self.midi_in_channel_combo.addItem(f"Channel {channel}")
        self.midi_in_channel_combo.setCurrentIndex(0)
        self.midi_in_channel_combo.setToolTip("Filter incoming MIDI to a single channel")

        self.midi_out_channel_combo = QtWidgets.QComboBox()
        self.midi_out_channel_combo.addItem("Use Mapping")
        for channel in range(1, 17):
            self.midi_out_channel_combo.addItem(f"Force Ch {channel}")
        self.midi_out_channel_combo.setCurrentIndex(0)
        self.midi_out_channel_combo.setToolTip("Override outgoing channel with a fixed value")

        form.addWidget(QtWidgets.QLabel("Input Device"), 0, 0)
        form.addWidget(self.midi_in_combo, 0, 1, 1, 2)
        form.addWidget(QtWidgets.QLabel("Channel Filter"), 1, 0)
        form.addWidget(self.midi_in_channel_combo, 1, 1)

        form.addWidget(QtWidgets.QLabel("Output Device"), 2, 0)
        form.addWidget(self.midi_out_combo, 2, 1, 1, 2)
        form.addWidget(QtWidgets.QLabel("Channel Mode"), 3, 0)
        form.addWidget(self.midi_out_channel_combo, 3, 1)

        layout.addLayout(form)

        self.refresh_midi_button = QtWidgets.QPushButton("Refresh MIDI Ports")
        hint = QtWidgets.QLabel("Use refresh after connecting new hardware.")
        hint.setObjectName("captionLabel")
        hint.setWordWrap(True)

        button_row = QtWidgets.QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        button_row.addWidget(self.refresh_midi_button)
        button_row.addStretch(1)

        layout.addLayout(button_row)
        layout.addWidget(hint)

        return card

    def _build_osc_tab(self) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QtWidgets.QLabel("OSC to MIDI mappings drive how incoming OSC turns into MIDI events.")
        header.setObjectName("cardSubtitle")
        header.setWordWrap(True)
        layout.addWidget(header)

        self.osc_table_model = MappingTableModel(self.preset_data.osc_to_midi, mapping_type="osc")
        self.osc_table = QtWidgets.QTableView()
        self.osc_table.setModel(self.osc_table_model)
        self.osc_table.horizontalHeader().setStretchLastSection(True)
        self.osc_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.osc_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.osc_table.setAlternatingRowColors(True)

        layout.addWidget(self.osc_table)

        button_row = QtWidgets.QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        self.add_osc_btn = QtWidgets.QPushButton("Add Mapping")
        self.edit_osc_btn = QtWidgets.QPushButton("Edit")
        self.remove_osc_btn = QtWidgets.QPushButton("Remove")
        button_row.addWidget(self.add_osc_btn)
        button_row.addWidget(self.edit_osc_btn)
        button_row.addWidget(self.remove_osc_btn)
        button_row.addStretch(1)

        layout.addLayout(button_row)

        return tab

    def _build_midi_tab(self) -> QtWidgets.QWidget:
        tab = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(tab)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        header = QtWidgets.QLabel("Define how MIDI input should emit OSC messages.")
        header.setObjectName("cardSubtitle")
        header.setWordWrap(True)
        layout.addWidget(header)

        self.midi_table_model = MappingTableModel(self.preset_data.midi_to_osc, mapping_type="midi")
        self.midi_table = QtWidgets.QTableView()
        self.midi_table.setModel(self.midi_table_model)
        self.midi_table.horizontalHeader().setStretchLastSection(True)
        self.midi_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.midi_table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.SingleSelection)
        self.midi_table.setAlternatingRowColors(True)

        layout.addWidget(self.midi_table)

        button_row = QtWidgets.QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)
        self.add_midi_btn = QtWidgets.QPushButton("Add Mapping")
        self.edit_midi_btn = QtWidgets.QPushButton("Edit")
        self.remove_midi_btn = QtWidgets.QPushButton("Remove")
        button_row.addWidget(self.add_midi_btn)
        button_row.addWidget(self.edit_midi_btn)
        button_row.addWidget(self.remove_midi_btn)
        button_row.addStretch(1)

        layout.addLayout(button_row)

        return tab

    def _build_preset_card(self) -> QtWidgets.QWidget:
        card = QtWidgets.QFrame()
        card.setObjectName("cardFrame")
        layout = QtWidgets.QVBoxLayout(card)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)

        title = QtWidgets.QLabel("Presets")
        title.setObjectName("cardTitle")
        layout.addWidget(title)

        subtitle = QtWidgets.QLabel("Save or reload your mapping set. Changes persist automatically on exit.")
        subtitle.setObjectName("cardSubtitle")
        subtitle.setWordWrap(True)
        layout.addWidget(subtitle)

        button_row = QtWidgets.QHBoxLayout()
        button_row.setContentsMargins(0, 0, 0, 0)
        button_row.setSpacing(8)

        self.quick_save_btn = QtWidgets.QPushButton("Save Presets")
        self.quick_reload_btn = QtWidgets.QPushButton("Reload Presets")
        button_row.addWidget(self.quick_save_btn)
        button_row.addWidget(self.quick_reload_btn)
        button_row.addStretch(1)

        layout.addLayout(button_row)

        path_label = QtWidgets.QLabel(f"Stored at: {self.preset_path}")
        path_label.setObjectName("captionLabel")
        path_label.setWordWrap(True)
        path_label.setTextInteractionFlags(QtCore.Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(path_label)

        return card

    def _connect_signals(self) -> None:
        self.refresh_midi_button.clicked.connect(self._refresh_midi_ports)
        self.start_button.clicked.connect(self._start_server)
        self.stop_button.clicked.connect(self._stop_server)

        self.quick_save_btn.clicked.connect(self._save_presets)
        self.quick_reload_btn.clicked.connect(self._load_presets)

        self.midi_in_combo.currentIndexChanged.connect(self._update_midi_input)
        self.midi_out_combo.currentIndexChanged.connect(self._update_midi_output)

        self.add_osc_btn.clicked.connect(self._add_osc_mapping)
        self.edit_osc_btn.clicked.connect(lambda: self._edit_mapping(self.osc_table, self.osc_table_model))
        self.remove_osc_btn.clicked.connect(lambda: self._remove_mapping(self.osc_table, self.osc_table_model))

        self.add_midi_btn.clicked.connect(self._add_midi_mapping)
        self.edit_midi_btn.clicked.connect(lambda: self._edit_mapping(self.midi_table, self.midi_table_model))
        self.remove_midi_btn.clicked.connect(lambda: self._remove_mapping(self.midi_table, self.midi_table_model))

        self.event_bridge.osc_message_received.connect(self._on_osc_message)
        self.event_bridge.midi_message_received.connect(self._on_midi_message)

        self.target_host_edit.editingFinished.connect(self._invalidate_osc_client)
        self.target_port_spin.valueChanged.connect(lambda _: self._invalidate_osc_client())

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # type: ignore[override]
        self._stop_server()
        self.monitor_panel.shutdown()
        self.midi_worker.stop()
        self._save_presets()
        super().closeEvent(event)

    def _refresh_midi_ports(self) -> None:
        current_in = self.midi_in_combo.currentText()
        current_out = self.midi_out_combo.currentText()
        self.midi_in_combo.blockSignals(True)
        self.midi_out_combo.blockSignals(True)
        self.midi_in_combo.clear()
        self.midi_out_combo.clear()
        
        if not MIDI_AVAILABLE:
            self.midi_in_combo.addItem("(MIDI not available)")
            self.midi_out_combo.addItem("(MIDI not available)")
            self.midi_in_combo.blockSignals(False)
            self.midi_out_combo.blockSignals(False)
            return
            
        try:
            inputs = sorted(mido.get_input_names())  # type: ignore[attr-defined]
            outputs = sorted(mido.get_output_names())  # type: ignore[attr-defined]
        except Exception as exc:  # noqa: BLE001 - deliberate broad catch for backend issues
            logger.error(f"Failed to get MIDI device names: {exc}")
            inputs = []
            outputs = []
            QtWidgets.QMessageBox.warning(
                self,
                APP_NAME,
                (
                    "No MIDI backend available. Install 'python-rtmidi' or another Mido backend "
                    "to enable MIDI device support.\n\nDetails: "
                    f"{exc}"
                ),
            )
        self.midi_in_combo.addItem("(none)")
        self.midi_out_combo.addItem("(none)")
        self.midi_in_combo.addItems(inputs)
        self.midi_out_combo.addItems(outputs)
        if current_in and current_in in inputs:
            self.midi_in_combo.setCurrentText(current_in)
        if current_out and current_out in outputs:
            self.midi_out_combo.setCurrentText(current_out)
        self.midi_in_combo.blockSignals(False)
        self.midi_out_combo.blockSignals(False)
        self._update_midi_input()
        self._update_midi_output()

    def _update_midi_input(self) -> None:
        name = self.midi_in_combo.currentText()
        if name and name not in ["(none)", "(MIDI not available)"]:
            self.midi_worker.set_input(name)
            # Show connection status - will turn green when first message received
            self.midi_in_status.set_color(STATUS_IDLE)
        else:
            self.midi_worker.set_input(None)
            self.midi_in_status.set_color(STATUS_ERROR)

    def _update_midi_output(self) -> None:
        name = self.midi_out_combo.currentText()
        if name and name not in ["(none)", "(MIDI not available)"]:
            self.midi_worker.set_output(name)
            # Show connection status
            self.midi_out_status.set_color(STATUS_IDLE)
        else:
            self.midi_worker.set_output(None)
            self.midi_out_status.set_color(STATUS_ERROR)

    def _start_server(self) -> None:
        if self.osc_thread and self.osc_thread.isRunning():
            return
        bind_ip = self.bind_ip_edit.text().strip() or "0.0.0.0"
        port = self.bind_port_spin.value()
        self.osc_thread = OscServerThread(bind_ip, port, self.event_bridge)
        self.osc_thread.server_state_changed.connect(self._on_server_state)
        self.osc_thread.error_occurred.connect(self._on_server_error)
        self.osc_thread.start()
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)

    def _stop_server(self) -> None:
        if self.osc_thread:
            try:
                self.osc_thread.server_state_changed.disconnect(self._on_server_state)
            except (RuntimeError, TypeError):
                pass
            try:
                self.osc_thread.error_occurred.disconnect(self._on_server_error)
            except (RuntimeError, TypeError):
                pass
            self.osc_thread.stop()
            self.osc_thread = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.osc_server_status.set_color(STATUS_IDLE)

    @QtCore.Slot(bool)
    def _on_server_state(self, running: bool) -> None:
        if running:
            self.osc_server_status.set_color(STATUS_ACTIVE)
        else:
            self.osc_server_status.set_color(STATUS_ERROR)
            self.start_button.setEnabled(True)
            self.stop_button.setEnabled(False)
            if self.osc_thread and not self.osc_thread.isRunning():
                self.osc_thread = None

    @QtCore.Slot(str)
    def _on_server_error(self, message: str) -> None:
        QtWidgets.QMessageBox.critical(self, APP_NAME, f"Failed to start OSC server: {message}")
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.osc_server_status.set_color(STATUS_ERROR)
        if self.osc_thread and not self.osc_thread.isRunning():
            self.osc_thread = None

    def _add_osc_mapping(self) -> None:
        dialog = MappingDialog(self, osc_mapping=OscToMidiMapping("/example", "note", 0))
        dialog.osc_capture_requested.connect(self._capture_osc)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            result = dialog.result()
            if result and result[0] == "osc_to_midi":
                self.osc_table_model.add_mapping(result[1])
                self._save_presets()

    def _add_midi_mapping(self) -> None:
        dialog = MappingDialog(self, midi_mapping=MidiToOscMapping("note_on", 0, note=60, velocity=100, osc_path="/example"))
        dialog.midi_capture_requested.connect(self._capture_midi)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            result = dialog.result()
            if result and result[0] == "midi_to_osc":
                self.midi_table_model.add_mapping(result[1])
                self._save_presets()

    def _edit_mapping(self, table: QtWidgets.QTableView, model: MappingTableModel) -> None:
        index = table.currentIndex()
        if not index.isValid():
            return
        mapping = model.mapping_at(index.row())
        dialog = MappingDialog(
            self,
            osc_mapping=mapping if isinstance(mapping, OscToMidiMapping) else None,
            midi_mapping=mapping if isinstance(mapping, MidiToOscMapping) else None,
        )
        dialog.osc_capture_requested.connect(self._capture_osc)
        dialog.midi_capture_requested.connect(self._capture_midi)
        if dialog.exec() == QtWidgets.QDialog.DialogCode.Accepted and dialog.result():
            result = dialog.result()
            if result:
                _, new_mapping = result
                updated = model._data[:]
                updated[index.row()] = new_mapping
                model.set_data(updated)
                self._save_presets()

    def _remove_mapping(self, table: QtWidgets.QTableView, model: MappingTableModel) -> None:
        index = table.currentIndex()
        if not index.isValid():
            return
        model.remove_mapping(index.row())
        self._save_presets()

    def _capture_midi(self, parent: QtWidgets.QWidget) -> None:
        dialog = MidiCaptureDialog(self)
        message = dialog.capture(self.midi_worker)
        if message:
            parent.apply_captured_midi(message)  # type: ignore[arg-type]

    def _capture_osc(self, parent: QtWidgets.QWidget) -> None:
        dialog = OscCaptureDialog(self.event_bridge, self)
        captured = dialog.capture()
        if captured:
            path, args = captured
            parent.apply_captured_osc(path, args)  # type: ignore[arg-type]

    def _on_osc_message(self, path: str, args: list[Any], host: str) -> None:
        # Flash OSC In indicator
        self.osc_in_status.set_color(STATUS_ACTIVE)
        self._osc_in_reset_timer.start(self.POLL_INTERVAL_MS)
        self._log_osc(path, args, host)
        for mapping in list(self.preset_data.osc_to_midi):
            if mapping.osc_path == path:
                self._apply_osc_mapping(mapping, args)

    def _on_midi_message(self, source: str, message: mido.Message) -> None:
        # Check MIDI input channel filter
        selected_channel_index = self.midi_in_channel_combo.currentIndex()
        if selected_channel_index > 0:  # 0 = "All Channels"
            expected_channel = selected_channel_index - 1  # Convert to 0-based
            if hasattr(message, 'channel') and getattr(message, 'channel', None) != expected_channel:
                return  # Filter out this message
        
        # Flash MIDI In indicator
        self.midi_in_status.set_color(STATUS_ACTIVE)
        self._midi_in_reset_timer.start(self.POLL_INTERVAL_MS)
        self._log_midi(source, message)
        for mapping in list(self.preset_data.midi_to_osc):
            if self._midi_matches(mapping, message):
                self._apply_midi_mapping(mapping, message)

    def _apply_osc_mapping(self, mapping: OscToMidiMapping, args: Sequence[Any]) -> None:
        # Apply MIDI output channel filter if set
        output_channel = mapping.channel  # Default to mapping's channel
        selected_output_channel_index = self.midi_out_channel_combo.currentIndex()
        if selected_output_channel_index > 0:  # 0 = "Use Mapping", >0 = "Force Ch X"
            output_channel = selected_output_channel_index - 1  # Convert to 0-based
        
        value = self._value_to_midi_range(args[0]) if args else None
        if mapping.message_type == "note":
            velocity = value if value is not None else mapping.velocity
            msg_type = "note_on" if velocity else "note_off"
            midi_message = mido.Message(msg_type, channel=output_channel, note=mapping.note, velocity=velocity)
        else:
            cc_value = value if value is not None else 64
            midi_message = mido.Message("control_change", channel=output_channel, control=mapping.cc, value=cc_value)
        self.midi_worker.send_message(midi_message)
        # Flash MIDI Out indicator
        self.midi_out_status.set_color(STATUS_ACTIVE)
        self._midi_out_reset_timer.start(self.POLL_INTERVAL_MS)
        self._log_midi("mapped", midi_message)

    def _apply_midi_mapping(self, mapping: MidiToOscMapping, message: mido.Message) -> None:
        if not self.osc_client:
            host = self.target_host_edit.text().strip() or "127.0.0.1"
            port = self.target_port_spin.value()
            self.osc_client = udp_client.SimpleUDPClient(host, port)
        args = list(mapping.osc_args)
        if mapping.message_type == "cc" and hasattr(message, "value"):
            args.insert(0, getattr(message, "value", 0))
        elif hasattr(message, "velocity"):
            args.insert(0, getattr(message, "velocity", 0))
        try:
            self.osc_client.send_message(mapping.osc_path, args)
            # Flash OSC Out indicator
            self.osc_out_status.set_color(STATUS_ACTIVE)
            self._osc_out_reset_timer.start(self.POLL_INTERVAL_MS)
            self._log_osc(mapping.osc_path, args, "local")
        except OSError as exc:
            QtWidgets.QMessageBox.critical(self, APP_NAME, f"Failed to send OSC message: {exc}")

    def _value_to_midi_range(self, value: Any) -> Optional[int]:
        if isinstance(value, (int, float)):
            scaled = value
            if -1.0 <= value <= 1.0:
                scaled = value * 127
            return int(max(0, min(127, round(scaled))))
        return None

    def _midi_matches(self, mapping: MidiToOscMapping, message: mido.Message) -> bool:
        if getattr(message, "type", "") != mapping.message_type:
            return False
        if getattr(message, "channel", -1) != mapping.channel:
            return False
        if mapping.message_type == "cc":
            return mapping.cc is None or getattr(message, "control", None) == mapping.cc
        if mapping.note is not None and getattr(message, "note", None) != mapping.note:
            return False
        return True

    def _log_osc(self, path: str, args: Sequence[Any], host: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {host} {path} {list(args)}"
        self.monitor_panel.append_osc(line)

    def _log_midi(self, source: str, message: mido.Message) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {source}: {message}"
        self.monitor_panel.append_midi(line)

    def _invalidate_osc_client(self) -> None:
        self.osc_client = None

    def _load_presets(self) -> None:
        self.preset_data = self.preset_manager.load()
        self.osc_table_model.set_data(self.preset_data.osc_to_midi)
        self.midi_table_model.set_data(self.preset_data.midi_to_osc)

    def _save_presets(self) -> None:
        self.preset_data.osc_to_midi = self.osc_table_model._data
        self.preset_data.midi_to_osc = self.midi_table_model._data
        self.preset_manager.save(self.preset_data)


def main() -> None:
    try:
        app = QtWidgets.QApplication(sys.argv)
        app.setApplicationName(APP_NAME)
        apply_dark_theme(app)
        window = MainWindow()
        window.show()
        sys.exit(app.exec())
    except Exception as e:
        logger.error(f"Error in main: {e}", exc_info=True)
        sys.exit(1)


if __name__ == "__main__":
    main()
