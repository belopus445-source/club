#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WEBPANEL — платная веб-панель преподавателя/кружка.
Кладётся на VPS рядом с sm.py (хаб). Открывается в браузере:
  http://194.87.237.188:8080

Запуск:  python3 webpanel.py
Файлы:   /root/downloads   (можно сменить через DOWNLOADS=/path)

ПОДПИСКИ (оплата пока вручную — админ активирует в админ-панели):
  Дешёвая  (basic):   10 руб/неделя, 25 руб/месяц
      базовые действия: просмотр экранов, замок, сообщения, звук, картинки,
      файлы, downloads. БЕЗ удалённого печатания, камеры, CMD и обновления.
  Дорогая  (premium): 20 руб/неделя, 50 руб/месяц
      всё из дешёвой + удалённое печатание (клавиатура/мышь), камера,
      выполнение CMD, обновление клиента. Ещё и кнопка админ-панели.
  Без активной подписки панель только смотрит список ПК/журнал.

АККАУНТЫ:
  * При ПЕРВОЙ регистрации спрашивается имя + придумается пароль
    (имя потом запоминается в браузере).
  * Дальше при входе нужен ТОЛЬКО пароль (имя подставляется из браузера;
    если пароль ни у кого не повторяется — сервер найдёт аккаунт сам).
  * ПЕРВЫЙ зарегистрированный аккаунт автоматически = владелец (admin)
    с Premium без срока. Он заходит в «Админ-панель» по кнопке,
    вводит пароль ещё раз (доп. проверка) и там назначает другим:
    подписку (нет/basic/premium), срок («до скольки оплачено»: дней или дату),
    роль (user/admin), удаляет аккаунты.
  * Пароли хранятся только хешами (pbkdf2), старый общий WEB_KEY убран.

Настройки можно переопределить переменными окружения:
  HUB_HOST, HUB_PORT, WEB_PORT, HUB_TOKEN, DOWNLOADS, WEBPANEL_DB,
  WEB_ADMIN_NAME + WEB_ADMIN_PASSWORD (заранее создать владельца).
"""

import hashlib
import hmac
import json
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from datetime import datetime
from http.cookies import SimpleCookie
from urllib.parse import urlparse, parse_qs, unquote, quote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ==================== НАСТРОЙКИ ====================
HUB_HOST = os.environ.get("HUB_HOST", "127.0.0.1")
HUB_PORT = int(os.environ.get("HUB_PORT", "9999"))
WEB_PORT = int(os.environ.get("WEB_PORT", "8080"))
HUB_TOKEN = os.environ.get("HUB_TOKEN", "Kruzhok2024_x9Kp2mNq7wRt4z")  # = SECRET_TOKEN в sm.py
DOWNLOADS = os.environ.get("DOWNLOADS", "/root/downloads")
DB_PATH = os.environ.get(
    "WEBPANEL_DB",
    os.path.join(os.path.dirname(os.path.abspath(__file__)),
                 "webpanel_users.db"))

SESSION_TTL = 30 * 86400      # обычная сессия входа (сек)
ADMIN_TTL = 600               # окно админ-панели после ввода пароля (сек)

PLANS = {
    "none":    {"label": "Нет подписки",        "week": 0,  "month": 0},
    "basic":   {"label": "Дешёвая (Basic)",     "week": 10, "month": 25},
    "premium": {"label": "Дорогая (Premium)",   "week": 20, "month": 50},
}
# Команды, доступные только в дорогой подписке
PREMIUM_ONLY_PREFIXES = ("KEY:", "MOUSE:", "EXEC:", "CAM:")

# ==================== СОСТОЯНИЕ ====================
state_lock = threading.Lock()
devices = []
frames = {}        # dev -> (jpeg, origW, origH)
camframes = {}     # dev -> jpeg
cam_seen = set()   # dev, от которых уже ловили кадры вебки (для лога 1 раз)
log_lines = []
hub_sock = None
hub_send_lock = threading.Lock()


def log(msg):
    ts = time.strftime("%H:%M:%S")
    with state_lock:
        log_lines.append(f"[{ts}] {msg}")
        if len(log_lines) > 80:
            del log_lines[:len(log_lines) - 80]
    print(f"[{ts}] {msg}")


# ==================== АККАУНТЫ / ПОДПИСКИ (БД) ====================
db_lock = threading.RLock()


def _db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


def _hash_pw(password, salt):
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"),
                               salt, 220_000).hex()


def init_db():
    with db_lock:
        conn = _db()
        try:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id         INTEGER PRIMARY KEY AUTOINCREMENT,
                    username   TEXT NOT NULL,
                    pw_hash    TEXT NOT NULL,
                    salt       TEXT NOT NULL,
                    role       TEXT NOT NULL DEFAULT 'user',
                    plan       TEXT NOT NULL DEFAULT 'none',
                    sub_until  INTEGER,
                    created_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS sessions (
                    token_hash  TEXT PRIMARY KEY,
                    user_id     INTEGER NOT NULL,
                    expires_at  INTEGER NOT NULL,
                    admin_until INTEGER NOT NULL DEFAULT 0
                );
                """)
            conn.commit()
            # Необязательный заранее созданный владелец из окружения
            name = os.environ.get("WEB_ADMIN_NAME", "").strip()
            pw = os.environ.get("WEB_ADMIN_PASSWORD", "")
            if name and pw:
                row = conn.execute(
                    "SELECT id FROM users WHERE lower(username)=lower(?)",
                    (name,)).fetchone()
                if not row:
                    salt = secrets.token_bytes(16)
                    conn.execute(
                        "INSERT INTO users(username,pw_hash,salt,role,plan,"
                        "sub_until,created_at) VALUES(?,?,?,?,?,NULL,?)",
                        (name, _hash_pw(pw, salt), salt.hex(),
                         "admin", "premium", int(time.time())))
                    conn.commit()
                    log(f"👤 Создан владелец из окружения: {name}")
        finally:
            conn.close()


def count_users():
    with db_lock:
        conn = _db()
        try:
            return conn.execute("SELECT COUNT(*) c FROM users").fetchone()["c"]
        finally:
            conn.close()


def get_user_by_name(username):
    if not username:
        return None
    with db_lock:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT * FROM users WHERE lower(username)=lower(?)",
                (username.strip(),)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def get_user_by_id(user_id):
    with db_lock:
        conn = _db()
        try:
            row = conn.execute("SELECT * FROM users WHERE id=?",
                               (user_id,)).fetchone()
            return dict(row) if row else None
        finally:
            conn.close()


def all_users():
    with db_lock:
        conn = _db()
        try:
            return [dict(r) for r in conn.execute(
                "SELECT * FROM users ORDER BY id").fetchall()]
        finally:
            conn.close()


def count_admins():
    with db_lock:
        conn = _db()
        try:
            return conn.execute(
                "SELECT COUNT(*) c FROM users WHERE role='admin'"
            ).fetchone()["c"]
        finally:
            conn.close()


def create_user(username, password):
    """Создаёт аккаунт. Первый в системе = владелец(admin)+Premium без срока."""
    salt = secrets.token_bytes(16)
    with db_lock:
        conn = _db()
        try:
            first = conn.execute(
                "SELECT COUNT(*) c FROM users").fetchone()["c"] == 0
            role = "admin" if first else "user"
            plan = "premium" if first else "none"
            sub_until = None      # у владельца — без срока
            cur = conn.execute(
                "INSERT INTO users(username,pw_hash,salt,role,plan,sub_until,"
                "created_at) VALUES(?,?,?,?,?,?,?)",
                (username, _hash_pw(password, salt), salt.hex(),
                 role, plan, sub_until, int(time.time())))
            conn.commit()
            return get_user_by_id(cur.lastrowid)
        finally:
            conn.close()


def verify_password(user, password):
    if not user or password is None:
        return False
    try:
        calc = _hash_pw(str(password), bytes.fromhex(user["salt"]))
    except Exception:
        return False
    return hmac.compare_digest(calc, user["pw_hash"])


def is_active(user):
    """Активна ли подписка. Владелец(admin) активен всегда."""
    if not user:
        return False
    if user.get("role") == "admin":
        return True
    if user.get("plan") not in ("basic", "premium"):
        return False
    if user.get("sub_until") is None:      # оплачено без срока
        return True
    return int(user["sub_until"]) > int(time.time())


def features_for(user):
    act = is_active(user)
    premium = bool(user) and act and (
        user.get("role") == "admin" or user.get("plan") == "premium")
    return {
        "active": act,
        "remoteTyping": premium,   # удалённое печатание: KEY:/MOUSE:
        "exec": premium,           # CMD: EXEC:
        "camera": premium,         # CAM:
        "update": premium,         # обновление клиента
        "adminPanel": bool(user) and (
            user.get("role") == "admin"
            or (act and user.get("plan") == "premium")),
    }


