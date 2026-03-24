#!/usr/bin/env python3
import os
import sys
import math
import sqlite3
import subprocess
from dataclasses import dataclass
from datetime import datetime, date

from PySide6.QtCore import Qt, QTimer, QSettings, QPoint
from PySide6.QtGui import QIcon, QPixmap, QAction
from PySide6.QtWidgets import (
    QApplication, QSystemTrayIcon, QMenu, QDialog, QVBoxLayout, QFormLayout,
    QLineEdit, QPushButton, QDialogButtonBox, QMessageBox, QComboBox, QTextEdit,
    QDateEdit, QDoubleSpinBox, QWidget
)

# Import your accounting app module so we keep DB init/migrations aligned.
# This relies on the schema/functions defined in zeiten.py. :contentReference[oaicite:2]{index=2}
import zeiten  # /mnt/data/zeiten.py when you run from same folder


def _make_default_icon() -> QIcon:
    # Simple generated icon (no external file needed)
    pm = QPixmap(64, 64)
    pm.fill(Qt.transparent)
    # Draw a simple "clock" using pixmap paint via QWidget grab trick is overkill;
    # instead: just use a colored square with a "T" (works everywhere).
    # If you want a nicer icon, set it in config dialog.
    from PySide6.QtGui import QPainter, QColor, QFont
    p = QPainter(pm)
    p.setRenderHint(QPainter.Antialiasing, True)
    p.setBrush(QColor(40, 120, 220))
    p.setPen(Qt.NoPen)
    p.drawRoundedRect(4, 4, 56, 56, 12, 12)
    p.setPen(Qt.white)
    f = QFont()
    f.setBold(True)
    f.setPointSize(28)
    p.setFont(f)
    p.drawText(pm.rect(), Qt.AlignCenter, "T")
    p.end()
    return QIcon(pm)


@dataclass(frozen=True)
class ProjectItem:
    project_id: int
    customer_id: int
    label: str  # "Customer — Project"


class ConfigDialog(QDialog):
    def __init__(self, parent: QWidget | None, settings: QSettings):
        super().__init__(parent)
        self.setWindowTitle("Timer – Config")
        self._settings = settings

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.db_path = QLineEdit(settings.value("db_path", "times.db"))
        form.addRow("DB file (times.db)", self.db_path)

        self.icon_path = QLineEdit(settings.value("icon_path", ""))
        form.addRow("Icon path (optional)", self.icon_path)

        self.round_to_minutes = QComboBox()
        self.round_to_minutes.addItem("No rounding", 0)
        self.round_to_minutes.addItem("Round to 6 min (0.10h)", 6)
        self.round_to_minutes.addItem("Round to 15 min (0.25h)", 15)
        self.round_to_minutes.addItem("Round to 30 min (0.50h)", 30)
        self.round_to_minutes.addItem("Round to 60 min (1.00h)", 60)
        cur_val = int(settings.value("round_to_minutes", 15))
        idx = 0
        for i in range(self.round_to_minutes.count()):
            if int(self.round_to_minutes.itemData(i)) == cur_val:
                idx = i
                break
        self.round_to_minutes.setCurrentIndex(idx)
        form.addRow("Rounding", self.round_to_minutes)

        self.default_desc = QLineEdit(settings.value("default_desc", "Work"))
        form.addRow("Default description", self.default_desc)

        self.launch_accounting_cmd = QLineEdit(settings.value("launch_cmd", f"{sys.executable} zeiten.py"))
        form.addRow("Launch accounting cmd", self.launch_accounting_cmd)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self._save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _save(self):
        self._settings.setValue("db_path", self.db_path.text().strip() or "times.db")
        self._settings.setValue("icon_path", self.icon_path.text().strip())
        self._settings.setValue("round_to_minutes", int(self.round_to_minutes.currentData()))
        self._settings.setValue("default_desc", self.default_desc.text().strip() or "Work")
        self._settings.setValue("launch_cmd", self.launch_accounting_cmd.text().strip())
        self.accept()


