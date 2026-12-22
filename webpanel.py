#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
WEBPANEL v2.1 — веб-панель преподавателя (исправленная, полная).
Кладётся на VPS рядом с server.py. Открывается в браузере:
  http://194.87.237.188:8080

Запуск:  python3 webpanel.py
Файлы:   /root/downloads
"""

import socket
import threading
import json
import time
import re
import os
from urllib.parse import urlparse, parse_qs, unquote
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ==================== НАСТРОЙКИ ====================
HUB_HOST = "127.0.0.1"
HUB_PORT = 9999
WEB_PORT = 8080
HUB_TOKEN = "Kruzhok2024_x9Kp2mNq7wRt4z"   # токен хаба (= SECRET_TOKEN)
WEB_KEY = "mam"                # ← пароль входа в панель (сменить!)
DOWNLOADS = "/root/downloads"

# ==================== СОСТОЯНИЕ ====================
state_lock = threading.Lock()
devices = []
frames = {}        # dev -> (jpeg, origW, origH)
camframes = {}     # dev -> jpeg
log_lines = []
update_blob = None
hub_sock = None
hub_send_lock = threading.Lock()


def log(msg):
    ts = time.strftime("%H:%M:%S")
    with state_lock:
        log_lines.append(f"[{ts}] {msg}")
        if len(log_lines) > 80:
            del log_lines[:len(log_lines) - 80]
    print(f"[{ts}] {msg}")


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
            elif ma:
                pass  # микрофон в веб-панели не слушаем — отбрасываем
            elif mt:
                log(f"[{mt.group(1)}] {payload.decode('utf-8', errors='replace')}")
            else:
                os.makedirs(DOWNLOADS, exist_ok=True)
                p = os.path.join(DOWNLOADS, md.group(2))
                try:
                    with open(p, 'wb') as f:
                        f.write(payload)
                    log(f"📥 Файл от {md.group(1)}: downloads/{md.group(2)}")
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
#login{max-width:320px;margin:80px auto;text-align:center}
#login input{width:100%;padding:12px;font-size:16px;background:#10101c;
  border:1px solid #2b3350;color:#dfe4ff;border-radius:6px;margin:10px 0}
button,.btn{background:#2b3350;color:#dde3ff;border:0;border-radius:6px;
  padding:10px 12px;font-size:14px;cursor:pointer;margin:2px}
button:active{filter:brightness(1.3)}
.red{background:#7a1f1f}.green{background:#1f5c2e}.blue{background:#26418f}
.gray{background:#2b3350}.purple{background:#311b92}
#status{position:fixed;top:8px;right:10px;font-weight:bold;font-size:13px}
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
</style></head><body>

<div id="login">
  <h2 style="text-align:center">Панель кружка</h2>
  <input id="key" type="password" placeholder="Пароль панели">
  <button class="blue" style="width:100%" onclick="doLogin()">Войти</button>
  <div id="lerr" style="color:#e57373;font-size:12px;margin-top:8px"></div>
</div>

<div id="app" style="display:none">
<div id="status">…</div>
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
  <button onclick="doCmd()">⌨ CMD</button>
  <button onclick="sendFile()">📤 Файл на ПК</button>
  <button onclick="getFile()">📥 Забрать файл</button>
  <button class="purple" onclick="openWall()">🖥 Стена экранов</button>
  <button onclick="stopStreams()">⏹ Стоп стримы</button>
  <button class="blue" onclick="openViewer(selDev())">⛶ Экран выбранного</button>
  <button class="blue" onclick="openCam(selDev())">🎥 Камера</button>
  <button class="purple" onclick="pickUpdate()">⬆ Обновить клиент</button>
  <button onclick="location.href='/dlist?key='+KEY">📁 Downloads</button>
</div>

<h2>ЖУРНАЛ</h2>
<div id="log"></div>
</div>

<div id="modal">
  <div class="bar">
    <label><input type="checkbox" id="ctrl"> Управление мышью/клавиатурой</label>
    <b id="mtitle" style="color:#8899bb"></b>
    <button class="red" onclick="closeModal()">✕ Закрыть</button>
  </div>
  <img id="mimg" tabindex="0">
</div>

<div id="cammodal">
  <div class="bar">
    <b id="ctitle" style="color:#8899bb"></b>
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
let KEY = localStorage.getItem('pkey') || '';
let devices = [];
let selected = null;
let modalDev = null;
let camDev = null;
let lastLogLen = -1;
let wallTimers = [];
let camTimer = null;
let viewerTimer = null;

/* ---------- login ---------- */
function doLogin(){
  KEY = document.getElementById('key').value.trim();
  fetch('/state?key='+KEY).then(r=>{
    if(r.status===200){ localStorage.setItem('pkey',KEY);
      document.getElementById('login').style.display='none';
      document.getElementById('app').style.display='block';
      poll();
    } else {
      document.getElementById('lerr').textContent='Неверный пароль';
    }
  });
}
window.addEventListener('load',()=>{
  if(KEY){ document.getElementById('key').value=KEY; doLogin(); }
});

/* ---------- helpers ---------- */
function devName(id){
  const d = devices.find(x=>x.id===id);
  return d ? d.hostname : id;
}
function selDev(){ return selected; }

function pick(dev){
  selected = dev;
  document.getElementById('sel').textContent = devName(dev);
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
  const box = document.getElementById('pcs');
  box.innerHTML='';
  devices.forEach(d=>{
    const el=document.createElement('div');
    el.className='pc'+(d.id===selected?' sel':'');
    el.innerHTML=`<b>${d.hostname}</b><br><span>${d.os} | ${d.user} | ${d.ip}</span>`;
    el.onclick=()=>pick(d.id);
    box.appendChild(el);
  });
  document.getElementById('status').textContent =
    '● онлайн · ПК: '+devices.length;
  document.getElementById('status').style.color='#81c784';
}

async function poll(){
  try{
    const r = await fetch('/state?key='+KEY);
    if(r.status!==200){ throw 0; }
    const j = await r.json();
    devices = j.devices;
    if(selected && !devices.find(x=>x.id===selected)){
      selected=null;
      document.getElementById('sel').textContent='ничего';
    }
    renderPcs();
    const log=document.getElementById('log');
    if(j.log.length!==lastLogLen){
      lastLogLen=j.log.length;
      log.textContent=j.log.join('\n');
      log.scrollTop=log.scrollHeight;
    }
  }catch(e){
    document.getElementById('status').textContent='◦ нет связи';
    document.getElementById('status').style.color='#e57373';
  }
  setTimeout(poll,1500);
}

async function postCmd(dev,cmd){
  await fetch('/cmd?key='+KEY,{method:'POST',
    headers:{'Content-Type':'text/plain'},
    body:dev+'|'+cmd});
}
function cmdSel(c){ const d=pickOrAsk(); if(d) postCmd(d,c); }
function cmdAll(c){ devices.forEach(d=>postCmd(d.id,c)); }

function sendMsg(){
  const t=prompt('Текст сообщения:'); if(!t) return;
  const all=confirm('ДА — всем, НЕТ — выбранному');
  (all?devices.map(d=>d.id):[pickOrAsk()].filter(Boolean))
    .forEach(d=>postCmd(d,'MSG:'+t));
}
function doCmd(){
  const d=pickOrAsk(); if(!d) return;
  const c=prompt('Команда для '+devName(d)+':','dir'); if(!c) return;
  postCmd(d,'EXEC:'+c);
}
function getFile(){
  const d=pickOrAsk(); if(!d) return;
  const p=prompt('Полный путь к файлу на ПК:'); if(!p) return;
  postCmd(d,'DOWNLOAD:'+p);
}

function showImage(){
  if(!devices.length){alert('Нет ПК');return;}
  const all=confirm('ДА — всем, НЕТ — выбранному');
  if(!all && !pickOrAsk()) return;
  const sec=prompt('Секунд показа (0 = пока не уберёте):','30');
  if(sec===null) return;
  window._targets = all?devices.map(d=>d.id):[selected];
  window._imgtime = parseInt(sec)||0;
  document.getElementById('fimg').click();
}
function sendSound(){
  const all=confirm('ДА — всем, НЕТ — выбранному');
  if(!all && !pickOrAsk()) return;
  window._targets = all?devices.map(d=>d.id):[selected];
  document.getElementById('fsnd').click();
}
function sendFile(){
  if(!pickOrAsk()) return;
  window._targets=[selected];
  document.getElementById('ffile').click();
}

async function pushFile(input,action){
  const f=input.files[0]; if(!f) return;
  const blob=await f.arrayBuffer();
  for(const t of window._targets||[]){
    if(action==='img' && window._imgtime>0)
      await postCmd(t,'IMGTIME:'+window._imgtime);
    await fetch('/push?key='+KEY+'&dev='+encodeURIComponent(t)
      +'&action='+action+'&fn='+encodeURIComponent(f.name),
      {method:'POST',body:blob});
  }
  input.value='';
}

/* ---------- обновление клиента ---------- */
function pickUpdate(){
  if(!devices.length){alert('Нет ПК');return;}
  const all=confirm('ДА — обновить ВСЕ ПК\nНЕТ — только выбранному');
  if(!all && !pickOrAsk()) return;
  window._targets = all?devices.map(d=>d.id):[selected];
  document.getElementById('fupd').click();
}
async function doUpdate(input){
  const f=input.files[0]; if(!f) return;
  if(!confirm('Разлить '+f.name+' на '+window._targets.length+' ПК?')) return;
  const blob=await f.arrayBuffer();
  const r=await fetch('/update?key='+KEY+'&dev='+
    (window._targets.length===devices.length?'ALL':encodeURIComponent(window._targets[0])),
    {method:'POST',body:blob});
  if(r.ok) alert('UPDATE отправлен на '+window._targets.length+' ПК.\n'+
    'Перезапуск ~15-30с, ПК появятся сами.');
  else alert('Ошибка обновления: '+r.status);
  input.value='';
}

/* ---------- просмотр экрана (X-Orig + contain-маппинг) ---------- */
async function openViewer(dev){
  if(!dev){dev=pickOrAsk(); if(!dev) return;}
  if(modalDev!==null) closeModal();
  modalDev=dev;
  document.getElementById('mtitle').textContent=devName(dev);
  document.getElementById('modal').style.display='flex';
  postCmd(dev,'STREAM:2:1024');
  refreshModal();
}
async function refreshModal(){
  if(modalDev===null) return;
  try{
    const r=await fetch('/frame?key='+KEY+'&dev='+
      encodeURIComponent(modalDev)+'&t='+Date.now());
    if(!r.ok) throw 0;
    const blob=await r.blob();
    const img=document.getElementById('mimg');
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
  document.getElementById('modal').style.display='none';
}

/* мышь: маппинг через object-fit:contain + оригинальное разрешение */
function mapClick(e){
  const img=document.getElementById('mimg');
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
  const xy=mapClick(e);
  if(!xy) return;
  postCmd(modalDev,`MOUSE:${xy[0]},${xy[1]},${action}`);
}
const mimg=document.getElementById('mimg');
mimg.addEventListener('mousedown',e=>{
  if(!document.getElementById('ctrl').checked||!modalDev) return;
  e.preventDefault();
  if(e.button===0) mouse(e,'down');
  if(e.button===2) mouse(e,'rdown');
  if(e.button===1) mouse(e,'mclick');
});
mimg.addEventListener('mousemove',e=>{
  if(!document.getElementById('ctrl').checked||!modalDev) return;
  if(e.buttons&1) mouse(e,'drag');
});
mimg.addEventListener('mouseup',e=>{
  if(!document.getElementById('ctrl').checked||!modalDev) return;
  if(e.button===0) mouse(e,'up');
  if(e.button===2) mouse(e,'rup');
});
mimg.addEventListener('contextmenu',e=>e.preventDefault());
mimg.addEventListener('wheel',e=>{
  if(!document.getElementById('ctrl').checked||!modalDev) return;
  e.preventDefault();
  mouse(e, e.deltaY<0?'scrollup':'scrolldown');
},{passive:false});

document.addEventListener('keydown',e=>{
  if(modalDev===null || !document.getElementById('ctrl').checked) return;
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

/* ---------- камера ---------- */
function openCam(dev){
  if(!dev){dev=pickOrAsk(); if(!dev) return;}
  if(camDev!==null) closeCam();
  camDev=dev;
  document.getElementById('ctitle').textContent='Камера: '+devName(dev);
  document.getElementById('cammodal').style.display='flex';
  postCmd(dev,'CAM:1');
  camTimer=setInterval(()=>{
    if(camDev===null) return;
    const img=document.getElementById('cimg');
    img.src='/camframe?key='+KEY+'&dev='+encodeURIComponent(camDev)+'&t='+Date.now();
  },700);
}
function closeCam(){
  if(camTimer){ clearInterval(camTimer); camTimer=null; }
  if(camDev!==null) postCmd(camDev,'CAM:0');
  camDev=null;
  document.getElementById('cammodal').style.display='none';
}

/* ---------- стена ---------- */
function openWall(){
  if(!devices.length){alert('Нет ПК');return;}
  document.getElementById('wall').style.display='block';
  const box=document.getElementById('wcells');
  box.innerHTML='';
  devices.forEach(d=>{
    const c=document.createElement('div'); c.className='cell';
    c.innerHTML=`<div style="color:#8899bb;font-size:11px;padding:2px">${d.hostname}</div>`;
    const img=document.createElement('img');
    img.onclick=()=>{ closeWall(); openViewer(d.id); };
    c.appendChild(img); box.appendChild(c);
    const timer=setInterval(()=>{
      img.src='/frame?key='+KEY+'&dev='+encodeURIComponent(d.id)+'&t='+Date.now();
    },1200);
    wallTimers.push(timer);
    postCmd(d.id,'STREAM:1:480');
  });
}
function closeWall(){
  wallTimers.forEach(clearInterval); wallTimers=[];
  document.getElementById('wall').style.display='none';
  stopStreams();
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

    def _check_key(self, qs):
        return qs.get('key', [''])[0] == WEB_KEY

    def _send(self, code, body, ctype='text/html; charset=utf-8',
              headers=None):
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

    def do_GET(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)

        if url.path == '/':
            self._send(200, HTML.encode('utf-8'))
            return

        if not self._check_key(qs):
            self._send(403, b'forbidden', 'text/plain')
            return

        if url.path == '/state':
            with state_lock:
                out = {'devices': list(devices),
                       'log': list(log_lines)}
            self._send(200, json.dumps(out, ensure_ascii=False).encode(),
                       'application/json; charset=utf-8')
            return

        if url.path == '/frame':
            dev = unquote(qs.get('dev', [''])[0])
            with state_lock:
                item = frames.get(dev)
            if not item:
                self._send(404, b'no frame', 'text/plain')
                return
            jpeg, ow, oh = item
            self._send(200, jpeg, 'image/jpeg',
                       {'X-Orig': f'{ow}x{oh}'})
            return

        if url.path == '/camframe':
            dev = unquote(qs.get('dev', [''])[0])
            with state_lock:
                jpeg = camframes.get(dev)
            if not jpeg:
                self._send(404, b'no frame', 'text/plain')
                return
            self._send(200, jpeg, 'image/jpeg')
            return

        if url.path == '/dl':
            name = os.path.basename(unquote(qs.get('name', [''])))
            p = os.path.join(DOWNLOADS, name)
            if not os.path.abspath(p).startswith(
                    os.path.abspath(DOWNLOADS)):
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
            os.makedirs(DOWNLOADS, exist_ok=True)
            rows = []
            for fn in sorted(os.listdir(DOWNLOADS)):
                p = os.path.join(DOWNLOADS, fn)
                if os.path.isfile(p):
                    sz = os.path.getsize(p)
                    rows.append(f'<li><a href="/dl?key={WEB_KEY}&name='
                                f'{fn}">{fn}</a> ({sz} байт)</li>')
            body = (f'<html><body style="background:#0d0d14;color:#dfe4ff;'
                    f'font-family:Arial"><h2>Downloads</h2><ul>{"".join(rows)}'
                    f'</ul></body></html>').encode()
            self._send(200, body)
            return

        self._send(404, b'not found', 'text/plain')

    def do_POST(self):
        url = urlparse(self.path)
        qs = parse_qs(url.query)
        if not self._check_key(qs):
            self._send(403, b'forbidden', 'text/plain')
            return

        try:
            length = int(self.headers.get('Content-Length', 0))
            body = self.rfile.read(length) if length else b''
        except Exception:
            body = b''

        if url.path == '/cmd':
            try:
                dev, cmd = body.decode('utf-8').split('|', 1)
                ok = hub_cmd(dev, cmd)
                self._send(200, b'ok' if ok else b'offline', 'text/plain')
            except Exception:
                self._send(400, b'bad', 'text/plain')
            return

        if url.path == '/push':
            dev = unquote(qs.get('dev', [''])[0])
            action = qs.get('action', ['save'])[0]
            fname = os.path.basename(unquote(qs.get('fn', ['file'])[0]))
            ok = hub_push(dev, action, fname, body)
            self._send(200, b'ok' if ok else b'offline', 'text/plain')
            return

        if url.path == '/update':
            global update_blob
            dev = unquote(qs.get('dev', ['ALL'])[0])
            if len(body) < 1_000_000:
                self._send(400, b'too small', 'text/plain')
                return
            if not hub_send(f"UPSET:{len(body)}\n".encode() + body):
                self._send(502, b'hub offline', 'text/plain')
                return
            time.sleep(1.5)   # даём хабу сохранить блоб
            if dev == "ALL":
                with state_lock:
                    targets = [d['id'] for d in devices]
            else:
                targets = [dev]
            for t in targets:
                hub_cmd(t, "UPDATE")
            log(f"⬆ UPDATE → {len(targets)} ПК ({len(body)} Б)")
            self._send(200, f'ok:{len(targets)}'.encode(), 'text/plain')
            return

        self._send(404, b'not found', 'text/plain')


def main():
    threading.Thread(target=hub_connect_loop, daemon=True).start()
    srv = ThreadingHTTPServer(('0.0.0.0', WEB_PORT), Handler)
    log(f"Веб-панель: http://0.0.0.0:{WEB_PORT}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