def public_user(user, session=None):
    if not user:
        return None
    return {
        "id": user["id"],
        "username": user["username"],
        "role": user.get("role", "user"),
        "plan": user.get("plan", "none"),
        "planLabel": PLANS.get(user.get("plan", "none"),
                               PLANS["none"])["label"],
        "sub_until": user.get("sub_until"),
        "created_at": user.get("created_at"),
        "active": is_active(user),
        "isAdmin": user.get("role") == "admin",
        "adminVerified": bool(session and session.get("admin_until")
                              and int(session["admin_until"]) > int(time.time())),
        "features": features_for(user),
    }


def create_session(user_id):
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = int(time.time())
    with db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM sessions WHERE expires_at < ?", (now,))
            conn.execute(
                "INSERT INTO sessions(token_hash,user_id,expires_at,"
                "admin_until) VALUES(?,?,?,0)",
                (token_hash, user_id, now + SESSION_TTL))
            conn.commit()
        finally:
            conn.close()
    return token


def get_session(token):
    """-> (user_dict, session_dict) или (None, None)."""
    if not token:
        return None, None
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    now = int(time.time())
    with db_lock:
        conn = _db()
        try:
            row = conn.execute(
                "SELECT u.*, s.expires_at AS s_expires, "
                "s.admin_until AS s_admin_until FROM sessions s "
                "JOIN users u ON u.id=s.user_id WHERE s.token_hash=?",
                (token_hash,)).fetchone()
            if not row:
                return None, None
            if int(row["s_expires"]) < now:
                conn.execute("DELETE FROM sessions WHERE token_hash=?",
                             (token_hash,))
                conn.commit()
                return None, None
            user = dict(row)
            session = {"expires_at": row["s_expires"],
                       "admin_until": row["s_admin_until"]}
            # лишние колонки сессии не нужны снаружи
            for k in ("s_expires", "s_admin_until"):
                user.pop(k, None)
            return user, session
        finally:
            conn.close()


def delete_session(token):
    if not token:
        return
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with db_lock:
        conn = _db()
        try:
            conn.execute("DELETE FROM sessions WHERE token_hash=?",
                         (token_hash,))
            conn.commit()
        finally:
            conn.close()


def mark_admin_verified(token):
    token_hash = hashlib.sha256(token.encode()).hexdigest()
    with db_lock:
        conn = _db()
        try:
            conn.execute(
                "UPDATE sessions SET admin_until=? WHERE token_hash=?",
                (int(time.time()) + ADMIN_TTL, token_hash))
            conn.commit()
        finally:
            conn.close()


