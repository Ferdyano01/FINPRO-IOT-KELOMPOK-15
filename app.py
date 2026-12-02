import csv
import io
import json
import math
import random
import socket
import struct
import threading
import time
from collections import deque
from datetime import datetime
from flask import Flask, Response, jsonify, request

app = Flask(__name__)

MQTT_BROKER = "broker.hivemq.com"
MQTT_PORT = 1883
MQTT_TELEMETRY_TOPIC = "coolmesh/ui/telemetry"
MQTT_CONTROL_TOPIC = "coolmesh/ui/control"

state_lock = threading.RLock()
history = deque(maxlen=40)
events = deque(maxlen=30)

system_state = {
    "node": "EDGE_01",
    "temp": 25.0,
    "hum": 60.0,
    "door": 0,
    "limit": 28.0,
    "relay": 0,
    "fan_override": False,
    "alarm": 0,
    "muted": 0,
    "heap": 215000,
    "cpu_mhz": 80,
    "rssi": -55,
    "mesh_online": 0,
    "source": "Menunggu Gateway...",
    "last_updated": "--:--:--",
    "last_rx_epoch": 0.0,
    "door_opened_epoch": None,
    "mqtt_connected": False,
    "sim_mode": False,
    "sim_scenario": "normal",
    "packet_count": 0,
}

control_state = {
    "fan_override": False,
    "mute": False,
}

mqtt_send_queue = deque()


def log_event(level, message):
    ts = datetime.now().strftime("%H:%M:%S")
    with state_lock:
        events.appendleft({"time": ts, "level": level, "message": message})


def _num(value):
    """Ubah nilai apa pun menjadi float yang valid (bukan NaN / Infinity)."""
    v = float(value)
    if not math.isfinite(v):
        raise ValueError("nilai tidak berhingga")
    return v


def _int(value):
    return int(_num(value))


def apply_telemetry(payload, source_name="HTTP"):
    if not isinstance(payload, dict):
        raise ValueError("payload harus berupa objek")

    now = time.time()
    ts_str = datetime.now().strftime("%H:%M:%S")

    with state_lock:
        prev_door = system_state["door"]
        prev_alarm = system_state["alarm"]
        prev_relay = system_state["relay"]
        prev_limit = system_state["limit"]

        # Semua nilai diparse dulu. Jika ada yang tidak valid, state tidak berubah.
        temp = _num(payload.get("temp", payload.get("temperature", system_state["temp"])))
        hum = _num(payload.get("hum", payload.get("humidity", system_state["hum"])))
        door = _int(payload.get("door", system_state["door"]))
        limit = _num(payload.get("limit", system_state["limit"]))
        relay = _int(payload.get("relay", 1 if (temp > limit or control_state["fan_override"]) else 0))
        alarm = _int(payload.get("alarm", 1 if (temp > limit) else 0))
        muted = _int(payload.get("muted", 0))
        heap = _int(payload.get("heap", system_state["heap"]))
        cpu_mhz = _int(payload.get("cpu_mhz", 240 if (door == 1 or temp > limit) else 80))
        rssi = _int(payload.get("rssi", system_state["rssi"]))
        mesh_online = _int(payload.get("mesh_online", 1))
        node = str(payload.get("node", payload.get("node_id", "EDGE_01")))[:32]

        if door == 1 and prev_door == 0:
            system_state["door_opened_epoch"] = now
            log_event("warn", "Pintu ruang pendingin TERBUKA. Timer masa tenggang 10 detik aktif.")
        elif door == 0 and prev_door == 1:
            system_state["door_opened_epoch"] = None
            log_event("ok", "Pintu ruang pendingin kembali TERTUTUP.")
        elif door == 1 and system_state["door_opened_epoch"] is None:
            system_state["door_opened_epoch"] = now
        elif door == 0:
            system_state["door_opened_epoch"] = None

        if alarm == 1 and prev_alarm == 0:
            reason = "Suhu melewati batas" if temp > limit else "Pintu terbuka > 10 detik"
            log_event("danger", f"ALARM DARURAT AKTIF: {reason}!")
        elif alarm == 0 and prev_alarm == 1:
            log_event("ok", "Kondisi darurat berakhir, sistem kembali AMAN.")

        if relay != prev_relay:
            log_event("info", f"Relay kipas berubah menjadi {'ON' if relay else 'OFF'}.")

        if abs(limit - prev_limit) > 0.05:
            log_event("info", f"Batas suhu diperbarui menjadi {limit:.1f} °C.")

        system_state.update({
            "node": node,
            "temp": round(temp, 2),
            "hum": round(hum, 2),
            "door": door,
            "limit": round(limit, 1),
            "relay": relay,
            "alarm": alarm,
            "muted": muted,
            "heap": heap,
            "cpu_mhz": cpu_mhz,
            "rssi": rssi,
            "mesh_online": mesh_online,
            "source": source_name,
            "last_updated": ts_str,
            "last_rx_epoch": now,
            "packet_count": system_state["packet_count"] + 1,
        })

        history.append({
            "time": ts_str,
            "temp": round(temp, 2),
            "hum": round(hum, 2),
            "limit": round(limit, 1),
            "door": door,
            "relay": relay,
            "alarm": alarm,
        })


# --- Klien MQTT 3.1.1 murni Python (tanpa paho-mqtt) ---
def _encode_rem_len(n):
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n > 0:
            byte |= 0x80
        out.append(byte)
        if n == 0:
            break
    return bytes(out)


def _encode_str(s):
    b = s.encode("utf-8")
    return struct.pack("!H", len(b)) + b


def _build_connect(client_id):
    vh = _encode_str("MQTT") + b"\x04\x02" + struct.pack("!H", 30)
    pl = _encode_str(client_id)
    return b"\x10" + _encode_rem_len(len(vh) + len(pl)) + vh + pl