class StopEntryDialog(QDialog):
    def __init__(self, parent: QWidget | None, *, project_label: str, hours: float, default_desc: str):
        super().__init__(parent)
        self.setWindowTitle("Save time entry")

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.project = QLineEdit(project_label)
        self.project.setReadOnly(True)
        form.addRow("Project", self.project)

        self.day = QDateEdit()
        self.day.setCalendarPopup(True)
        self.day.setDate(date.today())
        form.addRow("Date", self.day)

        self.hours = QDoubleSpinBox()
        self.hours.setRange(0.0, 24.0)
        self.hours.setDecimals(2)
        self.hours.setSingleStep(0.25)
        self.hours.setValue(max(0.0, hours))
        form.addRow("Hours", self.hours)

        self.desc = QTextEdit()
        self.desc.setPlainText(default_desc)
        self.desc.setFixedHeight(90)
        form.addRow("Description", self.desc)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def get_values(self):
        return (
            self.day.date().toString("yyyy-MM-dd"),
            float(self.hours.value()),
            self.desc.toPlainText().strip()
        )


class TrayTimerApp:
    def __init__(self):
        self.app = QApplication(sys.argv)
        self.app.setQuitOnLastWindowClosed(False)
        self._accumulated_seconds = 0.0
        self.settings = QSettings("FlorianTools", "ProjectTrayTimer")

        # Ensure DB is created/migrated using your accounting script logic. :contentReference[oaicite:3]{index=3}
        self._ensure_db()

        self.tray = QSystemTrayIcon()
        self._apply_icon()
        self.tray.setToolTip("Timer: idle")

        self.menu = QMenu()
        self.action_status = QAction("Idle")
        self.action_status.setEnabled(False)

        self.action_start = QAction("Start")
        self.action_stop = QAction("Stop")
        self.action_stop.setEnabled(False)

        self.projects_menu = QMenu("Select project")
        self.action_launch = QAction("Open accounting app…")
        self.action_quit = QAction("Quit")

        self.menu.addAction(self.action_status)
        self.menu.addSeparator()
        self.menu.addMenu(self.projects_menu)
        self.menu.addSeparator()
        self.menu.addAction(self.action_start)
        self.menu.addAction(self.action_stop)
        self.menu.addSeparator()
        self.menu.addAction(self.action_launch)
        self.menu.addAction(self.action_quit)

        self.tray.activated.connect(self._on_tray_activated)
        self.action_start.triggered.connect(self.start)
        self.action_stop.triggered.connect(self.stop)
        self.action_launch.triggered.connect(self.launch_accounting)
        self.action_quit.triggered.connect(self.app.quit)

        self._selected_project: ProjectItem | None = None
        self._running_since: datetime | None = None

        self.tick = QTimer()
        self.tick.setInterval(1000)
        self.tick.timeout.connect(self._update_tooltip)

        

        self.tray.show()
        self._anchor = QWidget()
        self._anchor.setWindowFlag(Qt.Tool, True)
        self._anchor.hide()

        self.dlg: ConfigDialog | None = None
        
        self.action_pause = QAction("Pause")
        self.action_resume = QAction("Resume")
        self.action_pause.setEnabled(False)
        self.action_resume.setEnabled(False)

        # add to menu near Start/Stop
        self.menu.addAction(self.action_start)
        self.menu.addAction(self.action_pause)
        self.menu.addAction(self.action_resume)
        self.menu.addAction(self.action_stop)

        self.action_pause.triggered.connect(self.pause)
        self.action_resume.triggered.connect(self.resume)
        
        self._reload_projects_menu()
        

    def start(self):
        if self._selected_project is None:
            return
        if self._running_since is not None:
            return

        self._running_since = datetime.now()      # 1) set running state FIRST
        self._accumulated_seconds = 0.0           # if you use pause/resume
        self.tick.start()

        self._update_actions_enabled()            # 2) then update actions
        self._update_tooltip()

        QTimer.singleShot(0, self.menu.close)     # 3) close menu so UI state refreshes

        

    def stop(self):
        if self._selected_project is None:
            return
        if self._running_since is None and self._accumulated_seconds <= 0.0:
            return

        total_seconds = self._current_total_seconds()
        QTimer.singleShot(0, lambda: self._stop_finish_total(total_seconds))
        self._update_actions_enabled()
        self._update_tooltip()
        QTimer.singleShot(0, self.menu.close)        
        

    def _stop_finish_total(self, total_seconds: float):
        hours = total_seconds / 3600.0

        round_min = int(self.settings.value("round_to_minutes", 15))
        if round_min > 0:
            q = round_min * 60.0
            total_seconds = q * round(total_seconds / q)
            hours = total_seconds / 3600.0

        default_desc = self.settings.value("default_desc", "Work")
        dlg = StopEntryDialog(
            self._dialog_parent(),
            project_label=self._selected_project.label,
            hours=hours,
            default_desc=default_desc
        )

        # Cancel => keep running/paused state unchanged
        if dlg.exec() != QDialog.Accepted:
            return

        entry_date, hours_final, desc = dlg.get_values()
        if hours_final <= 0 or not desc:
            QMessageBox.warning(self._dialog_parent(), "Invalid",
                                "Hours must be > 0 and description must not be empty.")
            return

        # Commit stop now (reset timer state)
        prev_running_since = self._running_since
        prev_acc = self._accumulated_seconds

        self._running_since = None
        self._accumulated_seconds = 0.0
        self.tick.stop()
        self._update_actions_enabled()

        try:
            self._insert_entry(
                customer_id=self._selected_project.customer_id,
                project_id=self._selected_project.project_id,
                entry_date=entry_date,
                hours=hours_final,
                description=desc
            )
        except Exception as e:
            # restore state if save fails
            self._running_since = prev_running_since
            self._accumulated_seconds = prev_acc
            if self._running_since is not None:
                self.tick.start()
            self._update_actions_enabled()
            QMessageBox.critical(self._dialog_parent(), "DB error", f"Could not save entry:\n{e}")
            return

        self._update_tooltip()


    def pause(self):
        if self._running_since is None:
            return
        now = datetime.now()
        self._accumulated_seconds += max(0.0, (now - self._running_since).total_seconds())
        self._running_since = None
        self.tick.stop()
        self._update_actions_enabled()
        self._update_tooltip()
        QTimer.singleShot(0, self.menu.close)

    def resume(self):
        if self._selected_project is None:
            return
        if self._running_since is not None:
            return
        if self._accumulated_seconds <= 0.0:
            return
        self._running_since = datetime.now()
        self.tick.start()
        self._update_actions_enabled()
        self._update_tooltip()
        QTimer.singleShot(0, self.menu.close)

    def _update_actions_enabled(self):
        has_project = self._selected_project is not None
        running = self._running_since is not None
        paused = (self._running_since is None) and (self._accumulated_seconds > 0.0)

        self.action_start.setEnabled(has_project and not running and not paused)
        self.action_pause.setEnabled(running)
        self.action_resume.setEnabled(has_project and paused)
        self.action_stop.setEnabled(running or paused)

    def _current_total_seconds(self) -> float:
        total = float(self._accumulated_seconds)
        if self._running_since is not None:
            total += max(0.0, (datetime.now() - self._running_since).total_seconds())
        return total


    def _dialog_parent(self):
        return self._anchor

    def _ensure_db(self):
        # DB path is configurable; zeiten.py uses DB_FILE="times.db" internally.
        # We set its DB_FILE at runtime so its db_connect/db_init_and_migrate use our chosen path. :contentReference[oaicite:4]{index=4}
        db_path = self.settings.value("db_path", "times.db")
        zeiten.DB_FILE = db_path
        zeiten.db_init_and_migrate()

    def _apply_icon(self):
        icon_path = self.settings.value("icon_path", "")
        if icon_path and os.path.exists(icon_path):
            self.tray.setIcon(QIcon(icon_path))
        else:
            self.tray.setIcon(_make_default_icon())

    def _db(self) -> sqlite3.Connection:
        # Use zeiten.db_connect so foreign keys are enabled. :contentReference[oaicite:5]{index=5}
        return zeiten.db_connect()

    def _reload_projects_menu(self):
        self.projects_menu.clear()
        projects = self._load_projects()

        if not projects:
            a = QAction("No projects found (create in accounting app)", self.projects_menu)
            a.setEnabled(False)
            self.projects_menu.addAction(a)
            self.action_start.setEnabled(False)
            return

        group = []
        for p in projects:
            act = QAction(p.label, self.projects_menu)
            act.setCheckable(True)
            act.setChecked(self._selected_project is not None and self._selected_project.project_id == p.project_id)
            act.triggered.connect(lambda checked, pp=p: self._select_project(pp))
            self.projects_menu.addAction(act)
            group.append(act)

        if self._selected_project is None:
            # Auto-select first project for convenience
            self._select_project(projects[0])

        self._update_actions_enabled()

    def _load_projects(self) -> list[ProjectItem]:
        out: list[ProjectItem] = []
        try:
            conn = self._db()
            cur = conn.cursor()
            cur.execute("""
                SELECT p.id, p.customer_id, c.name, p.name
                FROM projects p
                JOIN customers c ON c.id = p.customer_id
                ORDER BY c.name, p.name;
            """)
            for pid, cid, cname, pname in cur.fetchall():
                out.append(ProjectItem(int(pid), int(cid), f"{cname} — {pname}"))
        except Exception:
            return []
        finally:
            try:
                conn.close()
            except Exception:
                pass
        return out

    def _select_project(self, p: ProjectItem):
        self._selected_project = p
        self.action_status.setText(f"Selected: {p.label}")
        self._update_tooltip()
        self._update_actions_enabled()
        # refresh checks
        for act in self.projects_menu.actions():
            if act.isCheckable():
                act.setChecked(act.text() == p.label)

    def _toggle_config(self):
        if self.dlg is not None and self.dlg.isVisible():
            self.dlg.close()
        else:
            self.open_config()


    def _on_tray_activated(self, reason: QSystemTrayIcon.ActivationReason):
        # Requirement:
        # - left click => menu
        # - right click => config dialog
        if reason == QSystemTrayIcon.Trigger:  # typically left click
            self._toggle_config()
                
        elif reason == QSystemTrayIcon.Context:  # typically right click
            self._reload_projects_menu()
            self.menu.popup(self._cursor_pos())

    def _cursor_pos(self) -> QPoint:
        # Works across platforms
        from PySide6.QtGui import QCursor
        return QCursor.pos()

    def open_config(self):
        if self.dlg is not None and self.dlg.isVisible():
            self.dlg.raise_()
            self.dlg.activateWindow()
            return

        self.dlg = ConfigDialog(self._dialog_parent(), self.settings)
        self.dlg.finished.connect(self._on_config_closed)
        self.dlg.show()   # non-modal
        self.dlg.raise_()
        self.dlg.activateWindow()

    def _on_config_closed(self, result: int):
        # If accepted, apply changes
        if result == QDialog.Accepted:
            self._ensure_db()
            self._apply_icon()
            self._reload_projects_menu()
            self._update_tooltip()
        self.dlg = None


    def launch_accounting(self):
        cmd = (self.settings.value("launch_cmd", f"{sys.executable} zeiten.py") or "").strip()
        if not cmd:
            QMessageBox.warning(None, "Launch failed", "No launch command configured.")
            return
        try:
            # shell=True for convenience with simple strings; change to list if you prefer strictness.
            subprocess.Popen(cmd, shell=True)
        except Exception as e:
            QMessageBox.warning(None, "Launch failed", str(e))


    def _insert_entry(self, *, customer_id: int, project_id: int, entry_date: str, hours: float, description: str):
        # Insert into schema used by zeiten.py (entries includes project_id, exported fields default). :contentReference[oaicite:6]{index=6}
        conn = self._db()
        try:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO entries(customer_id, project_id, entry_date, hours, description, created_at)
                VALUES(?, ?, ?, ?, ?, ?);
            """, (
                int(customer_id),
                int(project_id),
                entry_date,
                float(hours),
                description,
                datetime.now().isoformat(timespec="seconds")
            ))
            conn.commit()
        finally:
            conn.close()

    def _update_tooltip(self):
        if self._selected_project is None:
            self.tray.setToolTip("Timer: no project selected")
            self.action_status.setText("No project selected")
            return

        if self._running_since is None and self._accumulated_seconds <= 0.0:
            self.tray.setToolTip(f"Timer: idle\n{self._selected_project.label}")
            self.action_status.setText(f"Idle — {self._selected_project.label}")
            return

        secs = int(self._current_total_seconds())
        hh = secs // 3600
        mm = (secs % 3600) // 60
        ss = secs % 60

        if self._running_since is None:
            s = f"Paused: {hh:02d}:{mm:02d}:{ss:02d}\n{self._selected_project.label}"
            self.action_status.setText(f"Paused — {hh:02d}:{mm:02d}:{ss:02d}")
        else:
            s = f"Running: {hh:02d}:{mm:02d}:{ss:02d}\n{self._selected_project.label}"
            self.action_status.setText(f"Running — {hh:02d}:{mm:02d}:{ss:02d}")

        self.tray.setToolTip(s)


    def run(self):
        return self.app.exec()


def main():
    TrayTimerApp().run()


if __name__ == "__main__":
    main()
