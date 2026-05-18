#!/usr/bin/env python3
"""
Test GUI components for OSC & MIDI Monitor and Manipulator.
Provides reusable widgets: LogWidget, MidiTestPanel, MidiMonitor,
OscTestPanel, and OscListener.
"""

import threading
from datetime import datetime
from typing import Any, List, Optional

import mido
from pythonosc import dispatcher, osc_server, udp_client
from PySide6 import QtCore, QtWidgets


# ---------------------------------------------------------------------------
# StatusIndicator
# ---------------------------------------------------------------------------

class StatusIndicator(QtWidgets.QLabel):
    """Small circular LED-style status indicator."""

    def __init__(self, size: int = 12, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setFixedSize(size, size)
        self._active = False
        self._color = "#555555"
        self._update_style()

    def set_active(self, active: bool) -> None:
        self._active = active
        self._color = "#00ff88" if active else "#555555"
        self._update_style()

    def pulse(self) -> None:
        self._color = "#00ffff"
        self._update_style()
        QtCore.QTimer.singleShot(150, lambda: self.set_active(self._active))

    def _update_style(self) -> None:
        size = self.width()
        self.setStyleSheet(
            f"border-radius: {size // 2}px;"
            f" background: qradialgradient(cx:0.5, cy:0.5, radius:0.5,"
            f" fx:0.3, fy:0.3, stop:0 {self._color}, stop:1 rgba(0,0,0,0.8));"
            " border: 1px solid rgba(255,255,255,0.1);"
        )


# ---------------------------------------------------------------------------
# LogWidget
# ---------------------------------------------------------------------------

class LogWidget(QtWidgets.QWidget):
    """Timestamped, colour-coded log display with auto-scroll."""

    append_requested = QtCore.Signal(str, str)

    def __init__(self, title: str, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        layout = QtWidgets.QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)

        header = QtWidgets.QWidget()
        header_layout = QtWidgets.QHBoxLayout(header)
        header_layout.setContentsMargins(6, 3, 6, 3)

        self.indicator = StatusIndicator(8)
        title_label = QtWidgets.QLabel(title)
        title_label.setStyleSheet("font-weight: bold; color: #e0e0e0; font-size: 10px;")

        header_layout.addWidget(self.indicator)
        header_layout.addWidget(title_label)
        header_layout.addStretch()

        self.clear_btn = QtWidgets.QPushButton("Clear")
        self.clear_btn.setMaximumWidth(60)
        header_layout.addWidget(self.clear_btn)

        self.text_edit = QtWidgets.QTextEdit()
        self.text_edit.setReadOnly(True)
        self.text_edit.document().setMaximumBlockCount(500)

        layout.addWidget(header)
        layout.addWidget(self.text_edit)

        self.clear_btn.clicked.connect(self.text_edit.clear)
        self.append_requested.connect(self._append_internal)

    def append(self, message: str, color: str = "#cccccc") -> None:
        self.append_requested.emit(message, color)

    @QtCore.Slot(str, str)
    def _append_internal(self, message: str, color: str) -> None:
        timestamp = datetime.now().strftime("%H:%M:%S.%f")[:-3]
        html = (
            f'<span style="color:#888;">[{timestamp}]</span> '
            f'<span style="color:{color};">{message}</span>'
        )
        self.text_edit.append(html)
        self.indicator.pulse()


# ---------------------------------------------------------------------------
# MidiMonitor  (background thread)
# ---------------------------------------------------------------------------

class MidiMonitor(QtCore.QThread):
    """Listens to a MIDI input port and emits received messages."""

    message_received = QtCore.Signal(object)

    def __init__(self, port_name: str, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self._port_name = port_name
        self._running = False

    def run(self) -> None:
        self._running = True
        try:
            with mido.open_input(self._port_name) as port:  # type: ignore[attr-defined]
                while self._running:
                    for msg in port.iter_pending():
                        self.message_received.emit(msg)
                    self.msleep(5)
        except Exception as exc:
            print(f"MidiMonitor error: {exc}")
        finally:
            self._running = False

    def stop(self) -> None:
        self._running = False
        self.wait(2000)


# ---------------------------------------------------------------------------
# MidiTestPanel
# ---------------------------------------------------------------------------

class MidiTestPanel(QtWidgets.QGroupBox):
    """Controls for sending test MIDI messages via a selectable output port."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__("MIDI Test Controls", parent)
        self.midi_output: Optional[mido.ports.BaseOutput] = None  # type: ignore[name-defined]
        self._build_ui()
        self.refresh_midi_ports()

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(6)

        # --- Output port selector ---
        port_row = QtWidgets.QHBoxLayout()
        port_row.addWidget(QtWidgets.QLabel("Output:"))
        self.port_combo = QtWidgets.QComboBox()
        port_row.addWidget(self.port_combo, 1)
        self.refresh_btn = QtWidgets.QPushButton("↻")
        self.refresh_btn.setMaximumWidth(30)
        self.refresh_btn.setToolTip("Refresh MIDI ports")
        port_row.addWidget(self.refresh_btn)
        layout.addLayout(port_row)

        # --- Note controls ---
        note_group = QtWidgets.QGroupBox("Note")
        note_layout = QtWidgets.QGridLayout(note_group)

        note_layout.addWidget(QtWidgets.QLabel("Ch"), 0, 0)
        self.note_channel = QtWidgets.QSpinBox()
        self.note_channel.setRange(1, 16)
        self.note_channel.setValue(1)
        note_layout.addWidget(self.note_channel, 0, 1)

        note_layout.addWidget(QtWidgets.QLabel("Note"), 0, 2)
        self.note_number = QtWidgets.QSpinBox()
        self.note_number.setRange(0, 127)
        self.note_number.setValue(60)
        note_layout.addWidget(self.note_number, 0, 3)

        note_layout.addWidget(QtWidgets.QLabel("Vel"), 0, 4)
        self.note_velocity = QtWidgets.QSpinBox()
        self.note_velocity.setRange(0, 127)
        self.note_velocity.setValue(100)
        note_layout.addWidget(self.note_velocity, 0, 5)

        self.note_on_btn = QtWidgets.QPushButton("Note ON")
        self.note_off_btn = QtWidgets.QPushButton("Note OFF")
        self.note_pulse_btn = QtWidgets.QPushButton("Pulse")
        note_layout.addWidget(self.note_on_btn, 1, 0, 1, 2)
        note_layout.addWidget(self.note_off_btn, 1, 2, 1, 2)
        note_layout.addWidget(self.note_pulse_btn, 1, 4, 1, 2)
        layout.addWidget(note_group)

        # --- CC controls ---
        cc_group = QtWidgets.QGroupBox("Control Change")
        cc_layout = QtWidgets.QGridLayout(cc_group)

        cc_layout.addWidget(QtWidgets.QLabel("Ch"), 0, 0)
        self.cc_channel = QtWidgets.QSpinBox()
        self.cc_channel.setRange(1, 16)
        self.cc_channel.setValue(1)
        cc_layout.addWidget(self.cc_channel, 0, 1)

        cc_layout.addWidget(QtWidgets.QLabel("CC"), 0, 2)
        self.cc_number = QtWidgets.QSpinBox()
        self.cc_number.setRange(0, 127)
        self.cc_number.setValue(1)
        cc_layout.addWidget(self.cc_number, 0, 3)

        cc_layout.addWidget(QtWidgets.QLabel("Val"), 0, 4)
        self.cc_value = QtWidgets.QSpinBox()
        self.cc_value.setRange(0, 127)
        self.cc_value.setValue(64)
        cc_layout.addWidget(self.cc_value, 0, 5)

        self.cc_send_btn = QtWidgets.QPushButton("Send CC")
        cc_layout.addWidget(self.cc_send_btn, 1, 0, 1, 6)
        layout.addWidget(cc_group)

        # --- Sequence buttons ---
        seq_row = QtWidgets.QHBoxLayout()
        self.chord_btn = QtWidgets.QPushButton("Chord")
        self.scale_btn = QtWidgets.QPushButton("Scale")
        self.random_btn = QtWidgets.QPushButton("Random")
        seq_row.addWidget(self.chord_btn)
        seq_row.addWidget(self.scale_btn)
        seq_row.addWidget(self.random_btn)
        layout.addLayout(seq_row)

        self.refresh_btn.clicked.connect(self.refresh_midi_ports)
        self.port_combo.currentIndexChanged.connect(self._on_port_changed)

    def refresh_midi_ports(self) -> None:
        current = self.port_combo.currentText()
        self.port_combo.blockSignals(True)
        self.port_combo.clear()
        try:
            outputs = mido.get_output_names()  # type: ignore[attr-defined]
            if outputs:
                self.port_combo.addItems(outputs)
                if current in outputs:
                    self.port_combo.setCurrentText(current)
            else:
                self.port_combo.addItem("(No MIDI outputs)")
        except Exception as exc:
            self.port_combo.addItem(f"Error: {exc}")
        self.port_combo.blockSignals(False)

    def _on_port_changed(self) -> None:
        if self.midi_output is not None:
            try:
                self.midi_output.close()
            except Exception:
                pass
            self.midi_output = None

    def _ensure_output(self) -> bool:
        if self.midi_output is not None:
            return True
        name = self.port_combo.currentText()
        if not name or name.startswith("("):
            return False
        try:
            self.midi_output = mido.open_output(name)  # type: ignore[attr-defined]
            return True
        except Exception as exc:
            print(f"MIDI output open failed: {exc}")
            return False

    def send_message(self, msg: mido.Message) -> bool:  # type: ignore[name-defined]
        if not self._ensure_output():
            return False
        try:
            assert self.midi_output is not None
            self.midi_output.send(msg)
            return True
        except Exception as exc:
            print(f"MIDI send failed: {exc}")
            return False


# ---------------------------------------------------------------------------
# OscTestPanel
# ---------------------------------------------------------------------------

class OscTestPanel(QtWidgets.QGroupBox):
    """Controls for sending test OSC messages to a configurable target."""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__("OSC Test Controls", parent)
        self._client: Optional[udp_client.SimpleUDPClient] = None
        self._build_ui()

    def _build_ui(self) -> None:
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(6)

        # --- Target host / port ---
        target_row = QtWidgets.QHBoxLayout()
        target_row.addWidget(QtWidgets.QLabel("Host:"))
        self.host_edit = QtWidgets.QLineEdit("127.0.0.1")
        self.host_edit.setMaximumWidth(140)
        target_row.addWidget(self.host_edit)
        target_row.addWidget(QtWidgets.QLabel("Port:"))
        self.port_spin = QtWidgets.QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(9000)
        target_row.addWidget(self.port_spin)
        target_row.addStretch()
        layout.addLayout(target_row)

        # Invalidate cached client when target changes
        self.host_edit.editingFinished.connect(self._invalidate_client)
        self.port_spin.valueChanged.connect(lambda _: self._invalidate_client())

        # --- Custom message ---
        msg_row = QtWidgets.QHBoxLayout()
        msg_row.addWidget(QtWidgets.QLabel("Path:"))
        self.osc_path = QtWidgets.QLineEdit("/test")
        msg_row.addWidget(self.osc_path, 1)
        msg_row.addWidget(QtWidgets.QLabel("Args:"))
        self.osc_args = QtWidgets.QLineEdit("")
        self.osc_args.setPlaceholderText("e.g. 60 100  or  0.5  or  hello")
        msg_row.addWidget(self.osc_args, 1)
        self.send_osc_btn = QtWidgets.QPushButton("Send")
        msg_row.addWidget(self.send_osc_btn)
        layout.addLayout(msg_row)

        # --- Preset buttons ---
        preset_row = QtWidgets.QHBoxLayout()
        self.osc_note_btn = QtWidgets.QPushButton("Note")
        self.osc_cc_btn = QtWidgets.QPushButton("CC")
        self.osc_fader_btn = QtWidgets.QPushButton("Fader")
        self.osc_trigger_btn = QtWidgets.QPushButton("Trigger")
        for btn in (self.osc_note_btn, self.osc_cc_btn, self.osc_fader_btn, self.osc_trigger_btn):
            preset_row.addWidget(btn)
        layout.addLayout(preset_row)

        # --- Auto-send ---
        auto_row = QtWidgets.QHBoxLayout()
        self.auto_send_btn = QtWidgets.QPushButton("Start Auto-Send")
        self.auto_send_btn.setCheckable(True)
        auto_row.addWidget(self.auto_send_btn)
        auto_row.addWidget(QtWidgets.QLabel("Interval (ms):"))
        self.auto_interval = QtWidgets.QSpinBox()
        self.auto_interval.setRange(50, 10000)
        self.auto_interval.setValue(500)
        auto_row.addWidget(self.auto_interval)
        auto_row.addStretch()
        layout.addLayout(auto_row)

    def _invalidate_client(self) -> None:
        self._client = None

    def get_client(self) -> udp_client.SimpleUDPClient:
        if self._client is None:
            host = self.host_edit.text().strip() or "127.0.0.1"
            port = self.port_spin.value()
            self._client = udp_client.SimpleUDPClient(host, port)
        return self._client

    @staticmethod
    def parse_args(text: str) -> List[Any]:
        """Parse a space-separated string into typed OSC arguments."""
        result: List[Any] = []
        for token in text.split():
            try:
                result.append(int(token))
                continue
            except ValueError:
                pass
            try:
                result.append(float(token))
                continue
            except ValueError:
                pass
            result.append(token)
        return result


# ---------------------------------------------------------------------------
# OscListener  (background thread)
# ---------------------------------------------------------------------------

class OscListener(QtCore.QThread):
    """Listens on a UDP port for incoming OSC messages."""

    message_received = QtCore.Signal(str, list)

    def __init__(self, host: str, port: int, parent: Optional[QtCore.QObject] = None) -> None:
        super().__init__(parent)
        self.host = host
        self.port = port
        self.server: Optional[osc_server.ThreadingOSCUDPServer] = None
        self._stop_requested = False

    def run(self) -> None:
        self._stop_requested = False
        disp = dispatcher.Dispatcher()
        disp.map("/*", self._handle_message)
        try:
            self.server = osc_server.ThreadingOSCUDPServer((self.host, self.port), disp)
            self.server.serve_forever()
        except Exception as exc:
            if not self._stop_requested:
                print(f"OscListener error: {exc}")
        finally:
            self.server = None

    def _handle_message(self, address: str, *args: Any) -> None:
        self.message_received.emit(address, list(args))

    def stop(self) -> None:
        self._stop_requested = True
        if self.server:
            self.server.shutdown()
            self.server.server_close()
            self.server = None
        self.wait(3000)