def _build_subscribe(packet_id, topic):
    vh = struct.pack("!H", packet_id)
    pl = _encode_str(topic) + b"\x00"
    return b"\x82" + _encode_rem_len(len(vh) + len(pl)) + vh + pl


def _build_publish(topic, payload_str):
    vh = _encode_str(topic)
    pl = payload_str.encode("utf-8")
    return b"\x30" + _encode_rem_len(len(vh) + len(pl)) + vh + pl


def _read_exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("EOF")
        buf.extend(chunk)
    return bytes(buf)


def _read_packet(sock):
    # Byte pertama boleh timeout (belum ada data yang terbaca, aman diulang).
    first = sock.recv(1)
    if not first:
        raise ConnectionError("EOF")

    # Setelah paket mulai datang, beri waktu cukup agar paket tidak terpotong
    # oleh timeout 1 detik yang dipakai untuk polling.
    old_timeout = sock.gettimeout()
    sock.settimeout(8)
    try:
        mult = 1
        rem_len = 0
        while True:
            b = _read_exact(sock, 1)[0]
            rem_len += (b & 0x7F) * mult
            if (b & 0x80) == 0:
                break
            mult *= 128
            if mult > 128 ** 3:
                raise ConnectionError("Remaining length tidak valid")
        body = _read_exact(sock, rem_len) if rem_len > 0 else b""
    finally:
        sock.settimeout(old_timeout)
    return first[0] >> 4, first[0], body


def mqtt_worker():
    client_id = f"CoolMeshDash-{random.randint(10000, 99999)}"
    while True:
        sock = None
        try:
            sock = socket.create_connection((MQTT_BROKER, MQTT_PORT), timeout=8)
            sock.sendall(_build_connect(client_id))
            pkt_type, _, body = _read_packet(sock)
            if pkt_type != 2 or len(body) < 2 or body[1] != 0:
                raise ConnectionError("MQTT CONNACK ditolak")

            sock.sendall(_build_subscribe(1, MQTT_TELEMETRY_TOPIC))
            with state_lock:
                system_state["mqtt_connected"] = True
            log_event("info", f"Terhubung ke MQTT broker ({MQTT_BROKER}).")

            sock.settimeout(1.0)
            last_ping = time.time()

            while True:
                while mqtt_send_queue:
                    cmd_json = mqtt_send_queue.popleft()
                    sock.sendall(_build_publish(MQTT_CONTROL_TOPIC, cmd_json))

                if time.time() - last_ping >= 15:
                    sock.sendall(b"\xC0\x00")
                    last_ping = time.time()

                try:
                    pkt_type, flags, body = _read_packet(sock)
                except socket.timeout:
                    continue

                if pkt_type == 3 and len(body) >= 2:  # PUBLISH
                    t_len = struct.unpack("!H", body[:2])[0]
                    idx = 2 + t_len
                    qos = (flags >> 1) & 0x03
                    if qos > 0:
                        idx += 2
                    msg_str = body[idx:].decode("utf-8", errors="ignore")
                    try:
                        data = json.loads(msg_str)
                        with state_lock:
                            sim = system_state["sim_mode"]
                        if not sim:
                            apply_telemetry(data, "MQTT Live")
                    except Exception:
                        pass
        except Exception:
            with state_lock:
                was_conn = system_state["mqtt_connected"]
                system_state["mqtt_connected"] = False
            if was_conn:
                log_event("warn", "Koneksi MQTT terputus, mencoba hubung ulang...")
            time.sleep(5)
        finally:
            if sock:
                try:
                    sock.close()
                except Exception:
                    pass


def simulator_worker():
    step = 0
    while True:
        time.sleep(2.5)
        try:
            with state_lock:
                sim = system_state["sim_mode"]
                scen = system_state["sim_scenario"]
                limit = system_state["limit"]
                fan_ov = control_state["fan_override"]
                muted = system_state["muted"]
                door_start = system_state["door_opened_epoch"]

            if not sim:
                continue

            step += 1
            if scen == "overheat":
                t = limit + 2.4 + math.sin(step * 0.5) * 0.6
                h = 72.0 + math.cos(step * 0.4) * 2.5
                door = 0
                alarm = 1
            elif scen == "door":
                t = limit - 1.2 + (step % 4) * 0.4
                h = 68.0 + (step % 3) * 1.2
                door = 1
                elapsed = (time.time() - door_start) if door_start else 0
                alarm = 1 if elapsed >= 10 else 0
            else:
                t = 24.5 + math.sin(step * 0.4) * 1.3
                h = 61.0 + math.cos(step * 0.35) * 3.0
                door = 0
                alarm = 0

            apply_telemetry({
                "node": "EDGE_01",
                "temp": round(t, 2),
                "hum": round(h, 2),
                "door": door,
                "limit": limit,
                "relay": 1 if (t > limit or fan_ov) else 0,
                "alarm": alarm,
                "muted": muted if alarm else 0,
                "heap": 214500 - (step % 7) * 128,
                "cpu_mhz": 240 if (door == 1 or t > limit) else 80,
                "rssi": -52 - (step % 5),
                "mesh_online": 1,
            }, "Simulator Demo")
        except Exception:
            # Simulator tidak boleh berhenti hanya karena satu iterasi gagal.
            pass


