import os
import sqlite3
import math
import csv
import io

from functools import wraps
from datetime import date

from flask import (
    Flask, render_template, request,
    redirect, url_for, session, flash, g,
    Response
)

from werkzeug.security import generate_password_hash, check_password_hash

app = Flask(__name__)
app.config["SECRET_KEY"] = os.environ.get(
    "SECRET_KEY", "dev-key-change-before-deployment"
)

DATABASE = os.path.join(app.instance_path, "smart_meter.db")


# Подключение к базе данных
def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DATABASE)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


@app.teardown_appcontext
def close_db(error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


# Создание таблиц
def init_db():
    os.makedirs(app.instance_path, exist_ok=True)

    db = sqlite3.connect(DATABASE)
    db.execute("PRAGMA foreign_keys = ON")

    db.executescript("""
        CREATE TABLE IF NOT EXISTS users (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            full_name TEXT NOT NULL,
            username TEXT NOT NULL UNIQUE,
            password_hash TEXT NOT NULL,
            role TEXT NOT NULL CHECK(role IN ('resident', 'employee')),
            apartment_id INTEGER,
            FOREIGN KEY (apartment_id)
                REFERENCES apartments(id)
        );

        CREATE TABLE IF NOT EXISTS apartments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            address TEXT NOT NULL,
            apartment_number TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS meters (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            apartment_id INTEGER NOT NULL,
            meter_number TEXT NOT NULL UNIQUE,
            resource_type TEXT NOT NULL
                CHECK(resource_type IN ('Холодная вода',
                                        'Горячая вода',
                                        'Тепло')),
            unit TEXT NOT NULL,
            active INTEGER NOT NULL DEFAULT 1,
            FOREIGN KEY (apartment_id)
                REFERENCES apartments(id)
        );

        CREATE TABLE IF NOT EXISTS readings (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            meter_id INTEGER NOT NULL,
            user_id INTEGER NOT NULL,
            value REAL NOT NULL CHECK(value >= 0),
            reading_date TEXT NOT NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (meter_id) REFERENCES meters(id),
            FOREIGN KEY (user_id) REFERENCES users(id)
        );
    """)

    # Демонстрационные данные для первого запуска
    apartment = db.execute(
        """SELECT id FROM apartments
           WHERE address = ? AND apartment_number = ?""",
        ("г. Махачкала, ул. Примерная, д. 10", "15")
    ).fetchone()

    if apartment is None:
        cursor = db.execute(
            """INSERT INTO apartments (address, apartment_number)
               VALUES (?, ?)""",
            ("г. Махачкала, ул. Примерная, д. 10", "15")
        )
        apartment_id = cursor.lastrowid
    else:
        apartment_id = apartment[0]

    # Тестовый жилец
    resident = db.execute(
        "SELECT id FROM users WHERE username = ?",
        ("resident",)
    ).fetchone()

    if resident is None:
        db.execute(
            """INSERT INTO users
               (full_name, username, password_hash, role, apartment_id)
               VALUES (?, ?, ?, ?, ?)""",
            (
                "Сафарбекова Лейла Назимовна",
                "resident",
                generate_password_hash("Leila123"),
                "resident",
                apartment_id
            )
        )

    # Тестовый сотрудник
    employee = db.execute(
        "SELECT id FROM users WHERE username = ?",
        ("employee",)
    ).fetchone()

    if employee is None:
        db.execute(
            """INSERT INTO users
               (full_name, username, password_hash, role, apartment_id)
               VALUES (?, ?, ?, ?, NULL)""",
            (
                "Петров Пётр Сергеевич",
                "employee",
                generate_password_hash("Employe123"),
                "employee"
            )
        )

    # Демонстрационные приборы учёта
    demo_meters = [
        ("W-1001", "Холодная вода", "м³"),
        ("W-1002", "Горячая вода", "м³"),
        ("H-1001", "Тепло", "Гкал")
    ]

    for number, resource, unit in demo_meters:
        exists = db.execute(
            "SELECT id FROM meters WHERE meter_number = ?",
            (number,)
        ).fetchone()

        if exists is None:
            db.execute(
                """INSERT INTO meters
                   (apartment_id, meter_number, resource_type, unit)
                   VALUES (?, ?, ?, ?)""",
                (apartment_id, number, resource, unit)
            )

    db.commit()
    db.close()


# Проверка авторизации
def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapped_view


# Страница входа
@app.route("/", methods=["GET", "POST"])
def login():
    if "user_id" in session:
        return redirect(url_for("dashboard"))

    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")

        user = get_db().execute(
            "SELECT * FROM users WHERE username = ?",
            (username,)
        ).fetchone()

        if user and check_password_hash(
            user["password_hash"], password
        ):
            session.clear()
            session["user_id"] = user["id"]
            return redirect(url_for("dashboard"))

        flash("Неверный логин или пароль.", "error")

    return render_template("login.html")



# Главная страница
@app.route("/dashboard")
@login_required
def dashboard():
    db = get_db()

    user = db.execute(
        "SELECT * FROM users WHERE id = ?",
        (session["user_id"],)
    ).fetchone()

    if user is None:
        session.clear()
        return redirect(url_for("login"))

    # Список приборов пользователя или всех приборов для сотрудника
    if user["role"] == "employee":
        meters = db.execute("""
            SELECT meters.*, apartments.address,
                   apartments.apartment_number
            FROM meters
            JOIN apartments ON meters.apartment_id = apartments.id
            WHERE meters.active = 1
            ORDER BY apartments.apartment_number, meters.id
        """).fetchall()
    else:
        meters = db.execute("""
            SELECT meters.*, apartments.address,
                   apartments.apartment_number
            FROM meters
            JOIN apartments ON meters.apartment_id = apartments.id
            WHERE meters.apartment_id = ?
              AND meters.active = 1
            ORDER BY meters.id
        """, (user["apartment_id"],)).fetchall()

    meter_data = []
    chart_totals = {}
    submitted_meters = 0

    # Карточки приборов и последние показания
    for meter in meters:
        readings = db.execute("""
            SELECT value, reading_date
            FROM readings
            WHERE meter_id = ?
            ORDER BY reading_date DESC, id DESC
            LIMIT 2
        """, (meter["id"],)).fetchall()

        latest = readings[0] if readings else None
        previous = readings[1] if len(readings) > 1 else None

        consumption = None

        if latest is not None:
            submitted_meters += 1

        if latest is not None and previous is not None:
            consumption = round(
                float(latest["value"]) - float(previous["value"]), 3
            )

        meter_data.append({
            "meter": meter,
            "latest": latest,
            "previous": previous,
            "consumption": consumption
        })

        # История прибора для графика
        full_history = db.execute("""
            SELECT value, reading_date
            FROM readings
            WHERE meter_id = ?
            ORDER BY reading_date ASC, id ASC
        """, (meter["id"],)).fetchall()

        previous_value = None

        for reading in full_history:
            current_value = float(reading["value"])

            if previous_value is not None:
                amount = round(current_value - previous_value, 3)
                key = (meter["resource_type"], reading["reading_date"])

                chart_totals[key] = round(
                    chart_totals.get(key, 0) + amount, 3
                )

            previous_value = current_value

    # Подготовка данных графика
    chart_dates = sorted(set(
        reading_date for resource, reading_date in chart_totals
    ))

    resources = ["Холодная вода", "Горячая вода", "Тепло"]

    chart_datasets = []

    for resource in resources:
        values = []

        for reading_date in chart_dates:
            key = (resource, reading_date)
            values.append(chart_totals.get(key))

        if any(value is not None for value in values):
            chart_datasets.append({
                "label": resource,
                "data": values
            })

    chart_data = {
        "labels": chart_dates,
        "datasets": chart_datasets
    }

    # Статистика
    apartment_count = db.execute("""
        SELECT COUNT(DISTINCT apartment_id)
        FROM meters
        WHERE active = 1
    """).fetchone()[0]

    stats = {
        "meters": len(meters),
        "submitted": submitted_meters,
        "missing": len(meters) - submitted_meters,
        "apartments": apartment_count
    }

    return render_template(
    "dashboard.html",
    user=user,
    meter_data=meter_data,
    chart_data=chart_data,
    stats=stats
)

# Показания и история
@app.route("/readings", methods=["GET", "POST"])
@login_required
def readings():
    db = get_db()

    user = db.execute(
        "SELECT * FROM users WHERE id = ?",
        (session["user_id"],)
    ).fetchone()

    if user is None:
        session.clear()
        return redirect(url_for("login"))

    if user["role"] == "employee":
        meters = db.execute("""
            SELECT meters.*, apartments.apartment_number,
                   apartments.address
            FROM meters
            JOIN apartments ON meters.apartment_id = apartments.id
            WHERE meters.active = 1
            ORDER BY meters.id
        """).fetchall()
    else:
        meters = db.execute("""
            SELECT meters.*, apartments.apartment_number,
                   apartments.address
            FROM meters
            JOIN apartments ON meters.apartment_id = apartments.id
            WHERE meters.apartment_id = ?
              AND meters.active = 1
            ORDER BY meters.id
        """, (user["apartment_id"],)).fetchall()

    if request.method == "POST":
        if user["role"] != "resident":
            flash(
                "В этой версии сотрудник может просматривать "
                "данные, но не передавать показания от имени жильца.",
                "error"
            )
            return redirect(url_for("readings"))

        try:
            meter_id = int(request.form.get("meter_id", ""))
            value = float(request.form.get("value", ""))
            reading_date = request.form.get("reading_date", "")
            date.fromisoformat(reading_date)
        except (ValueError, TypeError):
            flash("Проверьте значение показания и дату.", "error")
            return redirect(url_for("readings"))

        if not math.isfinite(value) or value < 0:
            flash(
                "Введите корректное неотрицательное значение показания.",
                "error"
            )
            return redirect(url_for("readings"))

        meter = db.execute("""
            SELECT * FROM meters
            WHERE id = ? AND apartment_id = ? AND active = 1
        """, (meter_id, user["apartment_id"])).fetchone()

        if meter is None:
            flash("Выбранный прибор учёта не найден.", "error")
            return redirect(url_for("readings"))

        previous = db.execute("""
            SELECT value, reading_date
            FROM readings
            WHERE meter_id = ?
            ORDER BY reading_date DESC, id DESC
            LIMIT 1
        """, (meter_id,)).fetchone()

        if previous and reading_date <= previous["reading_date"]:
            flash(
                "Дата нового показания должна быть позже "
                "даты предыдущего показания.",
                "error"
            )
            return redirect(url_for("readings"))

        if previous and value < previous["value"]:
            flash(
                "Новое показание меньше предыдущего. "
                "Проверьте данные или обратитесь к сотруднику.",
                "error"
            )
            return redirect(url_for("readings"))

        db.execute("""
            INSERT INTO readings
                (meter_id, user_id, value, reading_date)
            VALUES (?, ?, ?, ?)
        """, (meter_id, user["id"], value, reading_date))

        db.commit()
        flash("Показание успешно сохранено.", "success")
        return redirect(url_for("readings"))

    if user["role"] == "resident":
        history_rows = db.execute("""
            SELECT readings.*, meters.resource_type, meters.unit,
                   meters.meter_number
            FROM readings
            JOIN meters ON readings.meter_id = meters.id
            WHERE meters.apartment_id = ?
            ORDER BY readings.reading_date DESC, readings.id DESC
        """, (user["apartment_id"],)).fetchall()
    else:
        history_rows = db.execute("""
            SELECT readings.*, meters.resource_type, meters.unit,
                   meters.meter_number, apartments.apartment_number
            FROM readings
            JOIN meters ON readings.meter_id = meters.id
            JOIN apartments ON meters.apartment_id = apartments.id
            ORDER BY readings.reading_date DESC, readings.id DESC
        """).fetchall()

    history = [dict(row) for row in history_rows]

    previous_values = {}

    for row in reversed(history):
        meter_id = row["meter_id"]
        current_value = float(row["value"])

        if meter_id in previous_values:
            row["consumption"] = round(
                current_value - previous_values[meter_id], 3
            )
        else:
            row["consumption"] = None

        previous_values[meter_id] = current_value

    return render_template(
        "readings.html",
        user=user,
        meters=meters,
        history=history,
        today=date.today().isoformat()
    )


# Экспорт показаний в CSV
@app.route("/export-readings")
@login_required
def export_readings():
    db = get_db()

    user = db.execute(
        "SELECT * FROM users WHERE id = ?",
        (session["user_id"],)
    ).fetchone()

    if user is None:
        session.clear()
        return redirect(url_for("login"))

    if user["role"] == "employee":
        rows = db.execute("""
            SELECT readings.id, readings.value,
                   readings.reading_date,
                   meters.meter_number,
                   meters.resource_type,
                   meters.unit,
                   apartments.address,
                   apartments.apartment_number
            FROM readings
            JOIN meters ON readings.meter_id = meters.id
            JOIN apartments ON meters.apartment_id = apartments.id
            ORDER BY apartments.apartment_number,
                     meters.id,
                     readings.reading_date,
                     readings.id
        """).fetchall()
    else:
        rows = db.execute("""
            SELECT readings.id, readings.value,
                   readings.reading_date,
                   meters.meter_number,
                   meters.resource_type,
                   meters.unit,
                   apartments.address,
                   apartments.apartment_number,
                   readings.meter_id
            FROM readings
            JOIN meters ON readings.meter_id = meters.id
            JOIN apartments ON meters.apartment_id = apartments.id
            WHERE apartments.id = ?
            ORDER BY meters.id,
                     readings.reading_date,
                     readings.id
        """, (user["apartment_id"],)).fetchall()

    # Расчёт расхода между показаниями
    previous_values = {}
    export_rows = []

    for row in rows:
        meter_id = row["meter_number"]
        current_value = float(row["value"])

        consumption = None

        if meter_id in previous_values:
            consumption = round(
                current_value - previous_values[meter_id], 3
            )

        previous_values[meter_id] = current_value

        export_rows.append({
            "address": row["address"],
            "apartment": row["apartment_number"],
            "meter": row["meter_number"],
            "resource": row["resource_type"],
            "date": row["reading_date"],
            "value": row["value"],
            "consumption": consumption,
            "unit": row["unit"]
        })

    # Формирование CSV-файла
    output = io.StringIO()
    writer = csv.writer(output, delimiter=";")

    writer.writerow([
        "Адрес",
        "Квартира",
        "Номер прибора",
        "Ресурс",
        "Дата показания",
        "Показание",
        "Расход",
        "Единица измерения"
    ])

    for row in export_rows:
        writer.writerow([
            row["address"],
            row["apartment"],
            row["meter"],
            row["resource"],
            row["date"],
            row["value"],
            row["consumption"] if row["consumption"] is not None else "",
            row["unit"]
        ])

    # BOM нужен для корректного отображения кириллицы в Excel
    csv_content = "\ufeff" + output.getvalue()

    filename = "readings_export.csv"

    return Response(
        csv_content,
        mimetype="text/csv; charset=utf-8",
        headers={
            "Content-Disposition":
                f'attachment; filename="{filename}"'
        }
    )

# Выход из системы
@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# Создаём базу при запуске приложения
init_db()


if __name__ == "__main__":
    app.run(debug=True)