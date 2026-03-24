import sys
import sqlite3
from datetime import datetime

from PySide6.QtCore import Qt, QDate
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
    QLabel, QLineEdit, QTextEdit, QPushButton, QComboBox, QTableWidget,
    QTableWidgetItem, QMessageBox, QDoubleSpinBox, QDateEdit, QFileDialog,
    QGroupBox, QFormLayout, QHeaderView, QDialog, QDialogButtonBox, QSpinBox
)


# Optional: charts
try:
    import pyqtgraph as pg
except Exception:
    pg = None

from reportlab.lib.pagesizes import A4
from reportlab.pdfgen import canvas
from reportlab.lib.units import mm

DB_FILE = "times.db"

# Standard VAT rate for services (Germany)
DEFAULT_VAT_RATE = 19.0


def db_connect():
    conn = sqlite3.connect(DB_FILE)
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def table_exists(conn, table: str) -> bool:
    cur = conn.cursor()
    cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name=?;", (table,))
    return cur.fetchone() is not None


def col_exists(conn, table: str, col: str) -> bool:
    cur = conn.cursor()
    cur.execute(f"PRAGMA table_info({table});")
    return any(row[1] == col for row in cur.fetchall())


def db_init_and_migrate():
    conn = db_connect()
    cur = conn.cursor()

    # customers
    cur.execute("""
        CREATE TABLE IF NOT EXISTS customers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        );
    """)
    # add customer address fields (migration-safe)
    if not col_exists(conn, "customers", "address"):
        cur.execute("ALTER TABLE customers ADD COLUMN address TEXT NOT NULL DEFAULT '';")
    if not col_exists(conn, "customers", "vat_id"):
        cur.execute("ALTER TABLE customers ADD COLUMN vat_id TEXT NOT NULL DEFAULT '';")

    # projects
    cur.execute("""
        CREATE TABLE IF NOT EXISTS projects (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            name TEXT NOT NULL,
            hourly_rate REAL NOT NULL DEFAULT 0.0,
            vat_rate REAL NOT NULL DEFAULT 0.0, -- percent e.g. 25.0
            UNIQUE(customer_id, name),
            FOREIGN KEY(customer_id) REFERENCES customers(id) ON DELETE CASCADE
        );
    """)

    # entries (new schema with project_id)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            customer_id INTEGER NOT NULL,
            project_id INTEGER NOT NULL,
            entry_date TEXT NOT NULL,         -- ISO YYYY-MM-DD
            hours REAL NOT NULL,
            description TEXT NOT NULL,
            created_at TEXT NOT NULL,
            exported_invoice_no TEXT NOT NULL DEFAULT '',
            exported_at TEXT NOT NULL DEFAULT '',
            FOREIGN KEY(customer_id) REFERENCES customers(id) ON DELETE CASCADE,
            FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE RESTRICT
        );
    """)

    # If legacy entries table (without project_id) exists, migrate best-effort
    if table_exists(conn, "entries") and not col_exists(conn, "entries", "project_id"):
        cur.execute("ALTER TABLE entries RENAME TO entries_legacy;")

        cur.execute("""
            CREATE TABLE entries (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_id INTEGER NOT NULL,
                project_id INTEGER NOT NULL,
                entry_date TEXT NOT NULL,
                hours REAL NOT NULL,
                description TEXT NOT NULL,
                created_at TEXT NOT NULL,
                exported_invoice_no TEXT NOT NULL DEFAULT '',
                exported_at TEXT NOT NULL DEFAULT '',
                FOREIGN KEY(customer_id) REFERENCES customers(id) ON DELETE CASCADE,
                FOREIGN KEY(project_id) REFERENCES projects(id) ON DELETE RESTRICT
            );
        """)

        cur.execute("SELECT DISTINCT customer_id FROM entries_legacy;")
        customer_ids = [r[0] for r in cur.fetchall()]
        for cid in customer_ids:
            cur.execute("""
                INSERT OR IGNORE INTO projects(customer_id, name, hourly_rate, vat_rate)
                VALUES(?, 'Allgemein', 0.0, 0.0);
            """, (cid,))
            cur.execute("SELECT id FROM projects WHERE customer_id=? AND name='Allgemein';", (cid,))
            pid = cur.fetchone()[0]
            cur.execute("""
                INSERT INTO entries(customer_id, project_id, entry_date, hours, description, created_at)
                SELECT customer_id, ?, entry_date, hours, description, created_at
                FROM entries_legacy WHERE customer_id=?;
            """, (pid, cid))

        cur.execute("DROP TABLE entries_legacy;")

    # add invoice export tracking fields (migration-safe)
    if not col_exists(conn, "entries", "exported_invoice_no"):
        cur.execute("ALTER TABLE entries ADD COLUMN exported_invoice_no TEXT NOT NULL DEFAULT ''; ")
    if not col_exists(conn, "entries", "exported_at"):
        cur.execute("ALTER TABLE entries ADD COLUMN exported_at TEXT NOT NULL DEFAULT ''; ")

    # Settings (your company data, payment terms)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );
    """)

    # invoice sequences (YYYY -> last_number)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS invoice_sequences (
            year INTEGER PRIMARY KEY,
            last_number INTEGER NOT NULL
        );
    """)

    # ensure defaults (only if missing)
    def set_default(k, v):
        cur.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?);", (k, v))

    set_default("company_name", "Meine Firma")
    set_default("company_address", "Strasse 1\n12345 Stadt\nLand")
    set_default("company_vat_id", "DE123456789")
    set_default("company_iban", "DE00 0000 0000 0000 0000 00")
    set_default("company_bic", "ABCDEFGH")
    set_default("payment_terms_days", "14")
    set_default("payment_note", "Bitte überweisen Sie den Rechnungsbetrag unter Angabe der Rechnungsnummer.")

    conn.commit()
    conn.close()


def money_eur(x: float) -> str:
    return f"{x:.2f} €"


def get_setting(conn, key: str) -> str:
    cur = conn.cursor()
    cur.execute("SELECT value FROM settings WHERE key=?;", (key,))
    r = cur.fetchone()
    return r[0] if r else ""


def set_setting(conn, key: str, value: str):
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO settings(key, value) VALUES(?, ?)
        ON CONFLICT(key) DO UPDATE SET value=excluded.value;
    """, (key, value))
    conn.commit()


def next_invoice_number(conn, inv_date_yyyy_mm_dd: str) -> str:
    year = int(inv_date_yyyy_mm_dd[:4])
    cur = conn.cursor()
    cur.execute("SELECT last_number FROM invoice_sequences WHERE year=?;", (year,))
    r = cur.fetchone()
    last = int(r[0]) if r else 0
    new_no = last + 1
    if r:
        cur.execute("UPDATE invoice_sequences SET last_number=? WHERE year=?;", (new_no, year))
    else:
        cur.execute("INSERT INTO invoice_sequences(year, last_number) VALUES(?, ?);", (year, new_no))
    conn.commit()
    return f"{year}-{new_no:04d}"


