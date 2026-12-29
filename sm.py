#!/usr/bin/env python3
"""
SERVER — хаб на VPS.
Запуск: python3 server.py [порт]
"""

import socket
import threading
import sys
import json
import re
import os
import secrets
from datetime import datetime

HOST = '0.0.0.0'
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 9999
SECRET_TOKEN = "Kruzhok2024_x9Kp2mNq7wRt4z"

admins = {}
devices = {}
update_blob = None
lock = threading.Lock()
send_lock = threading.Lock()


def log(m):
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {m}")


def send(sock, data):
    try:
        with send_lock:
            sock.sendall(data.encode('utf-8') if isinstance(data, str) else data)
        return True
    except Exception:
        return False


def recv(sock, n=65536):
    try:
        return sock.recv(n)
    except Exception:
        return None


def sys_text(text):
    b = text.encode('utf-8')
    return f"FROM:СИСТЕМА:TEXT:{len(b)}\n".encode() + b


def broadcast_devices():
    with lock:
        snap = [dict(i) for i in devices.values()]
        socks = list(admins.keys())
    payload = ("DEVICES:" + json.dumps(snap, ensure_ascii=False) + "\n").encode('utf-8')
    for s in socks:
        send(s, payload)


def renamed_sound_name(fname):
    """Сервер сам меняет имя звука при отправке на устройство.

    Исходное имя (с пробелами/кириллицей/коллизия на разных ПК) заменяется
    на безопасное случайное, расширение аудиофайла сохраняется:
    ``мой трек.mp3`` -> ``sound_9f31ac....mp3``.
    """
    ext = os.path.splitext(str(fname))[1].lower()
    ext = re.sub(r"[^a-z0-9]", "", ext)
    if ext not in ("mp3", "wav", "ogg", "m4a", "flac", "aac"):
        ext = "mp3"
    return f"sound_{secrets.token_hex(6)}.{ext}"


def find_device_socket(dev_id):
    with lock:
        for s, i in devices.items():
            if i['id'] == dev_id:
                return s
    return None


def authenticate(sock):
    send(sock, "AUTH")
    d = recv(sock, 1024)
    if d and d.decode('utf-8', errors='replace').strip() == SECRET_TOKEN:
        send(sock, "OK")
        return True
    send(sock, "DENIED")
    return False


def handle_admin(sock, address):
    global update_blob
    with lock:
        admins[sock] = address
    log(f"[ADMIN] + {address[0]}")
    broadcast_devices()
    buf = b""
    try:
        while True:
            d = recv(sock)
            if not d:
                break
            buf += d
            while True:
                nl = buf.find(b"\n")
                if nl == -1:
                    if len(buf) > 100_000_000:
                        buf = b""
                    break
                header = buf[:nl].decode('utf-8', errors='replace')

                if header.startswith("UPSET:"):
                    try:
                        size = int(header.split(":", 1)[1])
                    except ValueError:
                        buf = buf[nl + 1:]
                        continue
                    need = nl + 1 + size
                    if len(buf) < need:
                        break
                    payload = buf[nl + 1:need]
                    buf = buf[need:]
                    with lock:
                        update_blob = payload
                    log(f"[UPDATE] Новый клиент от админа: {size} байт")

                elif header.startswith("PUSH:"):
                    parts = header.split(":")
                    if len(parts) < 5:
                        buf = buf[nl + 1:]
                        continue
                    dev, action, fname = parts[1], parts[2], parts[3]
                    size = int(parts[4])
                    need = nl + 1 + size
                    if len(buf) < need:
                        break
                    payload = buf[nl + 1:need]
                    buf = buf[need:]
                    # при отправке звука сервер меняет его имя сам
                    orig_fname = fname
                    if action.lower() == "sound":
                        fname = renamed_sound_name(fname)
                    pkt = f"PUSH:{action}:{fname}:{len(payload)}\n".encode() + payload
                    if dev == "ALL":
                        with lock:
                            tsocks = list(devices.keys())
                        for ts in tsocks:
                            send(ts, pkt)
                        log(f"[PUSH ALL] {action}:{fname} ({size} Б)")
                    else:
                        target = find_device_socket(dev)
                        if target:
                            send(target, pkt)
                            log(f"[PUSH] {dev} ← {action}:{fname} ({size} Б)"
                                + (f" [имя звука изменено: {orig_fname} -> {fname}]"
                                   if fname != orig_fname else ""))
                        else:
                            send(sock, sys_text(f"[!] {dev} офлайн — файл не отправлен"))

                elif header.startswith("CMD:"):
                    buf = buf[nl + 1:]
                    try:
                        _, dev, cmd = header.split(":", 2)
                    except ValueError:
                        continue
                    if dev == "ALL":
                        with lock:
                            tsocks = list(devices.keys())
                        for ts in tsocks:
                            send(ts, cmd + "\n")
                        log(f"[CMD ALL] {cmd[:60]}")
                    else:
                        target = find_device_socket(dev)
                        if target:
                            send(target, cmd + "\n")
                        else:
                            send(sock, sys_text(f"[!] {dev} офлайн"))

                elif header == "GET_DEVICES":
                    buf = buf[nl + 1:]
                    broadcast_devices()
                else:
                    buf = buf[nl + 1:]
    finally:
        with lock:
            admins.pop(sock, None)
        try:
            sock.close()
        except Exception:
            pass
        log(f"[ADMIN] - {address[0]}")


