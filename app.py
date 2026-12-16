# -----------------------------------------------------------------------------
# Servitech STOCK SYSTEM
#
# Admin app for the parts ordering portal (PartsProjectMain):
#   - outstanding part requests and dispatches (shared Postgres database)
#   - the parts catalogue: parts.csv in the PartsProjectMain GitHub repository
# -----------------------------------------------------------------------------

from datetime import datetime
import base64
import copy
import csv
import hmac
import io
import math
import os
import time

from flask import (Flask, Response, abort, flash, jsonify, redirect,
                   render_template, request, session, url_for)
from flask_mail import Mail, Message
from flask_sqlalchemy import SQLAlchemy
from markupsafe import escape
from sqlalchemy import case, func, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import selectinload
import requests


# -- App configuration ---------------------------------------------------------
app = Flask(__name__)

app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "dev-key-change-in-production")
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"

# Database configuration (DATABASE_URL is set on Render)
DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL and DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
if DATABASE_URL:
    database_url = make_url(DATABASE_URL)
    if database_url.drivername in {"postgresql", "postgresql+psycopg"}:
        DATABASE_URL = database_url.set(
            drivername="postgresql+psycopg2"
        ).render_as_string(hide_password=False)

if not DATABASE_URL:
    raise RuntimeError(
        "DATABASE_URL environment variable is not set. "
        "Add it in Render: Dashboard > this service > Environment."
    )
app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URL
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False

# Email configuration
app.config["MAIL_SERVER"] = os.environ.get("MAIL_SERVER", "smtp-mail.outlook.com")
app.config["MAIL_PORT"] = int(os.environ.get("MAIL_PORT", 587))
app.config["MAIL_USE_TLS"] = os.environ.get("MAIL_USE_TLS", "True").lower() == "true"
app.config["MAIL_USERNAME"] = os.environ.get("MAIL_USERNAME", "stocksystemservitech@outlook.com")
app.config["MAIL_PASSWORD"] = os.environ.get("MAIL_PASSWORD")
app.config["MAIL_DEFAULT_SENDER"] = ("Servitech Stock", app.config["MAIL_USERNAME"])

# GitHub configuration (the catalogue is PartsProjectMain/parts.csv)
GITHUB_TOKEN = os.environ.get("GITHUB_TOKEN")
GITHUB_REPO = os.environ.get("GITHUB_REPO", "tomward0606/PartsProjectMain")
CSV_FILE_PATH = os.environ.get("CSV_FILE_PATH", "parts.csv")

# Optional sign-in: set STOCK_ADMIN_PASSWORD on Render to require a password.
# When it is not set the app stays open, as it always has been.
STOCK_ADMIN_PASSWORD = os.environ.get("STOCK_ADMIN_PASSWORD", "")

db = SQLAlchemy(app)
mail = Mail(app)

DETAIL_HISTORY_LIMIT = 25      # dispatches shown on an engineer's page
DISPATCH_PAGE_SIZE = 50        # dispatches per page on Dispatch History
PICKERS = ["Jayn", "Dan", "Thomas"]


# -- Database models (shared with the ordering portal) --------------------------

class PartsOrder(db.Model):
    __tablename__ = "parts_order"
    id = db.Column(db.Integer, primary_key=True)
    email = db.Column(db.String(120), nullable=False)
    date = db.Column(db.DateTime, default=datetime.utcnow)
    status = db.Column(db.String(20), nullable=True)
    items = db.relationship("PartsOrderItem", backref="order", cascade="all, delete-orphan")


class PartsOrderItem(db.Model):
    __tablename__ = "parts_order_item"
    id = db.Column(db.Integer, primary_key=True)
    order_id = db.Column(db.Integer, db.ForeignKey("parts_order.id"), nullable=False)
    part_number = db.Column(db.String(64))
    description = db.Column(db.String(256))
    quantity = db.Column(db.Integer)
    quantity_sent = db.Column(db.Integer, default=0)
    back_order = db.Column(db.Boolean, nullable=False, default=False)

    @property
    def qty_remaining(self) -> int:
        try:
            return max(0, int(self.quantity or 0) - int(self.quantity_sent or 0))
        except Exception:
            return 0


class DispatchNote(db.Model):
    __tablename__ = "dispatch_note"
    id = db.Column(db.Integer, primary_key=True)
    engineer_email = db.Column(db.String(120), nullable=False)
    date = db.Column(db.DateTime, default=datetime.utcnow)
    picker_name = db.Column(db.String(100), nullable=True)
    items = db.relationship("DispatchItem", backref="dispatch_note", cascade="all, delete-orphan")