class CompanySettingsDialog(QDialog):
    def __init__(self, parent, conn):
        super().__init__(parent)
        self.setWindowTitle("Firmendaten / Rechnungseinstellungen")
        self.conn = conn

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.company_name = QLineEdit(get_setting(conn, "company_name"))
        form.addRow("Firmenname", self.company_name)

        self.company_address = QTextEdit(get_setting(conn, "company_address"))
        self.company_address.setFixedHeight(90)
        form.addRow("Adresse (mehrzeilig)", self.company_address)

        self.company_vat_id = QLineEdit(get_setting(conn, "company_vat_id"))
        form.addRow("USt-IdNr.", self.company_vat_id)

        self.company_iban = QLineEdit(get_setting(conn, "company_iban"))
        form.addRow("IBAN", self.company_iban)

        self.company_bic = QLineEdit(get_setting(conn, "company_bic"))
        form.addRow("BIC", self.company_bic)

        self.payment_terms = QSpinBox()
        self.payment_terms.setRange(0, 365)
        try:
            self.payment_terms.setValue(int(get_setting(conn, "payment_terms_days")))
        except Exception:
            self.payment_terms.setValue(14)
        form.addRow("Zahlungsziel (Tage)", self.payment_terms)

        self.payment_note = QTextEdit(get_setting(conn, "payment_note"))
        self.payment_note.setFixedHeight(70)
        form.addRow("Zahlungshinweis", self.payment_note)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        set_setting(self.conn, "company_name", self.company_name.text().strip())
        set_setting(self.conn, "company_address", self.company_address.toPlainText().strip())
        set_setting(self.conn, "company_vat_id", self.company_vat_id.text().strip())
        set_setting(self.conn, "company_iban", self.company_iban.text().strip())
        set_setting(self.conn, "company_bic", self.company_bic.text().strip())
        set_setting(self.conn, "payment_terms_days", str(int(self.payment_terms.value())))
        set_setting(self.conn, "payment_note", self.payment_note.toPlainText().strip())
        self.accept()


class CustomerEditDialog(QDialog):
    def __init__(self, parent, conn, customer_id: int):
        super().__init__(parent)
        self.setWindowTitle("Kundendaten")
        self.conn = conn
        self.customer_id = customer_id

        cur = conn.cursor()
        cur.execute("SELECT name, address, vat_id FROM customers WHERE id=?;", (customer_id,))
        r = cur.fetchone() or ("", "", "")

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.name = QLineEdit(r[0])
        form.addRow("Name", self.name)

        self.address = QTextEdit(r[1] or "")
        self.address.setFixedHeight(90)
        form.addRow("Adresse (mehrzeilig)", self.address)

        self.vat_id = QLineEdit(r[2] or "")
        form.addRow("USt-IdNr. (optional)", self.vat_id)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        name = self.name.text().strip()
        if not name:
            QMessageBox.warning(self, "Fehlt", "Bitte Kundennamen eingeben.")
            return
        cur = self.conn.cursor()
        try:
            cur.execute("""
                UPDATE customers
                SET name=?, address=?, vat_id=?
                WHERE id=?;
            """, (
                name,
                self.address.toPlainText().strip(),
                self.vat_id.text().strip(),
                self.customer_id
            ))
            self.conn.commit()
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, "Schon vorhanden", "Ein Kunde mit diesem Namen existiert bereits.")
            return
        self.accept()


class ProjectEditDialog(QDialog):
    """Create or edit a project (name, hourly rate, VAT rate) for a given customer."""

    def __init__(self, parent, conn, *, customer_id: int, project_id: int | None = None):
        super().__init__(parent)
        self.conn = conn
        self.customer_id = customer_id
        self.project_id = project_id

        self.setWindowTitle("Projekt" if project_id is None else "Projekt bearbeiten")

        # load existing
        name0, rate0, vat0 = "", 0.0, DEFAULT_VAT_RATE
        if project_id is not None:
            cur = conn.cursor()
            cur.execute("SELECT name, hourly_rate, vat_rate FROM projects WHERE id=? AND customer_id=?;",
                        (project_id, customer_id))
            r = cur.fetchone()
            if r:
                name0, rate0, vat0 = (r[0] or ""), float(r[1] or 0.0), float(r[2] or 0.0)

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.name = QLineEdit(name0)
        form.addRow("Projektname", self.name)

        self.hourly_rate = QDoubleSpinBox()
        self.hourly_rate.setRange(0.0, 10000.0)
        self.hourly_rate.setDecimals(2)
        self.hourly_rate.setSingleStep(5.0)
        self.hourly_rate.setSuffix(" €/h")
        self.hourly_rate.setValue(rate0)
        form.addRow("Stundensatz", self.hourly_rate)

        self.vat_rate = QDoubleSpinBox()
        self.vat_rate.setRange(0.0, 100.0)
        self.vat_rate.setDecimals(2)
        self.vat_rate.setSingleStep(1.0)
        self.vat_rate.setSuffix(" % MwSt")
        self.vat_rate.setValue(vat0)
        form.addRow("MwSt-Satz", self.vat_rate)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        pname = self.name.text().strip()
        if not pname:
            QMessageBox.warning(self, "Fehlt", "Bitte einen Projektnamen eingeben.")
            return

        rate = float(self.hourly_rate.value())
        vat = float(self.vat_rate.value())

        cur = self.conn.cursor()
        try:
            if self.project_id is None:
                cur.execute("""
                    INSERT INTO projects(customer_id, name, hourly_rate, vat_rate)
                    VALUES(?, ?, ?, ?);
                """, (self.customer_id, pname, rate, vat))
                self.project_id = int(cur.lastrowid)
            else:
                cur.execute("""
                    UPDATE projects
                    SET name=?, hourly_rate=?, vat_rate=?
                    WHERE id=? AND customer_id=?;
                """, (pname, rate, vat, self.project_id, self.customer_id))
            self.conn.commit()
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, "Schon vorhanden", "Dieses Projekt gibt es bei diesem Kunden bereits.")
            return

        self.accept()