def handle_client(sock, address):
    global update_blob
    info = {'id': address[0], 'hostname': address[0], 'os': '?',
            'user': '?', 'ip': address[0],
            'since': datetime.now().strftime('%d.%m %H:%M')}
    data = recv(sock)
    if data:
        try:
            meta = json.loads(data.decode('utf-8'))
            info['hostname'] = meta.get('hostname', address[0])
            info['os'] = meta.get('os', '?')
            info['user'] = meta.get('user', '?')
            info['id'] = meta.get('hostname', address[0])
        except Exception:
            pass

    with lock:
        for s in list(devices.keys()):
            if devices[s]['id'] == info['id']:
                devices.pop(s, None)
                try:
                    s.close()
                except Exception:
                    pass
        devices[sock] = info

    log(f"[+] В сети: {info['hostname']} | {info['os']} | {info['user']}")
    broadcast_devices()

    buf = b""
    cam_first_logged = False
    try:
        while True:
            data = recv(sock)
            if not data:
                break
            buf += data
            while True:
                nl = buf.find(b"\n")
                if nl == -1:
                    if len(buf) > 4_000_000:
                        buf = b""
                    break
                header = buf[:nl].decode('utf-8', errors='replace')

                if header == "GETUPDATE":
                    buf = buf[nl + 1:]
                    with lock:
                        blob = update_blob
                    if blob:
                        send(sock, f"UPDATEFILE:{len(blob)}\n".encode() + blob)
                        log(f"[UPDATE] Отдаю клиент → {info['hostname']} ({len(blob)} Б)")
                    else:
                        log(f"[UPDATE] {info['hostname']} просит файл, но его нет")
                    continue

                m = re.match(r"^FRAME:(\d+)x(\d+):(\d+)$", header)
                mc = re.match(r"^CAMFRAME:(\d+)x(\d+):(\d+)$", header)
                m2 = re.match(r"^(TEXT|AUDIO):(\d+)$", header)
                m3 = re.match(r"^FILE:(.+):(\d+)$", header)
                if m:
                    size = int(m.group(3))
                elif mc:
                    size = int(mc.group(3))
                elif m2:
                    size = int(m2.group(2))
                elif m3:
                    size = int(m3.group(2))
                else:
                    buf = buf[nl + 1:]
                    continue
                need = nl + 1 + size
                if len(buf) < need:
                    break
                payload = buf[nl + 1:need]
                buf = buf[need:]

                with lock:
                    dev_id = devices.get(sock, {}).get('id', '?')
                    socks = list(admins.keys())

                if m:
                    out = f"FROM:{dev_id}:FRAME:{m.group(1)}x{m.group(2)}:{size}\n".encode() + payload
                elif mc:
                    out = f"FROM:{dev_id}:CAMFRAME:{mc.group(1)}x{mc.group(2)}:{size}\n".encode() + payload
                elif m2 and m2.group(1) == "TEXT":
                    out = f"FROM:{dev_id}:TEXT:{size}\n".encode() + payload
                elif m2:
                    out = f"FROM:{dev_id}:AUDIO:{size}\n".encode() + payload
                else:
                    out = f"FROM:{dev_id}:FILE:{m3.group(1)}:{size}\n".encode() + payload
                for a in socks:
                    send(a, out)
                if mc and not cam_first_logged:
                    cam_first_logged = True
                    log(f"[CAM] {dev_id}: клиент прислал первый кадр вебки "
                        f"({size} Б) — пробрасываю в панель")
    finally:
        with lock:
            devices.pop(sock, None)
        try:
            sock.close()
        except Exception:
            pass
        log(f"[-] Офлайн: {info['hostname']}")
        broadcast_devices()


def handle_connection(sock, address):
    send(sock, "ROLE")
    d = recv(sock, 1024)
    if not d:
        sock.close()
        return
    role = d.decode('utf-8', errors='replace').strip()
    if not authenticate(sock):
        log(f"[!] Плохой токен: {address}")
        sock.close()
        return
    if role == "ADMIN":
        handle_admin(sock, address)
    elif role == "CLIENT":
        handle_client(sock, address)
    else:
        sock.close()


def main():
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((HOST, PORT))
    srv.listen(30)
    srv.settimeout(1.0)
    log(f"Сервер запущен на {HOST}:{PORT}")
    try:
        while True:
            try:
                s, a = srv.accept()
                threading.Thread(target=handle_connection,
                                 args=(s, a), daemon=True).start()
            except socket.timeout:
                continue
    except KeyboardInterrupt:
        log("Остановлен")
    finally:
        srv.close()


if __name__ == "__main__":
    main()