HTML_DASHBOARD = r"""<!DOCTYPE html>
<html lang="id">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>CoolMesh | Monitor Ruang Pendingin</title>
  <style>
    :root {
      --k: #000;
      --w: #fff;
      --bd: 4px solid #000;
      --sh: 8px 8px 0 #000;
      --sh-sm: 4px 4px 0 #000;
      --hatch: repeating-linear-gradient(135deg, #000 0 3px, #fff 3px 9px);
      --hazard: repeating-linear-gradient(135deg, #000 0 14px, #fff 14px 28px);
      --sans: "Arial Black", "Helvetica Neue", Helvetica, Arial, sans-serif;
      --body: Arial, "Helvetica Neue", Helvetica, sans-serif;
      --mono: "Courier New", Courier, monospace;
    }
    * { box-sizing: border-box; }
    html { -webkit-text-size-adjust: 100%; }
    body {
      margin: 0; background: var(--w); color: var(--k);
      font-family: var(--body); font-size: 16px; line-height: 1.35;
      min-height: 100vh;
    }
    .mono { font-family: var(--mono); font-weight: 700; }
    .wrap { max-width: 1360px; margin: 0 auto; padding: 24px 20px 40px; }
    :focus-visible { outline: 4px solid #000; outline-offset: 3px; }

    /* Masthead */
    .mast {
      border: var(--bd); box-shadow: var(--sh); background: var(--k); color: var(--w);
      display: flex; flex-wrap: wrap; gap: 16px 24px;
      align-items: flex-end; justify-content: space-between;
      padding: 18px 22px; margin-bottom: 24px;
    }
    .mast h1 {
      margin: 0; font-family: var(--sans); font-weight: 900;
      font-size: clamp(2.4rem, 7vw, 5rem); line-height: 0.9; letter-spacing: -2px;
      display: flex; align-items: center; gap: 16px;
    }
    .live {
      width: 22px; height: 22px; border: 4px solid var(--w); background: var(--w);
      display: inline-block; flex: none;
      animation: blink 1.2s steps(1, end) infinite;
    }
    @keyframes blink { 50% { background: var(--k); } }
    .mast p { margin: 10px 0 0; font-size: 0.95rem; font-weight: 700; max-width: 52ch; }
    .tools { display: flex; flex-wrap: wrap; gap: 12px; }

    /* Buttons */
    .btn {
      font: inherit; font-weight: 900; font-size: 0.95rem;
      border: 3px solid var(--k); background: var(--w); color: var(--k);
      padding: 10px 16px; cursor: pointer; text-decoration: none;
      box-shadow: var(--sh-sm); display: inline-block;
      transition: transform 0.08s ease, box-shadow 0.08s ease;
    }
    .btn:hover { background: var(--k); color: var(--w); }
    .btn:active { transform: translate(4px, 4px); box-shadow: 0 0 0 var(--k); }
    .btn.on { background: var(--k); color: var(--w); }
    .btn.on:hover { background: var(--w); color: var(--k); }
    .mast .btn { border-color: var(--w); box-shadow: 4px 4px 0 var(--w); }
    .mast .btn:active { box-shadow: 0 0 0 var(--w); }
    .mast .btn:hover { background: var(--k); color: var(--w); outline: 3px solid var(--w); outline-offset: -3px; }
    .mast .btn.on { background: var(--w); color: var(--k); }
    .mast .btn.on:hover { background: var(--k); color: var(--w); }

    /* Chips */
    .chips { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 24px; }
    .chip {
      border: 3px solid var(--k); background: var(--w); color: var(--k);
      padding: 4px 10px; font-weight: 900; font-size: 0.85rem; display: inline-block;
    }
    .chip.solid { background: var(--k); color: var(--w); }
    .chip.hatch { background: var(--hatch); color: var(--k); }
    .chip.hatch span { background: var(--w); padding: 0 4px; }

    /* Status banner */
    .banner {
      border: var(--bd); box-shadow: var(--sh); background: var(--w); color: var(--k);
      margin-bottom: 24px; overflow: hidden;
    }
    .banner .stripe { height: 16px; background: var(--hazard); border-bottom: var(--bd); display: none; }
    .banner.warn .stripe, .banner.danger .stripe { display: block; }
    .banner.danger { background: var(--k); color: var(--w); }
    .banner.danger .stripe { animation: slide 1.2s linear infinite; border-bottom-color: var(--w); }
    @keyframes slide { to { background-position: 39.6px 0; } }
    .banner-in {
      padding: 18px 22px; display: flex; flex-wrap: wrap; gap: 16px;
      align-items: center; justify-content: space-between;
    }
    .banner-title {
      font-family: var(--sans); font-weight: 900; line-height: 1;
      font-size: clamp(1.6rem, 4.2vw, 3rem); letter-spacing: -1px;
    }
    .banner-sub { margin-top: 8px; font-weight: 700; max-width: 70ch; }
    .banner.danger .btn { border-color: var(--w); box-shadow: 4px 4px 0 var(--w); }
    .banner.danger .btn:active { box-shadow: 0 0 0 var(--w); }
    .banner.danger .btn:hover { background: var(--k); color: var(--w); outline: 3px solid var(--w); outline-offset: -3px; }
    .banner.danger .btn.on { background: var(--w); color: var(--k); }
    .banner.danger .btn.on:hover { background: var(--k); color: var(--w); }

    /* Layout */
    .hero-grid { display: grid; grid-template-columns: 1.25fr 1fr; gap: 24px; margin-bottom: 24px; }
    .side { display: grid; grid-template-rows: repeat(3, 1fr); gap: 24px; }
    .low-grid { display: grid; grid-template-columns: 1.6fr 1fr; gap: 24px; margin-bottom: 24px; }
    @media (max-width: 1000px) {
      .hero-grid, .low-grid { grid-template-columns: 1fr; }
    }

    .cell {
      border: var(--bd); box-shadow: var(--sh); background: var(--w); color: var(--k);
      display: flex; flex-direction: column;
    }
    .cell-head {
      display: flex; justify-content: space-between; align-items: center; gap: 10px;
      padding: 8px 14px; border-bottom: var(--bd); font-weight: 900; font-size: 1rem;
    }
    .cell-body { padding: 14px; display: flex; flex-direction: column; gap: 10px; flex: 1; justify-content: space-between; }
    .cell.inv { background: var(--k); color: var(--w); }
    .cell.inv .cell-head { border-bottom-color: var(--w); }
    .cell.inv .chip { background: var(--w); color: var(--k); border-color: var(--w); }
    .cell.inv .chip.hatch { background: var(--hatch); }

    .huge {
      font-family: var(--sans); font-weight: 900; line-height: 0.85; letter-spacing: -4px;
      font-size: clamp(5rem, 14vw, 10.5rem); margin: 6px 0 0; word-break: keep-all;
    }
    .huge small { font-size: 0.32em; letter-spacing: 0; margin-left: 8px; }
    .big {
      font-family: var(--sans); font-weight: 900; line-height: 1; letter-spacing: -1.5px;
      font-size: clamp(2rem, 4.2vw, 3rem);
    }
    .big small { font-size: 0.45em; letter-spacing: 0; margin-left: 6px; }
    .note { font-weight: 700; font-size: 0.95rem; }

    /* Segmented meter */
    .seg {
      display: grid; gap: 4px; padding: 4px; border: 3px solid var(--k); background: var(--w);
    }
    .seg-cell { height: 16px; border: 2px solid var(--k); background: var(--w); }
    .seg-cell.on { background: var(--k); }
    .seg-cell.hatch { background: var(--hatch); }
    .cell.inv .seg { border-color: var(--w); background: var(--k); }
    .cell.inv .seg-cell { border-color: var(--w); background: var(--k); }
    .cell.inv .seg-cell.on { background: var(--w); }
    .cell.inv .seg-cell.hatch { background: repeating-linear-gradient(135deg, #fff 0 3px, #000 3px 9px); }

    .fan { width: 34px; height: 34px; flex: none; }
    .spin { animation: spin 0.85s linear infinite; transform-origin: 50% 50%; }
    @keyframes spin { to { transform: rotate(360deg); } }

    /* Topology */
    .topo { display: flex; flex-wrap: wrap; align-items: stretch; gap: 8px; }
    .node {
      flex: 1; min-width: 100px; border: 3px solid var(--k); background: var(--w);
      padding: 8px; box-shadow: var(--sh-sm); font-size: 0.8rem; font-weight: 700;
    }
    .node strong { display: block; font-family: var(--sans); font-size: 0.95rem; margin-bottom: 4px; }
    .node.black { background: var(--k); color: var(--w); }
    .node span { display: block; }
    .join { align-self: center; font-family: var(--sans); font-size: 1.4rem; }

    .scen { margin-top: 18px; border: 3px dashed var(--k); padding: 12px; }
    .scen b { font-family: var(--sans); font-size: 1rem; }
    .scen p { margin: 4px 0 0; font-size: 0.88rem; font-weight: 700; }
    .row { display: flex; flex-wrap: wrap; gap: 10px; margin-top: 10px; }

    /* Chart */
    .legend { display: flex; flex-wrap: wrap; gap: 14px; font-size: 0.85rem; font-weight: 900; align-items: center; }
    .legend i { display: inline-block; width: 34px; height: 0; vertical-align: middle; margin-right: 6px; }
    .l-temp { border-top: 5px solid #000; }
    .l-hum { border-top: 5px dotted #000; }
    .l-lim { border-top: 4px dashed #000; }
    canvas { width: 100%; height: 300px; display: block; background: var(--w); border: 3px solid var(--k); }

    /* Log */
    .logs { max-height: 280px; overflow-y: auto; border: 3px solid var(--k); }
    .log-row {
      display: grid; grid-template-columns: 92px 84px 1fr; gap: 12px; align-items: center;
      padding: 8px 12px; border-bottom: 3px solid var(--k); font-weight: 700; font-size: 0.92rem;
    }
    .log-row:last-child { border-bottom: 0; }
    .log-row .t { font-family: var(--mono); font-weight: 700; }
    .badge { border: 3px solid var(--k); padding: 1px 6px; text-align: center; font-weight: 900; font-size: 0.78rem; background: var(--w); }
    .badge.warn { background: var(--hatch); }
    .badge.warn b { background: var(--w); padding: 0 3px; }
    .badge.danger { background: var(--k); color: var(--w); }
    .log-row.danger { background: var(--k); color: var(--w); }
    .log-row.danger .badge { background: var(--w); color: var(--k); border-color: var(--w); }
    @media (max-width: 620px) {
      .log-row { grid-template-columns: 1fr; gap: 4px; }
    }

    .footer {
      border: var(--bd); box-shadow: var(--sh-sm); background: var(--k); color: var(--w);
      padding: 12px 16px; font-weight: 900; font-size: 0.85rem; text-align: center;
    }

    @media (prefers-reduced-motion: reduce) {
      .live, .spin, .banner.danger .stripe { animation: none; }
      .btn { transition: none; }
    }
  </style>
</head>
<body>
  <div class="wrap">

    <header class="mast">
      <div>
        <h1><span class="live"></span>CoolMesh</h1>
        <p>Monitor ruang pendingin. ESP32 FreeRTOS, painlessMesh, BLE GATT, MQTT dan Blynk.</p>
      </div>
      <div class="tools">
        <button class="btn" id="btn-sim" onclick="toggleSim()">Mode demo: mati</button>
        <a class="btn" href="/api/export.csv">Unduh CSV</a>
      </div>
    </header>

    <div class="chips">
      <span class="chip" id="pill-source">Sumber: menunggu</span>
      <span class="chip" id="pill-mqtt">MQTT: menghubungkan</span>
      <span class="chip mono" id="pill-age">Update: --:--:--</span>
      <span class="chip solid mono" id="pill-packets">0 paket</span>
    </div>

    <section class="banner" id="status-banner" aria-live="polite">
      <div class="stripe"></div>
      <div class="banner-in">
        <div>
          <div class="banner-title" id="banner-title">Sistem aman</div>
          <div class="banner-sub" id="banner-sub">Menunggu paket telemetry dari Gateway, atau nyalakan Mode demo untuk simulasi.</div>
        </div>
        <div class="tools">
          <button class="btn" id="btn-fan" onclick="toggleFan()">Kipas manual: mati</button>
          <button class="btn" id="btn-mute" onclick="muteAlarm()">Bungkam buzzer</button>
        </div>
      </div>
    </section>

    <div class="hero-grid">
      <section class="cell" id="cell-temp">
        <div class="cell-head">
          <span>Suhu ruang</span>
          <span class="chip mono" id="pill-limit">Batas 28.0 °C</span>
        </div>
        <div class="cell-body">
          <div>
            <div class="huge"><span id="val-temp">--</span><small>°C</small></div>
            <div class="note" id="sub-temp" style="margin-top:14px;">Belum ada data</div>
          </div>
          <div class="seg" id="meter-temp"></div>
        </div>
      </section>

      <div class="side">
        <section class="cell" id="cell-hum">
          <div class="cell-head">
            <span>Kelembaban</span>
            <span class="chip mono">DHT22 P4</span>
          </div>
          <div class="cell-body">
            <div>
              <div class="big"><span id="val-hum">--</span><small>%</small></div>
              <div class="note">Kelembaban relatif ruang pendingin</div>
            </div>
            <div class="seg" id="meter-hum"></div>
          </div>
        </section>

        <section class="cell" id="cell-door">
          <div class="cell-head">
            <span>Pintu MC-38</span>
            <span class="chip mono" id="pill-grace">Tenggang 10 d</span>
          </div>
          <div class="cell-body">
            <div>
              <div class="big" id="val-door">Tertutup</div>
              <div class="note" id="sub-door">GPIO 33 stabil (LOW ke GND)</div>
            </div>
            <div class="seg" id="meter-door"></div>
          </div>
        </section>

        <section class="cell" id="cell-relay">
          <div class="cell-head">
            <span>Aktuator</span>
            <svg class="fan" id="fan-svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" aria-hidden="true">
              <circle cx="12" cy="12" r="2.3"/>
              <path d="M12 9.7V3.5L16.5 6.2"/>
              <path d="M14.3 12H20.5L17.8 16.5"/>
              <path d="M12 14.3V20.5L7.5 17.8"/>
              <path d="M9.7 12H3.5L6.2 7.5"/>
            </svg>
          </div>
          <div class="cell-body">
            <div>
              <div class="big" id="val-relay">Kipas mati</div>
              <div class="note" id="sub-buzzer">Buzzer (GPIO 27): diam</div>
            </div>
            <div class="seg" id="meter-relay"></div>
          </div>
        </section>
      </div>
    </div>

    <div class="low-grid">
      <section class="cell">
        <div class="cell-head">
          <span>Grafik telemetry</span>
          <div class="legend">
            <span><i class="l-temp"></i>Suhu °C (kiri)</span>
            <span><i class="l-hum"></i>Kelembaban % (kanan)</span>
            <span><i class="l-lim"></i>Batas suhu</span>
          </div>
        </div>
        <div class="cell-body">
          <canvas id="chart" role="img" aria-label="Grafik suhu dan kelembaban terhadap waktu"></canvas>
        </div>
      </section>

      <section class="cell">
        <div class="cell-head">
          <span>Topologi mesh dan uji skenario</span>
          <span class="chip" id="pill-mesh">Mesh: menunggu</span>
        </div>
        <div class="cell-body" style="justify-content:flex-start;">
          <div class="topo">
            <div class="node black">
              <strong id="node-name">EDGE_01</strong>
              <span class="mono" id="node-cpu">CPU: 80 MHz</span>
              <span class="mono" id="node-heap">Heap: -- KB</span>
            </div>
            <div class="join">+</div>
            <div class="node">
              <strong>CoolMeshNet</strong>
              <span class="mono">painlessMesh</span>
              <span class="mono">Port 5555</span>
            </div>
            <div class="join">+</div>
            <div class="node">
              <strong>Gateway</strong>
              <span class="mono" id="node-rssi">RSSI: -- dBm</span>
              <span class="mono">MQTT + HTTP</span>
            </div>
          </div>

          <div class="scen">
            <b>Uji skenario presentasi</b>
            <p>Jalankan alur darurat langsung tanpa memanaskan sensor DHT22.</p>
            <div class="row">
              <button class="btn" id="sc-normal" onclick="setScenario('normal')">Normal</button>
              <button class="btn" id="sc-overheat" onclick="setScenario('overheat')">Overheat</button>
              <button class="btn" id="sc-door" onclick="setScenario('door')">Pintu terbuka</button>
            </div>
          </div>
        </div>
      </section>
    </div>

    <section class="cell" style="margin-bottom:24px;">
      <div class="cell-head">
        <span>Log aktivitas dan peringatan</span>
        <span class="chip mono">Refresh 1,5 d</span>
      </div>
      <div class="cell-body">
        <div class="logs" id="logs"></div>
      </div>
    </section>

    <footer class="footer">
      Kelompok 15 &bull; Ferdyano (2406353723) &bull; Nicholas Edmund Tanaka (2406352986) &bull; David Alexander (2406351592) &bull; Tubagus Daffa
    </footer>
  </div>

  <script>
    let latestHistory = [];
    const $ = (id) => document.getElementById(id);

    function esc(v) {
      return String(v).replace(/[&<>"']/g, (c) => (
        { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
      ));
    }

    function clamp(v, lo, hi) { return Math.max(lo, Math.min(hi, v)); }

    // mode: 'on' (hitam penuh) atau 'hatch' (garis diagonal)
    function renderMeter(id, count, mode, total) {
      const el = $(id);
      total = total || 10;
      el.style.gridTemplateColumns = `repeat(${total}, 1fr)`;
      let html = '';
      for (let i = 0; i < total; i++) {
        html += `<div class="seg-cell ${i < count ? mode : ''}"></div>`;
      }
      el.innerHTML = html;
    }

    async function sendControl(payload) {
      try {
        await fetch('/api/control', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify(payload)
        });
      } catch (e) {
        console.error(e);
      }
      refreshState();
    }

    function toggleFan() { sendControl({ fan_override: !$('btn-fan').classList.contains('on') }); }
    function muteAlarm() { sendControl({ mute: true }); }
    function toggleSim() { sendControl({ sim_mode: !$('btn-sim').classList.contains('on') }); }
    function setScenario(scen) { sendControl({ sim_mode: true, sim_scenario: scen }); }

    function drawChart(items) {
      const canvas = $('chart');
      const dpr = window.devicePixelRatio || 1;
      const rect = canvas.getBoundingClientRect();
      if (rect.width === 0 || rect.height === 0) return;
      canvas.width = Math.round(rect.width * dpr);
      canvas.height = Math.round(rect.height * dpr);
      const ctx = canvas.getContext('2d');
      ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

      const W = rect.width, H = rect.height;
      const pad = { l: 46, r: 50, t: 24, b: 34 };
      const cw = W - pad.l - pad.r, ch = H - pad.t - pad.b;

      ctx.fillStyle = '#fff';
      ctx.fillRect(0, 0, W, H);
      ctx.font = 'bold 12px "Courier New", monospace';

      // Grid: 5 interval. Kiri = suhu 0-50 °C, kanan = kelembaban 0-100 %.
      for (let g = 0; g <= 5; g++) {
        const y = pad.t + (ch * g) / 5;
        ctx.strokeStyle = '#000';
        ctx.lineWidth = g === 5 ? 0 : 1;
        if (g !== 5) {
          ctx.save();
          ctx.setLineDash([2, 6]);
          ctx.beginPath(); ctx.moveTo(pad.l, y); ctx.lineTo(W - pad.r, y); ctx.stroke();
          ctx.restore();
        }
        ctx.fillStyle = '#000';
        ctx.textAlign = 'right';
        ctx.fillText(String(50 - g * 10), pad.l - 8, y + 4);
        ctx.textAlign = 'left';
        ctx.fillText(String(100 - g * 20), W - pad.r + 8, y + 4);
      }
      ctx.textAlign = 'left';

      ctx.strokeStyle = '#000';
      ctx.lineWidth = 4;
      ctx.beginPath();
      ctx.moveTo(pad.l, pad.t);
      ctx.lineTo(pad.l, H - pad.b);
      ctx.lineTo(W - pad.r, H - pad.b);
      ctx.lineTo(W - pad.r, pad.t);
      ctx.stroke();

      if (!items || items.length === 0) {
        ctx.fillStyle = '#000';
        ctx.font = 'bold 15px Arial, sans-serif';
        ctx.fillText('Menunggu data telemetry masuk...', pad.l + 20, pad.t + ch / 2);
        return;
      }

      const xFor = (i) => pad.l + (items.length === 1 ? cw / 2 : (i / (items.length - 1)) * cw);
      const yTemp = (v) => pad.t + ch - (clamp(v, 0, 50) / 50) * ch;
      const yHum = (v) => pad.t + ch - (clamp(v, 0, 100) / 100) * ch;

      // Kelembaban: titik-titik tebal
      ctx.save();
      ctx.strokeStyle = '#000';
      ctx.lineWidth = 4;
      ctx.setLineDash([2, 7]);
      ctx.lineCap = 'butt';
      ctx.beginPath();
      items.forEach((d, i) => {
        const x = xFor(i), y = yHum(d.hum);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();
      ctx.restore();

      // Batas suhu: garis putus-putus + label hitam
      const latestLimit = items[items.length - 1].limit;
      const yLim = yTemp(latestLimit);
      ctx.save();
      ctx.setLineDash([16, 8]);
      ctx.strokeStyle = '#000';
      ctx.lineWidth = 3;
      ctx.beginPath(); ctx.moveTo(pad.l, yLim); ctx.lineTo(W - pad.r, yLim); ctx.stroke();
      ctx.restore();

      const label = `BATAS ${latestLimit.toFixed(1)}°C`;
      const lw = ctx.measureText(label).width + 14;
      const ly = clamp(yLim - 22, pad.t + 2, H - pad.b - 22);
      ctx.fillStyle = '#000';
      ctx.fillRect(pad.l + 8, ly, lw, 20);
      ctx.fillStyle = '#fff';
      ctx.fillText(label, pad.l + 15, ly + 14);

      // Suhu: garis solid tebal
      ctx.strokeStyle = '#000';
      ctx.lineWidth = 5;
      ctx.lineJoin = 'miter';
      ctx.beginPath();
      items.forEach((d, i) => {
        const x = xFor(i), y = yTemp(d.temp);
        if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
      });
      ctx.stroke();

      // Titik persegi: putih = normal, hitam besar = alarm
      items.forEach((d, i) => {
        const x = xFor(i), y = yTemp(d.temp);
        const s = d.alarm ? 11 : 8;
        ctx.fillStyle = d.alarm ? '#000' : '#fff';
        ctx.fillRect(x - s / 2, y - s / 2, s, s);
        ctx.strokeStyle = '#000';
        ctx.lineWidth = 3;
        ctx.strokeRect(x - s / 2, y - s / 2, s, s);
      });

      ctx.fillStyle = '#000';
      ctx.font = 'bold 12px "Courier New", monospace';
      const marks = Array.from(new Set([0, Math.floor(items.length / 2), items.length - 1]));
      marks.forEach((i) => {
        const x = xFor(i);
        ctx.fillText(items[i].time, clamp(x - 28, pad.l - 6, W - pad.r - 56), H - 10);
      });
    }

    async function refreshState() {
      try {
        const res = await fetch('/api/state');
        if (!res.ok) throw new Error('HTTP ' + res.status);
        const payload = await res.json();
        const s = payload.state;
        latestHistory = payload.history || [];

        // Chip status
        const pillSrc = $('pill-source');
        pillSrc.textContent = `Sumber: ${s.source}`;
        pillSrc.className = 'chip' + (s.sim_mode ? ' solid' : '');

        const pillMqtt = $('pill-mqtt');
        pillMqtt.textContent = s.mqtt_connected ? 'MQTT: terhubung' : 'MQTT: offline, mencoba lagi';
        pillMqtt.className = 'chip' + (s.mqtt_connected ? ' solid' : '');

        const age = payload.data_age_sec;
        const stale = !s.sim_mode && age !== null && age > 15;
        const pillAge = $('pill-age');
        pillAge.textContent = `Update: ${s.last_updated}` + (stale ? ` (basi ${Math.round(age)} d)` : '');
        pillAge.className = 'chip mono' + (stale ? ' solid' : '');
        $('pill-packets').textContent = `${s.packet_count} paket`;

        // Tombol
        const btnSim = $('btn-sim');
        btnSim.textContent = `Mode demo: ${s.sim_mode ? 'nyala' : 'mati'}`;
        btnSim.classList.toggle('on', !!s.sim_mode);

        const btnFan = $('btn-fan');
        btnFan.textContent = `Kipas manual: ${payload.fan_override ? 'nyala' : 'mati'}`;
        btnFan.classList.toggle('on', !!payload.fan_override);

        ['normal', 'overheat', 'door'].forEach((k) => {
          $('sc-' + k).classList.toggle('on', !!s.sim_mode && s.sim_scenario === k);
        });

        // Suhu
        const diff = s.temp - s.limit;
        const over = diff > 0;
        $('val-temp').textContent = s.temp.toFixed(2);
        $('pill-limit').textContent = `Batas ${s.limit.toFixed(1)} °C`;
        $('sub-temp').textContent = over
          ? `+${diff.toFixed(1)} °C melebihi batas BLE`
          : (s.packet_count === 0 ? 'Belum ada data' : `${diff.toFixed(1)} °C di bawah batas BLE`);
        $('cell-temp').classList.toggle('inv', over);
        const tSegs = clamp(Math.round((s.temp / Math.max(1, s.limit * 1.25)) * 20), 1, 20);
        renderMeter('meter-temp', tSegs, 'on', 20);

        // Kelembaban
        $('val-hum').textContent = s.hum.toFixed(2);
        renderMeter('meter-hum', clamp(Math.round(s.hum / 10), 1, 10), 'on', 10);

        // Pintu
        const doorOpen = s.door === 1;
        const graceRem = payload.grace_remaining_sec;
        const doorAlarm = doorOpen && graceRem <= 0;
        $('val-door').textContent = doorOpen ? 'Terbuka' : 'Tertutup';
        const pg = $('pill-grace');
        pg.textContent = doorOpen ? (graceRem > 0 ? `Sisa ${Math.ceil(graceRem)} d` : 'Alarm') : 'Tenggang 10 d';
        pg.className = 'chip mono' + (doorOpen && graceRem > 0 ? ' hatch' : '');
        if (doorOpen && graceRem > 0) pg.innerHTML = `<span>${esc(pg.textContent)}</span>`;
        $('sub-door').textContent = doorOpen
          ? (graceRem > 0 ? `Tutup dalam ${graceRem.toFixed(1)} detik.` : 'Terbuka lebih dari 10 detik.')
          : 'GPIO 33 stabil (LOW ke GND)';
        $('cell-door').classList.toggle('inv', doorAlarm);
        if (doorOpen) {
          renderMeter('meter-door', clamp(Math.round(10 - graceRem), 1, 10), doorAlarm ? 'on' : 'hatch', 10);
        } else {
          renderMeter('meter-door', 10, 'on', 10);
        }

        // Relay dan buzzer
        const relayOn = s.relay === 1;
        $('val-relay').textContent = relayOn ? 'Kipas nyala' : 'Kipas mati';
        $('fan-svg').classList.toggle('spin', relayOn);
        $('cell-relay').classList.toggle('inv', relayOn);
        renderMeter('meter-relay', relayOn ? 10 : 0, 'on', 10);

        let buzzText = 'diam';
        if (s.alarm === 1 && s.muted === 1) buzzText = 'dibungkam (muted)';
        else if (s.alarm === 1) buzzText = 'berbunyi (GPIO 27 HIGH)';
        $('sub-buzzer').textContent = `Buzzer: ${buzzText}`;

        // Banner status
        const banner = $('status-banner');
        const bTitle = $('banner-title');
        const bSub = $('banner-sub');
        if (s.alarm === 1) {
          banner.className = 'banner danger';
          bTitle.textContent = s.muted ? 'Darurat, buzzer dibungkam' : 'Darurat: alarm aktif';
          bSub.textContent = over
            ? `Suhu (${s.temp.toFixed(1)} °C) melewati batas (${s.limit.toFixed(1)} °C). Kipas pendingin aktif.`
            : 'Pintu ruang pendingin terbuka melewati batas waktu 10 detik.';
        } else if (doorOpen) {
          banner.className = 'banner warn';
          bTitle.textContent = `Pintu terbuka (${Math.max(0, graceRem).toFixed(1)} d)`;
          bSub.textContent = 'Buzzer berbunyi otomatis jika pintu tidak ditutup dalam 10 detik.';
        } else {
          banner.className = 'banner';
          bTitle.textContent = 'Sistem aman';
          bSub.textContent = s.packet_count === 0
            ? 'Menunggu paket telemetry dari Gateway, atau nyalakan Mode demo untuk simulasi.'
            : `Suhu ruang pendingin stabil (${s.temp.toFixed(1)} °C), pintu tertutup, sistem normal.`;
        }
        // Tombol di dalam banner ikut state aktif
        $('btn-fan').classList.toggle('on', !!payload.fan_override);

        // Topologi
        $('node-name').textContent = s.node;
        $('node-cpu').textContent = `CPU: ${s.cpu_mhz} MHz`;
        $('node-heap').textContent = `Heap: ${(s.heap / 1024).toFixed(1)} KB`;
        $('node-rssi').textContent = `RSSI: ${s.rssi} dBm`;
        const pMesh = $('pill-mesh');
        pMesh.textContent = s.mesh_online ? 'Mesh: online' : 'Mesh: menunggu';
        pMesh.className = 'chip' + (s.mesh_online ? ' solid' : '');

        // Log
        const evs = payload.events || [];
        $('logs').innerHTML = evs.length ? evs.map((ev) => {
          const lvl = ['ok', 'info', 'warn', 'danger'].includes(ev.level) ? ev.level : 'info';
          const badge = lvl === 'warn'
            ? `<span class="badge warn"><b>WARN</b></span>`
            : `<span class="badge ${lvl}">${lvl.toUpperCase()}</span>`;
          return `<div class="log-row ${lvl}"><span class="t">${esc(ev.time)}</span>${badge}<span>${esc(ev.message)}</span></div>`;
        }).join('') : '<div class="log-row"><span class="t">--:--:--</span><span class="badge">INFO</span><span>Belum ada event tercatat.</span></div>';

        drawChart(latestHistory);
      } catch (e) {
        console.error(e);
        const pillAge = $('pill-age');
        pillAge.textContent = 'Server dashboard tidak terjangkau';
        pillAge.className = 'chip solid mono';
      }
    }

    window.addEventListener('resize', () => drawChart(latestHistory));
    refreshState();
    setInterval(refreshState, 1500);
  </script>
</body>
</html>
"""


