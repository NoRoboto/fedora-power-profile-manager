#!/usr/bin/python3
"""Small KDE-friendly power profile manager for NVIDIA/AMD GPUs and RyzenAdj."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

from PyQt6.QtCore import QSettings, QTimer
from PyQt6.QtWidgets import (
    QApplication,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMainWindow,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
    QWidget,
)

HELPER = "/usr/local/sbin/workstation-power-profile-helper"
GPU_TOOL = "/usr/local/bin/workstation-gpu"
ENERGY_SUMMARY = Path("/run/workstation-power-profile/energy-summary")
ENERGY_LOG_DIR = Path("/var/lib/workstation-power-profile/energy")
CUSTOM = "custom"
# Combo data is the helper argument: whole watts, or a keyword the helper understands.
CPU_LIMITS = (
    ("Quiet | 30 W", "30"),
    ("Eco | 35 W", "35"),
    ("Balanced | 45 W", "45"),
    ("Focus | 50 W", "50"),
    ("Maximum | 75 W", "75"),
    ("Stock | saved firmware limits", "stock"),
    ("Custom", CUSTOM),
)


def run(command: list[str], timeout: int = 10) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )


class LimitChooser(QWidget):
    """A preset selector plus a watt field that is only editable for "Custom"."""

    def __init__(self, settings: QSettings, key: str, default_watts: int) -> None:
        super().__init__()
        self.settings = settings
        self.key = key
        self.combo = QComboBox()
        self.spin = QSpinBox()
        self.spin.setRange(1, 1000)
        self.spin.setSuffix(" W")
        self.spin.setValue(int(settings.value(f"custom_{key}_watts", default_watts)))
        self.spin.valueChanged.connect(
            lambda value: settings.setValue(f"custom_{key}_watts", value)
        )
        self.combo.currentIndexChanged.connect(self.sync_spin)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(self.combo, 1)
        row.addWidget(self.spin)

    def set_items(self, items: tuple[tuple[str, str], ...]) -> None:
        self.combo.clear()
        for label, data in items:
            self.combo.addItem(label, data)
        saved = self.combo.findData(self.settings.value(f"{self.key}_choice", ""))
        self.combo.setCurrentIndex(max(saved, 0))
        self.sync_spin()

    def sync_spin(self) -> None:
        self.spin.setEnabled(self.combo.currentData() == CUSTOM)

    def remember(self) -> None:
        """Persist the choice once applied, so a reopened window shows the active mode."""
        self.settings.setValue(f"{self.key}_choice", self.combo.currentData())

    def value(self) -> str:
        data = str(self.combo.currentData())
        return str(self.spin.value()) if data == CUSTOM else data


class PowerWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle("Workstation Power Profiles")
        self.setMinimumWidth(500)
        self.settings = QSettings("NoRoboto", "WorkstationPowerProfiles")

        self.power_label = QLabel("GPU: querying...")
        self.power_label.setStyleSheet("font-size: 18px; font-weight: 600; padding: 12px;")
        self.energy_label = QLabel("CPU + GPU energy: waiting for the first minute...")
        self.energy_label.setStyleSheet("font-size: 15px; padding: 8px 12px;")
        self.status_label = QLabel("Choose a limit.")
        self.status_label.setWordWrap(True)

        self.cpu_limit = LimitChooser(self.settings, "cpu", 50)
        self.cpu_limit.spin.setRange(10, 75)
        self.cpu_limit.set_items(CPU_LIMITS)
        apply_cpu = QPushButton("Apply CPU limit")
        apply_cpu.setMinimumHeight(42)
        apply_cpu.clicked.connect(self.apply_cpu)
        cpu_form = QFormLayout()
        cpu_form.addRow("Power limit:", self.cpu_limit)
        cpu_form.addRow(apply_cpu)
        cpu_group = QGroupBox("CPU")
        cpu_group.setLayout(cpu_form)

        # The GPU choices depend on the detected card, so refresh_status fills them in.
        self.gpu_limit = LimitChooser(self.settings, "gpu", 150)
        # Radeon cards refuse a power cap below their firmware floor, so they also
        # get a clock selector. The row is hidden for GPUs without one.
        self.clock_combo = QComboBox()
        self.clock_label = QLabel("Core clock:")
        apply_gpu = QPushButton("Apply GPU limit")
        apply_gpu.setMinimumHeight(42)
        apply_gpu.clicked.connect(self.apply_gpu)
        gpu_form = QFormLayout()
        gpu_form.addRow("Power limit:", self.gpu_limit)
        gpu_form.addRow(self.clock_label, self.clock_combo)
        gpu_form.addRow(apply_gpu)
        self.gpu_group = QGroupBox("GPU")
        self.gpu_group.setLayout(gpu_form)
        self.gpu_group.setEnabled(False)
        self.load_gpu_clock()

        layout = QVBoxLayout()
        layout.addWidget(self.power_label)
        layout.addWidget(self.energy_label)
        layout.addWidget(cpu_group)
        layout.addWidget(self.gpu_group)
        layout.addWidget(self.status_label)
        note = QLabel(
            "The GPU range comes from its VBIOS. Energy totals cover CPU package and GPU only. "
            f"Monthly CSV files: {ENERGY_LOG_DIR}"
        )
        note.setWordWrap(True)
        layout.addWidget(note)
        container = QWidget()
        container.setLayout(layout)
        self.setCentralWidget(container)

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh_status)
        self.timer.start(2000)
        self.refresh_status()

    def refresh_status(self) -> None:
        self.refresh_energy()
        try:
            result = run([GPU_TOOL, "query"], timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            self.power_label.setText("GPU: unknown")
            return

        fields = [value.strip() for value in result.stdout.strip().split("|")]
        if result.returncode != 0 or len(fields) != 5:
            self.power_label.setText("GPU: unknown")
            return
        name = fields[0]
        try:
            draw, limit, minimum, maximum = (float(value) for value in fields[1:])
        except ValueError:
            self.power_label.setText(f"{name} | power limits unavailable")
            return

        self.power_label.setText(
            f"{name}\nNow: {draw:.0f} W | limit: {limit:.0f} W | range: {minimum:.0f}-{maximum:.0f} W"
        )
        if not self.gpu_group.isEnabled():
            self.gpu_limit.spin.setRange(round(minimum), round(maximum))
            self.gpu_limit.set_items(
                (
                    (f"Minimum | {minimum:.0f} W", "min"),
                    (f"Maximum | {maximum:.0f} W", "max"),
                    ("Custom", CUSTOM),
                )
            )
            self.gpu_group.setEnabled(True)

    def load_gpu_clock(self) -> None:
        try:
            result = run([GPU_TOOL, "clock"], timeout=5)
        except (OSError, subprocess.TimeoutExpired):
            result = None
        fields = result.stdout.strip().split("|") if result else []
        available = result is not None and result.returncode == 0 and len(fields) == 3
        self.clock_label.setVisible(available)
        self.clock_combo.setVisible(available)
        if not available:
            return
        mode, minimum, maximum = fields
        self.clock_combo.clear()
        self.clock_combo.addItem(f"Automatic | up to {maximum} MHz", "auto")
        self.clock_combo.addItem(f"Minimum | locked at {minimum} MHz", "min")
        self.clock_combo.setCurrentIndex(self.clock_combo.findData(mode))

    def refresh_energy(self) -> None:
        try:
            summary = ENERGY_SUMMARY.read_text(encoding="utf-8").strip()
        except OSError:
            self.energy_label.setText("CPU + GPU energy: waiting for the first minute...")
            return
        self.energy_label.setText(f"CPU + GPU energy | {summary}")

    def prerequisites_available(self) -> bool:
        if not shutil.which("sudo") or not Path(HELPER).is_file():
            QMessageBox.critical(
                self,
                "Incomplete installation",
                f"{HELPER} is missing. Run ./install.sh from the project directory.",
            )
            return False
        return True

    def apply_cpu(self) -> None:
        if not shutil.which("ryzenadj"):
            QMessageBox.critical(
                self,
                "RyzenAdj unavailable",
                "ryzenadj was not found in PATH. Install it before applying CPU limits.",
            )
            return
        if self.apply_helper(["cpu", self.cpu_limit.value()]):
            self.cpu_limit.remember()

    def apply_gpu(self) -> None:
        if not self.apply_helper(["gpu", self.gpu_limit.value()]):
            return
        self.gpu_limit.remember()
        if self.clock_combo.isVisible():
            limit_message = self.status_label.text()
            if self.apply_helper(["gpu-clock", str(self.clock_combo.currentData())]):
                self.status_label.setText(f"{limit_message} {self.status_label.text()}")

    def apply_helper(self, arguments: list[str]) -> bool:
        if not self.prerequisites_available():
            return False
        self.status_label.setText("Applying...")
        QApplication.processEvents()
        try:
            result = run(["sudo", "-n", HELPER, *arguments], timeout=15)
        except subprocess.TimeoutExpired:
            QMessageBox.critical(self, "Timed out", "The helper did not finish within 15 seconds.")
            return False

        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            if "password" in detail.lower():
                detail += "\n\nRun ./install.sh again to refresh the restricted NOPASSWD rule."
            QMessageBox.critical(self, "Limit failed", detail)
            self.status_label.setText("Could not apply the limit.")
            return False

        self.status_label.setText(result.stdout.strip() or "Limit applied.")
        self.refresh_status()
        return True


def main() -> int:
    app = QApplication(sys.argv)
    window = PowerWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