class EditEntryDialog(QDialog):
    def __init__(self, parent, conn, customer_id: int, project_items, entry):
        super().__init__(parent)
        self.setWindowTitle(f"Eintrag bearbeiten (ID {entry['id']})")
        self.conn = conn
        self.entry_id = entry["id"]

        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)

        self.project_combo = QComboBox()
        for pid, pname in project_items:
            self.project_combo.addItem(pname, pid)
        for i in range(self.project_combo.count()):
            if self.project_combo.itemData(i) == entry["project_id"]:
                self.project_combo.setCurrentIndex(i)
                break
        form.addRow("Projekt", self.project_combo)

        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        d = QDate.fromString(entry["entry_date"], "yyyy-MM-dd")
        self.date_edit.setDate(d if d.isValid() else QDate.currentDate())
        form.addRow("Datum", self.date_edit)

        self.hours_spin = QDoubleSpinBox()
        self.hours_spin.setRange(0.0, 24.0)
        self.hours_spin.setDecimals(2)
        self.hours_spin.setSingleStep(0.25)
        self.hours_spin.setValue(float(entry["hours"]))
        form.addRow("Stunden", self.hours_spin)

        self.desc_edit = QTextEdit(entry["description"])
        self.desc_edit.setFixedHeight(120)
        form.addRow("Beschreibung", self.desc_edit)

        buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        buttons.accepted.connect(self.save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def save(self):
        project_id = self.project_combo.currentData()
        entry_date = self.date_edit.date().toString("yyyy-MM-dd")
        hours = float(self.hours_spin.value())
        desc = self.desc_edit.toPlainText().strip()

        if hours <= 0:
            QMessageBox.warning(self, "Fehlt", "Stunden müssen > 0 sein.")
            return
        if not desc:
            QMessageBox.warning(self, "Fehlt", "Bitte eine Beschreibung eingeben.")
            return

        cur = self.conn.cursor()
        cur.execute("""
            UPDATE entries
            SET project_id=?, entry_date=?, hours=?, description=?
            WHERE id=?;
        """, (project_id, entry_date, hours, desc, self.entry_id))
        self.conn.commit()
        self.accept()



class HoursPerDayDialog(QDialog):
    """Simple per-day hours chart using pyqtgraph."""

    def __init__(self, parent, conn, customer_id: int, project_id: int | None = None):
        super().__init__(parent)
        self.conn = conn
        self.customer_id = customer_id
        self.project_id = project_id

        self.setWindowTitle("Stunden pro Tag")
        self.resize(900, 520)

        layout = QVBoxLayout(self)

        if pg is None:
            layout.addWidget(QLabel("pyqtgraph ist nicht installiert.\n\n"
                                    "Installiere es z.B. mit: pip install pyqtgraph"))
            bb = QDialogButtonBox(QDialogButtonBox.Close)
            bb.rejected.connect(self.reject)
            layout.addWidget(bb)
            return

        # Controls
        controls = QHBoxLayout()
        layout.addLayout(controls)

        controls.addWidget(QLabel("Von:"))
        self.from_date = QDateEdit()
        self.from_date.setCalendarPopup(True)
        self.from_date.setDate(QDate.currentDate().addDays(-30))
        controls.addWidget(self.from_date)

        controls.addWidget(QLabel("Bis:"))
        self.to_date = QDateEdit()
        self.to_date.setCalendarPopup(True)
        self.to_date.setDate(QDate.currentDate())
        controls.addWidget(self.to_date)

        btn_refresh = QPushButton("Aktualisieren")
        btn_refresh.clicked.connect(self.refresh_plot)
        controls.addWidget(btn_refresh)
        controls.addStretch(1)

        # Plot
        axis = pg.graphicsItems.DateAxisItem.DateAxisItem(orientation='bottom')
        self.plot = pg.PlotWidget(axisItems={'bottom': axis})
        self.plot.showGrid(x=True, y=True)
        self.plot.setLabel('left', 'Stunden')
        self.plot.setLabel('bottom', 'Datum')
        layout.addWidget(self.plot, 1)

        bb = QDialogButtonBox(QDialogButtonBox.Close)
        bb.rejected.connect(self.reject)
        layout.addWidget(bb)

        self.from_date.dateChanged.connect(self.refresh_plot)
        self.to_date.dateChanged.connect(self.refresh_plot)

        self.refresh_plot()

    def refresh_plot(self):
        if pg is None:
            return

        d1 = self.from_date.date().toString("yyyy-MM-dd")
        d2 = self.to_date.date().toString("yyyy-MM-dd")

        cur = self.conn.cursor()
        if self.project_id is None:
            cur.execute(
                """
                SELECT entry_date, COALESCE(SUM(hours), 0.0) AS h
                FROM entries
                WHERE customer_id=?
                  AND entry_date >= ?
                  AND entry_date <= ?
                GROUP BY entry_date
                ORDER BY entry_date;
                """,
                (self.customer_id, d1, d2),
            )
        else:
            cur.execute(
                """
                SELECT entry_date, COALESCE(SUM(hours), 0.0) AS h
                FROM entries
                WHERE customer_id=?
                  AND project_id=?
                  AND entry_date >= ?
                  AND entry_date <= ?
                GROUP BY entry_date
                ORDER BY entry_date;
                """,
                (self.customer_id, self.project_id, d1, d2),
            )

        rows = cur.fetchall()

        # Clear & redraw
        self.plot.clear()

        if not rows:
            self.plot.setTitle("Keine Daten im Zeitraum")
            return

        # Bar chart (x in seconds since epoch)
        xs = []
        hs = []
        for day, hours in rows:
            dt = datetime.strptime(day, "%Y-%m-%d")
            xs.append(int(dt.timestamp()))
            hs.append(float(hours))

        self.plot.setTitle("Stunden pro Tag")
        width = int(0.8 * 24 * 3600)  # 0.8 day
        bg = pg.BarGraphItem(x=xs, height=hs, width=width)
        self.plot.addItem(bg)
        self.plot.setXRange(min(xs) - 24*3600, max(xs) + 24*3600, padding=0)
        self.plot.setYRange(0, max(hs) * 1.2 if max(hs) > 0 else 1, padding=0.05)


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("Stundenerfassung + Rechnung (Pro)")
        self.resize(1150, 760)

        self.conn = db_connect()

        root = QWidget()
        self.setCentralWidget(root)
        main = QVBoxLayout(root)

        # Top bar: company settings
        top = QHBoxLayout()
        main.addLayout(top)
        btn_company = QPushButton("Firmendaten…")
        btn_company.clicked.connect(self.open_company_settings)
        top.addWidget(btn_company)
        top.addStretch(1)

        # Customer bar
        cust = QHBoxLayout()
        main.addLayout(cust)

        cust.addWidget(QLabel("Kunde:"))
        self.customer_combo = QComboBox()
        self.customer_combo.currentIndexChanged.connect(self.on_customer_changed)
        cust.addWidget(self.customer_combo, 2)

        self.new_customer_name = QLineEdit()
        self.new_customer_name.setPlaceholderText("Neuen Kunden anlegen …")
        cust.addWidget(self.new_customer_name, 2)

        btn_add_customer = QPushButton("Kunde anlegen")
        btn_add_customer.clicked.connect(self.add_customer)
        cust.addWidget(btn_add_customer)

        btn_edit_customer = QPushButton("Kundendaten…")
        btn_edit_customer.clicked.connect(self.edit_customer)
        cust.addWidget(btn_edit_customer)

        btn_delete_customer = QPushButton("Kunde löschen")
        btn_delete_customer.clicked.connect(self.delete_customer)
        cust.addWidget(btn_delete_customer)

        # Project bar
        proj = QHBoxLayout()
        main.addLayout(proj)

        proj.addWidget(QLabel("Projekt:"))
        self.project_combo = QComboBox()
        self.project_combo.currentIndexChanged.connect(self.refresh_entries)
        self.project_combo.currentIndexChanged.connect(self.on_project_changed)
        proj.addWidget(self.project_combo, 2)

        btn_new_project = QPushButton("Neues Projekt…")
        btn_new_project.clicked.connect(self.new_project_dialog)
        proj.addWidget(btn_new_project)

        btn_edit_project = QPushButton("Projekt bearbeiten…")
        btn_edit_project.clicked.connect(self.edit_project_dialog)
        proj.addWidget(btn_edit_project)

        btn_delete_project = QPushButton("Projekt löschen")
        btn_delete_project.clicked.connect(self.delete_project)
        proj.addWidget(btn_delete_project)

        # Customer statistics (unbilled)
        stats = QHBoxLayout()
        main.addLayout(stats)
        stats.addWidget(QLabel("Offen (nicht abgerechnet):"))

        self.lbl_unbilled_hours = QLabel("0.00 h")
        self.lbl_unbilled_hours.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        self.lbl_unbilled_amount_net = QLabel("0.00 €")
        self.lbl_unbilled_amount_net.setAlignment(Qt.AlignRight | Qt.AlignVCenter)

        stats.addWidget(QLabel("Stunden:"))
        stats.addWidget(self.lbl_unbilled_hours)
        stats.addSpacing(12)
        stats.addWidget(QLabel("Betrag (netto):"))
        stats.addWidget(self.lbl_unbilled_amount_net)
        stats.addStretch(1)


        # Entry form
        form_box = QGroupBox("Neuer Eintrag")
        main.addWidget(form_box)
        form = QFormLayout(form_box)

        self.date_edit = QDateEdit()
        self.date_edit.setCalendarPopup(True)
        self.date_edit.setDate(QDate.currentDate())
        form.addRow("Datum", self.date_edit)

        self.hours_spin = QDoubleSpinBox()
        self.hours_spin.setRange(0.0, 24.0)
        self.hours_spin.setDecimals(2)
        self.hours_spin.setSingleStep(0.25)
        form.addRow("Stunden", self.hours_spin)

        self.desc_edit = QTextEdit()
        self.desc_edit.setPlaceholderText("Beschreibung …")
        self.desc_edit.setFixedHeight(90)
        form.addRow("Beschreibung", self.desc_edit)

        btn_row = QHBoxLayout()
        btn_add_entry = QPushButton("Eintrag speichern")
        btn_add_entry.clicked.connect(self.add_entry)
        btn_row.addWidget(btn_add_entry)

        btn_delete_entry = QPushButton("Ausgewählten Eintrag löschen")
        btn_delete_entry.clicked.connect(self.delete_selected_entry)
        btn_row.addWidget(btn_delete_entry)

        form.addRow(btn_row)

        # Table
        self.table = QTableWidget(0, 7)
        self.table.setHorizontalHeaderLabels([
            "ID", "Datum", "Projekt", "Stunden", "Netto", "Abgerechnet", "Beschreibung"
        ])
        self.table.setSelectionBehavior(QTableWidget.SelectRows)
        self.table.setSelectionMode(QTableWidget.SingleSelection)
        self.table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.table.cellDoubleClicked.connect(self.edit_entry_dialog)

        hh = self.table.horizontalHeader()
        hh.setSectionResizeMode(0, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(3, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(4, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(5, QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(6, QHeaderView.Stretch)
        main.addWidget(self.table, 1)

        # Invoice export
        inv_box = QGroupBox("Rechnung")
        main.addWidget(inv_box)
        inv = QFormLayout(inv_box)

        row1 = QHBoxLayout()
        self.inv_number = QLineEdit()
        self.inv_number.setPlaceholderText("Automatisch, oder überschreiben (z.B. 2026-0007)")
        row1.addWidget(QLabel("Rechnungsnr."))
        row1.addWidget(self.inv_number, 1)

        self.inv_date = QDateEdit()
        self.inv_date.setCalendarPopup(True)
        self.inv_date.setDate(QDate.currentDate())
        self.inv_date.dateChanged.connect(self.suggest_invoice_number)
        row1.addWidget(QLabel("Rechnungsdatum"))
        row1.addWidget(self.inv_date)
        inv.addRow(row1)

        row2 = QHBoxLayout()
        row2.addWidget(QLabel("Von:"))
        self.from_date = QDateEdit()
        self.from_date.setCalendarPopup(True)
        self.from_date.setDate(QDate.currentDate().addMonths(-1))
        row2.addWidget(self.from_date)

        row2.addWidget(QLabel("Bis:"))
        self.to_date = QDateEdit()
        self.to_date.setCalendarPopup(True)
        self.to_date.setDate(QDate.currentDate())
        row2.addWidget(self.to_date)

        btn_new_no = QPushButton("Nummer neu vorschlagen")
        btn_new_no.clicked.connect(self.suggest_invoice_number)
        row2.addWidget(btn_new_no)

        btn_export = QPushButton("Rechnungs-PDF exportieren")
        btn_export.clicked.connect(self.export_invoice_pdf)
        row2.addWidget(btn_export)

        btn_reset_invoice = QPushButton("Rechnung zurücksetzen")
        btn_reset_invoice.clicked.connect(self.reset_invoice_status)
        row2.addWidget(btn_reset_invoice)

        btn_export_hours = QPushButton("Stunden-PDF exportieren")
        btn_export_hours.clicked.connect(self.export_hours_pdf)
        row2.addWidget(btn_export_hours)
        btn_export_hours = QPushButton("Stunden-PDF exportieren")
        btn_export_hours.clicked.connect(self.export_hours_pdf)
        row2.addWidget(btn_export_hours)

        btn_hours_chart = QPushButton("Stunden/Tag…")
        btn_hours_chart.clicked.connect(self.open_hours_per_day_dialog)
        row2.addWidget(btn_hours_chart)
        
        row2.addStretch(1)
        inv.addRow(row2)

        self.load_customers()
        self.suggest_invoice_number()

    # ---- UI actions
    def open_company_settings(self):
        dlg = CompanySettingsDialog(self, self.conn)
        dlg.exec()

    def open_hours_per_day_dialog(self):
        cid = self.current_customer_id()
        if cid is None:
            QMessageBox.information(self, "Kein Kunde", "Bitte zuerst einen Kunden auswählen.")
            return
        # show for current customer (all projects). If you want per-project, pass current_project_id().
        dlg = HoursPerDayDialog(self, self.conn, customer_id=cid, project_id=None)
        dlg.exec()


    def current_customer_id(self):
        idx = self.customer_combo.currentIndex()
        return None if idx < 0 else self.customer_combo.currentData()

    def current_project_id(self):
        idx = self.project_combo.currentIndex()
        return None if idx < 0 else self.project_combo.currentData()

    # ---- load
    def load_customers(self):
        self.customer_combo.blockSignals(True)
        self.customer_combo.clear()
        cur = self.conn.cursor()
        cur.execute("SELECT id, name FROM customers ORDER BY name;")
        for cid, name in cur.fetchall():
            self.customer_combo.addItem(name, cid)
        self.customer_combo.blockSignals(False)
        self.on_customer_changed()

    def on_customer_changed(self):
        cid = self.current_customer_id()
        self.load_projects_for_customer(cid)
        self.refresh_entries()

    def load_projects_for_customer(self, customer_id: int):
        self.project_combo.blockSignals(True)
        self.project_combo.clear()
        if customer_id is None:
            self.project_combo.blockSignals(False)
            return
        cur = self.conn.cursor()
        cur.execute("SELECT id, name FROM projects WHERE customer_id=? ORDER BY name;", (customer_id,))
        for pid, name in cur.fetchall():
            self.project_combo.addItem(name, pid)
        self.project_combo.blockSignals(False)
        self.on_project_changed()

    def on_project_changed(self):
        # Terms (hourly rate / VAT) are edited via ProjectEditDialog.
        return

    # ---- customers
    def add_customer(self):
        name = self.new_customer_name.text().strip()
        if not name:
            QMessageBox.warning(self, "Fehlt", "Bitte einen Kundennamen eingeben.")
            return
        try:
            cur = self.conn.cursor()
            cur.execute("INSERT INTO customers(name, address, vat_id) VALUES(?, '', '');", (name,))
            self.conn.commit()
        except sqlite3.IntegrityError:
            QMessageBox.warning(self, "Schon vorhanden", "Diesen Kunden gibt es bereits.")
            return
        self.new_customer_name.clear()
        self.load_customers()
        for i in range(self.customer_combo.count()):
            if self.customer_combo.itemText(i) == name:
                self.customer_combo.setCurrentIndex(i)
                break

    def edit_customer(self):
        cid = self.current_customer_id()
        if cid is None:
            return
        dlg = CustomerEditDialog(self, self.conn, cid)
        if dlg.exec() == QDialog.Accepted:
            self.load_customers()

    def delete_customer(self):
        cid = self.current_customer_id()
        if cid is None:
            return
        name = self.customer_combo.currentText()
        ok = QMessageBox.question(
            self, "Kunde löschen",
            f"Kunde '{name}' wirklich löschen?\nAlle Projekte & Einträge werden gelöscht.",
            QMessageBox.Yes | QMessageBox.No
        )
        if ok != QMessageBox.Yes:
            return
        cur = self.conn.cursor()
        cur.execute("DELETE FROM customers WHERE id=?;", (cid,))
        self.conn.commit()
        self.load_customers()

    # ---- projects
    def new_project_dialog(self):
        cid = self.current_customer_id()
        if cid is None:
            QMessageBox.warning(self, "Kein Kunde", "Bitte zuerst einen Kunden auswählen.")
            return
        dlg = ProjectEditDialog(self, self.conn, customer_id=cid, project_id=None)
        if dlg.exec() == QDialog.Accepted:
            self.load_projects_for_customer(cid)
            # select new project
            for i in range(self.project_combo.count()):
                if self.project_combo.itemData(i) == dlg.project_id:
                    self.project_combo.setCurrentIndex(i)
                    break
            self.refresh_entries()

    def edit_project_dialog(self):
        cid = self.current_customer_id()
        pid = self.current_project_id()
        if cid is None or pid is None:
            return
        dlg = ProjectEditDialog(self, self.conn, customer_id=cid, project_id=pid)
        if dlg.exec() == QDialog.Accepted:
            current_pid = dlg.project_id
            self.load_projects_for_customer(cid)
            for i in range(self.project_combo.count()):
                if self.project_combo.itemData(i) == current_pid:
                    self.project_combo.setCurrentIndex(i)
                    break
            self.refresh_entries()

    def delete_project(self):
        pid = self.current_project_id()
        cid = self.current_customer_id()
        if pid is None:
            return
        pname = self.project_combo.currentText()
        cur = self.conn.cursor()
        cur.execute("SELECT COUNT(*) FROM entries WHERE project_id=?;", (pid,))
        n = cur.fetchone()[0]
        if n > 0:
            QMessageBox.warning(self, "Nicht möglich",
                                f"Projekt '{pname}' hat noch {n} Einträge.\nBitte erst Einträge löschen/verschieben.")
            return
        ok = QMessageBox.question(self, "Projekt löschen", f"Projekt '{pname}' wirklich löschen?",
                                  QMessageBox.Yes | QMessageBox.No)
        if ok != QMessageBox.Yes:
            return
        cur.execute("DELETE FROM projects WHERE id=?;", (pid,))
        self.conn.commit()
        self.load_projects_for_customer(cid)
        self.refresh_entries()

    # ---- entries
    def add_entry(self):
        cid = self.current_customer_id()
        pid = self.current_project_id()
        if cid is None:
            QMessageBox.warning(self, "Kein Kunde", "Bitte zuerst einen Kunden auswählen.")
            return
        if pid is None:
            QMessageBox.warning(self, "Kein Projekt", "Bitte zuerst ein Projekt auswählen/erstellen.")
            return

        entry_date = self.date_edit.date().toString("yyyy-MM-dd")
        hours = float(self.hours_spin.value())
        desc = self.desc_edit.toPlainText().strip()
        if hours <= 0:
            QMessageBox.warning(self, "Fehlt", "Stunden müssen > 0 sein.")
            return
        if not desc:
            QMessageBox.warning(self, "Fehlt", "Bitte eine Beschreibung eingeben.")
            return

        cur = self.conn.cursor()
        cur.execute("""
            INSERT INTO entries(customer_id, project_id, entry_date, hours, description, created_at)
            VALUES(?, ?, ?, ?, ?, ?);
        """, (cid, pid, entry_date, hours, desc, datetime.now().isoformat(timespec="seconds")))
        self.conn.commit()
        self.hours_spin.setValue(0.0)
        self.desc_edit.clear()
        self.refresh_entries()

    def refresh_customer_stats(self):
        """Update UI stats for the currently selected customer: unbilled hours and NET amount."""
        cid = self.current_customer_id()
        if cid is None:
            self.lbl_unbilled_hours.setText("0.00 h")
            self.lbl_unbilled_amount_net.setText("0.00 €")
            return

        cur = self.conn.cursor()
        cur.execute(
            """
            SELECT
                COALESCE(SUM(e.hours), 0.0) AS hours_sum,
                COALESCE(SUM(e.hours * p.hourly_rate), 0.0) AS net_sum
            FROM entries e
            JOIN projects p ON p.id = e.project_id
            WHERE e.customer_id=?
              AND TRIM(COALESCE(e.exported_invoice_no, '')) = '';
            """,
            (cid,),
        )

        r = cur.fetchone() or (0.0, 0.0)
        hours_sum = float(r[0] or 0.0)
        net_sum = float(r[1] or 0.0)

        self.lbl_unbilled_hours.setText(f"{hours_sum:.2f} h")
        self.lbl_unbilled_amount_net.setText(money_eur(net_sum))

    def refresh_entries(self):
        cid = self.current_customer_id()
        if cid is None:
            self.table.setRowCount(0)
            self.refresh_customer_stats()
            return
        cur = self.conn.cursor()
        cur.execute("""
            SELECT e.id, e.entry_date, p.name, e.hours, e.description, p.hourly_rate, e.exported_invoice_no
            FROM entries e
            JOIN projects p ON p.id = e.project_id
            WHERE e.customer_id=?
            ORDER BY e.entry_date DESC, e.id DESC;
        """, (cid,))
        rows = cur.fetchall()
        self.table.resizeRowsToContents()
        self.refresh_customer_stats()

        self.table.setRowCount(len(rows))
        for r, (eid, d, pname, hours, desc, rate, exported_no) in enumerate(rows):
            net = float(hours) * float(rate)
            self.table.setItem(r, 0, QTableWidgetItem(str(eid)))
            self.table.setItem(r, 1, QTableWidgetItem(d))
            self.table.setItem(r, 2, QTableWidgetItem(pname))
            self.table.setItem(r, 3, QTableWidgetItem(f"{float(hours):.2f}"))
            self.table.setItem(r, 4, QTableWidgetItem(money_eur(net)))
            billed = "Ja" if (exported_no or "").strip() else "Nein"
            if (exported_no or "").strip():
                billed = f"Ja ({exported_no})"
            self.table.setItem(r, 5, QTableWidgetItem(billed))
            self.table.setItem(r, 6, QTableWidgetItem(desc))
        self.table.resizeRowsToContents()

    def selected_entry_id(self):
        sel = self.table.selectionModel().selectedRows()
        if not sel:
            return None
        row = sel[0].row()
        return int(self.table.item(row, 0).text())

    def selected_entry_invoice_no(self):
        eid = self.selected_entry_id()
        if eid is None:
            return ""
        cur = self.conn.cursor()
        cur.execute("SELECT exported_invoice_no FROM entries WHERE id=?;", (eid,))
        r = cur.fetchone()
        return (r[0] or "").strip() if r else ""

    def delete_selected_entry(self):
        eid = self.selected_entry_id()
        if eid is None:
            QMessageBox.information(self, "Nichts gewählt", "Bitte erst eine Zeile auswählen.")
            return
        ok = QMessageBox.question(self, "Eintrag löschen", f"Eintrag ID {eid} wirklich löschen?",
                                  QMessageBox.Yes | QMessageBox.No)
        if ok != QMessageBox.Yes:
            return
        cur = self.conn.cursor()
        cur.execute("DELETE FROM entries WHERE id=?;", (eid,))
        self.conn.commit()
        self.refresh_entries()

    def edit_entry_dialog(self, row: int, col: int):
        item = self.table.item(row, 0)
        if not item:
            return
        eid = int(item.text())
        cid = self.current_customer_id()
        if cid is None:
            return
        cur = self.conn.cursor()
        cur.execute("SELECT id, project_id, entry_date, hours, description FROM entries WHERE id=?;", (eid,))
        r = cur.fetchone()
        if not r:
            return
        entry = {"id": r[0], "project_id": r[1], "entry_date": r[2], "hours": r[3], "description": r[4]}
        cur.execute("SELECT id, name FROM projects WHERE customer_id=? ORDER BY name;", (cid,))
        project_items = cur.fetchall()
        dlg = EditEntryDialog(self, self.conn, cid, project_items, entry)
        if dlg.exec() == QDialog.Accepted:
            self.refresh_entries()

    def reset_invoice_status(self):
        cid = self.current_customer_id()
        if cid is None:
            QMessageBox.information(self, "Kein Kunde", "Bitte zuerst einen Kunden auswählen.")
            return

        invoice_no = self.selected_entry_invoice_no()
        if not invoice_no:
            raw_no = self.inv_number.text().strip()
            if raw_no and raw_no not in ("AUTO", "auto") and not raw_no.endswith("-AUTO"):
                invoice_no = raw_no

        if not invoice_no:
            QMessageBox.information(
                self,
                "Keine Rechnung gewählt",
                "Bitte einen bereits abgerechneten Eintrag auswählen oder eine Rechnungsnummer eintragen."
            )
            return

        cur = self.conn.cursor()
        cur.execute(
            """
            SELECT COUNT(*), COALESCE(SUM(hours), 0.0)
            FROM entries
            WHERE customer_id=? AND exported_invoice_no=?;
            """,
            (cid, invoice_no),
        )
        count, hours_sum = cur.fetchone() or (0, 0.0)

        if int(count or 0) == 0:
            QMessageBox.information(
                self,
                "Nichts gefunden",
                f"Für die Rechnungsnummer '{invoice_no}' wurden bei diesem Kunden keine Einträge gefunden."
            )
            return

        ok = QMessageBox.question(
            self,
            "Rechnung zurücksetzen",
            f"Rechnung '{invoice_no}' wirklich zurücksetzen?\n"
            f"{int(count)} Einträge ({float(hours_sum):.2f} h) werden wieder als nicht abgerechnet markiert.",
            QMessageBox.Yes | QMessageBox.No,
        )
        if ok != QMessageBox.Yes:
            return

        cur.execute(
            """
            UPDATE entries
            SET exported_invoice_no='', exported_at=''
            WHERE customer_id=? AND exported_invoice_no=?;
            """,
            (cid, invoice_no),
        )
        self.conn.commit()

        if self.inv_number.text().strip() == invoice_no:
            self.inv_number.clear()
            self.suggest_invoice_number()

        self.refresh_entries()
        QMessageBox.information(
            self,
            "Zurückgesetzt",
            f"Die Rechnung '{invoice_no}' wurde zurückgesetzt. Du kannst die Einträge jetzt erneut abrechnen."
        )

    # ---- invoice number
    def suggest_invoice_number(self):
        # only suggest if field is empty (so you can override manually)
        if self.inv_number.text().strip():
            return
        inv_date = self.inv_date.date().toString("yyyy-MM-dd")
        year = inv_date[:4]
        # preview next (without increment) is complicated; simplest: generate on export.
        # For user feedback we show "YYYY-????".
        self.inv_number.setText(f"{year}-AUTO")

    def _write_pdf(self, path, customer_name, project_name, d_from, d_to, rows):
        c = canvas.Canvas(path, pagesize=A4)
        w, h = A4

        margin = 18 * mm
        x = margin
        y = h - margin

        c.setTitle("Stundennachweis")
        c.setFont("Helvetica-Bold", 16)
        c.drawString(x, y, "Stundennachweis")
        y -= 10 * mm

        c.setFont("Helvetica", 11)
        c.drawString(x, y, f"Kunde: {customer_name}")
        y -= 6 * mm
        c.drawString(x, y, f"Projekt: {project_name}")
        y -= 10 * mm        
        c.drawString(x, y, f"Zeitraum: {d_from} bis {d_to}")
        y -= 14 * mm

        # Table header
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x, y, "Datum")
        c.drawString(x + 35 * mm, y, "Stunden")
        c.drawString(x + 60 * mm, y, "Beschreibung")
        y -= 5 * mm
        c.line(x, y, w - margin, y)
        y -= 6 * mm

        c.setFont("Helvetica", 10)

        total = 0.0
        for d, hours, desc in rows:
            total += float(hours)

            # page break
            if y < margin + 25 * mm:
                c.showPage()
                y = h - margin
                c.setFont("Helvetica-Bold", 11)
                c.drawString(x, y, "Datum")
                c.drawString(x + 35 * mm, y, "Stunden")
                c.drawString(x + 60 * mm, y, "Beschreibung")
                y -= 5 * mm
                c.line(x, y, w - margin, y)
                y -= 6 * mm
                c.setFont("Helvetica", 10)

            c.drawString(x, y, d)
            c.drawRightString(x + 55 * mm, y, f"{float(hours):.2f}")

            # simple wrapping for description
            max_width = (w - margin) - (x + 60 * mm)
            lines = self._wrap_text(c, desc, max_width)
            c.drawString(x + 60 * mm, y, lines[0] if lines else "")
            y -= 5 * mm
            for extra in lines[1:]:
                if y < margin + 15 * mm:
                    c.showPage()
                    y = h - margin
                    c.setFont("Helvetica", 10)
                c.drawString(x + 60 * mm, y, extra)
                y -= 5 * mm

            y -= 2 * mm

        y -= 2 * mm
        c.line(x, y, w - margin, y)
        y -= 8 * mm
        c.setFont("Helvetica-Bold", 12)
        c.drawString(x, y, "Summe")
        c.drawRightString(x + 55 * mm, y, f"{total:.2f} h")

        c.showPage()
        c.save()


    def export_hours_pdf(self):
        cid = self.current_customer_id()
        if cid is None:
            QMessageBox.warning(self, "Kein Kunde", "Bitte einen Kunden auswählen.")
            return

        # Optional: export only for selected project
        pid = self.current_project_id()  # if you have it in your UI
        if pid is None:
            QMessageBox.warning(self, "Kein Projekt", "Bitte ein Projekt auswählen.")
            return

        customer_name = self.customer_combo.currentText()
        project_name = self.project_combo.currentText()

        d_from = self.from_date.date().toString("yyyy-MM-dd")
        d_to = self.to_date.date().toString("yyyy-MM-dd")

        if d_from > d_to:
            QMessageBox.warning(self, "Zeitraum", "‘Von’ muss vor ‘Bis’ liegen.")
            return

        cur = self.conn.cursor()
        cur.execute("""
            SELECT entry_date, hours, description
            FROM entries
            WHERE customer_id=? AND project_id=? AND entry_date BETWEEN ? AND ?
            ORDER BY entry_date ASC, id ASC;
        """, (cid, pid, d_from, d_to))
        rows = cur.fetchall()

        if not rows:
            QMessageBox.information(self, "Keine Daten", "Für diesen Zeitraum gibt es keine Einträge.")
            return

        default_name = f"Stunden_{customer_name}_{project_name}_{d_from}_bis_{d_to}.pdf".replace(" ", "_")
        path, _ = QFileDialog.getSaveFileName(self, "PDF speichern", default_name, "PDF (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"

        # IMPORTANT: you need a matching writer function
        self._write_pdf(path, customer_name, project_name, d_from, d_to, rows)
        QMessageBox.information(self, "Fertig", f"PDF gespeichert:\n{path}")


    # ---- invoice PDF
    def export_invoice_pdf(self):
        cid = self.current_customer_id()
        pid = self.current_project_id()
        if cid is None or pid is None:
            QMessageBox.warning(self, "Fehlt", "Bitte Kunde und Projekt auswählen.")
            return

        inv_date = self.inv_date.date().toString("yyyy-MM-dd")
        d_from = self.from_date.date().toString("yyyy-MM-dd")
        d_to = self.to_date.date().toString("yyyy-MM-dd")
        if d_from > d_to:
            QMessageBox.warning(self, "Zeitraum", "‘Von’ muss vor ‘Bis’ liegen.")
            return

        # load customer
        cur = self.conn.cursor()
        cur.execute("SELECT name, address, vat_id FROM customers WHERE id=?;", (cid,))
        customer = cur.fetchone()
        if not customer:
            QMessageBox.warning(self, "Fehler", "Kunde nicht gefunden.")
            return
        customer_name, customer_address, customer_vat = customer

        project_name = self.project_combo.currentText()
        cur.execute("SELECT hourly_rate, vat_rate FROM projects WHERE id=?;", (pid,))
        pr = cur.fetchone()
        if not pr:
            QMessageBox.warning(self, "Fehler", "Projekt nicht gefunden.")
            return
        hourly_rate = float(pr[0])
        vat_rate = float(pr[1])

        # entries in period (for that project)
        cur.execute("""
            SELECT entry_date, hours, description
            FROM entries
            WHERE customer_id=? AND project_id=? AND entry_date BETWEEN ? AND ?
            ORDER BY entry_date ASC, id ASC;
        """, (cid, pid, d_from, d_to))
        entries = cur.fetchall()
        if not entries:
            QMessageBox.information(self, "Keine Daten", "Für diesen Zeitraum gibt es keine Einträge.")
            return

        # invoice number
        raw_no = self.inv_number.text().strip()
        if raw_no in ("", "AUTO", "auto") or raw_no.endswith("-AUTO") or raw_no == "AUTO":
            invoice_no = next_invoice_number(self.conn, inv_date)
        else:
            invoice_no = raw_no

        default_name = f"Rechnung_{invoice_no}_{customer_name}_{project_name}.pdf".replace(" ", "_")
        path, _ = QFileDialog.getSaveFileName(self, "Rechnungs-PDF speichern", default_name, "PDF (*.pdf)")
        if not path:
            return
        if not path.lower().endswith(".pdf"):
            path += ".pdf"

        # company settings
        company_name = get_setting(self.conn, "company_name")
        company_address = get_setting(self.conn, "company_address")
        company_vat_id = get_setting(self.conn, "company_vat_id")
        company_iban = get_setting(self.conn, "company_iban")
        company_bic = get_setting(self.conn, "company_bic")
        try:
            payment_terms_days = int(get_setting(self.conn, "payment_terms_days") or "14")
        except Exception:
            payment_terms_days = 14
        payment_note = get_setting(self.conn, "payment_note")

        self._write_invoice_pdf(
            path=path,
            company_name=company_name,
            company_address=company_address,
            company_vat_id=company_vat_id,
            company_iban=company_iban,
            company_bic=company_bic,
            payment_terms_days=payment_terms_days,
            payment_note=payment_note,
            customer_name=customer_name,
            customer_address=customer_address,
            customer_vat_id=customer_vat,
            invoice_no=invoice_no,
            invoice_date=inv_date,
            project_name=project_name,
            period_from=d_from,
            period_to=d_to,
            hourly_rate=hourly_rate,
            vat_rate=vat_rate,
            entries=entries
        )

        # mark exported entries as billed (only after PDF was written successfully)
        cur.execute("""
            UPDATE entries
            SET exported_invoice_no=?, exported_at=?
            WHERE customer_id=? AND project_id=? AND entry_date BETWEEN ? AND ?;
        """, (invoice_no, datetime.now().isoformat(timespec="seconds"), cid, pid, d_from, d_to))
        self.conn.commit()

        # keep number field set (so you see what was used)
        self.inv_number.setText(invoice_no)

        # refresh table so the new "Abgerechnet" status becomes visible immediately
        self.refresh_entries()

        QMessageBox.information(self, "Fertig", f"Rechnung gespeichert:\n{path}")

    def _write_invoice_pdf(self, *, path, company_name, company_address, company_vat_id, company_iban, company_bic,
                           payment_terms_days, payment_note,
                           customer_name, customer_address, customer_vat_id,
                           invoice_no, invoice_date, project_name, period_from, period_to,
                           hourly_rate, vat_rate, entries):
        c = canvas.Canvas(path, pagesize=A4)
        w, h = A4
        margin = 18 * mm
        x = margin
        y = h - margin

        c.setTitle(f"Rechnung {invoice_no}")

        # Company block (top-left)
        c.setFont("Helvetica-Bold", 12)
        c.drawString(x, y, company_name)
        y -= 5 * mm
        c.setFont("Helvetica", 10)
        for line in (company_address or "").splitlines():
            c.drawString(x, y, line)
            y -= 4.2 * mm
        if company_vat_id.strip():
            y -= 1 * mm
            c.drawString(x, y, f"USt-IdNr.: {company_vat_id}")
            y -= 5 * mm

        # Invoice meta (top-right)
        y_meta = h - margin
        c.setFont("Helvetica-Bold", 16)
        c.drawRightString(w - margin, y_meta, "RECHNUNG")
        y_meta -= 8 * mm
        c.setFont("Helvetica", 10)
        c.drawRightString(w - margin, y_meta, f"Rechnungsnr.: {invoice_no}")
        y_meta -= 5 * mm
        c.drawRightString(w - margin, y_meta, f"Datum: {invoice_date}")
        y_meta -= 5 * mm
        c.drawRightString(w - margin, y_meta, f"Projekt: {project_name}")
        y_meta -= 5 * mm
        c.drawRightString(w - margin, y_meta, f"Zeitraum: {period_from} – {period_to}")

        # Customer block (below)
        y = min(y, y_meta) - 10 * mm
        c.setFont("Helvetica-Bold", 11)
        c.drawString(x, y, "Rechnung an:")
        y -= 6 * mm
        c.setFont("Helvetica", 10)
        c.drawString(x, y, customer_name)
        y -= 4.6 * mm
        for line in (customer_address or "").splitlines():
            c.drawString(x, y, line)
            y -= 4.2 * mm
        if (customer_vat_id or "").strip():
            y -= 1 * mm
            c.drawString(x, y, f"USt-IdNr.: {customer_vat_id}")
            y -= 5 * mm

        y -= 4 * mm
        c.setFont("Helvetica", 10)
        c.drawString(x, y, f"Stundensatz: {money_eur(hourly_rate)} / h")
        y -= 8 * mm

        # Table header
        c.setFont("Helvetica-Bold", 10)
        c.drawString(x, y, "Datum")
        c.drawRightString(x + 42 * mm, y, "Std.")
        c.drawString(x + 48 * mm, y, "Beschreibung")
        c.drawRightString(w - margin, y, "Netto")
        y -= 4 * mm
        c.line(x, y, w - margin, y)
        y -= 6 * mm

        c.setFont("Helvetica", 9.5)

        net_sum = 0.0
        for d, hours, desc in entries:
            hours = float(hours)
            line_net = hours * hourly_rate
            net_sum += line_net

            if y < margin + 45 * mm:
                c.showPage()
                y = h - margin
                c.setFont("Helvetica-Bold", 10)
                c.drawString(x, y, "Datum")
                c.drawRightString(x + 42 * mm, y, "Std.")
                c.drawString(x + 48 * mm, y, "Beschreibung")
                c.drawRightString(w - margin, y, "Netto")
                y -= 4 * mm
                c.line(x, y, w - margin, y)
                y -= 6 * mm
                c.setFont("Helvetica", 9.5)

            c.drawString(x, y, d)
            c.drawRightString(x + 42 * mm, y, f"{hours:.2f}")

            max_width = (w - margin) - (x + 48 * mm) - 30 * mm
            lines = self._wrap_text(c, desc, max_width, font="Helvetica", size=9.5)
            c.drawString(x + 48 * mm, y, lines[0] if lines else "")
            c.drawRightString(w - margin, y, money_eur(line_net))
            y -= 4.6 * mm

            for extra in lines[1:]:
                if y < margin + 30 * mm:
                    c.showPage()
                    y = h - margin
                    c.setFont("Helvetica", 9.5)
                c.drawString(x + 48 * mm, y, extra)
                y -= 4.6 * mm

            y -= 2 * mm

        vat_amount = net_sum * (vat_rate / 100.0)
        gross_sum = net_sum + vat_amount

        y -= 2 * mm
        c.line(x, y, w - margin, y)
        y -= 10 * mm

        c.setFont("Helvetica-Bold", 10.5)
        c.drawRightString(w - margin - 50 * mm, y, "Summe netto:")
        c.drawRightString(w - margin, y, money_eur(net_sum))
        y -= 6 * mm
        c.drawRightString(w - margin - 50 * mm, y, f"MwSt ({vat_rate:.2f}%):")
        c.drawRightString(w - margin, y, money_eur(vat_amount))
        y -= 7 * mm
        c.setFont("Helvetica-Bold", 12)
        c.drawRightString(w - margin - 50 * mm, y, "Summe brutto:")
        c.drawRightString(w - margin, y, money_eur(gross_sum))

        # Footer payment info
        y -= 12 * mm
        c.setFont("Helvetica", 9.5)
        due = f"Zahlungsziel: {payment_terms_days} Tage"
        c.drawString(x, y, due)
        y -= 5 * mm
        if payment_note.strip():
            for line in payment_note.splitlines():
                c.drawString(x, y, line)
                y -= 4.4 * mm
        y -= 2 * mm
        c.drawString(x, y, f"IBAN: {company_iban}   BIC: {company_bic}")

        c.showPage()
        c.save()

    def _wrap_text(self, canvas_obj, text, max_width, font="Helvetica", size=9.5):
        words = (text or "").split()
        if not words:
            return [""]
        lines = []
        current = words[0]
        for w_ in words[1:]:
            cand = current + " " + w_
            if canvas_obj.stringWidth(cand, font, size) <= max_width:
                current = cand
            else:
                lines.append(current)
                current = w_
        lines.append(current)
        return lines

    def closeEvent(self, event):
        try:
            self.conn.close()
        except Exception:
            pass
        super().closeEvent(event)


def main():
    db_init_and_migrate()
    app = QApplication(sys.argv)
    win = MainWindow()
    win.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