@app.route("/", methods=["GET"])
def index():
    return Response(HTML_DASHBOARD, mimetype="text/html")


@app.route("/api/state", methods=["GET"])
@app.route("/api/data", methods=["GET"])
def get_state():
    with state_lock:
        s = dict(system_state)
        hist = list(history)
        ev = list(events)
        fan_ov = control_state["fan_override"]

    now = time.time()
    grace_rem = 10.0
    if s["door"] == 1 and s["door_opened_epoch"]:
        grace_rem = max(0.0, 10.0 - (now - s["door_opened_epoch"]))

    data_age = round(now - s["last_rx_epoch"], 1) if s["last_rx_epoch"] else None

    return jsonify({
        "state": s,
        "history": hist,
        "events": ev,
        "fan_override": fan_ov,
        "grace_remaining_sec": round(grace_rem, 1),
        "data_age_sec": data_age,
    }), 200


@app.route("/api/control", methods=["POST"])
def post_control():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        data = {}
    cmd_to_send = {}

    with state_lock:
        if "fan_override" in data:
            control_state["fan_override"] = bool(data["fan_override"])
            system_state["fan_override"] = control_state["fan_override"]
            cmd_to_send["fan_override"] = control_state["fan_override"]
            log_event("info", f"Dashboard mengubah Kipas Manual menjadi {'ON' if control_state['fan_override'] else 'OFF'}.")

        if "mute" in data and data["mute"]:
            control_state["mute"] = True
            system_state["muted"] = 1
            cmd_to_send["mute"] = True
            log_event("warn", "Perintah Mute Buzzer dikirim dari Dashboard.")

        if "sim_mode" in data:
            system_state["sim_mode"] = bool(data["sim_mode"])
            log_event("info", f"Mode Simulasi Demo {'DIAKTIFKAN' if system_state['sim_mode'] else 'DIMATIKAN'}.")

        if "sim_scenario" in data:
            scen = str(data["sim_scenario"])
            if scen not in ("normal", "overheat", "door"):
                scen = "normal"
            system_state["sim_scenario"] = scen
            log_event("info", f"Skenario simulasi diubah ke '{scen}'.")

        ctrl_copy = dict(control_state)

    if cmd_to_send:
        mqtt_send_queue.append(json.dumps(cmd_to_send))

    return jsonify({"status": "ok", "control": ctrl_copy}), 200


