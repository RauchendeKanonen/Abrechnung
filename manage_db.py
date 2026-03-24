#!/usr/bin/env python3
import sys
import sqlite3
from datetime import datetime, date

from PySide6.QtCore import Qt, QSettings, QDate
from PySide6.QtWidgets import QAbstractItemView
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QPushButton, QFileDialog, QMessageBox, QGroupBox, QFormLayout,
    QComboBox, QDateEdit, QSpinBox, QTableWidget, QTableWidgetItem,
    QHeaderView
)

import zeiten  # uses schema + db_init_and_migrate() :contentReference[oaicite:1]{index=1}


def confirm(parent, title, text) -> bool:
    return QMessageBox.question(parent, title, text) == QMessageBox.Yes


class MaintenanceWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Times DB – Maintenance")

        self.settings = QSettings("FlorianTools", "TimesDbMaintenance")
        self.db_path = self.settings.value("db_path", "times.db")

        # init/migrate schema using zeiten.py :contentReference[oaicite:2]{index=2}
        zeiten.DB_FILE = self.db_path
        zeiten.db_init_and_migrate()

        root = QWidget()
        self.setCentralWidget(root)
        layout = QVBoxLayout(root)

        # ---- DB picker
        top = QHBoxLayout()
        self.db_label = QLabel(f"DB: {self.db_path}")
        btn_pick = QPushButton("Select DB…")
        btn_pick.clicked.connect(self.pick_db)
        top.addWidget(self.db_label, 1)
        top.addWidget(btn_pick)
        layout.addLayout(top)

        # ---- Invoice sequences
        seq_box = QGroupBox("Invoice number sequence (bill counter)")
        seq_layout = QVBoxLayout(seq_box)

        self.seq_table = QTableWidget(0, 2)
        self.seq_table.setHorizontalHeaderLabels(["Year", "Last number"])
        self.seq_table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        
        self.seq_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.seq_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        seq_layout.addWidget(self.seq_table)

        seq_controls = QHBoxLayout()
        self.year_spin = QSpinBox()
        self.year_spin.setRange(2000, 2100)
        self.year_spin.setValue(date.today().year)

        self.last_spin = QSpinBox()
        self.last_spin.setRange(0, 10_000_000)
        self.last_spin.setValue(0)

        btn_set_seq = QPushButton("Set last number for year")
        btn_set_seq.clicked.connect(self.set_sequence)

        btn_reset_seq = QPushButton("Reset year to 0")
        btn_reset_seq.clicked.connect(self.reset_sequence_year)

        seq_controls.addWidget(QLabel("Year:"))
        seq_controls.addWidget(self.year_spin)
        seq_controls.addSpacing(12)
        seq_controls.addWidget(QLabel("Last #:"))
        seq_controls.addWidget(self.last_spin)
        seq_controls.addSpacing(12)
        seq_controls.addWidget(btn_set_seq)
        seq_controls.addWidget(btn_reset_seq)
        seq_layout.addLayout(seq_controls)

        layout.addWidget(seq_box)

        # ---- Reset billed flags
        billed_box = QGroupBox("Fix billing flags (exported_invoice_no / exported_at)")
        form = QFormLayout(billed_box)

        self.customer_cb = QComboBox()
        self.project_cb = QComboBox()
        self.project_cb.setEnabled(False)

        self.date_from = QDateEdit()
        self.date_from.setCalendarPopup(True)
        self.date_from.setDate(QDate.currentDate().addMonths(-1))

        self.date_to = QDateEdit()
        self.date_to.setCalendarPopup(True)
        self.date_to.setDate(QDate.currentDate())

        form.addRow("Customer", self.customer_cb)
        form.addRow("Project", self.project_cb)
        form.addRow("From", self.date_from)
        form.addRow("To", self.date_to)

        btns = QHBoxLayout()
        btn_clear_filtered = QPushButton("Clear billed flag (filtered)")
        btn_clear_filtered.clicked.connect(self.clear_billed_filtered)

        btn_clear_all = QPushButton("Clear billed flag (ALL entries)")
        btn_clear_all.clicked.connect(self.clear_billed_all)

        btn_vacuum = QPushButton("VACUUM (compact DB)")
        btn_vacuum.clicked.connect(self.vacuum_db)

        btns.addWidget(btn_clear_filtered)
        btns.addWidget(btn_clear_all)
        btns.addStretch(1)
        btns.addWidget(btn_vacuum)
        form.addRow(btns)

        layout.addWidget(billed_box)

        # load initial data
        self.customer_cb.currentIndexChanged.connect(self._load_projects_for_customer)
        self.reload_all()

    # ----- DB helpers
    def conn(self) -> sqlite3.Connection:
        zeiten.DB_FILE = self.db_path
        return zeiten.db_connect()  # enables foreign keys :contentReference[oaicite:3]{index=3}

    def pick_db(self):
        path, _ = QFileDialog.getOpenFileName(self, "Select times.db", "", "SQLite DB (*.db *.sqlite *.sqlite3);;All (*.*)")
        if not path:
            return
        self.db_path = path
        self.settings.setValue("db_path", self.db_path)
        self.db_label.setText(f"DB: {self.db_path}")

        zeiten.DB_FILE = self.db_path
        zeiten.db_init_and_migrate()
        self.reload_all()

    def reload_all(self):
        self._load_sequences()
        self._load_customers()
        self._load_projects_for_customer()

    # ----- Invoice sequences
    def _load_sequences(self):
        try:
            c = self.conn()
            cur = c.cursor()
            cur.execute("SELECT year, last_number FROM invoice_sequences ORDER BY year DESC;")
            rows = cur.fetchall()
        finally:
            try: c.close()
            except Exception: pass

        self.seq_table.setRowCount(len(rows))
        for r, (y, n) in enumerate(rows):
            self.seq_table.setItem(r, 0, QTableWidgetItem(str(int(y))))
            self.seq_table.setItem(r, 1, QTableWidgetItem(str(int(n))))

    def set_sequence(self):
        y = int(self.year_spin.value())
        n = int(self.last_spin.value())
        if not confirm(self, "Confirm", f"Set invoice last_number for {y} to {n}?"):
            return
        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute(
                "INSERT INTO invoice_sequences(year, last_number) VALUES(?, ?) "
                "ON CONFLICT(year) DO UPDATE SET last_number=excluded.last_number;",
                (y, n)
            )
            c.commit()
        finally:
            c.close()
        self._load_sequences()

    def reset_sequence_year(self):
        y = int(self.year_spin.value())
        if not confirm(self, "Confirm", f"Reset invoice counter for {y} to 0?"):
            return
        self.last_spin.setValue(0)
        self.set_sequence()

    # ----- Customers / Projects
    def _load_customers(self):
        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute("SELECT id, name FROM customers ORDER BY name;")
            rows = cur.fetchall()
        finally:
            c.close()

        self.customer_cb.blockSignals(True)
        self.customer_cb.clear()
        for cid, name in rows:
            self.customer_cb.addItem(name, int(cid))
        self.customer_cb.blockSignals(False)

    def _load_projects_for_customer(self):
        cid = self.customer_cb.currentData()
        self.project_cb.blockSignals(True)
        self.project_cb.clear()
        self.project_cb.addItem("All projects", None)

        if cid is None:
            self.project_cb.setEnabled(False)
            self.project_cb.blockSignals(False)
            return

        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute("SELECT id, name FROM projects WHERE customer_id=? ORDER BY name;", (int(cid),))
            rows = cur.fetchall()
        finally:
            c.close()

        for pid, name in rows:
            self.project_cb.addItem(name, int(pid))

        self.project_cb.setEnabled(True)
        self.project_cb.blockSignals(False)

    # ----- Clear billed flags
    def clear_billed_filtered(self):
        cid = self.customer_cb.currentData()
        pid = self.project_cb.currentData()  # None means all projects
        if cid is None:
            QMessageBox.warning(self, "Missing customer", "Select a customer first.")
            return

        d_from = self.date_from.date().toString("yyyy-MM-dd")
        d_to = self.date_to.date().toString("yyyy-MM-dd")

        where = ["customer_id=?",
                 "entry_date BETWEEN ? AND ?",
                 "(exported_invoice_no <> '' OR exported_at <> '')"]
        args = [int(cid), d_from, d_to]

        if pid is not None:
            where.append("project_id=?")
            args.append(int(pid))

        where_sql = " AND ".join(where)

        # Count affected
        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute(f"SELECT COUNT(*) FROM entries WHERE {where_sql};", args)
            (cnt,) = cur.fetchone()
        finally:
            c.close()

        if cnt == 0:
            QMessageBox.information(self, "Nothing to do", "No billed entries matched your filter.")
            return

        proj_txt = self.project_cb.currentText()
        if not confirm(self, "Confirm",
                       f"This will clear billed flags on {cnt} entries.\n"
                       f"Customer: {self.customer_cb.currentText()}\n"
                       f"Project: {proj_txt}\n"
                       f"Range: {d_from} .. {d_to}\n\nProceed?"):
            return

        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute("BEGIN;")
            cur.execute(
                f"UPDATE entries SET exported_invoice_no='', exported_at='' WHERE {where_sql};",
                args
            )
            c.commit()
        except Exception as e:
            c.rollback()
            raise
        finally:
            c.close()

        QMessageBox.information(self, "Done", f"Cleared billed flags for {cnt} entries.")
        # no UI table to refresh except sequences, but still fine

    def clear_billed_all(self):
        if not confirm(self, "Confirm",
                       "This will clear billed flags (exported_invoice_no/exported_at)\n"
                       "for ALL entries in the database.\n\nProceed?"):
            return

        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute("BEGIN;")
            cur.execute(
                "UPDATE entries SET exported_invoice_no='', exported_at='' "
                "WHERE (exported_invoice_no <> '' OR exported_at <> '');"
            )
            cnt = cur.rowcount
            c.commit()
        except Exception:
            c.rollback()
            raise
        finally:
            c.close()

        QMessageBox.information(self, "Done", f"Cleared billed flags for {cnt} entries.")

    def vacuum_db(self):
        if not confirm(self, "Confirm", "VACUUM rewrites the whole DB file.\nDo this only when nothing else uses the DB.\n\nProceed?"):
            return
        c = self.conn()
        try:
            cur = c.cursor()
            cur.execute("VACUUM;")
        finally:
            c.close()
        QMessageBox.information(self, "Done", "VACUUM completed.")


def main():
    app = QApplication(sys.argv)
    w = MaintenanceWindow()
    w.resize(900, 650)
    w.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