def parse_until(value):
    """epoch / 'ГГГГ-ММ-ДД' / 'ДД.ММ.ГГГГ' -> epoch конца дня."""
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip()
    if re.fullmatch(r"\d{9,}", s):
        return int(s)
    for fmt in ("%Y-%m-%d", "%d.%m.%Y", "%Y-%m-%d %H:%M", "%d.%m.%Y %H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            return int(dt.timestamp()) + 86399
        except ValueError:
            continue
    raise ValueError("bad date")


try:
    init_db()
except Exception as e:
    print(f"[!] init_db: {e}")


# ==================== КЛИЕНТ К ХАБУ ====================

def hub_connect_loop():
    global hub_sock
    while True:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.connect((HUB_HOST, HUB_PORT))
            if s.recv(1024) == b"ROLE":
                s.sendall(b"ADMIN")
            if s.recv(1024) == b"AUTH":
                s.sendall(HUB_TOKEN.encode())
                if s.recv(1024) != b"OK":
                    log("Хаб отверг токен!")
                    time.sleep(15)
                    continue
            hub_sock = s
            log("✓ Подключено к хабу")
            s.sendall(b"GET_DEVICES\n")
            hub_listener(s)
        except Exception as e:
            log(f"Хаб недоступен: {e}")
        hub_sock = None
        with state_lock:
            devices.clear()
            frames.clear()
            camframes.clear()
            cam_seen.clear()
        time.sleep(5)


def hub_listener(s):
    buf = b""
    while True:
        data = s.recv(65536)
        if not data:
            break
        buf += data
        while True:
            nl = buf.find(b"\n")
            if nl == -1:
                if len(buf) > 8_000_000:
                    buf = b""
                break
            header = buf[:nl].decode('utf-8', errors='replace')

            if header.startswith("DEVICES:"):
                buf = buf[nl + 1:]
                try:
                    with state_lock:
                        devices[:] = json.loads(header[8:])
                except Exception:
                    pass
                continue

            # Парсим ВСЕ типы пакетов (включая AUDIO/CAMFRAME),
            # иначе бинарные payload'ы остаются в буфере → десинк
            mfr = re.match(r"^FROM:(.+):FRAME:(\d+)x(\d+):(\d+)$", header)
            mcm = re.match(r"^FROM:(.+):CAMFRAME:(\d+)x(\d+):(\d+)$", header)
            mt = re.match(r"^FROM:(.+):TEXT:(\d+)$", header)
            md = re.match(r"^FROM:(.+):FILE:(.+):(\d+)$", header)
            ma = re.match(r"^FROM:(.+):AUDIO:(\d+)$", header)

            if mfr:
                size = int(mfr.group(4))
            elif mcm:
                size = int(mcm.group(4))
            elif ma:
                size = int(ma.group(2))
            elif mt:
                size = int(mt.group(2))
            elif md:
                size = int(md.group(3))
            else:
                buf = buf[nl + 1:]
                continue

            need = nl + 1 + size
            if len(buf) < need:
                break
            payload = buf[nl + 1:need]
            buf = buf[need:]

            if mfr:
                with state_lock:
                    frames[mfr.group(1)] = (payload,
                                            int(mfr.group(2)), int(mfr.group(3)))
            elif mcm:
                with state_lock:
                    camframes[mcm.group(1)] = payload
                    first_cam = mcm.group(1) not in cam_seen
                    cam_seen.add(mcm.group(1))
                if first_cam:
                    log(f"📷 Вебка {mcm.group(1)}: кадры пошли "
                        f"({len(payload)} Б) — поток до панели доходит")
            elif ma:
                pass  # микрофон в веб-панели не слушаем — отбрасываем
            elif mt:
                log(f"[{mt.group(1)}] {payload.decode('utf-8', errors='replace')}")
            else:
                os.makedirs(DOWNLOADS, exist_ok=True)
                fn = os.path.basename(md.group(2).replace("\\", "/")) or "file"
                p = os.path.join(DOWNLOADS, fn)
                try:
                    with open(p, 'wb') as f:
                        f.write(payload)
                    log(f"📥 Файл от {md.group(1)}: downloads/{fn}")
                except Exception as e:
                    log(f"✗ Файл: {e}")


def hub_send(data):
    s = hub_sock
    if not s:
        return False
    try:
        with hub_send_lock:
            s.sendall(data.encode() if isinstance(data, str) else data)
        return True
    except Exception:
        return False


def hub_cmd(dev, cmd):
    return hub_send(f"CMD:{dev}:{cmd}\n")


def hub_push(dev, action, fname, blob):
    # Имя звука при этом поменяет сам сервер (sm.py: renamed_sound_name)
    return hub_send(f"PUSH:{dev}:{action}:{fname}:{len(blob)}\n".encode() + blob)


# ==================== HTML ====================

HTML = r"""<!DOCTYPE html>
<html lang="ru"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Кружок — панель</title>
<style>
*{box-sizing:border-box;margin:0;padding:0}
body{background:#0d0d14;color:#dfe4ff;font-family:Arial,sans-serif;padding:10px}
h2{color:#8899bb;font-size:15px;margin:14px 0 6px}
#login{max-width:460px;margin:30px auto}
#login input{width:100%;padding:12px;font-size:16px;background:#10101c;
  border:1px solid #2b3350;color:#dfe4ff;border-radius:6px;margin:10px 0}
.hint{color:#8899bb;font-size:12px;margin:6px 0;line-height:1.4}
a{color:#8ab4ff}
.tabs{display:flex;gap:4px;margin-top:10px}
.tabs button{flex:1;padding:12px;font-size:15px}
.tabs button.on{background:#26418f}
button,.btn{background:#2b3350;color:#dde3ff;border:0;border-radius:6px;
  padding:10px 12px;font-size:14px;cursor:pointer;margin:2px}
button:active{filter:brightness(1.3)}
button:disabled{opacity:.45;cursor:not-allowed}
.red{background:#7a1f1f}.green{background:#1f5c2e}.blue{background:#26418f}
.gray{background:#2b3350}.purple{background:#311b92}
#status{position:fixed;top:8px;right:10px;font-weight:bold;font-size:13px}
#mebar{background:#1e2438;border-radius:6px;padding:8px 10px;margin:4px 0;
  display:flex;gap:6px;align-items:center;flex-wrap:wrap}
#meInfo{color:#ffe066;font-size:13px;margin-right:auto;line-height:1.4}
.pc{background:#1e2438;border-radius:6px;padding:8px 10px;margin:4px 0;
  cursor:pointer;border:2px solid transparent}
.pc.sel{border-color:#4caf50}
.pc b{font-size:14px}.pc span{color:#8899bb;font-size:12px}
#acts{display:grid;grid-template-columns:1fr 1fr;gap:4px}
#acts button{padding:12px 4px;font-size:13px}
#log{background:#0b0b12;color:#9fe0a8;font:11px Consolas,monospace;
  padding:8px;border-radius:6px;height:150px;overflow-y:auto;white-space:pre-wrap}
#modal,#cammodal{display:none;position:fixed;inset:0;background:#000c;z-index:9;
  padding:8px;flex-direction:column}
#mimg,#cimg{flex:1;object-fit:contain;min-height:0;width:100%;
  background:#000;border:1px solid #333}
#modal .bar,#cammodal .bar{padding:6px;display:flex;gap:6px;
  align-items:center;flex-wrap:wrap}
#wall{display:none;position:fixed;inset:0;background:#000c;z-index:8;
  overflow-y:auto;padding:6px}
#wall .cell{display:inline-block;margin:3px;border:1px solid #333;
  vertical-align:top;text-align:center}
#wall img{display:block;max-width:320px}
#subBanner{display:none;background:#3d2c05;border:1px solid #8a6d1c;
  border-radius:6px;padding:10px;margin:6px 0;font-size:13px;line-height:1.5}
.prices{display:flex;gap:8px;margin:12px 0;flex-wrap:wrap}
.price{flex:1;min-width:190px;background:#1e2438;border:1px solid #2b3350;
  border-radius:8px;padding:10px;font-size:13px;line-height:1.5}
.price.prem{border-color:#8a6d1c}
.price b{font-size:15px}
.price .cost{color:#ffe066;font-weight:bold;font-size:16px}
#adminpanel{background:#181226;border:1px solid #311b92;border-radius:8px;
  padding:10px;margin:10px 0}
#adminpanel input,#adminpanel select{padding:7px;font-size:13px;background:#10101c;
  border:1px solid #2b3350;color:#dfe4ff;border-radius:6px;margin:2px}
.usr{background:#1e2438;border:1px solid #2b3350;border-radius:6px;
  padding:8px;margin:6px 0;font-size:13px;line-height:1.5}
.usr .days{width:70px}.usr .date{width:135px}
.err{color:#e57373;font-size:12px;margin-top:8px;min-height:16px}
</style></head><body>

<div id="login">
  <h2 style="text-align:center;font-size:20px">Панель кружка</h2>
  <div class="tabs">
    <button id="tabLogin" class="on" onclick="showTab('login')">Вход</button>
    <button id="tabReg" onclick="showTab('reg')">Регистрация</button>
  </div>

  <div id="loginForm">
    <div id="loginNameWrap" style="display:none">
      <input id="uname" placeholder="Имя (только если в этом браузере не сохранилось)">
    </div>
    <input id="key" type="password" placeholder="Пароль"
      onkeydown="if(event.key==='Enter')doLogin()">
    <button class="blue" style="width:100%" onclick="doLogin()">Войти</button>
    <div class="hint">Имя спрашивается только при регистрации и запоминается
      в этом браузере — потом нужен только пароль.
      <a href="#" onclick="toggleNameField(event)">Ввести / сменить имя</a></div>
  </div>

  <div id="regForm" style="display:none">
    <input id="rname" placeholder="Имя — спрашивается только при регистрации">
    <input id="rpass" type="password" placeholder="Пароль (придумайте при первом входе)">
    <input id="rpass2" type="password" placeholder="Пароль ещё раз"
      onkeydown="if(event.key==='Enter')doRegister()">
    <button class="green" style="width:100%" onclick="doRegister()">Создать аккаунт и войти</button>
    <div class="hint">Первый аккаунт на сервере автоматически становится
      владельцем (admin) с дорогой подпиской без срока.</div>
  </div>

  <div id="lerr" class="err"></div>

  <div class="prices">
    <div class="price">
      <b>Дешёвая подписка</b><br>
      <span class="cost">10 ₽/неделя</span> · <span class="cost">25 ₽/месяц</span><br>
      Просмотр экранов, замок, сообщения, звук, картинки, файлы.<br>
      ✖ без удалённого печатания, камеры, CMD и обновления.
    </div>
    <div class="price prem">
      <b>Дорогая подписка ⭐</b><br>
      <span class="cost">20 ₽/неделя</span> · <span class="cost">50 ₽/месяц</span><br>
      Всё из дешёвой + удалённое печатание (мышь/клавиатура), камера,
      CMD, обновление клиента и кнопка админ-панели.
    </div>
  </div>
  <div class="hint">Оплата пока вручную: оплатили владельцу — он назначит
    подписку и срок в админ-панели.</div>
</div>

<div id="app" style="display:none">
<div id="status">…</div>

<div id="mebar">
  <span id="meInfo">…</span>
  <button id="btnAdmin" class="purple" style="display:none"
    onclick="toggleAdmin()">🛡 Админ-панель</button>
  <button onclick="doLogout()">Выйти</button>
</div>

<div id="subBanner">
  <b id="subBannerTitle">Нет активной подписки</b><br>
  Дешёвая: <b>10 ₽/неделя</b> или <b>25 ₽/месяц</b> ·
  Дорогая: <b>20 ₽/неделя</b> или <b>50 ₽/месяц</b> (удалённое печатание и др.).<br>
  Оплатите и напишите владельцу — он активирует подписку в админ-панели.
</div>

<h2>КОМПЬЮТЕРЫ <small style="font-size:11px">(тап — выбрать)</small></h2>
<div id="pcs"></div>
<div>выбрано: <b id="sel" style="color:#ffe066">ничего</b></div>

<h2>ДЕЙСТВИЯ</h2>
<div id="acts">
  <button class="red" onclick="cmdSel('LOCK')">🔒 Блок выбран.</button>
  <button class="green" onclick="cmdSel('UNLOCK')">🔓 Разблок. выбран.</button>
  <button class="red" onclick="cmdAll('LOCK')">🔒 Блок ВСЕМ</button>
  <button class="green" onclick="cmdAll('UNLOCK')">🔓 Разблок ВСЕМ</button>
  <button class="blue" onclick="showImage()">🖼 Картинка на экран</button>
  <button onclick="cmdAll('HIDEIMG')">✖ Убрать картинку</button>
  <button class="blue" onclick="sendMsg()">💬 Сообщение</button>
  <button onclick="cmdAll('BEEP')">🔔 Сигнал</button>
  <button class="blue" onclick="sendSound()">🔊 Звук mp3/wav</button>
  <button id="btnExec" onclick="doCmd()">⌨ CMD 🔒</button>
  <button onclick="sendFile()">📤 Файл на ПК</button>
  <button onclick="getFile()">📥 Забрать файл</button>
  <button class="purple" onclick="openWall()">🖥 Стена экранов</button>
  <button onclick="stopStreams()">⏹ Стоп стримы</button>
  <button class="blue" onclick="openViewer(selDev())">⛶ Экран выбранного</button>
  <button id="btnCam" class="blue" onclick="openCam(selDev())">🎥 Камера 🔒</button>
  <button id="btnUpdate" class="purple" onclick="pickUpdate()">⬆ Обновить клиент 🔒</button>
  <button onclick="location.href='/dlist'">📁 Downloads</button>
</div>

<div id="adminpanel">
  <h2 style="margin-top:0">🛡 Полная админ-панель владельца</h2>
  <div id="adminGate">
    <div class="hint">Сюда нужен пароль от аккаунта владельца: здесь можно
      назначать, у кого какая подписка и до скольки она оплачена,
      выдавать роль admin и удалять аккаунты.</div>
    <input id="adminPass" type="password" placeholder="Пароль администратора"
      onkeydown="if(event.key==='Enter')verifyAdmin()">
    <button class="purple" onclick="verifyAdmin()">Открыть админ-панель</button>
    <div id="aerr" class="err"></div>
  </div>
  <div id="adminBody" style="display:none">
    <button onclick="loadAdminUsers()">↻ Обновить список</button>
    <div id="usersBox"></div>
    <div class="hint">Каждому: план (нет / дешёвая 10₽·нед, 25₽·мес / дорогая
      20₽·нед, 50₽·мес), срок — дней с сейчас или дату «до скольки оплачено»,
      роль admin/user. Пустой срок у платного плана = без срока.</div>
  </div>
</div>

<h2>ЖУРНАЛ</h2>
<div id="log"></div>
</div>

<div id="modal">
  <div class="bar">
    <label><input type="checkbox" id="ctrl" style="width:auto">
      <span id="ctrlText">Управление мышью/клавиатурой</span></label>
    <b id="mtitle" style="color:#8899bb"></b>
    <button class="red" onclick="closeModal()">✕ Закрыть</button>
  </div>
  <img id="mimg" tabindex="0">
</div>

<div id="cammodal">
  <div class="bar">
    <b id="ctitle" style="color:#8899bb"></b>
    <span id="cstatus" style="color:#8899bb;font-size:12px"></span>
    <button class="red" onclick="closeCam()">✕ Закрыть</button>
  </div>
  <img id="cimg">
</div>

<div id="wall">
  <div style="padding:6px">
    <button class="red" onclick="closeWall()">✕ Закрыть стену</button>
    <small style="color:#8899bb">тап по плитке — полный просмотр</small>
  </div>
  <div id="wcells"></div>
</div>

<input type="file" id="fimg" accept="image/*" hidden onchange="pushFile(this,'img')">
<input type="file" id="fsnd" accept=".mp3,.wav,.ogg" hidden onchange="pushFile(this,'sound')">
<input type="file" id="ffile" hidden onchange="pushFile(this,'save')">
<input type="file" id="fupd" accept=".exe" hidden onchange="doUpdate(this)">

<script>
let ME = null;              // {username, role, plan, sub_until, active, features...}
let devices = [];
let selected = null;
let modalDev = null;
let camDev = null;
let lastLogLen = -1;
let wallTimers = [];
let camTimer = null;
let viewerTimer = null;

const $ = id => document.getElementById(id);
function features(){ return (ME && ME.features) || {}; }
function planTitle(u){
  if(!u) return '';
  if(u.role==='admin') return 'Владелец (admin) · без срока';
  if(u.plan==='none') return 'нет подписки';
  let until = 'без срока';
  if(u.sub_until) until = 'до ' + new Date(u.sub_until*1000).toLocaleDateString();
  return u.planLabel + ' · ' + (u.active ? until : 'истекла (' + until + ')');
}
function premiumNeeded(what){
  alert('🔒 Только в дорогой подписке (Premium): 20 ₽/неделя или 50 ₽/месяц.\n' + what);
  return false;
}
function needActive(){
  if(!ME) return false;
  if(!features().active){
    alert('Нет активной подписки.\nДешёвая: 10 ₽/неделя, 25 ₽/месяц.\n' +
          'Дорогая: 20 ₽/неделя, 50 ₽/месяц.\nОплатите владельцу — он активирует в админ-панели.');
    return false;
  }
  return true;
}

/* ---------- login / регистрация ---------- */
function showTab(t){
  $('loginForm').style.display = t==='login' ? 'block' : 'none';
  $('regForm').style.display = t==='reg' ? 'block' : 'none';
  $('tabLogin').className = t==='login' ? 'on' : '';
  $('tabReg').className = t==='reg' ? 'on' : '';
}
function toggleNameField(e){
  if(e) e.preventDefault();
  const w = $('loginNameWrap');
  w.style.display = w.style.display==='none' ? 'block' : 'none';
  if(w.style.display==='block') $('uname').focus();
}
async function apiJson(url, method, obj){
  const r = await fetch(url, {method: method||'GET',
    headers:{'Content-Type':'application/json'},
    body: obj ? JSON.stringify(obj) : undefined});
  let j = {};
  try{ j = await r.json(); }catch(e){}
  if(!r.ok){ const err = new Error(j.message||j.error||('HTTP '+r.status));
    err.status = r.status; err.data = j; throw err; }
  return j;
}
function enterApp(me){
  ME = me;
  $('login').style.display = 'none';
  $('app').style.display = 'block';
  applyFeatures();
  if(ME.adminVerified && ME.role==='admin'){
    $('adminpanel').style.display='block';
    $('adminGate').style.display='none';
    $('adminBody').style.display='block';
  }
  poll();
}
function showLogin(){
  ME = null;
  closeModal(); closeCam(); closeWall();
  $('app').style.display='none';
  $('login').style.display='block';
  $('adminpanel').style.display='none';
  $('adminGate').style.display='block';
  $('adminBody').style.display='none';
  $('adminPass').value='';
}
async function doLogin(){
  // Имя — только если не сохранилось в браузере; обычно нужен только пароль
  const uname = ($('loginNameWrap').style.display!=='none' && $('uname').value.trim())
                || localStorage.getItem('puser') || '';
  const password = $('key').value;
  if(!password){ $('lerr').textContent='Введите пароль'; return; }
  try{
    const j = await apiJson('/api/login','POST',{username:uname, password:password});
    if(j.user.username) localStorage.setItem('puser', j.user.username);
    $('key').value='';
    enterApp(j.user);
  }catch(e){
    $('lerr').textContent = e.message;
    if(e.data && e.data.error==='need_name') $('loginNameWrap').style.display='block';
  }
}
async function doRegister(){
  const name = $('rname').value.trim();
  const p1 = $('rpass').value, p2 = $('rpass2').value;
  if(name.length<2){ $('lerr').textContent='Имя: минимум 2 символа'; return; }
  if(p1.length<4){ $('lerr').textContent='Пароль: минимум 4 символа'; return; }
  if(p1!==p2){ $('lerr').textContent='Пароли не совпадают'; return; }
  try{
    const j = await apiJson('/api/register','POST',{username:name, password:p1});
    localStorage.setItem('puser', j.user.username);
    $('rpass').value=''; $('rpass2').value='';
    enterApp(j.user);
  }catch(e){ $('lerr').textContent = e.message; }
}
async function doLogout(){
  try{ await apiJson('/api/logout','POST',{}); }catch(e){}
  showLogin();   // имя в браузере остаётся — дальше вход только по паролю
}
window.addEventListener('load', async ()=>{
  const saved = localStorage.getItem('puser') || '';
  if(saved){ $('uname').value = saved; showTab('login'); }
  else{
    try{
      const st = await (await fetch('/api/auth-state')).json();
      showTab(st.hasUsers ? 'login' : 'reg');   // первый вход на сайт — регистрация
    }catch(e){}
  }
  try{ const me = await apiJson('/api/me'); enterApp(me); }catch(e){}
});

/* ---------- права / подписка в интерфейсе ---------- */
function applyFeatures(){
  if(!ME) return;
  const f = features();
  $('meInfo').innerHTML = '👤 <b>' + ME.username + '</b> · ' + planTitle(ME)
    + (ME.role==='admin' ? ' · 🛡 admin' : '');
  $('btnAdmin').style.display = f.adminPanel ? 'inline-block' : 'none';
  const banner = $('subBanner');
  if(f.active){ banner.style.display='none'; }
  else{
    banner.style.display='block';
    $('subBannerTitle').textContent = ME.plan==='none'
      ? 'Нет активной подписки — действия заблокированы'
      : 'Подписка истекла — действия заблокированы';
  }
  document.querySelectorAll('#acts button').forEach(b=>{ b.disabled = !f.active; });
  $('btnExec').disabled = !f.exec;
  $('btnExec').textContent = f.exec ? '⌨ CMD' : '⌨ CMD 🔒 Premium';
  $('btnCam').disabled = !f.camera;
  $('btnCam').textContent = f.camera ? '🎥 Камера' : '🎥 Камера 🔒 Premium';
  $('btnUpdate').disabled = !f.update;
  $('btnUpdate').textContent = f.update ? '⬆ Обновить клиент' : '⬆ Обновить клиент 🔒 Premium';
  const ctrl = $('ctrl');
  ctrl.disabled = !f.remoteTyping;
  if(!f.remoteTyping) ctrl.checked = false;
  $('ctrlText').textContent = f.remoteTyping
    ? 'Управление мышью/клавиатурой (печатание удалённо)'
    : 'Печатание удалённо — только Premium 🔒 20 ₽/нед';
}

/* ---------- админ-панель ---------- */
function toggleAdmin(){
  const p = $('adminpanel');
  p.style.display = p.style.display==='none' ? 'block' : 'none';
  if(p.style.display==='block'){
    if(ME && ME.role==='admin' && ME.adminVerified){
      $('adminGate').style.display='none'; $('adminBody').style.display='block';
      loadAdminUsers();
    } else { $('adminPass').focus(); }
    p.scrollIntoView({behavior:'smooth'});
  }
}
async function verifyAdmin(){
  try{
    const j = await apiJson('/api/admin/verify','POST',
      {password:$('adminPass').value});
    ME.adminVerified = true;
    $('adminPass').value='';
    $('aerr').textContent='';
    $('adminGate').style.display='none';
    $('adminBody').style.display='block';
    loadAdminUsers();
  }catch(e){ $('aerr').textContent = e.message; }
}
function isoDate(ts){
  if(!ts) return '';
  const d = new Date(ts*1000);
  const p = n => String(n).padStart(2,'0');
  return d.getFullYear()+'-'+p(d.getMonth()+1)+'-'+p(d.getDate());
}
async function loadAdminUsers(){
  try{
    const j = await apiJson('/api/admin/users');
    const box = $('usersBox'); box.innerHTML='';
    j.users.forEach(u=>{
      const el = document.createElement('div'); el.className='usr';
      const planOpts = ['none','basic','premium'].map(p=>{
        const lbl = {none:'Нет подписки',
          basic:'Дешёвая 10₽/нед · 25₽/мес',
          premium:'Дорогая 20₽/нед · 50₽/мес'}[p];
        return '<option value="'+p+'"'+(p===u.plan?' selected':'')+'>'+lbl+'</option>';
      }).join('');
      el.innerHTML =
        '<b>' + u.username + '</b> <span style="color:#8899bb">#' + u.id +
        ' · ' + u.role + ' · ' + planTitle(u) + '</span><br>' +
        '<label>Подписка <select id="plan_'+u.id+'">'+planOpts+'</select></label> ' +
        '<label>Срок: <input class="days" id="days_'+u.id+'" type="number" min="0" placeholder="дней"></label> ' +
        '<label>или до <input class="date" id="date_'+u.id+'" type="date" value="'+isoDate(u.sub_until)+'"></label> ' +
        '<label>Роль <select id="role_'+u.id+'">' +
          '<option value="user"'+(u.role==='user'?' selected':'')+'>user</option>' +
          '<option value="admin"'+(u.role==='admin'?' selected':'')+'>admin</option></select></label> ' +
        '<button class="green" onclick="saveAdminUser('+u.id+')">Сохранить</button>' +
        '<button class="red" onclick="deleteUser('+u.id+',\''+u.username.replace(/'/g,"")+'\')">Удалить</button>';
      box.appendChild(el);
    });
  }catch(e){ $('aerr').textContent = e.message; }
}
async function saveAdminUser(id){
  const payload = {id:id, plan:$('plan_'+id).value, role:$('role_'+id).value};
  const dv = $('date_'+id).value, days = $('days_'+id).value;
  if(dv) payload.sub_until = dv;               // дата «до скольки оплачено»
  else if(days !== '') payload.days = parseInt(days)||0;  // дней с сейчас
  try{
    await apiJson('/api/admin/users/update','POST',payload);
    loadAdminUsers();
    try{ ME = await apiJson('/api/me'); applyFeatures(); }catch(e){}
    alert('Сохранено');
  }catch(e){ alert('Ошибка: '+e.message); }
}
async function deleteUser(id, name){
  if(!confirm('Удалить аккаунт '+name+'?')) return;
  try{ await apiJson('/api/admin/users/delete','POST',{id:id}); loadAdminUsers(); }
  catch(e){ alert('Ошибка: '+e.message); }
}

/* ---------- helpers ---------- */
function devName(id){
  const d = devices.find(x=>x.id===id);
  return d ? d.hostname : id;
}
function selDev(){ return selected; }

function pick(dev){
  selected = dev;
  $('sel').textContent = devName(dev);
  renderPcs();
}
function pickOrAsk(){
  if(selected) return selected;
  if(devices.length===1){ pick(devices[0].id); return selected; }
  const n = prompt('Введите имя ПК:\n' + devices.map(d=>d.hostname).join('\n'));
  if(!n) return null;
  const d = devices.find(x=>x.hostname.toLowerCase().includes(n.toLowerCase()));
  if(d){ pick(d.id); return d.id; }
  alert('Сначала выберите ПК в списке');
  return null;
}

function renderPcs(){
  const box = $('pcs');
  box.innerHTML='';
  devices.forEach(d=>{
    const el=document.createElement('div');
    el.className='pc'+(d.id===selected?' sel':'');
    el.innerHTML=`<b>${d.hostname}</b><br><span>${d.os} | ${d.user} | ${d.ip}</span>`;
    el.onclick=()=>pick(d.id);
    box.appendChild(el);
  });
  $('status').textContent = '● онлайн · ПК: '+devices.length;
  $('status').style.color='#81c784';
}

async function poll(){
  try{
    const r = await fetch('/state');
    if(r.status===401){ showLogin(); return; }
    if(!r.ok) throw 0;
    const j = await r.json();
    if(j.me){ ME = j.me; applyFeatures(); }
    devices = j.devices;
    if(selected && !devices.find(x=>x.id===selected)){
      selected=null;
      $('sel').textContent='ничего';
    }
    renderPcs();
    const logEl=$('log');
    if(j.log.length!==lastLogLen){
      lastLogLen=j.log.length;
      logEl.textContent=j.log.join('\n');
      logEl.scrollTop=logEl.scrollHeight;
    }
  }catch(e){
    const st=$('status');
    if(st){ st.textContent='◦ нет связи'; st.style.color='#e57373'; }
  }
  setTimeout(poll,1500);
}

async function postCmd(dev,cmd){
  const r = await fetch('/cmd',{method:'POST',
    headers:{'Content-Type':'text/plain'},
    body:dev+'|'+cmd});
  if(r.status===403){ try{ alert((await r.json()).message||'Нет прав'); }catch(e){} }
}
function cmdSel(c){ if(!needActive())return; const d=pickOrAsk(); if(d) postCmd(d,c); }
function cmdAll(c){ if(!needActive())return; devices.forEach(d=>postCmd(d.id,c)); }

function sendMsg(){
  if(!needActive())return;
  const t=prompt('Текст сообщения:'); if(!t) return;
  const all=confirm('ДА — всем, НЕТ — выбранному');
  (all?devices.map(d=>d.id):[pickOrAsk()].filter(Boolean))
    .forEach(d=>postCmd(d,'MSG:'+t));
}
function doCmd(){
  if(!needActive())return;
  if(!features().exec) return premiumNeeded('Выполнение CMD — функция дорогой подписки.');
  const d=pickOrAsk(); if(!d) return;
  const c=prompt('Команда для '+devName(d)+':','dir'); if(!c) return;
  postCmd(d,'EXEC:'+c);
}
function getFile(){
  if(!needActive())return;
  const d=pickOrAsk(); if(!d) return;
  const p=prompt('Полный путь к файлу на ПК:'); if(!p) return;
  postCmd(d,'DOWNLOAD:'+p);
}

function showImage(){
  if(!needActive())return;
  if(!devices.length){alert('Нет ПК');return;}
  const all=confirm('ДА — всем, НЕТ — выбранному');
  if(!all && !pickOrAsk()) return;
  const sec=prompt('Секунд показа (0 = пока не уберёте):','30');
  if(sec===null) return;
  window._targets = all?devices.map(d=>d.id):[selected];
  window._imgtime = parseInt(sec)||0;
  $('fimg').click();
}
function sendSound(){
  if(!needActive())return;
  const all=confirm('ДА — всем, НЕТ — выбранному');
  if(!all && !pickOrAsk()) return;
  window._targets = all?devices.map(d=>d.id):[selected];
  $('fsnd').click();
}
function sendFile(){
  if(!needActive())return;
  if(!pickOrAsk()) return;
  window._targets=[selected];
  $('ffile').click();
}

async function pushFile(input,action){
  if(!needActive()){ input.value=''; return; }
  const f=input.files[0]; if(!f) return;
  const blob=await f.arrayBuffer();
  for(const t of window._targets||[]){
    if(action==='img' && window._imgtime>0)
      await postCmd(t,'IMGTIME:'+window._imgtime);
    const r = await fetch('/push?dev='+encodeURIComponent(t)
      +'&action='+action+'&fn='+encodeURIComponent(f.name),
      {method:'POST',body:blob});
    if(r.status===403){ try{ alert((await r.json()).message||'Нет прав'); }catch(e){} }
  }
  input.value='';
}

/* ---------- обновление клиента ---------- */
function pickUpdate(){
  if(!needActive())return;
  if(!features().update) return premiumNeeded('Обновление клиента — функция дорогой подписки.');
  if(!devices.length){alert('Нет ПК');return;}
  const all=confirm('ДА — обновить ВСЕ ПК\nНЕТ — только выбранному');
  if(!all && !pickOrAsk()) return;
  window._targets = all?devices.map(d=>d.id):[selected];
  $('fupd').click();
}
async function doUpdate(input){
  const f=input.files[0]; if(!f) return;
  if(!confirm('Разлить '+f.name+' на '+window._targets.length+' ПК?')){ input.value=''; return; }
  const blob=await f.arrayBuffer();
  const r=await fetch('/update?dev='+
    (window._targets.length===devices.length?'ALL':encodeURIComponent(window._targets[0])),
    {method:'POST',body:blob});
  if(r.ok) alert('UPDATE отправлен на '+window._targets.length+' ПК.\n' +
    'Перезапуск ~15-30с, ПК появятся сами.');
  else {
    let m='Ошибка обновления: '+r.status;
    try{ m = (await r.json()).message||m; }catch(e){}
    alert(m);
  }
  input.value='';
}

/* ---------- просмотр экрана (X-Orig + contain-маппинг) ---------- */
async function openViewer(dev){
  if(!needActive())return;
  if(!dev){dev=pickOrAsk(); if(!dev) return;}
  if(modalDev!==null) closeModal();
  modalDev=dev;
  $('mtitle').textContent=devName(dev);
  $('modal').style.display='flex';
  postCmd(dev,'STREAM:2:1024');
  refreshModal();
}
async function refreshModal(){
  if(modalDev===null) return;
  try{
    const r=await fetch('/frame?dev='+encodeURIComponent(modalDev)+'&t='+Date.now());
    if(!r.ok) throw 0;
    const blob=await r.blob();
    const img=$('mimg');
    const url=URL.createObjectURL(blob);
    if(img.dataset.url) URL.revokeObjectURL(img.dataset.url);
    img.src=url; img.dataset.url=url;
    const ox=r.headers.get('X-Orig')||'';
    if(ox){ const p=ox.split('x'); img.dataset.ow=p[0]; img.dataset.oh=p[1]; }
    viewerTimer=setTimeout(refreshModal,500);
  }catch(e){ viewerTimer=setTimeout(refreshModal,1500); }
}
function closeModal(){
  if(viewerTimer){ clearTimeout(viewerTimer); viewerTimer=null; }
  if(modalDev!==null) postCmd(modalDev,'STREAM:0:0');
  modalDev=null;
  const m=$('modal'); if(m) m.style.display='none';
}

/* мышь: маппинг через object-fit:contain + оригинальное разрешение */
function mapClick(e){
  const img=$('mimg');
  const ow=+img.dataset.ow, oh=+img.dataset.oh;
  if(!ow||!oh) return null;
  const r=img.getBoundingClientRect();
  const scale=Math.min(r.width/ow, r.height/oh);
  const rw=ow*scale, rh=oh*scale;
  const offx=(r.width-rw)/2, offy=(r.height-rh)/2;
  let x=(e.clientX-r.left-offx)/scale;
  let y=(e.clientY-r.top-offy)/scale;
  x=Math.max(0,Math.min(ow,x));
  y=Math.max(0,Math.min(oh,y));
  return [Math.round(x),Math.round(y)];
}
function mouse(e,action){
  if(!modalDev) return;
  if(!features().remoteTyping) return;   // удалённое печатание — только Premium
  const xy=mapClick(e);
  if(!xy) return;
  postCmd(modalDev,`MOUSE:${xy[0]},${xy[1]},${action}`);
}
const mimg=$('mimg');
mimg.addEventListener('mousedown',e=>{
  if(!$('ctrl').checked||!modalDev) return;
  e.preventDefault();
  if(e.button===0) mouse(e,'down');
  if(e.button===2) mouse(e,'rdown');
  if(e.button===1) mouse(e,'mclick');
});
mimg.addEventListener('mousemove',e=>{
  if(!$('ctrl').checked||!modalDev) return;
  if(e.buttons&1) mouse(e,'drag');
});
mimg.addEventListener('mouseup',e=>{
  if(!$('ctrl').checked||!modalDev) return;
  if(e.button===0) mouse(e,'up');
  if(e.button===2) mouse(e,'rup');
});
mimg.addEventListener('contextmenu',e=>e.preventDefault());
mimg.addEventListener('wheel',e=>{
  if(!$('ctrl').checked||!modalDev) return;
  e.preventDefault();
  mouse(e, e.deltaY<0?'scrollup':'scrolldown');
},{passive:false});

document.addEventListener('keydown',e=>{
  if(modalDev===null || !$('ctrl').checked) return;
  if(!features().remoteTyping) return;   // удалённое печатание — только Premium
  if(document.activeElement!==mimg) return;
  e.preventDefault();
  const d=modalDev;
  if(e.ctrlKey||e.altKey){
    let k=e.key.toLowerCase();
    if(['control','alt','shift'].includes(k)) return;
    postCmd(d,'KEY:combo:'+(e.ctrlKey?'ctrl+':'')+(e.altKey?'alt+':'')+k);
  } else if(e.key.length===1){
    postCmd(d,'KEY:char:'+e.key);
  } else {
    const map={Enter:'enter',BackSpace:'backspace',Escape:'esc',Delete:'del',
      Tab:'tab',' ':'space',ArrowUp:'up',ArrowDown:'down',ArrowLeft:'left',
      ArrowRight:'right',Home:'home',End:'end',PageUp:'pageup',PageDown:'pagedown'};
    if(map[e.key]) postCmd(d,'KEY:key:'+map[e.key]);
    else if(/^F\d+$/.test(e.key)) postCmd(d,'KEY:key:'+e.key.toLowerCase());
  }
});

/* ---------- камера ----------
   Кадры запрашиваем ПОСЛЕДОВАТЕЛЬНО через fetch (как экран выше):
   следующий запрос — только после ответа на предыдущий.
   Старый вариант вешал img.src каждые 700мс по таймеру: на медленной
   сети каждый новый запрос отменял предыдущий, картинка не успевала
   загрузиться никогда — видео потока не было. */
function openCam(dev){
  if(!needActive())return;
  if(!features().camera) return premiumNeeded('Камера — функция дорогой подписки.');
  if(!dev){dev=pickOrAsk(); if(!dev) return;}
  if(camDev!==null) closeCam();
  camDev=dev;
  $('ctitle').textContent='Камера: '+devName(dev);
  $('cstatus').textContent='ждём кадры с веб-камеры…';
  $('cammodal').style.display='flex';
  postCmd(dev,'CAM:1');
  refreshCam();
}
async function refreshCam(){
  if(camDev===null) return;
  try{
    const r=await fetch('/camframe?dev='+encodeURIComponent(camDev)
      +'&t='+Date.now(), {cache:'no-store'});
    if(r.status===403){
      $('cstatus').textContent='🔒 камера — только в дорогой подписке';
      camTimer=null;
      return;
    }
    if(!r.ok) throw 0;   // 404: клиент ещё не прислал первый кадр
    const blob=await r.blob();
    const img=$('cimg');
    const url=URL.createObjectURL(blob);
    if(img.dataset.url) URL.revokeObjectURL(img.dataset.url);
    img.src=url; img.dataset.url=url;
    $('cstatus').textContent='кадры идут · ' + new Date().toLocaleTimeString();
    camTimer=setTimeout(refreshCam,200);
  }catch(e){
    if(camDev!==null)
      $('cstatus').textContent='ждём кадры… ПК ещё не прислал первый кадр с вебки';
    camTimer=setTimeout(refreshCam,700);
  }
}
function closeCam(){
  if(camTimer){ clearTimeout(camTimer); camTimer=null; }
  if(camDev!==null) postCmd(camDev,'CAM:0');
  camDev=null;
  const c=$('cammodal'); if(c) c.style.display='none';
  const img=$('cimg');
  if(img){
    if(img.dataset.url){ URL.revokeObjectURL(img.dataset.url); delete img.dataset.url; }
    img.src='';
  }
  const st=$('cstatus'); if(st) st.textContent='';
}

/* ---------- стена ---------- */
function openWall(){
  if(!needActive())return;
  if(!devices.length){alert('Нет ПК');return;}
  $('wall').style.display='block';
  const box=$('wcells');
  box.innerHTML='';
  devices.forEach(d=>{
    const c=document.createElement('div'); c.className='cell';
    c.innerHTML=`<div style="color:#8899bb;font-size:11px;padding:2px">${d.hostname}</div>`;
    const img=document.createElement('img');
    img.onclick=()=>{ closeWall(); openViewer(d.id); };
    c.appendChild(img); box.appendChild(c);
    const timer=setInterval(()=>{
      img.src='/frame?dev='+encodeURIComponent(d.id)+'&t='+Date.now();
    },1200);
    wallTimers.push(timer);
    postCmd(d.id,'STREAM:1:480');
  });
}
function closeWall(){
  wallTimers.forEach(clearInterval); wallTimers=[];
  const w=$('wall'); if(w) w.style.display='none';
  if(ME) stopStreams();
}
function stopStreams(){ devices.forEach(d=>postCmd(d.id,'STREAM:0:0')); }

/* при закрытии вкладки — остановить стримы */
window.addEventListener('beforeunload',()=>{
  try{ stopStreams(); }catch(e){}
});
</script>
</body></html>"""


# ==================== HTTP СЕРВЕР ====================

class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    # ---------- общие помощники ----------
    def _send(self, code, body, ctype='text/html; charset=utf-8',
              headers=None):
        if isinstance(body, str):
            body = body.encode('utf-8')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _send_json(self, code, obj, headers=None):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'),
                   'application/json; charset=utf-8', headers)

    def _token(self):
        auth = self.headers.get('Authorization', '')
        if auth.lower().startswith('bearer '):
            return auth[7:].strip()
        tok = self.headers.get('X-Session', '')
        if tok:
            return tok.strip()
        cookie = SimpleCookie()
        try:
            cookie.load(self.headers.get('Cookie', ''))
        except Exception:
            pass
        m = cookie.get('session')
        return m.value if m else ''

    def _current(self):
        return get_session(self._token())   # (user, session)

    def _require_user(self):
        user, session = self._current()
        if not user:
            self._send_json(401, {"error": "auth_required",
                                  "message": "Сначала войдите (пароль)"})
            return None, None
        return user, session

    def _require_active(self, user):
        if is_active(user):
            return True
        self._send_json(403, {
            "error": "subscription_required",
            "message": ("Нет активной подписки. Дешёвая: 10 руб/неделя, "
                        "25 руб/месяц. Дорогая: 20 руб/неделя, 50 руб/месяц. "
                        "Оплатите владельцу — он активирует в админ-панели."),
            "plans": PLANS})
        return False

    def _admin_verified(self, user, session):
        return bool(user and user.get("role") == "admin" and session
                    and int(session.get("admin_until") or 0) > int(time.time()))

    def _require_admin_verified(self):
        user, session = self._current()
        if not user:
            self._send_json(401, {"error": "auth_required",
                                  "message": "Сначала войдите"})
            return None
        if not self._admin_verified(user, session):
            self._send_json(403, {
                "error": "admin_password_required",
                "message": ("Нужен пароль владельца: нажмите «Админ-панель» "
                            "и введите пароль администратора")})
            return None
        return user

    def _login_cookie(self, user):
        token = create_session(user["id"])
        return {'Set-Cookie':
                f"session={token}; Path=/; HttpOnly; SameSite=Lax; "
                f"Max-Age={SESSION_TTL}"}, token

    def _read_body(self):
        try:
            length = int(self.headers.get('Content-Length', 0))
            return self.rfile.read(length) if length else b''
        except Exception:
            return b''

    def _read_json(self, body):
        try:
            return json.loads(body.decode('utf-8')) if body else {}
        except Exception:
            return {}

    # ---------- GET ----------
    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)

        if url.path == '/':
            self._send(200, HTML.encode('utf-8'))
            return

        if url.path == '/api/auth-state':
            self._send_json(200, {"hasUsers": count_users() > 0,
                                  "plans": PLANS})
            return

        if url.path == '/api/me':
            user, session = self._require_user()
            if user:
                self._send_json(200, public_user(user, session))
            return

        if url.path == '/api/admin/users':
            admin = self._require_admin_verified()
            if admin:
                self._send_json(200, {"users": [public_user(u)
                                                for u in all_users()]})
            return

        user, session = self._require_user()
        if not user:
            return
        feats = features_for(user)

        if url.path == '/state':
            with state_lock:
                out = {'devices': list(devices),
                       'log': list(log_lines),
                       'me': public_user(user, session),
                       'plans': PLANS}
            self._send_json(200, out)
            return

        if url.path == '/frame':
            if not self._require_active(user):
                return
            dev = unquote(qs.get('dev', [''])[0])
            with state_lock:
                item = frames.get(dev)
            if not item:
                self._send(404, b'no frame', 'text/plain')
                return
            jpeg, ow, oh = item
            self._send(200, jpeg, 'image/jpeg', {'X-Orig': f'{ow}x{oh}'})
            return

        if url.path == '/camframe':
            if not feats["camera"]:
                self._send_json(403, {
                    "error": "premium_required",
                    "message": "Камера — только в дорогой подписке "
                               "(20 руб/неделя, 50 руб/месяц)"})
                return
            dev = unquote(qs.get('dev', [''])[0])
            with state_lock:
                jpeg = camframes.get(dev)
                if not jpeg and dev:
                    # запасной вариант: имя ПК могло отличаться регистром/пробелами
                    low = dev.strip().lower()
                    for k, v in camframes.items():
                        if k.strip().lower() == low:
                            jpeg = v
                            break
            if not jpeg:
                self._send(404, b'no frame', 'text/plain')
                return
            self._send(200, jpeg, 'image/jpeg')
            return

        if url.path == '/dl':
            if not self._require_active(user):
                return
            name = os.path.basename(unquote(qs.get('name', [''])[0]))
            p = os.path.join(DOWNLOADS, name)
            if not os.path.abspath(p).startswith(os.path.abspath(DOWNLOADS)):
                self._send(403, b'forbidden', 'text/plain')
                return
            if os.path.exists(p):
                with open(p, 'rb') as f:
                    self._send(200, f.read(), 'application/octet-stream',
                               {'Content-Disposition':
                                f'attachment; filename="{name}"'})
            else:
                self._send(404, b'not found', 'text/plain')
            return

        if url.path == '/dlist':
            if not self._require_active(user):
                return
            os.makedirs(DOWNLOADS, exist_ok=True)
            rows = []
            for fn in sorted(os.listdir(DOWNLOADS)):
                p = os.path.join(DOWNLOADS, fn)
                if os.path.isfile(p):
                    sz = os.path.getsize(p)
                    rows.append(f'<li><a href="/dl?name={quote(fn)}">'
                                f'{fn}</a> ({sz} байт)</li>')
            body = ('<html><body style="background:#0d0d14;color:#dfe4ff;'
                    'font-family:Arial"><h2>Downloads</h2><ul>'
                    + "".join(rows) + '</ul></body></html>')
            self._send(200, body.encode())
            return

        self._send(404, b'not found', 'text/plain')

    # ---------- POST ----------
    def do_POST(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        body = self._read_body()

        # ----- публичные API входа -----
        if url.path == '/api/register':
            data = self._read_json(body)
            username = str(data.get('username', '')).strip()
            password = str(data.get('password', ''))
            if not re.fullmatch(r"[\w\-]{2,32}", username, re.UNICODE):
                self._send_json(400, {"error": "bad_name",
                                      "message": "Имя: 2–32 символа, буквы/цифры/_/-"})
                return
            if len(password) < 4:
                self._send_json(400, {"error": "bad_password",
                                      "message": "Пароль: минимум 4 символа"})
                return
            if get_user_by_name(username):
                self._send_json(409, {"error": "name_taken",
                                      "message": "Такое имя уже занято"})
                return
            user = create_user(username, password)
            headers, _ = self._login_cookie(user)
            log(f"👤 Регистрация: {username} ({user['role']}/{user['plan']})")
            self._send_json(201, {"user": public_user(user)}, headers)
            return

        if url.path == '/api/login':
            data = self._read_json(body)
            password = str(data.get('password', ''))
            username = str(data.get('username', '')).strip()
            user = None
            if username:
                cand = get_user_by_name(username)
                if cand and verify_password(cand, password):
                    user = cand
            else:
                # Вход только по паролю: ищем аккаунт по паролю
                matches = [u for u in all_users()
                           if verify_password(u, password)]
                if len(matches) == 1:
                    user = matches[0]
                elif len(matches) > 1:
                    self._send_json(400, {
                        "error": "need_name",
                        "message": "Этот пароль подходит нескольким "
                                   "аккаунтам — укажите имя"})
                    return
            if not user:
                self._send_json(401, {"error": "bad_credentials",
                                      "message": "Неверный пароль (или имя)"})
                return
            headers, _ = self._login_cookie(user)
            self._send_json(200, {"user": public_user(user)}, headers)
            return

        if url.path == '/api/logout':
            delete_session(self._token())
            self._send_json(200, {"ok": True},
                            {'Set-Cookie': 'session=; Path=/; HttpOnly; '
                                           'SameSite=Lax; Max-Age=0'})
            return

        # ----- админ-панель владельца (нужен повторный пароль) -----
        if url.path == '/api/admin/verify':
            user, session = self._current()
            if not user:
                self._send_json(401, {"error": "auth_required",
                                      "message": "Сначала войдите"})
                return
            data = self._read_json(body)
            if not verify_password(user, str(data.get('password', ''))):
                self._send_json(401, {"error": "bad_password",
                                      "message": "Неверный пароль администратора"})
                return
            if user.get("role") != "admin":
                self._send_json(403, {
                    "error": "not_owner",
                    "message": "Пароль верный, но полная админ-панель — только "
                               "для владельца сервера (аккаунт с ролью admin)"})
                return
            mark_admin_verified(self._token())
            log(f"🛡 Админ-панель открыта: {user['username']}")
            self._send_json(200, {"ok": True,
                                  "admin_until": int(time.time()) + ADMIN_TTL})
            return

        if url.path == '/api/admin/users/update':
            admin = self._require_admin_verified()
            if not admin:
                return
            data = self._read_json(body)
            try:
                target_id = int(data.get('id'))
            except Exception:
                self._send_json(400, {"error": "bad_id",
                                      "message": "Не указан пользователь"})
                return
            target = get_user_by_id(target_id)
            if not target:
                self._send_json(404, {"error": "no_user",
                                      "message": "Пользователь не найден"})
                return
            plan = str(data.get('plan', target['plan']))
            role = str(data.get('role', target['role']))
            if plan not in PLANS:
                self._send_json(400, {"error": "bad_plan",
                                      "message": "План: none/basic/premium"})
                return
            if role not in ("user", "admin"):
                self._send_json(400, {"error": "bad_role",
                                      "message": "Роль: user/admin"})
                return
            if (target["id"] == admin["id"] and role != "admin"):
                self._send_json(400, {"error": "self_demote",
                                      "message": "Себе роль admin снять нельзя"})
                return
            if (target.get("role") == "admin" and role != "admin"
                    and count_admins() <= 1):
                self._send_json(400, {"error": "last_admin",
                                      "message": "Нельзя снять admin с последнего владельца"})
                return
            # Срок подписки: явная дата > дней с сейчас > прежний срок
            if plan == "none":
                sub_until = None
            elif data.get('sub_until') not in (None, ""):
                try:
                    sub_until = parse_until(data['sub_until'])
                except Exception:
                    self._send_json(400, {"error": "bad_date",
                                          "message": "Дата: ГГГГ-ММ-ДД"})
                    return
            elif data.get('days') not in (None, ""):
                try:
                    days = int(data['days'])
                except Exception:
                    self._send_json(400, {"error": "bad_days",
                                          "message": "Дни: число"})
                    return
                sub_until = None if days <= 0 else int(time.time()) + days * 86400
            elif plan == target['plan'] and (
                    target.get('sub_until') is None
                    or int(target['sub_until']) > int(time.time())):
                sub_until = target.get('sub_until')
            else:
                sub_until = int(time.time()) + 30 * 86400
            with db_lock:
                conn = _db()
                try:
                    conn.execute(
                        "UPDATE users SET plan=?, role=?, sub_until=? WHERE id=?",
                        (plan, role, sub_until, target_id))
                    conn.commit()
                finally:
                    conn.close()
            until_txt = ("без срока" if sub_until is None
                         else time.strftime("%d.%m.%Y %H:%M",
                                            time.localtime(sub_until)))
            log(f"🛡 {admin['username']} назначил {target['username']}: "
                f"{plan} до {until_txt}, роль {role}")
            self._send_json(200, {"user": public_user(get_user_by_id(target_id))})
            return

        if url.path == '/api/admin/users/delete':
            admin = self._require_admin_verified()
            if not admin:
                return
            data = self._read_json(body)
            try:
                target_id = int(data.get('id'))
            except Exception:
                self._send_json(400, {"error": "bad_id",
                                      "message": "Не указан пользователь"})
                return
            target = get_user_by_id(target_id)
            if not target:
                self._send_json(404, {"error": "no_user",
                                      "message": "Пользователь не найден"})
                return
            if target_id == admin["id"]:
                self._send_json(400, {"error": "self_delete",
                                      "message": "Себя удалить нельзя"})
                return
            if target.get("role") == "admin" and count_admins() <= 1:
                self._send_json(400, {"error": "last_admin",
                                      "message": "Нельзя удалить последнего владельца"})
                return
            with db_lock:
                conn = _db()
                try:
                    conn.execute("DELETE FROM sessions WHERE user_id=?",
                                 (target_id,))
                    conn.execute("DELETE FROM users WHERE id=?", (target_id,))
                    conn.commit()
                finally:
                    conn.close()
            log(f"🛡 {admin['username']} удалил аккаунт {target['username']}")
            self._send_json(200, {"ok": True})
            return

        if url.path.startswith('/api/'):
            self._send_json(404, {"error": "not_found",
                                  "message": "Нет такого API"})
            return

        # ----- обычные действия панели (нужна активная подписка) -----
        user, session = self._require_user()
        if not user:
            return
        feats = features_for(user)

        if url.path == '/cmd':
            if not self._require_active(user):
                return
            try:
                dev, cmd = body.decode('utf-8').split('|', 1)
            except Exception:
                self._send_json(400, {"error": "bad",
                                      "message": "Формат: dev|cmd"})
                return
            up = cmd.upper()
            if up.startswith(PREMIUM_ONLY_PREFIXES) and not feats["remoteTyping"] \
                    and not feats["exec"] and not feats["camera"]:
                self._send_json(403, {
                    "error": "premium_required",
                    "message": "Это есть только в дорогой подписке "
                               "(20 руб/неделя, 50 руб/месяц)"})
                return
            if up.startswith(("KEY:", "MOUSE:")) and not feats["remoteTyping"]:
                self._send_json(403, {
                    "error": "premium_required",
                    "message": "Удалённое печатание (клавиатура/мышь) — только "
                               "в дорогой подписке (20 руб/неделя, 50 руб/месяц)"})
                return
            if up.startswith("EXEC:") and not feats["exec"]:
                self._send_json(403, {
                    "error": "premium_required",
                    "message": "CMD — только в дорогой подписке "
                               "(20 руб/неделя, 50 руб/месяц)"})
                return
            if up.startswith("CAM:") and not feats["camera"]:
                self._send_json(403, {
                    "error": "premium_required",
                    "message": "Камера — только в дорогой подписке "
                               "(20 руб/неделя, 50 руб/месяц)"})
                return
            ok = hub_cmd(dev, cmd)
            if up.startswith("CAM:"):
                if up.startswith("CAM:1"):
                    with state_lock:
                        cam_seen.discard(dev)
                    log(f"📷 Вебка вкл: CAM:1 -> {dev} [{user['username']}]"
                        + ("" if ok else " (хост офлайн!)"))
                else:
                    log(f"📷 Вебка выкл: CAM:0 -> {dev} [{user['username']}]")
            self._send(200, b'ok' if ok else b'offline', 'text/plain')
            return

        if url.path == '/push':
            if not self._require_active(user):
                return
            dev = unquote(qs.get('dev', [''])[0])
            action = qs.get('action', ['save'])[0]
            if action not in ("img", "sound", "save"):
                action = "save"
            fname = os.path.basename(unquote(qs.get('fn', ['file'])[0]))
            ok = hub_push(dev, action, fname, body)
            log(f"📤 {user['username']} -> {dev} {action}:{fname} ({len(body)} Б)")
            self._send(200, b'ok' if ok else b'offline', 'text/plain')
            return

        if url.path == '/update':
            if not self._require_active(user):
                return
            if not feats["update"]:
                self._send_json(403, {
                    "error": "premium_required",
                    "message": "Обновление клиента — только в дорогой подписке "
                               "(20 руб/неделя, 50 руб/месяц)"})
                return
            dev = unquote(qs.get('dev', ['ALL'])[0])
            if len(body) < 1_000_000:
                self._send_json(400, {"error": "too_small",
                                      "message": "Файл слишком маленький"})
                return
            if not hub_send(f"UPSET:{len(body)}\n".encode() + body):
                self._send_json(502, {"error": "hub_offline",
                                      "message": "Хаб офлайн"})
                return
            time.sleep(1.5)   # даём хабу сохранить блоб
            if dev == "ALL":
                with state_lock:
                    targets = [d['id'] for d in devices]
            else:
                targets = [dev]
            for t in targets:
                hub_cmd(t, "UPDATE")
            log(f"⬆ UPDATE → {len(targets)} ПК ({len(body)} Б) [{user['username']}]")
            self._send_json(200, {'ok': True, 'targets': len(targets)})
            return

        self._send(404, b'not found', 'text/plain')


def main():
    try:
        init_db()
    except Exception as e:
        print(f"[!] init_db: {e}")
    threading.Thread(target=hub_connect_loop, daemon=True).start()
    srv = ThreadingHTTPServer(('0.0.0.0', WEB_PORT), Handler)
    log(f"Веб-панель: http://0.0.0.0:{WEB_PORT} (подписки: basic 10₽/нед, "
        f"premium 20₽/нед; БД: {DB_PATH})")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