@app.route("/api/telemetry", methods=["POST"])
@app.route("/data", methods=["POST"])
@app.route("/update", methods=["POST"])
def receive_telemetry():
    if request.is_json:
        payload = request.get_json(silent=True)
        if not isinstance(payload, dict):
            return jsonify({"status": "error", "message": "Payload JSON harus berupa objek"}), 400
    elif request.form:
        payload = request.form.to_dict()
    else:
        raw = request.get_data(as_text=True).strip()
        parts = [p.strip() for p in raw.split(",")]
        if len(parts) == 3:
            payload = {"node": parts[0], "temp": parts[1], "hum": parts[2]}
        else:
            return jsonify({"status": "error", "message": "Format payload tidak dikenali"}), 400

    try:
        apply_telemetry(payload, "HTTP Gateway")
    except (TypeError, ValueError):
        return jsonify({"status": "error", "message": "Nilai telemetry tidak valid"}), 400

    with state_lock:
        resp = {
            "status": "success",
            "fan_override": control_state["fan_override"],
            "mute": control_state["mute"],
        }
        control_state["mute"] = False  # Mute bersifat sekali kirim; reset setelah dikirim ke gateway

    return jsonify(resp), 200


@app.route("/api/export.csv", methods=["GET"])
def export_csv():
    with state_lock:
        rows = list(history)
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Waktu", "Suhu (C)", "Kelembaban (%)", "Batas BLE (C)", "Pintu", "Relay", "Alarm"])
    for r in rows:
        writer.writerow([r["time"], r["temp"], r["hum"], r["limit"], r["door"], r["relay"], r["alarm"]])
    return Response(
        buf.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": "attachment; filename=coolmesh_telemetry.csv"},
    )


if __name__ == "__main__":
    log_event("info", "Dashboard CoolMesh RTOS dimulai. Menunggu data MQTT atau HTTP Gateway...")
    threading.Thread(target=mqtt_worker, daemon=True).start()
    threading.Thread(target=simulator_worker, daemon=True).start()
    app.run(host="0.0.0.0", port=5000, debug=False)