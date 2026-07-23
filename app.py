import os
import re
import shutil
import sqlite3
import uuid
import zlib
from collections import deque
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from threading import Lock
from time import monotonic

import click
from flask import (
    Flask,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_socketio import SocketIO, disconnect, emit, join_room
from flask_wtf.csrf import CSRFError, CSRFProtect
from werkzeug.security import check_password_hash, generate_password_hash


BASE_DIR = Path(__file__).resolve().parent
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{4,20}$")
ALLOWED_USER_ROLES = frozenset({"USER", "ADMIN"})
ALLOWED_USER_STATUSES = frozenset({"ACTIVE", "DORMANT"})
ALLOWED_PRODUCT_STATUSES = frozenset({"ACTIVE", "BLOCKED", "DELETED"})
CHAT_RATE_LIMIT_COUNT = 10
CHAT_RATE_LIMIT_WINDOW_SECONDS = 10
GLOBAL_CHAT_ROOM = "chat:global"
MAX_PRODUCT_IMAGE_BYTES = 2 * 1024 * 1024
MAX_PRODUCT_IMAGE_DIMENSION = 8_000
MAX_PRODUCT_IMAGE_PIXELS = 20_000_000
PRODUCT_IMAGE_FILENAME_PATTERN = re.compile(r"^[0-9a-f]{32}\.(?:jpg|png)$")

_chat_rate_events = {}
_chat_rate_lock = Lock()


class ValidationError(ValueError):
    """Raised when untrusted input does not satisfy a server-side rule."""


def env_flag(name, default=False):
    value = os.environ.get(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def require_secret_key():
    secret_key = os.environ.get("SECRET_KEY")
    if secret_key is None:
        raise RuntimeError(
            "SECRET_KEY environment variable is required and must contain at least "
            "32 characters."
        )
    secret_key = secret_key.strip()
    if len(secret_key) < 32:
        raise RuntimeError(
            "SECRET_KEY environment variable is required and must contain at least "
            "32 characters."
        )
    return secret_key


app = Flask(__name__)
app.config.update(
    SECRET_KEY=require_secret_key(),
    DATABASE=os.environ.get("DATABASE_PATH", str(BASE_DIR / "market.db")),
    PRODUCT_IMAGE_DIR=os.environ.get(
        "PRODUCT_IMAGE_DIR", str(BASE_DIR / "instance" / "product_images")
    ),
    MAX_CONTENT_LENGTH=MAX_PRODUCT_IMAGE_BYTES + 64 * 1024,
    DEBUG=env_flag("FLASK_DEBUG", False),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=env_flag("SESSION_COOKIE_SECURE", False),
    PERMANENT_SESSION_LIFETIME=timedelta(minutes=30),
    WTF_CSRF_TIME_LIMIT=30 * 60,
    CONTENT_SECURITY_POLICY=os.environ.get(
        "CONTENT_SECURITY_POLICY",
        "default-src 'self'; "
        "script-src 'self' 'unsafe-inline' https://cdnjs.cloudflare.com; "
        "style-src 'self' 'unsafe-inline'; "
        "connect-src 'self' ws: wss:; "
        "img-src 'self' data:; "
        "object-src 'none'; base-uri 'self'; frame-ancestors 'none'",
    ),
)

csrf = CSRFProtect(app)
limiter = Limiter(key_func=get_remote_address, app=app, default_limits=[])
socketio = SocketIO(app, cors_allowed_origins=None)


def get_database_path():
    return Path(app.config["DATABASE"])


def get_db():
    db = getattr(g, "_database", None)
    if db is None:
        database_path = get_database_path()
        database_path.parent.mkdir(parents=True, exist_ok=True)
        db = g._database = sqlite3.connect(database_path)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys = ON")
    return db


@app.teardown_appcontext
def close_connection(exception):
    db = getattr(g, "_database", None)
    if db is not None:
        db.close()


SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS user (
        id TEXT PRIMARY KEY,
        username TEXT NOT NULL UNIQUE COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        bio TEXT NOT NULL DEFAULT '',
        role TEXT NOT NULL DEFAULT 'USER'
            CHECK (role IN ('USER', 'ADMIN')),
        status TEXT NOT NULL DEFAULT 'ACTIVE'
            CHECK (status IN ('ACTIVE', 'DORMANT')),
        balance INTEGER NOT NULL DEFAULT 100000
            CHECK (typeof(balance) = 'integer' AND balance >= 0),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS product (
        id TEXT PRIMARY KEY,
        title TEXT NOT NULL,
        description TEXT NOT NULL,
        price INTEGER NOT NULL
            CHECK (typeof(price) = 'integer' AND price > 0),
        image_filename TEXT,
        seller_id TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE'
            CHECK (status IN ('ACTIVE', 'BLOCKED', 'DELETED')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (seller_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS report (
        id TEXT PRIMARY KEY,
        reporter_id TEXT NOT NULL,
        target_user_id TEXT,
        target_product_id TEXT,
        reason TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'ACTIONED', 'DISMISSED')),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        resolved_at TEXT,
        CHECK (
            (target_user_id IS NOT NULL AND target_product_id IS NULL)
            OR
            (target_user_id IS NULL AND target_product_id IS NOT NULL)
        ),
        FOREIGN KEY (reporter_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT,
        FOREIGN KEY (target_user_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT,
        FOREIGN KEY (target_product_id) REFERENCES product(id)
            ON UPDATE CASCADE ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS chat_message (
        id TEXT PRIMARY KEY,
        sender_id TEXT NOT NULL,
        receiver_id TEXT,
        content TEXT NOT NULL CHECK (length(content) BETWEEN 1 AND 500),
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (sender_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT,
        FOREIGN KEY (receiver_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS transfer (
        id TEXT PRIMARY KEY,
        sender_id TEXT NOT NULL,
        receiver_id TEXT NOT NULL,
        amount INTEGER NOT NULL
            CHECK (typeof(amount) = 'integer' AND amount > 0),
        request_token TEXT NOT NULL UNIQUE,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        CHECK (sender_id <> receiver_id),
        FOREIGN KEY (sender_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT,
        FOREIGN KEY (receiver_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS admin_log (
        id TEXT PRIMARY KEY,
        admin_id TEXT NOT NULL,
        action TEXT NOT NULL,
        target_type TEXT NOT NULL,
        target_id TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        FOREIGN KEY (admin_id) REFERENCES user(id)
            ON UPDATE CASCADE ON DELETE RESTRICT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_product_seller ON product(seller_id)",
    "CREATE INDEX IF NOT EXISTS idx_product_status ON product(status)",
    "CREATE INDEX IF NOT EXISTS idx_product_created ON product(created_at)",
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_user_report
    ON report(reporter_id, target_user_id)
    WHERE status = 'PENDING' AND target_user_id IS NOT NULL
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS uq_pending_product_report
    ON report(reporter_id, target_product_id)
    WHERE status = 'PENDING' AND target_product_id IS NOT NULL
    """,
    "CREATE INDEX IF NOT EXISTS idx_report_target_user ON report(target_user_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_report_target_product ON report(target_product_id, status)",
    "CREATE INDEX IF NOT EXISTS idx_chat_sender ON chat_message(sender_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_chat_receiver ON chat_message(receiver_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_transfer_sender ON transfer(sender_id, created_at)",
    "CREATE INDEX IF NOT EXISTS idx_transfer_receiver ON transfer(receiver_id, created_at)",
)


def init_db():
    with app.app_context():
        db = get_db()
        for statement in SCHEMA_STATEMENTS:
            db.execute(statement)
        product_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(product)").fetchall()
        }
        if "image_filename" not in product_columns:
            db.execute("ALTER TABLE product ADD COLUMN image_filename TEXT")
        db.commit()


def backup_database():
    database_path = get_database_path()
    if not database_path.exists():
        return None

    backup_dir = BASE_DIR / "backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    backup_path = backup_dir / f"{database_path.stem}-before-stage2-{timestamp}.db"
    shutil.copy2(database_path, backup_path)
    return backup_path


def recreate_database():
    with app.app_context():
        db = g.pop("_database", None)
        if db is not None:
            db.close()

        backup_path = backup_database()
        database_path = get_database_path()
        if database_path.exists():
            database_path.unlink()
        init_db()
        return backup_path


@app.cli.command("recreate-db")
@click.option("--yes", is_flag=True, help="Confirm backup and database recreation.")
def recreate_db_command(yes):
    """Back up the current SQLite file and recreate the stage-2 schema."""
    if not yes:
        raise click.ClickException("Pass --yes to confirm database recreation.")
    backup_path = recreate_database()
    if backup_path:
        click.echo(f"Database backup: {backup_path}")
    click.echo(f"Database recreated: {get_database_path()}")


@app.cli.command("create-admin")
@click.option("--username", required=True, help="Admin username to create.")
@click.option("--password", required=True, help="Admin password to set.")
def create_admin_command(username, password):
    """Create an ACTIVE admin account from the command line."""
    init_db()
    with app.app_context():
        try:
            username = validate_username(username)
            password = validate_password(password)
        except ValidationError as error:
            raise click.ClickException(str(error))

        db = get_db()
        if db.execute(
            "SELECT id FROM user WHERE username = ?", (username,)
        ).fetchone():
            raise click.ClickException("이미 존재하는 사용자명입니다.")

        db.execute(
            """
            INSERT INTO user (id, username, password_hash, role, status)
            VALUES (?, ?, ?, 'ADMIN', 'ACTIVE')
            """,
            (str(uuid.uuid4()), username, generate_password_hash(password)),
        )
        db.commit()
        click.echo(f"Admin created: {username}")


def validate_text(value, field_name, min_length=1, max_length=255):
    if not isinstance(value, str):
        raise ValidationError(f"{field_name} 값의 형식이 올바르지 않습니다.")
    normalized = value.strip()
    if not min_length <= len(normalized) <= max_length:
        raise ValidationError(
            f"{field_name} 값은 {min_length}자 이상 {max_length}자 이하여야 합니다."
        )
    return normalized


def validate_username(value):
    username = validate_text(value, "사용자명", 4, 20)
    if not USERNAME_PATTERN.fullmatch(username):
        raise ValidationError("사용자명은 영문, 숫자, 밑줄만 사용할 수 있습니다.")
    return username


def validate_password(value):
    if not isinstance(value, str):
        raise ValidationError("비밀번호 값의 형식이 올바르지 않습니다.")
    password = value
    if not 8 <= len(password) <= 64:
        raise ValidationError("비밀번호 값은 8자 이상 64자 이하여야 합니다.")
    if not any(character.isalpha() for character in password) or not any(
        character.isdigit() for character in password
    ):
        raise ValidationError("비밀번호에는 영문과 숫자가 각각 하나 이상 필요합니다.")
    return password


def validate_integer(value, field_name, minimum, maximum):
    try:
        number = int(value)
    except (TypeError, ValueError) as error:
        raise ValidationError(f"{field_name} 값은 정수여야 합니다.") from error
    if not minimum <= number <= maximum:
        raise ValidationError(
            f"{field_name} 값은 {minimum} 이상 {maximum} 이하여야 합니다."
        )
    return number


def validate_uuid(value, field_name="ID"):
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError, AttributeError) as error:
        raise ValidationError(f"{field_name} 값의 형식이 올바르지 않습니다.") from error


def escape_like(value):
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def get_product_image_dir():
    return Path(app.config["PRODUCT_IMAGE_DIR"])


def validate_image_dimensions(width, height):
    if (
        width < 1
        or height < 1
        or width > MAX_PRODUCT_IMAGE_DIMENSION
        or height > MAX_PRODUCT_IMAGE_DIMENSION
        or width * height > MAX_PRODUCT_IMAGE_PIXELS
    ):
        raise ValidationError("상품 이미지의 크기가 허용 범위를 벗어났습니다.")


def get_png_dimensions(data):
    if not data.startswith(b"\x89PNG\r\n\x1a\n"):
        raise ValidationError("올바른 PNG 상품 이미지가 아닙니다.")

    position = 8
    seen_ihdr = False
    seen_idat = False
    while position + 12 <= len(data):
        chunk_length = int.from_bytes(data[position : position + 4], "big")
        chunk_type = data[position + 4 : position + 8]
        chunk_end = position + 12 + chunk_length
        if chunk_end > len(data):
            break
        chunk_data = data[position + 8 : position + 8 + chunk_length]
        stored_crc = int.from_bytes(
            data[position + 8 + chunk_length : chunk_end], "big"
        )
        if zlib.crc32(chunk_type + chunk_data) & 0xFFFFFFFF != stored_crc:
            break

        if not seen_ihdr:
            if chunk_type != b"IHDR" or chunk_length != 13:
                break
            seen_ihdr = True
            width = int.from_bytes(chunk_data[0:4], "big")
            height = int.from_bytes(chunk_data[4:8], "big")
        elif chunk_type == b"IHDR":
            break

        if chunk_type == b"IDAT":
            seen_idat = True
        if chunk_type == b"IEND":
            if chunk_length == 0 and seen_ihdr and seen_idat and chunk_end == len(data):
                return width, height
            break
        position = chunk_end

    raise ValidationError("올바른 PNG 상품 이미지가 아닙니다.")


def get_jpeg_dimensions(data):
    position = 2
    start_of_frame_markers = {
        0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF,
    }
    while position + 3 < len(data):
        if data[position] != 0xFF:
            position += 1
            continue
        while position < len(data) and data[position] == 0xFF:
            position += 1
        if position >= len(data):
            break
        marker = data[position]
        position += 1
        if marker in {0x01, 0xD8, 0xD9} or 0xD0 <= marker <= 0xD7:
            continue
        if position + 2 > len(data):
            break
        segment_length = int.from_bytes(data[position : position + 2], "big")
        if segment_length < 2 or position + segment_length > len(data):
            break
        if marker in start_of_frame_markers and segment_length >= 7:
            height = int.from_bytes(data[position + 3 : position + 5], "big")
            width = int.from_bytes(data[position + 5 : position + 7], "big")
            return width, height
        if marker == 0xDA:
            break
        position += segment_length
    raise ValidationError("올바른 JPEG 상품 이미지가 아닙니다.")


def validate_product_image(upload):
    if upload is None or not upload.filename:
        return None
    data = upload.stream.read(MAX_PRODUCT_IMAGE_BYTES + 1)
    if not data:
        raise ValidationError("상품 이미지 파일이 비어 있습니다.")
    if len(data) > MAX_PRODUCT_IMAGE_BYTES:
        raise ValidationError("상품 이미지는 2MB 이하여야 합니다.")

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        width, height = get_png_dimensions(data)
        validate_image_dimensions(width, height)
        return data, ".png"

    if data.startswith(b"\xff\xd8") and data.endswith(b"\xff\xd9"):
        width, height = get_jpeg_dimensions(data)
        validate_image_dimensions(width, height)
        return data, ".jpg"

    raise ValidationError("상품 이미지는 올바른 PNG 또는 JPEG 파일이어야 합니다.")


def store_product_image(upload):
    validated = validate_product_image(upload)
    if validated is None:
        return None
    data, suffix = validated
    image_dir = get_product_image_dir()
    image_dir.mkdir(parents=True, exist_ok=True)
    filename = f"{uuid.uuid4().hex}{suffix}"
    with (image_dir / filename).open("xb") as image_file:
        image_file.write(data)
    return filename


def remove_product_image(filename):
    if not filename or not PRODUCT_IMAGE_FILENAME_PATTERN.fullmatch(filename):
        return
    try:
        (get_product_image_dir() / filename).unlink(missing_ok=True)
    except OSError as error:
        app.logger.warning("Product image cleanup failed: %s", type(error).__name__)


def can_view_product(product, user):
    if product["status"] == "ACTIVE":
        return True
    if user is None or user["status"] != "ACTIVE":
        return False
    return product["seller_id"] == user["id"] or user["role"] == "ADMIN"


def get_product_or_404(product_id):
    try:
        normalized_product_id = validate_uuid(product_id, "상품 ID")
    except ValidationError:
        abort(404)
    product = get_db().execute(
        "SELECT * FROM product WHERE id = ?", (normalized_product_id,)
    ).fetchone()
    if product is None:
        abort(404)
    return product


def get_user_or_404(user_id):
    try:
        normalized_user_id = validate_uuid(user_id, "사용자 ID")
    except ValidationError:
        abort(404)
    user = get_db().execute(
        "SELECT * FROM user WHERE id = ?", (normalized_user_id,)
    ).fetchone()
    if user is None:
        abort(404)
    return user


def report_rate_limit_key():
    return session.get("user_id") or get_remote_address()


def private_chat_room(first_user_id, second_user_id):
    first, second = sorted((first_user_id, second_user_id))
    return f"chat:private:{first}:{second}"


def reset_chat_rate_limits():
    """Clear the single-process chat limiter, primarily between test runs."""
    with _chat_rate_lock:
        _chat_rate_events.clear()


def chat_rate_limit_allows(user_id):
    current_time = monotonic()
    cutoff = current_time - CHAT_RATE_LIMIT_WINDOW_SECONDS
    with _chat_rate_lock:
        events = _chat_rate_events.setdefault(user_id, deque())
        while events and events[0] <= cutoff:
            events.popleft()
        if len(events) >= CHAT_RATE_LIMIT_COUNT:
            return False
        events.append(current_time)
    return True


def get_active_socket_user():
    user = get_current_user()
    if user is None or user["status"] != "ACTIVE":
        return None
    return user


def validate_chat_message_data(data):
    if not isinstance(data, dict):
        raise ValidationError("메시지 값의 형식이 올바르지 않습니다.")
    return validate_text(data.get("content"), "메시지", 1, 500)


def build_chat_payload(message):
    return {
        "message_id": message["id"],
        "sender_id": message["sender_id"],
        "receiver_id": message["receiver_id"],
        "username": message["sender_username"],
        "content": message["content"],
        "created_at": message["created_at"],
    }


def store_chat_message(sender_id, receiver_id, content):
    message_id = str(uuid.uuid4())
    db = get_db()
    try:
        db.execute(
            """
            INSERT INTO chat_message (id, sender_id, receiver_id, content)
            VALUES (?, ?, ?, ?)
            """,
            (message_id, sender_id, receiver_id, content),
        )
        message = db.execute(
            """
            SELECT chat_message.id, chat_message.sender_id,
                   chat_message.receiver_id, chat_message.content,
                   chat_message.created_at,
                   user.username AS sender_username
            FROM chat_message
            JOIN user ON user.id = chat_message.sender_id
            WHERE chat_message.id = ?
            """,
            (message_id,),
        ).fetchone()
        db.commit()
    except sqlite3.DatabaseError:
        db.rollback()
        raise
    return message


def perform_transfer(sender_id, receiver_id, amount, current_password, request_token):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        sender = db.execute(
            """
            SELECT id, password_hash, status, balance
            FROM user
            WHERE id = ?
            """,
            (sender_id,),
        ).fetchone()
        receiver = db.execute(
            """
            SELECT id, status
            FROM user
            WHERE id = ?
            """,
            (receiver_id,),
        ).fetchone()

        if sender is None or sender["status"] != "ACTIVE":
            raise ValidationError("송금할 수 없는 사용자 상태입니다.")
        if receiver is None or receiver["status"] != "ACTIVE":
            raise ValidationError("활성 상태의 수신자에게만 송금할 수 있습니다.")
        if sender["id"] == receiver["id"]:
            raise ValidationError("자기 자신에게는 송금할 수 없습니다.")
        if not check_password_hash(sender["password_hash"], current_password):
            raise ValidationError("현재 비밀번호가 올바르지 않습니다.")
        if sender["balance"] < amount:
            raise ValidationError("보유 포인트가 부족합니다.")

        withdrawn = db.execute(
            """
            UPDATE user
            SET balance = balance - ?
            WHERE id = ? AND status = 'ACTIVE' AND balance >= ?
            """,
            (amount, sender["id"], amount),
        )
        deposited = db.execute(
            """
            UPDATE user
            SET balance = balance + ?
            WHERE id = ? AND status = 'ACTIVE'
            """,
            (amount, receiver["id"]),
        )
        if withdrawn.rowcount != 1 or deposited.rowcount != 1:
            raise ValidationError("송금 조건이 변경되어 요청을 처리할 수 없습니다.")

        transfer_id = str(uuid.uuid4())
        db.execute(
            """
            INSERT INTO transfer
                (id, sender_id, receiver_id, amount, request_token)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                transfer_id,
                sender["id"],
                receiver["id"],
                amount,
                request_token,
            ),
        )
        db.commit()
        return transfer_id
    except Exception:
        db.rollback()
        raise


def record_admin_action(db, admin_id, action, target_type, target_id):
    db.execute(
        """
        INSERT INTO admin_log (id, admin_id, action, target_type, target_id)
        VALUES (?, ?, ?, ?, ?)
        """,
        (str(uuid.uuid4()), admin_id, action, target_type, target_id),
    )


def apply_automatic_report_action(db, target_type, target, pending_count):
    if pending_count < 3:
        return False

    if target_type == "USER":
        if target["role"] == "ADMIN":
            return False
        updated = db.execute(
            """
            UPDATE user
            SET status = 'DORMANT'
            WHERE id = ? AND status = 'ACTIVE' AND role = 'USER'
            """,
            (target["id"],),
        )
        report_filter = "target_user_id"
    else:
        updated = db.execute(
            """
            UPDATE product
            SET status = 'BLOCKED', updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'ACTIVE'
            """,
            (target["id"],),
        )
        report_filter = "target_product_id"

    if updated.rowcount != 1:
        return False

    if report_filter == "target_user_id":
        db.execute(
            """
            UPDATE report
            SET status = 'ACTIONED', resolved_at = CURRENT_TIMESTAMP
            WHERE target_user_id = ? AND status = 'PENDING'
            """,
            (target["id"],),
        )
    else:
        db.execute(
            """
            UPDATE report
            SET status = 'ACTIONED', resolved_at = CURRENT_TIMESTAMP
            WHERE target_product_id = ? AND status = 'PENDING'
            """,
            (target["id"],),
        )
    return True


def submit_report(target_type, target_id, reason, reporter_id):
    db = get_db()
    db.execute("BEGIN IMMEDIATE")
    try:
        if target_type == "USER":
            target = db.execute(
                "SELECT id, role, status FROM user WHERE id = ?", (target_id,)
            ).fetchone()
            if target is None or target["status"] != "ACTIVE":
                raise ValidationError("신고 대상을 찾을 수 없습니다.")
            if target["id"] == reporter_id:
                raise ValidationError("자기 자신은 신고할 수 없습니다.")
            target_user_id = target["id"]
            target_product_id = None
        else:
            target = db.execute(
                """
                SELECT id, seller_id, status
                FROM product
                WHERE id = ?
                """,
                (target_id,),
            ).fetchone()
            if target is None or target["status"] != "ACTIVE":
                raise ValidationError("신고 대상을 찾을 수 없습니다.")
            if target["seller_id"] == reporter_id:
                raise ValidationError("자신의 상품은 신고할 수 없습니다.")
            target_user_id = None
            target_product_id = target["id"]

        db.execute(
            """
            INSERT INTO report
                (id, reporter_id, target_user_id, target_product_id, reason)
            VALUES (?, ?, ?, ?, ?)
            """,
            (
                str(uuid.uuid4()),
                reporter_id,
                target_user_id,
                target_product_id,
                reason,
            ),
        )

        if target_type == "USER":
            pending_count = db.execute(
                """
                SELECT COUNT(*)
                FROM report
                WHERE target_user_id = ? AND status = 'PENDING'
                """,
                (target["id"],),
            ).fetchone()[0]
        else:
            pending_count = db.execute(
                """
                SELECT COUNT(*)
                FROM report
                WHERE target_product_id = ? AND status = 'PENDING'
                """,
                (target["id"],),
            ).fetchone()[0]

        actioned = apply_automatic_report_action(
            db, target_type, target, pending_count
        )
        db.commit()
        return actioned
    except Exception:
        db.rollback()
        raise


def get_current_user():
    if hasattr(g, "current_user"):
        return g.current_user
    user_id = session.get("user_id")
    if not user_id:
        g.current_user = None
        return None
    g.current_user = get_db().execute(
        "SELECT * FROM user WHERE id = ?", (user_id,)
    ).fetchone()
    return g.current_user


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if get_current_user() is None:
            return redirect(url_for("login"))
        return view(*args, **kwargs)

    return wrapped_view


def active_user_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        user = get_current_user()
        if user is None:
            return redirect(url_for("login"))
        if user["status"] != "ACTIVE":
            abort(403)
        return view(*args, **kwargs)

    return wrapped_view


def admin_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        user = get_current_user()
        if user is None:
            return redirect(url_for("login"))
        if user["status"] != "ACTIVE" or user["role"] != "ADMIN":
            abort(403)
        return view(*args, **kwargs)

    return wrapped_view


ERROR_MESSAGES = {
    400: ("잘못된 요청", "요청을 처리할 수 없습니다."),
    403: ("접근 거부", "이 작업을 수행할 권한이 없습니다."),
    404: ("페이지 없음", "요청한 페이지를 찾을 수 없습니다."),
    413: ("파일 크기 초과", "업로드 파일이 허용된 크기를 초과했습니다."),
    429: ("요청 제한", "잠시 후 다시 시도해 주세요."),
    500: ("서버 오류", "요청 처리 중 오류가 발생했습니다."),
}


def render_error(status_code):
    title, message = ERROR_MESSAGES[status_code]
    return (
        render_template(
            "error.html", status_code=status_code, title=title, message=message
        ),
        status_code,
    )


@app.errorhandler(CSRFError)
def handle_csrf_error(error):
    return render_error(400)


@app.errorhandler(400)
def handle_bad_request(error):
    return render_error(400)


@app.errorhandler(403)
def handle_forbidden(error):
    return render_error(403)


@app.errorhandler(404)
def handle_not_found(error):
    return render_error(404)


@app.errorhandler(413)
def handle_request_entity_too_large(error):
    return render_error(413)


@app.errorhandler(429)
def handle_rate_limit(error):
    return render_error(429)


@app.errorhandler(500)
def handle_internal_error(error):
    app.logger.error("Unhandled server error: %s", type(error).__name__)
    return render_error(500)


@app.after_request
def add_security_headers(response):
    response.headers.setdefault(
        "Content-Security-Policy", app.config["CONTENT_SECURITY_POLICY"]
    )
    response.headers.setdefault("X-Frame-Options", "DENY")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    response.headers.setdefault(
        "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
    )
    if request.is_secure:
        response.headers.setdefault(
            "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
        )
    return response


@app.route("/")
def index():
    if get_current_user() is not None:
        return redirect(url_for("dashboard"))
    return render_template("index.html")


@app.route("/register", methods=["GET", "POST"])
@limiter.limit("3 per hour", methods=["POST"])
def register():
    if request.method == "POST":
        try:
            username = validate_username(request.form.get("username"))
            password = validate_password(request.form.get("password"))
            password_confirm = request.form.get("password_confirm")
            if password != password_confirm:
                raise ValidationError("비밀번호 확인이 일치하지 않습니다.")
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("register"))

        db = get_db()
        if db.execute(
            "SELECT id FROM user WHERE username = ?", (username,)
        ).fetchone():
            flash("이미 존재하는 사용자명입니다.")
            return redirect(url_for("register"))

        try:
            db.execute(
                "INSERT INTO user (id, username, password_hash) VALUES (?, ?, ?)",
                (str(uuid.uuid4()), username, generate_password_hash(password)),
            )
            db.commit()
        except sqlite3.IntegrityError:
            db.rollback()
            flash("회원가입 요청을 처리할 수 없습니다.")
            return redirect(url_for("register"))

        flash("회원가입이 완료되었습니다. 로그인 해주세요.")
        return redirect(url_for("login"))
    return render_template("register.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("5 per minute", methods=["POST"])
def login():
    if request.method == "POST":
        try:
            username = validate_username(request.form.get("username"))
            password = validate_password(request.form.get("password"))
        except ValidationError:
            user = None
        else:
            user = get_db().execute(
                "SELECT * FROM user WHERE username = ?", (username,)
            ).fetchone()

        if (
            user is not None
            and user["status"] == "ACTIVE"
            and check_password_hash(user["password_hash"], password)
        ):
            session.clear()
            session["user_id"] = user["id"]
            session.permanent = True
            flash("로그인 성공!")
            return redirect(url_for("dashboard"))

        flash("아이디 또는 비밀번호가 올바르지 않습니다.")
        return redirect(url_for("login"))
    return render_template("login.html")


@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    flash("로그아웃되었습니다.")
    return redirect(url_for("index"))


@app.route("/dashboard")
def dashboard():
    try:
        query = validate_text(request.args.get("q", ""), "검색어", 0, 50)
    except ValidationError as error:
        flash(str(error))
        return redirect(url_for("dashboard"))

    db = get_db()
    if query:
        like_query = f"%{escape_like(query)}%"
        products = db.execute(
            """
            SELECT *
            FROM product
            WHERE status = 'ACTIVE'
              AND (
                  title LIKE ? ESCAPE '\\'
                  OR description LIKE ? ESCAPE '\\'
              )
            ORDER BY created_at DESC, id ASC
            LIMIT 50
            """,
            (like_query, like_query),
        ).fetchall()
    else:
        products = db.execute(
            """
            SELECT *
            FROM product
            WHERE status = 'ACTIVE'
            ORDER BY created_at DESC, id ASC
            LIMIT 50
            """
        ).fetchall()
    return render_template(
        "dashboard.html", products=products, query=query, user=get_current_user()
    )


@app.route("/profile", methods=["GET", "POST"])
@active_user_required
def profile():
    db = get_db()
    current_user = get_current_user()
    if request.method == "POST":
        try:
            bio = validate_text(request.form.get("bio", ""), "소개글", 0, 500)
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("profile"))
        db.execute("UPDATE user SET bio = ? WHERE id = ?", (bio, current_user["id"]))
        db.commit()
        flash("프로필이 업데이트되었습니다.")
        return redirect(url_for("profile"))
    own_products = db.execute(
        """
        SELECT *
        FROM product
        WHERE seller_id = ?
        ORDER BY created_at DESC, id ASC
        """,
        (current_user["id"],),
    ).fetchall()
    transfers = db.execute(
        """
        SELECT transfer.id, transfer.sender_id, transfer.receiver_id,
               transfer.amount, transfer.created_at,
               sender.username AS sender_username,
               receiver.username AS receiver_username
        FROM transfer
        JOIN user AS sender ON sender.id = transfer.sender_id
        JOIN user AS receiver ON receiver.id = transfer.receiver_id
        WHERE transfer.sender_id = ? OR transfer.receiver_id = ?
        ORDER BY transfer.created_at DESC, transfer.id ASC
        LIMIT 50
        """,
        (current_user["id"], current_user["id"]),
    ).fetchall()
    return render_template(
        "profile.html", user=current_user, products=own_products, transfers=transfers
    )


@app.route("/password/change", methods=["GET", "POST"])
@active_user_required
def change_password():
    if request.method == "POST":
        try:
            current_password = validate_password(
                request.form.get("current_password")
            )
            new_password = validate_password(request.form.get("new_password"))
            new_password_confirm = request.form.get("new_password_confirm")
            if new_password != new_password_confirm:
                raise ValidationError("새 비밀번호 확인이 일치하지 않습니다.")
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("change_password"))

        user = get_current_user()
        if not check_password_hash(user["password_hash"], current_password):
            flash("현재 비밀번호가 올바르지 않습니다.")
            return redirect(url_for("change_password"))

        db = get_db()
        db.execute(
            "UPDATE user SET password_hash = ? WHERE id = ?",
            (generate_password_hash(new_password), user["id"]),
        )
        db.commit()
        session.clear()
        flash("비밀번호가 변경되었습니다. 다시 로그인해 주세요.")
        return redirect(url_for("login"))
    return render_template("change_password.html")


@app.route("/users")
@active_user_required
def users():
    try:
        query = validate_text(request.args.get("q", ""), "검색어", 0, 50)
    except ValidationError as error:
        flash(str(error))
        return redirect(url_for("users"))

    db = get_db()
    if query:
        public_users = db.execute(
            """
            SELECT id, username, bio
            FROM user
            WHERE status = 'ACTIVE' AND username LIKE ? ESCAPE '\\'
            ORDER BY username COLLATE NOCASE
            LIMIT 50
            """,
            (f"%{escape_like(query)}%",),
        ).fetchall()
    else:
        public_users = db.execute(
            """
            SELECT id, username, bio
            FROM user
            WHERE status = 'ACTIVE'
            ORDER BY username COLLATE NOCASE
            LIMIT 50
            """
        ).fetchall()
    return render_template("users.html", users=public_users, query=query)


@app.route("/user/<user_id>")
@active_user_required
def user_detail(user_id):
    try:
        normalized_user_id = validate_uuid(user_id, "사용자 ID")
    except ValidationError:
        abort(404)

    public_user = get_db().execute(
        """
        SELECT id, username, bio
        FROM user
        WHERE id = ? AND status = 'ACTIVE'
        """,
        (normalized_user_id,),
    ).fetchone()
    if public_user is None:
        abort(404)
    return render_template(
        "user_detail.html",
        public_user=public_user,
        current_user=get_current_user(),
    )


@app.route("/chat")
@active_user_required
def chat():
    messages = get_db().execute(
        """
        SELECT *
        FROM (
            SELECT chat_message.id, chat_message.sender_id,
                   chat_message.receiver_id, chat_message.content,
                   chat_message.created_at,
                   user.username AS sender_username
            FROM chat_message
            JOIN user ON user.id = chat_message.sender_id
            WHERE chat_message.receiver_id IS NULL
            ORDER BY chat_message.created_at DESC, chat_message.id DESC
            LIMIT 50
        ) AS recent_messages
        ORDER BY created_at ASC, id ASC
        """
    ).fetchall()
    return render_template(
        "chat.html",
        chat_mode="global",
        messages=messages,
        other_user=None,
    )


@app.route("/chat/<user_id>")
@active_user_required
def private_chat(user_id):
    current_user = get_current_user()
    try:
        normalized_user_id = validate_uuid(user_id, "사용자 ID")
    except ValidationError:
        abort(404)
    other_user = get_db().execute(
        "SELECT id, username FROM user WHERE id = ? AND status = 'ACTIVE'",
        (normalized_user_id,),
    ).fetchone()
    if other_user is None or other_user["id"] == current_user["id"]:
        abort(404)

    messages = get_db().execute(
        """
        SELECT *
        FROM (
            SELECT chat_message.id, chat_message.sender_id,
                   chat_message.receiver_id, chat_message.content,
                   chat_message.created_at,
                   user.username AS sender_username
            FROM chat_message
            JOIN user ON user.id = chat_message.sender_id
            WHERE (
                chat_message.sender_id = ? AND chat_message.receiver_id = ?
            ) OR (
                chat_message.sender_id = ? AND chat_message.receiver_id = ?
            )
            ORDER BY chat_message.created_at DESC, chat_message.id DESC
            LIMIT 50
        ) AS recent_messages
        ORDER BY created_at ASC, id ASC
        """,
        (
            current_user["id"],
            other_user["id"],
            other_user["id"],
            current_user["id"],
        ),
    ).fetchall()
    return render_template(
        "chat.html",
        chat_mode="private",
        messages=messages,
        other_user=other_user,
    )


@app.route("/transfer", methods=["GET", "POST"])
@active_user_required
@limiter.limit(
    "10 per minute", key_func=report_rate_limit_key, methods=["POST"]
)
def transfer():
    current_user = get_current_user()
    if request.method == "POST":
        try:
            receiver_id = validate_uuid(
                request.form.get("receiver_id"), "수신자 ID"
            )
            amount = validate_integer(
                request.form.get("amount"), "송금액", 1, 1_000_000
            )
            current_password = validate_password(
                request.form.get("current_password")
            )
            request_token = validate_uuid(
                request.form.get("request_token"), "요청 토큰"
            )
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("transfer"))

        try:
            perform_transfer(
                current_user["id"],
                receiver_id,
                amount,
                current_password,
                request_token,
            )
        except sqlite3.IntegrityError:
            flash("이미 처리된 송금 요청입니다.")
            return redirect(url_for("transfer"))
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("transfer"))
        except sqlite3.DatabaseError as error:
            app.logger.error("Transfer transaction failed: %s", type(error).__name__)
            flash("송금 요청을 처리할 수 없습니다.")
            return redirect(url_for("transfer"))

        flash("포인트 송금이 완료되었습니다.")
        return redirect(url_for("profile"))

    recipients = get_db().execute(
        """
        SELECT id, username
        FROM user
        WHERE status = 'ACTIVE' AND id <> ?
        ORDER BY username COLLATE NOCASE
        """,
        (current_user["id"],),
    ).fetchall()
    return render_template(
        "transfer.html",
        user=current_user,
        recipients=recipients,
        request_token=str(uuid.uuid4()),
    )


@app.route("/product/new", methods=["GET", "POST"])
@active_user_required
def new_product():
    if request.method == "POST":
        try:
            title = validate_text(request.form.get("title"), "제목", 2, 100)
            description = validate_text(
                request.form.get("description"), "설명", 1, 2000
            )
            price = validate_integer(
                request.form.get("price"), "가격", 1, 100_000_000
            )
            image_filename = store_product_image(request.files.get("image"))
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("new_product"))

        db = get_db()
        try:
            db.execute(
                """
                INSERT INTO product
                    (id, title, description, price, image_filename, seller_id)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    str(uuid.uuid4()),
                    title,
                    description,
                    price,
                    image_filename,
                    get_current_user()["id"],
                ),
            )
            db.commit()
        except Exception:
            db.rollback()
            remove_product_image(image_filename)
            raise
        flash("상품이 등록되었습니다.")
        return redirect(url_for("dashboard"))
    return render_template("new_product.html")


@app.route("/product/<product_id>")
def view_product(product_id):
    db = get_db()
    product = get_product_or_404(product_id)
    user = get_current_user()
    is_owner = user is not None and product["seller_id"] == user["id"]
    if not can_view_product(product, user):
        abort(404)
    seller = db.execute(
        "SELECT id, username, bio FROM user WHERE id = ?", (product["seller_id"],)
    ).fetchone()
    return render_template(
        "view_product.html",
        product=product,
        seller=seller,
        is_owner=is_owner,
        current_user=user,
    )


@app.route("/product/<product_id>/image")
def product_image(product_id):
    product = get_product_or_404(product_id)
    if not can_view_product(product, get_current_user()):
        abort(404)
    filename = product["image_filename"]
    if not filename or not PRODUCT_IMAGE_FILENAME_PATTERN.fullmatch(filename):
        abort(404)
    mimetype = "image/png" if filename.endswith(".png") else "image/jpeg"
    return send_from_directory(
        get_product_image_dir(),
        filename,
        mimetype=mimetype,
        conditional=True,
        max_age=3600,
    )


@app.route("/product/<product_id>/edit", methods=["GET", "POST"])
@active_user_required
def edit_product(product_id):
    product = get_product_or_404(product_id)
    if product["seller_id"] != get_current_user()["id"]:
        abort(403)
    if product["status"] == "DELETED":
        abort(404)

    if request.method == "POST":
        new_image_filename = None
        try:
            title = validate_text(request.form.get("title"), "제목", 2, 100)
            description = validate_text(
                request.form.get("description"), "설명", 1, 2000
            )
            price = validate_integer(
                request.form.get("price"), "가격", 1, 100_000_000
            )
            new_image_filename = store_product_image(request.files.get("image"))
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for("edit_product", product_id=product["id"]))

        db = get_db()
        image_filename = new_image_filename or product["image_filename"]
        try:
            db.execute(
                """
                UPDATE product
                SET title = ?, description = ?, price = ?, image_filename = ?,
                    updated_at = CURRENT_TIMESTAMP
                WHERE id = ? AND seller_id = ?
                """,
                (
                    title,
                    description,
                    price,
                    image_filename,
                    product["id"],
                    get_current_user()["id"],
                ),
            )
            db.commit()
        except Exception:
            db.rollback()
            remove_product_image(new_image_filename)
            raise
        if new_image_filename:
            remove_product_image(product["image_filename"])
        flash("상품이 수정되었습니다.")
        return redirect(url_for("view_product", product_id=product["id"]))
    return render_template("edit_product.html", product=product)


@app.route("/product/<product_id>/delete", methods=["POST"])
@active_user_required
def delete_product(product_id):
    product = get_product_or_404(product_id)
    if product["seller_id"] != get_current_user()["id"]:
        abort(403)

    if product["status"] != "DELETED":
        db = get_db()
        db.execute(
            """
            UPDATE product
            SET status = 'DELETED', updated_at = CURRENT_TIMESTAMP
            WHERE id = ? AND seller_id = ?
            """,
            (product["id"], get_current_user()["id"]),
        )
        db.commit()
        flash("상품이 삭제되었습니다.")
    return redirect(url_for("profile"))


@app.route("/report")
@active_user_required
def report_index():
    return redirect(url_for("users"))


def handle_report_request(target_type, target_id, target_name, redirect_endpoint):
    if get_current_user()["role"] == "ADMIN":
        abort(403)

    if request.method == "POST":
        try:
            reason = validate_text(request.form.get("reason"), "신고 사유", 10, 500)
            actioned = submit_report(
                target_type, target_id, reason, get_current_user()["id"]
            )
        except ValidationError as error:
            flash(str(error))
            return redirect(url_for(redirect_endpoint, **{f"{target_type.lower()}_id": target_id}))
        except sqlite3.IntegrityError:
            flash("같은 대상에 처리 중인 신고가 이미 있습니다.")
            return redirect(url_for(redirect_endpoint, **{f"{target_type.lower()}_id": target_id}))
        except sqlite3.DatabaseError as error:
            app.logger.error("Report transaction failed: %s", type(error).__name__)
            flash("신고 요청을 처리할 수 없습니다.")
            return redirect(url_for(redirect_endpoint, **{f"{target_type.lower()}_id": target_id}))

        if actioned:
            flash("신고가 접수되어 자동 조치되었습니다.")
        else:
            flash("신고가 접수되었습니다.")
        return redirect(url_for("dashboard"))

    return render_template(
        "report.html",
        target_type=target_type,
        target_id=target_id,
        target_name=target_name,
    )


@app.route("/report/user/<user_id>", methods=["GET", "POST"])
@active_user_required
@limiter.limit("5 per hour", key_func=report_rate_limit_key, methods=["POST"])
def report_user(user_id):
    target = get_user_or_404(user_id)
    if target["status"] != "ACTIVE":
        abort(404)
    return handle_report_request(
        "USER", target["id"], target["username"], "report_user"
    )


@app.route("/report/product/<product_id>", methods=["GET", "POST"])
@active_user_required
@limiter.limit("5 per hour", key_func=report_rate_limit_key, methods=["POST"])
def report_product(product_id):
    target = get_product_or_404(product_id)
    if target["status"] != "ACTIVE":
        abort(404)
    return handle_report_request(
        "PRODUCT", target["id"], target["title"], "report_product"
    )


@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    managed_users = db.execute(
        """
        SELECT id, username, role, status, created_at
        FROM user
        ORDER BY username COLLATE NOCASE
        """
    ).fetchall()
    managed_products = db.execute(
        """
        SELECT product.id, product.title, product.status, product.updated_at,
               user.username AS seller_username
        FROM product
        JOIN user ON user.id = product.seller_id
        ORDER BY product.created_at DESC, product.id ASC
        """
    ).fetchall()
    managed_reports = db.execute(
        """
        SELECT report.id, report.reason, report.status, report.created_at,
               report.resolved_at, reporter.username AS reporter_username,
               target_user.username AS target_username,
               target_product.title AS target_product_title
        FROM report
        JOIN user AS reporter ON reporter.id = report.reporter_id
        LEFT JOIN user AS target_user ON target_user.id = report.target_user_id
        LEFT JOIN product AS target_product
               ON target_product.id = report.target_product_id
        ORDER BY report.created_at DESC, report.id ASC
        """
    ).fetchall()
    managed_transfers = db.execute(
        """
        SELECT transfer.id, transfer.amount, transfer.created_at,
               sender.username AS sender_username,
               receiver.username AS receiver_username
        FROM transfer
        JOIN user AS sender ON sender.id = transfer.sender_id
        JOIN user AS receiver ON receiver.id = transfer.receiver_id
        ORDER BY transfer.created_at DESC, transfer.id ASC
        """
    ).fetchall()
    admin_logs = db.execute(
        """
        SELECT admin_log.action, admin_log.target_type, admin_log.target_id,
               admin_log.created_at, user.username AS admin_username
        FROM admin_log
        JOIN user ON user.id = admin_log.admin_id
        ORDER BY admin_log.created_at DESC, admin_log.id ASC
        LIMIT 100
        """
    ).fetchall()
    return render_template(
        "admin.html",
        users=managed_users,
        products=managed_products,
        reports=managed_reports,
        transfers=managed_transfers,
        admin_logs=admin_logs,
    )


@app.route("/admin/user/<user_id>/update", methods=["POST"])
@admin_required
def admin_update_user(user_id):
    target = get_user_or_404(user_id)
    role = request.form.get("role", "")
    status = request.form.get("status", "")
    if role not in ALLOWED_USER_ROLES or status not in ALLOWED_USER_STATUSES:
        flash("허용되지 않은 사용자 역할 또는 상태입니다.")
        return redirect(url_for("admin"))

    current_admin = get_current_user()
    if target["id"] == current_admin["id"] and status == "DORMANT":
        flash("관리자는 자신의 계정을 휴면 처리할 수 없습니다.")
        return redirect(url_for("admin"))

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        current_target = db.execute(
            "SELECT id, role, status FROM user WHERE id = ?", (target["id"],)
        ).fetchone()
        if current_target is None:
            db.rollback()
            abort(404)

        removes_active_admin = (
            current_target["role"] == "ADMIN"
            and current_target["status"] == "ACTIVE"
            and (role != "ADMIN" or status != "ACTIVE")
        )
        if removes_active_admin:
            active_admin_count = db.execute(
                """
                SELECT COUNT(*)
                FROM user
                WHERE role = 'ADMIN' AND status = 'ACTIVE'
                """
            ).fetchone()[0]
            if active_admin_count <= 1:
                db.rollback()
                flash("최소 한 명의 활성 관리자 계정을 유지해야 합니다.")
                return redirect(url_for("admin"))

        db.execute(
            "UPDATE user SET role = ?, status = ? WHERE id = ?",
            (role, status, current_target["id"]),
        )
        record_admin_action(
            db, current_admin["id"], "USER_UPDATE", "USER", current_target["id"]
        )
        db.commit()
    except sqlite3.DatabaseError as error:
        db.rollback()
        app.logger.error("Admin user update failed: %s", type(error).__name__)
        flash("사용자 변경 요청을 처리할 수 없습니다.")
        return redirect(url_for("admin"))

    flash("사용자 상태가 변경되었습니다.")
    return redirect(url_for("admin"))


@app.route("/admin/product/<product_id>/status", methods=["POST"])
@admin_required
def admin_update_product_status(product_id):
    product = get_product_or_404(product_id)
    status = request.form.get("status", "")
    if status not in ALLOWED_PRODUCT_STATUSES:
        flash("허용되지 않은 상품 상태입니다.")
        return redirect(url_for("admin"))

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        db.execute(
            """
            UPDATE product
            SET status = ?, updated_at = CURRENT_TIMESTAMP
            WHERE id = ?
            """,
            (status, product["id"]),
        )
        record_admin_action(
            db,
            get_current_user()["id"],
            "PRODUCT_STATUS_UPDATE",
            "PRODUCT",
            product["id"],
        )
        db.commit()
    except sqlite3.DatabaseError as error:
        db.rollback()
        app.logger.error("Admin product update failed: %s", type(error).__name__)
        flash("상품 상태 변경을 처리할 수 없습니다.")
        return redirect(url_for("admin"))

    flash("상품 상태가 변경되었습니다.")
    return redirect(url_for("admin"))


@app.route("/admin/report/<report_id>/dismiss", methods=["POST"])
@admin_required
def admin_dismiss_report(report_id):
    try:
        normalized_report_id = validate_uuid(report_id, "신고 ID")
    except ValidationError:
        abort(404)

    db = get_db()
    try:
        db.execute("BEGIN IMMEDIATE")
        updated = db.execute(
            """
            UPDATE report
            SET status = 'DISMISSED', resolved_at = CURRENT_TIMESTAMP
            WHERE id = ? AND status = 'PENDING'
            """,
            (normalized_report_id,),
        )
        if updated.rowcount != 1:
            exists = db.execute(
                "SELECT id FROM report WHERE id = ?", (normalized_report_id,)
            ).fetchone()
            db.rollback()
            if exists is None:
                abort(404)
            flash("PENDING 신고만 기각할 수 있습니다.")
            return redirect(url_for("admin"))

        record_admin_action(
            db,
            get_current_user()["id"],
            "REPORT_DISMISS",
            "REPORT",
            normalized_report_id,
        )
        db.commit()
    except sqlite3.DatabaseError as error:
        db.rollback()
        app.logger.error("Admin report dismissal failed: %s", type(error).__name__)
        flash("신고 기각 요청을 처리할 수 없습니다.")
        return redirect(url_for("admin"))

    flash("신고를 DISMISSED 상태로 종료했습니다.")
    return redirect(url_for("admin"))


@socketio.on("connect")
def handle_socket_connect(auth=None):
    user = get_active_socket_user()
    if user is None:
        return False
    join_room(GLOBAL_CHAT_ROOM)
    return True


@socketio.on("send_global_message")
def handle_send_global_message(data):
    user = get_active_socket_user()
    if user is None:
        disconnect()
        return {"ok": False, "error": "authentication_required"}

    try:
        content = validate_chat_message_data(data)
    except ValidationError:
        return {"ok": False, "error": "invalid_message"}
    if not chat_rate_limit_allows(user["id"]):
        return {"ok": False, "error": "rate_limited"}

    try:
        message = store_chat_message(user["id"], None, content)
    except sqlite3.DatabaseError as error:
        app.logger.error("Global chat storage failed: %s", type(error).__name__)
        return {"ok": False, "error": "storage_failed"}

    emit("chat_message", build_chat_payload(message), to=GLOBAL_CHAT_ROOM)
    return {"ok": True, "message_id": message["id"]}


@socketio.on("join_private_chat")
def handle_join_private_chat(data):
    user = get_active_socket_user()
    if user is None:
        disconnect()
        return {"ok": False, "error": "authentication_required"}
    if not isinstance(data, dict):
        return {"ok": False, "error": "invalid_receiver"}

    try:
        receiver_id = validate_uuid(data.get("receiver_id"), "수신자 ID")
    except ValidationError:
        return {"ok": False, "error": "invalid_receiver"}
    receiver = get_db().execute(
        "SELECT id, status FROM user WHERE id = ?", (receiver_id,)
    ).fetchone()
    if (
        receiver is None
        or receiver["status"] != "ACTIVE"
        or receiver["id"] == user["id"]
    ):
        return {"ok": False, "error": "invalid_receiver"}

    join_room(private_chat_room(user["id"], receiver["id"]))
    return {"ok": True}


@socketio.on("send_private_message")
def handle_send_private_message(data):
    user = get_active_socket_user()
    if user is None:
        disconnect()
        return {"ok": False, "error": "authentication_required"}

    try:
        content = validate_chat_message_data(data)
        receiver_id = validate_uuid(data.get("receiver_id"), "수신자 ID")
    except ValidationError:
        return {"ok": False, "error": "invalid_message_or_receiver"}
    receiver = get_db().execute(
        "SELECT id, status FROM user WHERE id = ?", (receiver_id,)
    ).fetchone()
    if (
        receiver is None
        or receiver["status"] != "ACTIVE"
        or receiver["id"] == user["id"]
    ):
        return {"ok": False, "error": "invalid_receiver"}
    if not chat_rate_limit_allows(user["id"]):
        return {"ok": False, "error": "rate_limited"}

    try:
        message = store_chat_message(user["id"], receiver["id"], content)
    except sqlite3.DatabaseError as error:
        app.logger.error("Private chat storage failed: %s", type(error).__name__)
        return {"ok": False, "error": "storage_failed"}

    room = private_chat_room(user["id"], receiver["id"])
    join_room(room)
    emit("chat_message", build_chat_payload(message), to=room)
    return {"ok": True, "message_id": message["id"]}


@socketio.on("disconnect")
def handle_socket_disconnect(reason=None):
    # Rate-limit timestamps intentionally remain keyed by user so reconnecting
    # cannot reset the 10-second sending window.
    return None


if __name__ == "__main__":
    init_db()
    socketio.run(app, debug=app.config["DEBUG"])