class DispatchItem(db.Model):
    __tablename__ = "dispatch_item"
    id = db.Column(db.Integer, primary_key=True)
    dispatch_note_id = db.Column(db.Integer, db.ForeignKey("dispatch_note.id"), nullable=False)
    part_number = db.Column(db.String(64))
    quantity_sent = db.Column(db.Integer)
    description = db.Column(db.String(256))


class HiddenPart(db.Model):
    __tablename__ = "hidden_part"
    part_number = db.Column(db.String, primary_key=True)
    reason = db.Column(db.String, nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    created_by = db.Column(db.String, nullable=True)


# -- Sign-in (only active when STOCK_ADMIN_PASSWORD is set) ----------------------

def login_enabled():
    return bool(STOCK_ADMIN_PASSWORD)


def safe_next_url(value):
    """Only redirect back into this site after signing in."""
    value = (value or "").strip()
    if value.startswith("/") and not value.startswith(("//", "/\\")):
        return value
    return url_for("home")


@app.before_request
def require_sign_in():
    if not login_enabled() or session.get("stock_admin"):
        return None
    if request.endpoint in (None, "static", "login"):
        return None
    if request.is_json or request.method in ("PUT", "DELETE"):
        return jsonify(success=False, message="Your session has expired. Please sign in again."), 401
    target = request.full_path if request.query_string else request.path
    return redirect(url_for("login", next=target))


@app.context_processor
def inject_sign_in_state():
    return {"login_enabled": login_enabled(), "signed_in": bool(session.get("stock_admin"))}


@app.route("/login", methods=["GET", "POST"])
def login():
    if not login_enabled():
        return redirect(url_for("home"))
    next_url = safe_next_url(request.values.get("next"))
    if request.method == "POST":
        password = request.form.get("password", "")
        if hmac.compare_digest(password.encode("utf-8"), STOCK_ADMIN_PASSWORD.encode("utf-8")):
            session.clear()
            session["stock_admin"] = True
            return redirect(next_url)
        flash("Incorrect password. Please try again.", "error")
        return render_template("login.html", next_url=next_url), 401
    return render_template("login.html", next_url=next_url)


@app.route("/logout")
def logout():
    session.pop("stock_admin", None)
    if login_enabled():
        flash("You have been signed out.", "info")
        return redirect(url_for("login"))
    return redirect(url_for("home"))


# -- Order helpers ---------------------------------------------------------------

def email_key(value):
    """Engineer emails are compared without regard to case."""
    return (value or "").strip().lower()


def remaining_expr():
    """Quantity still to send on an order line (NULLs count as 0)."""
    return func.coalesce(PartsOrderItem.quantity, 0) - func.coalesce(PartsOrderItem.quantity_sent, 0)


def get_outstanding_items(engineer_email, lock=False):
    query = (
        db.session.query(PartsOrderItem)
        .join(PartsOrder, PartsOrder.id == PartsOrderItem.order_id)
        .filter(
            func.lower(PartsOrder.email) == email_key(engineer_email),
            remaining_expr() > 0,
        )
        .order_by(PartsOrderItem.id.asc())
    )
    if lock:
        # Two people dispatching the same order at once wait for each other.
        query = query.with_for_update(of=PartsOrderItem)
    return query.all()


def get_back_orders(engineer_email):
    return (
        db.session.query(PartsOrderItem)
        .join(PartsOrder, PartsOrder.id == PartsOrderItem.order_id)
        .filter(
            func.lower(PartsOrder.email) == email_key(engineer_email),
            PartsOrderItem.back_order.is_(True),
            remaining_expr() > 0,
        )
        .order_by(PartsOrderItem.id.asc())
        .all()
    )


def parse_quantity(raw):
    """Blank counts as 0. Returns None for anything that is not a whole number of 0 or more."""
    raw = (raw or "").strip()
    if not raw:
        return 0
    try:
        value = int(raw)
    except ValueError:
        return None
    return value if value >= 0 else None


# -- Parts catalogue on GitHub ------------------------------------------------------

CSV_FIELDS = ["Product Code", "Description", "Category", "Make", "Manufacturer", "image"]
PART_KEYS = ["product_code", "description", "category", "make", "manufacturer", "image"]
# Header names accepted for each field; the first is used if the column has to be added.
FIELD_COLUMNS = {
    "product_code": ("Product Code", "product_code"),
    "description": ("Description", "description"),
    "category": ("Category", "category"),
    "make": ("Make", "make"),
    "manufacturer": ("Manufacturer", "manufacturer"),
    "image": ("image", "Image"),
}
EDITABLE_FIELDS = ("description", "category", "make", "manufacturer", "image")
MAX_CODE_LENGTH = 64           # the portal stores part numbers in a 64-character column
MAX_FIELD_LENGTH = 256


class CatalogueError(Exception):
    """The catalogue file could not be read safely."""


class CatalogueChangeRefused(Exception):
    """A requested catalogue change cannot be applied."""

    def __init__(self, message, status=400, retry=False):
        super().__init__(message)
        self.status = status
        self.retry = retry


def decode_csv_bytes(raw):
    try:
        return raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def clean_text(value):
    """Single-line text with no surrounding spaces."""
    value = "" if value is None else str(value)
    for char in "\r\n\t":
        value = value.replace(char, " ")
    return value.strip()


def github_headers():
    return {
        "Authorization": f"Bearer {GITHUB_TOKEN}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def github_contents_url():
    return f"https://api.github.com/repos/{GITHUB_REPO}/contents/{CSV_FILE_PATH}"


def get_github_file_info():
    """Current catalogue text and its version (sha) from the GitHub API, or (None, None)."""
    if not GITHUB_TOKEN:
        return None, None
    try:
        response = requests.get(github_contents_url(), headers=github_headers(), timeout=15)
    except requests.RequestException as exc:
        app.logger.warning("GitHub API request failed: %s", exc)
        return None, None
    if response.status_code != 200:
        app.logger.warning("GitHub API returned %s for %s", response.status_code, CSV_FILE_PATH)
        return None, None
    try:
        data = response.json()
        content, sha = data.get("content"), data.get("sha")
        if not content or not sha:
            app.logger.warning("GitHub API returned no content for %s", CSV_FILE_PATH)
            return None, None
        return decode_csv_bytes(base64.b64decode(content)), sha
    except (ValueError, TypeError) as exc:
        app.logger.warning("Could not read the GitHub API response: %s", exc)
        return None, None


def fetch_csv_from_github():
    """Public copy of the catalogue. GitHub caches it, so it can be a few minutes old."""
    url = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/{CSV_FILE_PATH}"
    try:
        response = requests.get(url, timeout=10)
        response.raise_for_status()
    except requests.RequestException as exc:
        app.logger.warning("Could not fetch the catalogue from GitHub: %s", exc)
        return None
    return decode_csv_bytes(response.content)


def load_catalogue_text():
    """Freshest copy available: the API when a token is set (so edits show at once)."""
    if GITHUB_TOKEN:
        content, _sha = get_github_file_info()
        if content is not None:
            return content
    return fetch_csv_from_github()


def column_map(header):
    """Which column of the file holds each field this app edits."""
    mapping = {}
    for key, names in FIELD_COLUMNS.items():
        for name in names:
            if name in header:
                mapping[key] = name
                break
    return mapping


def parse_catalogue(csv_content, strict=False):
    """The file's columns, and its rows as dicts.

    Columns this app does not show (such as the portal's Colour and Installs)
    are kept in each row's "extra", so saving writes them back unchanged.
    With strict=True problems raise CatalogueError instead of being skipped;
    used before writing the file back.
    """
    if not csv_content:
        if strict:
            raise CatalogueError("The catalogue file on GitHub is empty.")
        return list(CSV_FIELDS), []
    csv_content = csv_content.lstrip("\ufeff")
    try:
        reader = csv.DictReader(io.StringIO(csv_content))
        header = list(reader.fieldnames or [])
        mapping = column_map(header)
        if strict and "product_code" not in mapping:
            raise CatalogueError("The catalogue file on GitHub has no 'Product Code' column.")
        repeated = sorted({name for name in header if name and header.count(name) > 1})
        if strict and repeated:
            raise CatalogueError(
                f"The catalogue file on GitHub has more than one column called '{repeated[0]}', "
                "so nothing was changed."
            )
        known = set(mapping.values())
        extra_columns = [name for name in header if name not in known]
        parts = []
        for row in reader:
            part = {key: (row.get(mapping[key]) or "").strip() if key in mapping else ""
                    for key in PART_KEYS}
            part["extra"] = {name: row.get(name) or "" for name in extra_columns}
            if part["product_code"]:
                parts.append(part)
    except csv.Error as exc:
        if strict:
            raise CatalogueError(f"The catalogue file on GitHub could not be read: {exc}")
        app.logger.warning("Error parsing the catalogue: %s", exc)
        return list(CSV_FIELDS), []
    if strict:
        data_lines = sum(1 for line in csv_content.splitlines()[1:] if line.strip())
        if len(parts) < data_lines * 0.9:
            raise CatalogueError(
                "The catalogue file on GitHub could not be read cleanly, so nothing was changed."
            )
    columns = header + [FIELD_COLUMNS[key][0] for key in PART_KEYS if key not in mapping]
    return columns, parts


def parse_csv_content(csv_content, strict=False):
    """Catalogue rows as dicts (see parse_catalogue)."""
    return parse_catalogue(csv_content, strict)[1]


def serialise_catalogue(parts, columns=None):
    """CSV text with the file's own columns, so none are lost when saving."""
    columns = list(columns or CSV_FIELDS)
    field_for = {name: key for key, name in column_map(columns).items()}
    output = io.StringIO()
    writer = csv.writer(output, lineterminator="\r\n")
    writer.writerow(columns)
    for part in parts:
        extra = part.get("extra") or {}
        writer.writerow([part.get(field_for[name], "") if name in field_for else extra.get(name, "")
                         for name in columns])
    return output.getvalue()


def put_catalogue(csv_text, sha, commit_message):
    """Commit the catalogue to GitHub. Returns (status code or None, message)."""
    payload = {
        "message": commit_message,
        "content": base64.b64encode(csv_text.encode("utf-8")).decode("ascii"),
        "sha": sha,
    }
    try:
        response = requests.put(github_contents_url(), json=payload, headers=github_headers(), timeout=30)
    except requests.RequestException as exc:
        app.logger.warning("GitHub update failed: %s", exc)
        return None, "Could not reach GitHub. Nothing was saved, please try again."
    if response.status_code in (200, 201):
        return response.status_code, "Saved."
    app.logger.warning("GitHub update returned %s: %s", response.status_code, response.text[:300])
    return response.status_code, f"GitHub refused the change (error {response.status_code}). Nothing was saved."


def change_catalogue(apply_change, commit_message, attempts=3):
    """Load the catalogue, let apply_change(parts) edit the list in place, and commit it.

    If someone else saved the file in the meantime, GitHub answers 409; the
    change is then re-applied to the newer file. Returns (ok, message, status).
    """
    if not GITHUB_TOKEN:
        return False, "Catalogue editing is not set up: the GITHUB_TOKEN setting is missing.", 503
    message, status = "The catalogue was being changed by someone else at the same time. Please try again.", 409
    for attempt in range(attempts):
        if attempt:
            time.sleep(0.5 * attempt)
        content, sha = get_github_file_info()
        if content is None:
            return False, "Could not load the catalogue from GitHub. Nothing was saved, please try again.", 502
        try:
            columns, parts = parse_catalogue(content, strict=True)
        except CatalogueError as exc:
            return False, str(exc), 500
        before = copy.deepcopy(parts)
        try:
            apply_change(parts)
        except CatalogueChangeRefused as exc:
            if exc.retry and attempt + 1 < attempts:
                message, status = str(exc), exc.status
                continue
            return False, str(exc), exc.status
        if parts == before:
            return True, "No changes to save.", 200
        if not parts or len(parts) < len(before) - 1:
            return False, "Refusing to save: the catalogue would lose parts unexpectedly.", 500
        put_status, put_message = put_catalogue(serialise_catalogue(parts, columns), sha, commit_message)
        if put_status in (200, 201):
            return True, "Saved.", 200
        if put_status != 409:
            return False, put_message, 502
    return False, message, status


def find_part_index(parts, product_code, occurrence=0):
    """Index of the n-th row with this code (codes are not always unique)."""
    seen = -1
    for index, part in enumerate(parts):
        if part["product_code"] == product_code:
            seen += 1
            if seen == occurrence:
                return index
    raise CatalogueChangeRefused(
        f"Part {product_code} is no longer in the catalogue. Reload the page to see the latest version.", 404
    )


def non_negative_int(value, default=0):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number >= 0 else default


# -- Email ------------------------------------------------------------------------

def build_html_email(sent_items, back_orders, dispatch, generated_at=None) -> str:
    generated_at = generated_at or datetime.utcnow()

    def esc(value):
        return str(escape(value or ""))

    def order_date(item):
        order = getattr(item, "order", None)
        return order.date.strftime("%d %b %Y") if order is not None and order.date else ""

    sent_rows = (
        "".join(
            f"<tr><td>{esc(s.part_number)}</td>"
            f"<td>{esc(getattr(s, 'description', ''))}</td>"
            f"<td style='text-align:right'>{int(s.quantity_sent or 0)}</td></tr>"
            for s in sent_items
        )
        or "<tr><td colspan='3' style='text-align:center; color:#666'>(No items on this dispatch)</td></tr>"
    )

    bo_rows = (
        "".join(
            f"<tr><td>{esc(bo.part_number)}</td>"
            f"<td>{esc(bo.description)}</td>"
            f"<td style='text-align:right'>{bo.qty_remaining}</td>"
            f"<td>{order_date(bo)}</td></tr>"
            for bo in back_orders
            if bo.qty_remaining > 0
        )
        or "<tr><td colspan='4' style='text-align:center; color:#666'>No items on back order.</td></tr>"
    )

    return f"""
    <div style="font-family: system-ui, -apple-system, Segoe UI, Roboto, Arial, sans-serif; color:#111; line-height:1.4">
      <h2 style="margin:0 0 8px 0">Dispatch Note &mdash; {dispatch.date.strftime('%d %b %Y')}</h2>
      <p style="margin:0 0 12px 0"><strong>Engineer:</strong> {esc(dispatch.engineer_email)}<br>
      <strong>Picked by:</strong> {esc(dispatch.picker_name or 'Unknown')}<br>
      <span style="color:#666">Generated at {generated_at.strftime('%d %b %Y %H:%M UTC')}</span></p>

      <h3 style="margin:16px 0 8px 0; font-size:18px">Items Sent</h3>
      <table width="100%" cellpadding="8" cellspacing="0" border="1" style="border-collapse:collapse; border-color:#ddd">
        <thead style="background:#f8f9fa">
          <tr>
            <th align="left">Part Number</th>
            <th align="left">Description</th>
            <th align="right">Quantity Sent</th>
          </tr>
        </thead>
        <tbody>{sent_rows}</tbody>
      </table>

      <h3 style="margin:16px 0 8px 0; font-size:18px">Still on Back Order</h3>
      <table width="100%" cellpadding="8" cellspacing="0" border="1" style="border-collapse:collapse; border-color:#ddd">
        <thead style="background:#f8f9fa">
          <tr>
            <th align="left">Part Number</th>
            <th align="left">Description</th>
            <th align="right">Qty Remaining</th>
            <th align="left">Order Date</th>
          </tr>
        </thead>
        <tbody>{bo_rows}</tbody>
      </table>

      <p style="margin-top:16px">Thank you,<br>Servitech Stock System</p>
    </div>
    """


def send_dispatch_email(engineer_email: str, dispatch_id: int) -> str:
    """Email the dispatch note. Returns 'sent', 'not_configured' or 'failed'."""
    if not app.config["MAIL_PASSWORD"]:
        app.logger.warning("Dispatch email not sent: MAIL_PASSWORD is not set")
        return "not_configured"

    dispatch = db.session.get(DispatchNote, dispatch_id)
    if not dispatch:
        return "failed"

    sent_items = DispatchItem.query.filter_by(dispatch_note_id=dispatch_id).order_by(DispatchItem.id.asc()).all()
    back_orders = get_back_orders(engineer_email)

    subject = f"Dispatch Note - {dispatch.date.strftime('%d %b %Y')}"

    lines = ["Hello,\n", "Your dispatch has been processed."]
    if dispatch.picker_name:
        lines.append(f"Picker: {dispatch.picker_name}")
    lines.append("")

    lines.append("Items Sent:")
    if sent_items:
        for s in sent_items:
            lines.append(f"- {s.part_number} ({s.description or ''}): {s.quantity_sent}")
    else:
        lines.append("- (No items recorded on this dispatch)")

    if back_orders:
        lines.append("\nItems Still on Back Order:")
        for bo in back_orders:
            if bo.qty_remaining > 0:
                lines.append(f"- {bo.part_number} ({bo.description or ''}): {bo.qty_remaining}")

    lines.append("\nThank you,\nServitech Stock System")

    try:
        msg = Message(subject=subject, recipients=[engineer_email], body="\n".join(lines))
        msg.html = build_html_email(sent_items, back_orders, dispatch)
        mail.send(msg)
    except Exception as exc:
        app.logger.warning("Error sending dispatch email: %s", exc)
        return "failed"
    return "sent"


# -- Home ---------------------------------------------------------------------------

@app.route("/")
def home():
    try:
        db.session.execute(text("SELECT 1"))
        db_ok = True
    except Exception as exc:
        db.session.rollback()
        app.logger.warning("Database check failed: %s", exc)
        db_ok = False
    return render_template(
        "home.html",
        db_ok=db_ok,
        mail_ok=bool(app.config["MAIL_PASSWORD"]),
        github_ok=bool(GITHUB_TOKEN),
    )


# -- Outstanding orders ---------------------------------------------------------------

@app.route("/admin/parts_orders_list")
def parts_orders_list():
    remaining = remaining_expr()
    outstanding_total = func.sum(case((remaining > 0, remaining), else_=0))
    engineer = func.lower(PartsOrder.email)
    rows = (
        db.session.query(engineer.label("email"), outstanding_total.label("outstanding_total"))
        .join(PartsOrderItem, PartsOrderItem.order_id == PartsOrder.id)
        .group_by(engineer)
        .order_by(outstanding_total.desc(), engineer.asc())
        .all()
    )
    outstanding = [row for row in rows if (row.outstanding_total or 0) > 0]
    clear = [row for row in rows if not row.outstanding_total]
    return render_template("parts_orders_list.html", outstanding=outstanding, clear=clear)


def render_order_detail(email, status=200, form_state=None):
    outstanding_items = get_outstanding_items(email)
    back_orders = get_back_orders(email)
    history = DispatchNote.query.filter(func.lower(DispatchNote.engineer_email) == email_key(email))
    dispatch_total = history.count()
    engineer_dispatches = (
        history.options(selectinload(DispatchNote.items))
        .order_by(DispatchNote.date.desc(), DispatchNote.id.desc())
        .limit(DETAIL_HISTORY_LIMIT)
        .all()
    )
    return render_template(
        "parts_order_detail.html",
        email=email,
        outstanding_items=outstanding_items,
        back_orders=back_orders,
        engineer_dispatches=engineer_dispatches,
        dispatch_total=dispatch_total,
        history_limit=DETAIL_HISTORY_LIMIT,
        pickers=PICKERS,
        form_state=form_state or {},
    ), status


def record_dispatch(email):
    picker_choice = request.form.get("picker_name", "").strip()
    custom_picker = " ".join(request.form.get("custom_picker_name", "").split())
    picker = (custom_picker if picker_choice == "other" else picker_choice)[:100]

    shown_ids = []
    for key in request.form:
        if key.startswith("send_"):
            try:
                shown_ids.append(int(key[len("send_"):]))
            except ValueError:
                continue

    form_state = {
        "send": {item_id: request.form.get(f"send_{item_id}", "") for item_id in shown_ids},
        "flags": {item_id: request.form.get(f"back_order_{item_id}") == "on" for item_id in shown_ids},
        "picker": picker_choice,
        "custom_picker": custom_picker,
    }

    if not picker:
        flash("Please select or enter a picker name.", "error")
        return render_order_detail(email, 400, form_state)

    items_by_id = {item.id: item for item in get_outstanding_items(email, lock=True)}
    problems, dispatch_lines, flag_changes = [], [], []

    for item_id in shown_ids:
        raw = form_state["send"][item_id]
        qty = parse_quantity(raw)
        item = items_by_id.get(item_id)

        if item is None:
            if qty != 0:
                gone = db.session.get(PartsOrderItem, item_id)
                label = gone.part_number if gone is not None else "One of the items"
                problems.append(f"{label} is no longer outstanding: it was sent or cancelled after this page was opened.")
                form_state["send"].pop(item_id, None)
            continue
        if qty is None:
            problems.append(f"{item.part_number}: \"{raw}\" is not a whole number.")
            continue
        sent_before = request.form.get(f"sent_before_{item_id}")
        if qty > 0 and sent_before is not None and sent_before.strip() != str(item.quantity_sent or 0):
            problems.append(
                f"{item.part_number} was dispatched by someone else after this page was opened "
                f"({item.qty_remaining} now left to send). Please check it and submit again."
            )
            form_state["send"][item_id] = "0"
            continue
        if qty > item.qty_remaining:
            problems.append(f"{item.part_number}: only {item.qty_remaining} left to send, but {qty} was entered.")
            continue
        if qty > 0:
            dispatch_lines.append((item, qty))
        wanted_flag = form_state["flags"][item_id]
        if bool(item.back_order) != wanted_flag:
            flag_changes.append((item, wanted_flag))

    if problems:
        db.session.rollback()
        flash("Nothing was dispatched. Please correct the following and submit again:", "error")
        for problem in problems[:8]:
            flash(problem, "error")
        return render_order_detail(email, 400, form_state)

    if not dispatch_lines and not flag_changes:
        db.session.rollback()
        flash("No items were dispatched and no changes were made.", "warning")
        return redirect(url_for("parts_order_detail", email=email))

    engineer = email_key(email)
    dispatch = None
    if dispatch_lines:
        dispatch = DispatchNote(engineer_email=engineer, picker_name=picker)
        db.session.add(dispatch)
        for item, qty in dispatch_lines:
            dispatch.items.append(DispatchItem(
                part_number=item.part_number,
                description=item.description,
                quantity_sent=qty,
            ))
            item.quantity_sent = (item.quantity_sent or 0) + qty
    for item, wanted_flag in flag_changes:
        item.back_order = wanted_flag
    db.session.commit()

    if dispatch is not None:
        done = f"Dispatch recorded successfully. Picked by: {picker}."
        email_result = send_dispatch_email(engineer, dispatch.id)
        if email_result == "sent":
            flash(f"{done} The dispatch note was emailed to {engineer}.", "success")
        elif email_result == "not_configured":
            flash(f"{done} Email is not set up, so no dispatch note was emailed.", "warning")
        else:
            flash(f"{done} The dispatch note email could not be sent.", "warning")
    if flag_changes:
        flash("Back order flags updated.", "info")
    return redirect(url_for("parts_order_detail", email=email))


@app.route("/admin/parts_order_detail/<email>", methods=["GET", "POST"])
def parts_order_detail(email):
    if request.method == "POST":
        return record_dispatch(email)
    return render_order_detail(email)


@app.route("/admin/cancel_order_item/<int:item_id>", methods=["POST"])
def cancel_order_item(item_id: int):
    form_email = request.form.get("email", "").strip()
    item = db.session.get(PartsOrderItem, item_id)
    if item is None:
        flash("That item had already been removed from the order.", "info")
        if form_email:
            return redirect(url_for("parts_order_detail", email=form_email))
        return redirect(url_for("parts_orders_list"))

    order = item.order
    engineer_email = form_email or (order.email if order is not None else "")
    part_number = item.part_number

    db.session.delete(item)
    db.session.flush()
    if order is not None and PartsOrderItem.query.filter_by(order_id=order.id).count() == 0:
        db.session.delete(order)
    db.session.commit()

    flash(f"Removed item {part_number} from the order.", "success")
    if engineer_email:
        return redirect(url_for("parts_order_detail", email=engineer_email))
    return redirect(url_for("parts_orders_list"))


# -- Dispatch history --------------------------------------------------------------

@app.route("/admin/dispatched_orders")
def dispatched_orders():
    engineer = email_key(request.args.get("engineer"))
    page = request.args.get("page", 1, type=int) or 1

    query = DispatchNote.query
    if engineer:
        query = query.filter(func.lower(DispatchNote.engineer_email) == engineer)
    total = query.count()
    pages = max(1, math.ceil(total / DISPATCH_PAGE_SIZE))
    page = min(max(page, 1), pages)
    dispatches = (
        query.options(selectinload(DispatchNote.items))
        .order_by(DispatchNote.date.desc(), DispatchNote.id.desc())
        .offset((page - 1) * DISPATCH_PAGE_SIZE)
        .limit(DISPATCH_PAGE_SIZE)
        .all()
    )
    return render_template(
        "dispatched_orders.html",
        dispatches=dispatches,
        engineer=engineer,
        page=page,
        pages=pages,
        total=total,
    )


@app.route("/admin/dispatch_note/<int:dispatch_id>")
def view_dispatch_note(dispatch_id: int):
    dispatch = db.session.get(DispatchNote, dispatch_id)
    if dispatch is None:
        abort(404)
    sent_items = DispatchItem.query.filter_by(dispatch_note_id=dispatch_id).order_by(DispatchItem.id.asc()).all()
    back_orders = get_back_orders(dispatch.engineer_email)
    return render_template(
        "dispatch_note.html",
        dispatch=dispatch,
        sent_items=sent_items,
        back_orders=back_orders,
        generated_at=datetime.utcnow(),
        auto_print=request.args.get("print") == "1",
    )


# -- Catalogue manager ------------------------------------------------------------

def render_catalogue(add_values=None, status=200):
    search_query = request.args.get("search", "").strip()
    category_filter = request.args.get("category", "").strip()

    csv_content = load_catalogue_text()
    if csv_content is None:
        flash("Could not load the catalogue from GitHub. Please try again in a minute.", "error")
        all_parts = []
    else:
        all_parts = parse_csv_content(csv_content)

    # Codes are not always unique, so each row also carries which copy it is.
    seen = {}
    for part in all_parts:
        part["occurrence"] = seen.get(part["product_code"], 0)
        seen[part["product_code"]] = part["occurrence"] + 1

    parts = all_parts
    if search_query:
        needle = search_query.lower()
        parts = [
            p for p in parts
            if needle in p["product_code"].lower()
            or needle in p["description"].lower()
            or needle in p["make"].lower()
            or needle in p["manufacturer"].lower()
        ]
    if category_filter:
        parts = [p for p in parts if p["category"].lower() == category_filter.lower()]

    categories = sorted({p["category"] for p in all_parts if p["category"]}, key=str.lower)
    return render_template(
        "catalogue_manager.html",
        parts=parts,
        total_parts=len(all_parts),
        categories=categories,
        search_query=search_query,
        category_filter=category_filter,
        can_edit=bool(GITHUB_TOKEN),
        add_values=add_values or {},
        max_code_length=MAX_CODE_LENGTH,
        max_field_length=MAX_FIELD_LENGTH,
    ), status


@app.route("/admin/catalogue")
def catalogue_manager():
    return render_catalogue()


@app.route("/admin/catalogue/part", methods=["POST"])
def add_part():
    new_part = {key: clean_text(request.form.get(key, "")) for key in PART_KEYS}
    code = new_part["product_code"]

    problem = None
    if not code:
        problem = "Product code is required."
    elif len(code) > MAX_CODE_LENGTH:
        problem = f"Product code is too long (maximum {MAX_CODE_LENGTH} characters)."
    elif any(len(value) > MAX_FIELD_LENGTH for value in new_part.values()):
        problem = f"Each field can be at most {MAX_FIELD_LENGTH} characters."
    if problem:
        flash(problem, "error")
        return render_catalogue(add_values=new_part, status=400)

    def apply(parts):
        for part in parts:
            if part["product_code"].lower() == code.lower():
                raise CatalogueChangeRefused(f"Part {part['product_code']} already exists.", 409)
        parts.append(dict(new_part))
        parts.sort(key=lambda p: p["product_code"])

    ok, message, status = change_catalogue(apply, f"Add new part: {code}")
    if not ok:
        flash(f"Could not add part {code}: {message}", "error")
        return render_catalogue(add_values=new_part, status=status)
    flash(f"Successfully added part: {code}. The ordering portal shows it after its next update (usually a few minutes).", "success")
    return redirect(url_for("catalogue_manager"))


@app.route("/admin/catalogue/part/<path:product_code>", methods=["PUT", "DELETE"])
def update_or_delete_part(product_code):
    data = request.get_json(silent=True) or {}
    if not isinstance(data, dict):
        return jsonify(success=False, message="Unexpected request."), 400
    # The page also sends the code in the body, which avoids any URL-encoding issues.
    code = clean_text(data.get("product_code") or product_code)
    occurrence = non_negative_int(data.get("occurrence"), 0)

    if request.method == "DELETE":
        expected_description = data.get("description")

        def apply_delete(parts):
            index = find_part_index(parts, code, occurrence)
            if expected_description is not None and clean_text(parts[index]["description"]) != clean_text(expected_description):
                raise CatalogueChangeRefused(
                    f"Part {code} was changed by someone else after this page was loaded. "
                    "Reload the page and try again.", 409, retry=True)
            parts.pop(index)

        ok, message, status = change_catalogue(apply_delete, f"Delete part: {code}")
        return jsonify(success=ok, message=f"Deleted part {code}." if ok else message), status

    # PUT: {"field": ..., "value": ..., "original": ...}; older pages send {"description": "..."}
    expected = {}
    if "field" in data:
        field = data.get("field")
        if field not in EDITABLE_FIELDS:
            return jsonify(success=False, message="That field cannot be edited."), 400
        updates = {field: data.get("value", "")}
        if "original" in data:
            expected[field] = data.get("original")
    else:
        updates = {key: value for key, value in data.items() if key in EDITABLE_FIELDS}
    if not updates:
        return jsonify(success=False, message="Nothing to update."), 400

    cleaned = {field: clean_text(value) for field, value in updates.items()}
    for field, value in cleaned.items():
        if len(value) > MAX_FIELD_LENGTH:
            return jsonify(success=False, message=f"{field.title()} can be at most {MAX_FIELD_LENGTH} characters."), 400

    def apply_update(parts):
        part = parts[find_part_index(parts, code, occurrence)]
        for field, original in expected.items():
            # Both sides cleaned alike: stored values can hold a tab (2SI/AB1/295 does).
            if clean_text(part.get(field, "")) != clean_text(original):
                raise CatalogueChangeRefused(
                    f"The {field} of {code} was changed by someone else after this page was loaded. "
                    "Reload the page to see the latest version.", 409, retry=True)
        part.update(cleaned)

    ok, message, status = change_catalogue(apply_update, f"Update part: {code}")
    if ok and message == "Saved.":
        message = f"Saved {code}."
    return jsonify(success=ok, message=message, value=next(iter(cleaned.values()))), status


@app.route("/admin/catalogue/export")
def export_catalogue():
    csv_content = load_catalogue_text()
    if csv_content is None:
        flash("Could not load the catalogue from GitHub, so nothing was exported.", "error")
        return redirect(url_for("catalogue_manager"))
    # The byte-order mark makes Excel read the file as UTF-8.
    return Response(
        "﻿" + csv_content.lstrip("﻿"),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=parts_catalogue.csv"},
    )


# -- Legacy routes ------------------------------------------------------------------

@app.route("/admin/hidden-parts")
def hidden_parts_redirect():
    flash("The hidden parts feature has been upgraded to a full catalogue manager!", "info")
    return redirect(url_for("catalogue_manager"))


# -- Application initialisation -------------------------------------------------------

if __name__ == "__main__":
    with app.app_context():
        db.create_all()
    app.run(debug=True)
