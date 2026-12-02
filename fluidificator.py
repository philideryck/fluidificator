#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Fluidificator 4.3 — supprime les saccades et fluidifie les vidéos (50/60/120 i/s).

Moteur : interpolation par flux optique (OpenCV DIS) répartie sur tous les cœurs, images échangées entre
processus par mémoire partagée (aucune copie), retiming unifié (cadence irrégulière, images perdues, images
figées, faible cadence), cadence d'origine retrouvée quand les images sont répétées selon un motif régulier
(25/50 i/s enregistrés en 30/60…), garde-fou contre les artefacts (changements de plan, flashs),
décodage et encodage matériels via FFmpeg (VideoToolbox, NVENC, QSV, AMF).

  python3 fluidificator.py               → interface (fenêtre d'appli)
  python3 fluidificator.py VIDEO…        → ligne de commande (voir --help)
"""
import argparse
import collections
import fractions
import glob
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import queue
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
import zipfile
try:
    from multiprocessing import shared_memory as _shm_mod
except Exception:                       # Python sans mémoire partagée : transport classique
    _shm_mod = None
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

VERSION = "4.3.4"
APP = "Fluidificator"
# 4.2 — Fluidificator INDÉPENDANT : identité, dossier de données et ports à lui. Il ne s'ouvre plus sur le moteur de
# l'Atelier Multimédia, ne sert plus de moteur à ses pages, et l'atelier ne le reconnaît plus (donc ne le ferme plus).
APP_ID = "Fluidificator autonome"
PORT_BASE = 8790                        # l'atelier et les Fluidificator 3 à 4.1 utilisent 8765 et suivants
APP_DIR = os.path.dirname(os.path.abspath(__file__))
IS_MAC = sys.platform == "darwin"
IS_WIN = os.name == "nt"
NOWIN = 0x08000000 if IS_WIN else 0
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".mpg", ".mpeg",
             ".wmv", ".flv", ".3gp", ".mxf", ".dv", ".vob", ".ogv", ".hevc", ".h264", ".y4m"}
OUT_RX = re.compile(r"_fluide\d+(_\d+)?\.mp4$", re.I)


def _data_base():
    home = os.path.expanduser("~")
    if IS_MAC:
        return os.path.join(home, "Library", "Application Support")
    if IS_WIN:
        return os.environ.get("LOCALAPPDATA") or os.path.join(home, "AppData", "Local")
    return os.environ.get("XDG_DATA_HOME") or os.path.join(home, ".local", "share")


def _data_dir():
    d = os.path.join(_data_base(), APP_ID)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError:
        d = os.path.join(tempfile.gettempdir(), APP_ID)
        os.makedirs(d, exist_ok=True)
    return d


DATA_DIR = _data_dir()
# Dossier partagé jusqu'à la 4.1 avec l'Atelier Multimédia : seulement LU (moteur optique et FFmpeg déjà téléchargés,
# réglages repris une fois) pour ne rien retélécharger ; le Fluidificator n'y écrit plus jamais.
OLD_DATA_DIR = os.path.join(_data_base(), APP)
_PYTAG = "py%d%d-%s" % (sys.version_info[0], sys.version_info[1], (platform.machine() or "x").lower())
ENGINE_DIR = os.path.join(DATA_DIR, "moteur", _PYTAG)
ENGINE_DIRS = [ENGINE_DIR, os.path.join(OLD_DATA_DIR, "moteur", _PYTAG)]
for _d in reversed(ENGINE_DIRS):
    if os.path.isdir(_d) and _d not in sys.path:
        sys.path.insert(0, _d)

np = None
cv2 = None
ENGINE_ERR = ""


def load_engine():
    """Charge numpy + OpenCV (moteur optique). Renvoie True si disponible."""
    global np, cv2, ENGINE_ERR
    if np is not None and cv2 is not None:
        return True
    try:
        import importlib
        importlib.invalidate_caches()
        for d in reversed(ENGINE_DIRS):
            if os.path.isdir(d) and d not in sys.path:
                sys.path.insert(0, d)
        import cv2 as _cv2
        import numpy as _np
        if not hasattr(_cv2, "DISOpticalFlow_create"):
            raise ImportError("OpenCV sans DISOpticalFlow")
        np, cv2 = _np, _cv2
        ENGINE_ERR = ""
        return True
    except Exception as e:  # noqa
        ENGINE_ERR = "%s: %s" % (type(e).__name__, e)
        return False


load_engine()

# ───────────────────────────── journal ─────────────────────────────
QUIET = False
LOG_TAIL = collections.deque(maxlen=500)
_log_lock = threading.Lock()


def _log_path():
    p = os.path.join(APP_DIR, "fluidificator.log")
    try:
        with open(p, "a", encoding="utf-8"):
            pass
        return p
    except OSError:
        return os.path.join(DATA_DIR, "fluidificator.log")


LOG_PATH = None


def log(*a):
    global LOG_PATH
    line = time.strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
    with _log_lock:
        LOG_TAIL.append(line)
        try:
            if LOG_PATH is None:
                LOG_PATH = _log_path()
                if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > 2_000_000:
                    os.replace(LOG_PATH, LOG_PATH + ".ancien")
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(time.strftime("%Y-%m-%d ") + line + "\n")
        except OSError:
            pass
    if not QUIET:
        try:
            print(line, flush=True)
        except Exception:
            pass


# ───────────────────────────── utilitaires ─────────────────────────────
def run(cmd, timeout=None, **kw):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL,
                          timeout=timeout, creationflags=NOWIN, **kw)


def popen(cmd, **kw):
    return subprocess.Popen(cmd, creationflags=NOWIN, **kw)


def natkey(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def even(x):
    return max(2, int(round(x / 2.0)) * 2)


def fmt_dur(s):
    if s is None:
        return "?"
    s = int(round(s))
    if s < 60:
        return "%d s" % s
    if s < 3600:
        return "%d min %02d" % (s // 60, s % 60)
    return "%d h %02d" % (s // 3600, (s % 3600) // 60)


def parse_time(v):
    """'90', '1:30', '1:02:03.5' → secondes (float) ou None."""
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return float(v) if v >= 0 else None
    v = str(v).strip().replace(",", ".")
    if not v:
        return None
    try:
        parts = [float(p) for p in v.split(":")]
    except ValueError:
        return None
    t = 0.0
    for p in parts:
        t = t * 60 + p
    return t if t >= 0 else None


def unique_path(p):
    if not os.path.exists(p):
        return p
    root, ext = os.path.splitext(p)
    i = 2
    while os.path.exists("%s_%d%s" % (root, i, ext)):
        i += 1
    return "%s_%d%s" % (root, i, ext)


def safe_unlink(p):
    # Windows garde parfois le fichier verrouillé un instant après l'arrêt de FFmpeg : on réessaie.
    for i in range(6 if IS_WIN else 1):
        try:
            if p and os.path.exists(p):
                os.remove(p)
            return
        except OSError:
            time.sleep(0.3)


NOTIFY_MIN = float(os.environ.get("FLUID_NOTIFY_MIN") or 45)     # 3.4 : au-delà, une notification annonce la fin


def notify(title, msg, sound=True):
    """3.4 : notification du système (Mac : Centre de notifications + son ; Windows : bulle ; Linux : notify-send)."""
    test = os.environ.get("FLUID_TEST_NOTIFY")
    if test:                                  # tests : la notification est écrite dans un fichier
        try:
            with open(test, "a", encoding="utf-8") as fo:
                fo.write(json.dumps({"title": title, "msg": msg}, ensure_ascii=False) + "\n")
        except Exception:
            pass
        return
    try:
        if IS_MAC:
            q = lambda x: str(x).replace("\\", "\\\\").replace('"', '\\"')
            script = 'display notification "%s" with title "%s"%s' % (q(msg), q(title), ' sound name "Glass"' if sound else "")
            popen(["/usr/bin/osascript", "-e", script], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif IS_WIN:
            ps = ("Add-Type -AssemblyName System.Windows.Forms; $n=New-Object System.Windows.Forms.NotifyIcon; "
                  "$n.Icon=[System.Drawing.SystemIcons]::Information; $n.BalloonTipTitle=$env:FL_T; $n.BalloonTipText=$env:FL_M; "
                  "$n.Visible=$true; $n.ShowBalloonTip(8000); Start-Sleep -Seconds 9; $n.Dispose()")
            popen(["powershell", "-NoProfile", "-WindowStyle", "Hidden", "-Command", ps], env=dict(os.environ, FL_T=title, FL_M=msg),
                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif shutil.which("notify-send"):
            popen(["notify-send", title, msg], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log("notification impossible :", e)


def notify_long(settings, title, msg, elapsed):
    """Notifie seulement les traitements longs, et seulement si le réglage « notifier » est actif."""
    v = (settings or {}).get("notifier", True)
    if elapsed >= NOTIFY_MIN and v not in (False, 0, "0", "non", "false"):
        notify(title, msg)


class KeepAwake:
    """3.3 : empêche la mise en veille automatique tant qu'un traitement tourne (compteur partagé).
    Mac : caffeinate (s'arrête seul si le moteur s'arrête) ; Windows : SetThreadExecutionState.
    L'écran peut s'éteindre ; seul le capot fermé met encore l'ordinateur en veille."""

    def __init__(self):
        self.n = 0
        self.lock = threading.Lock()
        self.proc = None
        self.ev = None

    def __enter__(self):
        self.acquire()
        return self

    def __exit__(self, *a):
        self.release()

    def acquire(self):
        with self.lock:
            self.n += 1
            if self.n == 1:
                self._on()

    def release(self):
        with self.lock:
            self.n = max(0, self.n - 1)
            if self.n == 0:
                self._off()

    def _on(self):
        try:
            test = os.environ.get("FLUID_TEST_AWAKE")          # tests : commande factice qui tient le verrou
            if test:
                self.proc = popen(test.split() + [str(os.getpid())], stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif IS_MAC and os.path.exists("/usr/bin/caffeinate"):
                self.proc = popen(["/usr/bin/caffeinate", "-i", "-m", "-s", "-w", str(os.getpid())],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            elif IS_WIN:
                ev = threading.Event()
                self.ev = ev

                def hold():
                    import ctypes
                    k = ctypes.windll.kernel32
                    k.SetThreadExecutionState(0x80000000 | 0x00000001)     # ES_CONTINUOUS | ES_SYSTEM_REQUIRED
                    ev.wait()
                    k.SetThreadExecutionState(0x80000000)
                threading.Thread(target=hold, daemon=True).start()
        except Exception as e:
            log("anti-veille indisponible :", e)

    def _off(self):
        p, self.proc = self.proc, None
        if p is not None:
            try:
                p.terminate()
                p.wait(timeout=5)
            except Exception:
                pass
        ev, self.ev = self.ev, None
        if ev is not None:
            ev.set()

    @property
    def active(self):
        return self.n > 0


AWAKE = KeepAwake()


def lower_priority():
    """Processus de calcul en priorité basse : l'ordinateur reste réactif pendant un traitement."""
    try:
        if IS_WIN:
            import ctypes
            k = ctypes.windll.kernel32
            k.SetPriorityClass(k.GetCurrentProcess(), 0x4000)      # BELOW_NORMAL_PRIORITY_CLASS
        else:
            os.nice(5)
    except Exception:
        pass


def frac(v, default=None):
    try:
        if v in (None, "", "0/0", "N/A"):
            return default
        f = fractions.Fraction(str(v).replace(":", "/")).limit_denominator(100000)    # 3.9 : « 64:45 » (pixels non carrés)
        return f if f > 0 else default
    except (ValueError, ZeroDivisionError):
        return default


def default_out_dir():
    home = os.path.expanduser("~")
    for name in (("Movies",) if IS_MAC else ("Videos", "Vidéos")):
        d = os.path.join(home, name)
        if os.path.isdir(d):
            return os.path.join(d, APP)
    return os.path.join(home, APP)


def reveal(path):
    try:
        if IS_MAC:
            popen(["open", "-R", path])
        elif IS_WIN:
            popen('explorer /select,"%s"' % os.path.normpath(path))
        else:
            popen(["xdg-open", os.path.dirname(path)])
    except Exception as e:
        log("reveal:", e)


def open_file(path):
    try:
        if IS_MAC:
            popen(["open", path])
        elif IS_WIN:
            os.startfile(path)  # noqa
        else:
            popen(["xdg-open", path])
    except Exception as e:
        log("open:", e)


# ───────────────────────────── FFmpeg ─────────────────────────────
def find_tool(name):
    exe = name + (".exe" if IS_WIN else "")
    first = [APP_DIR, os.path.join(APP_DIR, "bin"), os.path.join(DATA_DIR, "bin"), os.path.join(OLD_DATA_DIR, "bin")]
    for d in first:
        p = os.path.join(d, exe)
        if os.path.isfile(p):
            return p
    p = shutil.which(name)
    if p:
        return p
    extra = ["/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/opt/local/bin", r"C:\ffmpeg\bin"]
    la = os.environ.get("LOCALAPPDATA")
    if la:
        extra.append(os.path.join(la, "Microsoft", "WinGet", "Links"))
        extra += glob.glob(os.path.join(la, "Microsoft", "WinGet", "Packages", "*FFmpeg*", "*", "bin"))
    for d in extra:
        p = os.path.join(d, exe)
        if os.path.isfile(p):
            return p
    return None


# encodeurs candidats par ordre de préférence
ENC_LADDER = {
    # 4.1.1 : Media Foundation (h264_mf / hevc_mf, Windows 10 et 11) passe par la puce vidéo de n'importe quelle carte
    # (Intel, AMD, NVIDIA) même quand Quick Sync / AMF / NVENC ne sont pas joignables directement par FFmpeg.
    # Sur un PC à 2 cœurs, l'encodage x264 prend à lui seul plus d'un tiers du processeur.
    "h264": ["h264_videotoolbox", "h264_nvenc", "h264_qsv", "h264_amf", "h264_mf", "libx264"],
    "hevc": ["hevc_videotoolbox", "hevc_nvenc", "hevc_qsv", "hevc_amf", "hevc_mf", "libx265"],
}
HW_LABEL = {"videotoolbox": "VideoToolbox (Apple)", "nvenc": "NVENC (NVIDIA)", "qsv": "Quick Sync (Intel)",
            "amf": "AMF (AMD)", "_mf": "Media Foundation (Windows)", "libx264": "processeur (x264)",
            "libx265": "processeur (x265)"}


class FF:
    ffmpeg = None
    ffprobe = None
    ok = False
    version = ""
    major = 0
    fps_mode = False
    showinfo = "showinfo"
    encoders = set()
    filters = set()
    working = {}          # nom -> {"8": bool, "10": bool}
    validated = threading.Event()
    vt_speed = False      # 3.3 : VideoToolbox accepte -prio_speed (encodage prioritaire sur la vitesse)
    scale_threads = False  # 3.3 : le filtre scale accepte threads=0 (mise à l'échelle sur tous les cœurs)

    @classmethod
    def refresh(cls):
        cls.ffmpeg = find_tool("ffmpeg")
        cls.ffprobe = find_tool("ffprobe")
        cls.ok = bool(cls.ffmpeg and cls.ffprobe)
        cls.encoders, cls.filters, cls.working = set(), set(), {}
        cls.validated.clear()
        if not cls.ok:
            cls.version = ""
            return False
        try:
            out = run([cls.ffmpeg, "-hide_banner", "-version"], timeout=20).stdout.decode("utf-8", "replace")
            cls.version = (out.splitlines() or [""])[0].replace("ffmpeg version ", "").split(" Copyright")[0]
            m = re.match(r"n?(\d+)\.", cls.version)
            cls.major = int(m.group(1)) if m else 99
            out = run([cls.ffmpeg, "-hide_banner", "-encoders"], timeout=20).stdout.decode("utf-8", "replace")
            cls.encoders = set(re.findall(r"^\s*V[\w.]{5}\s+(\S+)", out, re.M))
            out = run([cls.ffmpeg, "-hide_banner", "-filters"], timeout=20).stdout.decode("utf-8", "replace")
            cls.filters = set(re.findall(r"^\s*[\w.]{2,3}\s+(\w+)\s+\S+->\S+", out, re.M))
            r = run([cls.ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "nullsrc=s=32x32:d=0.1",
                     "-fps_mode", "passthrough", "-f", "null", "-"], timeout=20)
            cls.fps_mode = r.returncode == 0
            r = run([cls.ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "nullsrc=s=32x32:d=0.1",
                     "-vf", "showinfo=checksum=0", "-f", "null", "-"], timeout=20)
            cls.showinfo = "showinfo=checksum=0" if r.returncode == 0 else "showinfo"
            r = run([cls.ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x48:d=0.1",
                     "-vf", "scale=32:24:flags=lanczos:threads=0", "-f", "null", "-"], timeout=20)
            cls.scale_threads = r.returncode == 0 and os.environ.get("FLUID_NO_SCALE_THREADS") is None
        except Exception as e:
            log("ffmpeg: détection incomplète:", e)
        return True

    @classmethod
    def vsync(cls, mode):
        return ["-fps_mode", mode] if cls.fps_mode else ["-vsync", mode]

    @classmethod
    def _valid_key(cls):
        try:
            st = os.stat(cls.ffmpeg)
            return "%s|%s|%s|%d|%d|%s" % (VERSION, cls.ffmpeg, cls.version, st.st_size, int(st.st_mtime), platform.node())
        except (OSError, TypeError):
            return None

    @classmethod
    def validate(cls):
        """Vérifie par un vrai mini-encodage quels encodeurs fonctionnent sur cette machine.
        3.8 : résultat mémorisé (même FFmpeg, même machine, moins de 7 jours) → moteur prêt tout de suite au démarrage
        (≈ 15 s d'essais sur un PC 2 cœurs) ; les essais sont refaits ensuite en arrière-plan pour rester à jour."""
        cache = os.path.join(DATA_DIR, "encodeurs.json")
        key = cls._valid_key()
        if key and not cls.validated.is_set():
            try:
                with open(cache, encoding="utf-8") as f:
                    c = json.load(f)
                if c.get("key") == key and time.time() - c.get("time", 0) < 7 * 86400 and c.get("working"):
                    cls.working, cls.vt_speed = c["working"], bool(c.get("vt_speed"))
                    cls.validated.set()
                    ok = [n for n, s in cls.working.items() if s.get("8")]
                    log("encodeurs opérationnels (mémorisés) :", ", ".join(ok) or "aucun")
                    threading.Thread(target=cls._validate_now, args=(cache, key, True), daemon=True).start()
                    return cls.working
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                pass
        return cls._validate_now(cache, key, False)

    @classmethod
    def _validate_now(cls, cache=None, key=None, quiet=False):
        if quiet:
            time.sleep(20)                       # laisse d'abord la place à ce que l'utilisateur ouvre
        res = {}
        cls.vt_speed = False                 # 3.3 : les essais de base se font sans le mode vitesse
        for fam, lst in ENC_LADDER.items():
            for name in lst:
                if name not in cls.encoders:
                    continue
                if not IS_MAC and "videotoolbox" in name:
                    continue
                if not IS_WIN and name.endswith("_mf"):
                    continue
                st = {}
                for bits in (8, 10):
                    if bits == 10 and name == "libx264":
                        st["10"] = False
                        continue
                    args = enc_args(name, 320, 240, 30, "standard", bits)
                    cmd = [cls.ffmpeg, "-hide_banner", "-v", "error", "-f", "lavfi", "-i",
                           "testsrc2=s=320x240:r=30:d=0.4", "-vf", "format=" + ("yuv420p10le" if bits == 10 else "yuv420p")
                           ] + args + ["-f", "null", "-"]
                    try:
                        r = run(cmd, timeout=40)
                        st[str(bits)] = r.returncode == 0
                    except Exception:
                        st[str(bits)] = False
                res[name] = st
        # 3.3 : mode « vitesse » de VideoToolbox, gardé seulement si un vrai mini-encodage l'accepte sans erreur
        vt = [n for n, s in res.items() if "videotoolbox" in n and s.get("8")]
        cls.vt_speed = False
        if vt and os.environ.get("FLUID_NO_PRIO_SPEED") is None:
            ok_all = True
            for name in vt:
                cmd = [cls.ffmpeg, "-hide_banner", "-v", "warning", "-f", "lavfi", "-i", "testsrc2=s=320x240:r=30:d=0.4",
                       "-vf", "format=yuv420p"] + enc_args(name, 320, 240, 30, "standard", 8) + ["-prio_speed", "1", "-f", "null", "-"]
                try:
                    r = run(cmd, timeout=40)
                    txt = (r.stderr or b"").decode("utf-8", "replace").lower()
                    if r.returncode != 0 or "not supported" in txt or "prioritize" in txt:
                        ok_all = False
                except Exception:
                    ok_all = False
            cls.vt_speed = ok_all
        changed = res != cls.working
        cls.working = res
        cls.validated.set()
        ok = [n for n, s in res.items() if s.get("8")]
        if not quiet or changed:
            log("encodeurs opérationnels :", ", ".join(ok) or "aucun",
                "· VideoToolbox mode vitesse" if cls.vt_speed else "", "· mise à l'échelle multicœur" if cls.scale_threads else "")
        if cache and key:
            try:
                with open(cache, "w", encoding="utf-8") as f:
                    json.dump(dict(key=key, time=time.time(), working=res, vt_speed=cls.vt_speed), f)
            except OSError:
                pass
        return res

    @classmethod
    def pick_encoder(cls, codec, bits, cpu=False):
        cls.validated.wait(120)
        for name in ENC_LADDER["hevc" if codec == "hevc" else "h264"]:
            if cpu and not name.startswith("lib"):
                continue
            if cls.working.get(name, {}).get(str(10 if bits > 8 else 8)):
                return name
        if bits > 8:      # 10 bits impossible → retente en HEVC puis en 8 bits
            if codec != "hevc":
                return cls.pick_encoder("hevc", bits, cpu)
            return None
        if codec == "hevc":
            return cls.pick_encoder("h264", 8, cpu)
        return "libx264" if "libx264" in cls.encoders else ("mpeg4" if "mpeg4" in cls.encoders else None)


def enc_label(name):
    if not name:
        return "—"
    for k, v in HW_LABEL.items():
        if k in name:
            return v + (" · rapide" if name in ("libx264", "libx265") and enc_speed() == "rapide" else "")
    return name


def cpu_faible():
    """3.9 : machine modeste (2 cœurs au plus) — un encodage logiciel y tourne à peu près à la vitesse de lecture."""
    return (os.cpu_count() or 2) <= 2


_PROFILE = {}


def machine_profile():
    """4.3 — portrait de la machine, pour le journal, l'interface et le réglage « Cœurs utilisés ».
    Deux cibles de référence : le PC à 2 cœurs (tout est compté : 2 processus de calcul, encodage rapide ou par la
    puce vidéo, 720p proposé) et le Mac à 4 cœurs. Un Mac Apple Silicon annonce plus de cœurs qu'il n'en a de rapides
    (M1 : 8 = 4 rapides + 4 économes, nettement plus lents) : on les distingue ici."""
    n = os.cpu_count() or 2
    if _PROFILE.get("cores") == n:
        return _PROFILE
    perf = eff = 0
    test = os.environ.get("FLUID_TEST_PERF")                  # essais : « 4+4 »
    if test:
        try:
            perf, eff = [int(x) for x in test.split("+")]
        except ValueError:
            perf = eff = 0
    elif IS_MAC:
        try:
            perf = int(run(["sysctl", "-n", "hw.perflevel0.logicalcpu"], timeout=5).stdout.strip() or 0)
            eff = int(run(["sysctl", "-n", "hw.perflevel1.logicalcpu"], timeout=5).stdout.strip() or 0)
        except Exception:
            perf = eff = 0
    if not (perf > 0 and eff > 0 and perf + eff == n):
        perf = eff = 0
    name = "Mac" if IS_MAC else ("PC" if IS_WIN else "Linux")
    cores = ("%d cœurs rapides + %d économes" % (perf, eff)) if perf else ("%d cœur%s" % (n, "s" if n > 1 else ""))
    fast = perf or n
    _PROFILE.clear()
    _PROFILE.update(os=name, cores=n, perf=perf, eff=eff, fast=fast,
                    kind="2c" if n <= 2 else ("4c" if fast <= 4 else "8c"), label="%s · %s" % (name, cores))
    return _PROFILE


def enc_speed():
    """3.9 : vitesse des encodages logiciels (x264 / x265), réglage « encodage » : auto, normal, rapide.
    auto = rapide sur une machine de 4 cœurs au plus (4.1 ; 2 cœurs en 3.9), normal ailleurs. Ne concerne que
    l'encodage logiciel : un encodeur matériel (VideoToolbox, NVENC…) n'est pas touché."""
    try:
        v = str(((Q.settings if Q else None) or load_settings()).get("encodage") or "auto").strip().lower()
    except Exception:
        v = "auto"
    if v in ("normal", "rapide"):
        return v
    return "rapide" if (os.cpu_count() or 2) <= 4 else "normal"


# 3.9 : x264 « rapide » — préréglage ultrafast auquel on rend ce qui coûte peu et rapporte beaucoup (mb-tree, CABAC,
# filtre anti-blocs, 2 images B, quantification adaptative). Mesuré sur un épisode 720p 59,94 i/s (retouche couleurs) :
# 1,4× plus rapide que veryfast pour une taille (+17 %) et une qualité (SSIM 0,9755 contre 0,9768) voisines ;
# ultrafast seul irait à 1,7× mais avec des fichiers 3,7× plus gros.
X264_RAPIDE = "mbtree=1:rc-lookahead=10:aq-mode=1:no-deblock=0:cabac=1:bframes=2:b-adapt=0"


def enc_args(name, W, H, fps, image="standard", bits=8):
    """Arguments d'encodage vidéo pour l'encodeur `name`. image : standard, haute, apercu, leger.
    « leger » (3.9) : version lisible de l'atelier — on vise la vitesse et un décodage facile, pas l'archivage."""
    if image == "leger":
        if name == "libx264":
            return ["-c:v", name, "-preset", "ultrafast", "-crf", "24", "-pix_fmt", "yuv420p",
                    "-g", str(max(12, int(round(float(fps)))))]
        image = "standard"
    if image == "apercu":
        if name.startswith("lib"):
            return ["-c:v", name, "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
                    "-g", str(max(12, int(round(float(fps)))))]
        image = "haute"
    hq = image == "haute"
    hevc = "hevc" in name or "265" in name
    fps = float(fps)
    gop = str(max(12, int(round(fps * 2))))
    ten = bits > 8
    bpp = (0.16 if hq else 0.10) * (0.65 if hevc else 1.0)
    kbps = int(max(1500, W * H * fps * bpp / 1000.0))
    if "videotoolbox" in name:
        a = ["-c:v", name, "-b:v", "%dk" % kbps]
        if hevc:
            a += ["-tag:v", "hvc1", "-profile:v", "main10" if ten else "main"]
        else:
            a += ["-profile:v", "high"]
        a += ["-pix_fmt", "p010le" if ten else "yuv420p"]
        if FF.vt_speed:                     # 3.3 : encodage matériel prioritaire sur la vitesse (vérifié au démarrage)
            a += ["-prio_speed", "1"]
    elif "nvenc" in name:
        a = ["-c:v", name, "-preset", "p5", "-rc", "vbr", "-cq", "19" if hq else "23", "-b:v", "0",
             "-pix_fmt", "p010le" if ten else "yuv420p"]
        if hevc:
            a += ["-tag:v", "hvc1"] + (["-profile:v", "main10"] if ten else [])
    elif "qsv" in name:
        a = ["-c:v", name, "-global_quality", "20" if hq else "24", "-pix_fmt", "p010le" if ten else "nv12"]
        if hevc:
            a += ["-tag:v", "hvc1"]
    elif name.endswith("_mf"):                 # 4.1.1 : Media Foundation, matériel exigé (jamais l'encodeur logiciel de Windows)
        a = ["-c:v", name, "-hw_encoding", "1", "-rate_control", "u_vbr", "-b:v", "%dk" % int(kbps * (1.25 if hq else 1.0)),
             "-pix_fmt", "p010le" if ten else "nv12"]
        if hevc:
            a += ["-tag:v", "hvc1"]
    elif "amf" in name:
        q = "19" if hq else "23"
        a = ["-c:v", name, "-quality", "quality", "-rc", "cqp", "-qp_i", q, "-qp_p", q,
             "-pix_fmt", "p010le" if ten else "nv12"]
        if not hevc:
            a += ["-qp_b", q]
        else:
            a += ["-tag:v", "hvc1"]
    elif name == "libx265":
        vite = enc_speed() == "rapide"
        a = ["-c:v", "libx265", "-preset", ("fast" if hq else "superfast") if vite else ("medium" if hq else "fast"),
             "-crf", "20" if hq else "23",
             "-tag:v", "hvc1", "-pix_fmt", "yuv420p10le" if ten else "yuv420p", "-x265-params", "log-level=error"]
    elif name == "libx264":
        if enc_speed() == "rapide":             # 3.9
            a = (["-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p"] if hq else
                 ["-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-x264-params", X264_RAPIDE, "-pix_fmt", "yuv420p"])
        else:
            a = ["-c:v", "libx264", "-preset", "medium" if hq else "veryfast", "-crf", "17" if hq else "20",
                 "-pix_fmt", "yuv420p"]
    else:
        a = ["-c:v", name, "-q:v", "3", "-pix_fmt", "yuv420p"]
    return a + ["-g", gop]


def scale_threads(vf):
    """3.3 : ajoute threads=0 (tous les cœurs) à chaque filtre scale d'une chaîne de filtres, si FFmpeg l'accepte."""
    if not FF.scale_threads or not vf or "scale=" not in vf:
        return vf
    out, i, n = [], 0, len(vf)
    while i < n:
        j = vf.find("scale=", i)
        if j < 0:
            out.append(vf[i:])
            break
        if j > 0 and (vf[j - 1].isalnum() or vf[j - 1] == "_"):       # zscale=, scale_vt=… : non concernés
            out.append(vf[i:j + 6])
            i = j + 6
            continue
        k, q, depth = j + 6, False, 0
        while k < n:
            c = vf[k]
            if c == "\\":
                k += 2
                continue
            if c == "'":
                q = not q
            elif not q and c == "(":
                depth += 1
            elif not q and c == ")":
                depth -= 1
            elif not q and depth <= 0 and c in ",;[":
                break
            k += 1
        args = vf[j + 6:k]
        out.append(vf[i:k] if "threads" in args else vf[i:k] + ":threads=0")
        i = k
    return "".join(out)


FASTSTART_MAX = int(os.environ.get("FLUID_FASTSTART_MAX") or (1 << 30))   # 3.3 : au-delà de 1 Go, pas de « faststart » (réécriture complète du fichier, inutile en local)


def faststart_args(est_bytes):
    return ["-movflags", "+faststart"] if (est_bytes or 0) < FASTSTART_MAX else []


def hwdec_args(info, calcul="auto"):
    """Décodage par la puce vidéo (sauf en mode « processeur seul »)."""
    if calcul == "cpu":
        return []
    if IS_MAC:
        return ["-hwaccel", "videotoolbox"]
    if info and (info.get("codec") in ("hevc", "av1", "vp9") or info.get("h", 0) > 1100):
        return ["-hwaccel", "auto"]
    if (os.cpu_count() or 2) <= 4 and os.environ.get("FLUID_NO_HWDEC") != "1":
        # 4.1.1 : sur 2 à 4 cœurs, décoder par la puce vidéo rend 10 % du processeur au calcul (FFmpeg repasse seul
        # au logiciel s'il n'y a pas de puce ; un échec relance le traitement en décodage logiciel)
        return ["-hwaccel", "auto"]
    return []


# ───────────────────────────── sondage ─────────────────────────────
def probe(path):
    r = run([FF.ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_streams", "-show_chapters",
             path], timeout=60)
    try:
        d = json.loads(r.stdout.decode("utf-8", "replace") or "{}")
    except ValueError:
        d = {}
    streams = d.get("streams") or []
    vs = [s for s in streams if s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")]
    if not vs:
        raise RuntimeError("aucune piste vidéo lisible" + (" (" + r.stderr.decode("utf-8", "replace").strip()[-160:] + ")"
                                                        if r.stderr else ""))
    v = vs[0]
    fmt = d.get("format") or {}
    w, h = int(v.get("width") or 0), int(v.get("height") or 0)
    if not w or not h:
        raise RuntimeError("dimensions vidéo inconnues")
    fps = frac(v.get("avg_frame_rate")) or frac(v.get("r_frame_rate")) or fractions.Fraction(30)
    rfr = frac(v.get("r_frame_rate"))
    if fps > 300 and rfr and rfr <= 300:
        fps = rfr
    if fps > 300:
        fps = fractions.Fraction(30)
    rot = 0
    for sd in v.get("side_data_list") or []:
        if "rotation" in sd:
            try:
                rot = int(round(float(sd["rotation"])))
            except ValueError:
                pass
    if not rot and (v.get("tags") or {}).get("rotate"):
        try:
            rot = int((v.get("tags") or {}).get("rotate"))
        except ValueError:
            pass
    dw, dh = w, h
    sar = frac(v.get("sample_aspect_ratio"))
    if sar and sar != 1:
        dw = int(round(w * sar))
    if abs(rot) % 180 == 90:
        dw, dh = dh, dw
    pf = v.get("pix_fmt") or ""
    bits = 8
    m = re.search(r"p(\d\d)(le|be)?$", pf)
    if m:
        bits = int(m.group(1))
    elif v.get("bits_per_raw_sample") and str(v.get("bits_per_raw_sample")).isdigit():
        bits = max(8, int(v["bits_per_raw_sample"]))
    dur = None
    for cand in (fmt.get("duration"), v.get("duration")):
        try:
            if cand not in (None, "N/A") and float(cand) > 0:
                dur = float(cand)
                break
        except ValueError:
            pass
    nb = v.get("nb_frames")
    nb = int(nb) if nb and str(nb).isdigit() else None
    if not dur and nb:
        dur = nb / float(fps)
    au = [s for s in streams if s.get("codec_type") == "audio"]
    a = None
    audios = [dict(index=x["index"], codec=x.get("codec_name", ""), ch=x.get("channels", 2),
                   lang=(x.get("tags") or {}).get("language", "")) for x in au if x.get("codec_name")]
    if audios:
        a = audios[0]
    subs = [dict(index=x["index"], codec=x.get("codec_name", ""), lang=(x.get("tags") or {}).get("language", ""))
            for x in streams if x.get("codec_type") == "subtitle"]
    fo = v.get("field_order") or "progressive"
    info = dict(
        path=path, name=os.path.basename(path), size=int(fmt.get("size") or os.path.getsize(path) or 0),
        container=fmt.get("format_name", ""), duration=dur or 0.0, vindex=v["index"],
        codec=v.get("codec_name", "?"), w=w, h=h, dw=even(dw), dh=even(dh), rot=rot,
        fps=fps, fps_f=float(fps), nb_frames=nb, pix_fmt=pf, bits=bits,
        interlaced=fo in ("tt", "bb", "tb", "bt"), field_order=fo,
        color=dict(primaries=v.get("color_primaries"), trc=v.get("color_transfer"),
                   space=v.get("color_space"), range=v.get("color_range")),
        audio=a, audios=audios, subs=subs, chapters=len(d.get("chapters") or []),
        bitrate=int(fmt.get("bit_rate") or 0),
    )
    info["hdr"] = info["color"]["trc"] in ("smpte2084", "arib-std-b67")
    return info


def nominal_fps(f):
    """Arrondit une cadence mesurée à la cadence nominale la plus proche (23.976, 25, 29.97…)."""
    f = float(f)
    best = min((8, 10, 12, 12.5, 15, 23.976, 24, 25, 29.97, 30, 48, 50, 59.94, 60, 90, 100, 119.88, 120, 144, 240),
               key=lambda n: abs(f - n) / n)
    return best if abs(f - best) / best < 0.012 else round(f, 3)


def to_fraction(n):
    n = float(n)
    for base in (24, 30, 60, 120):
        if abs(n - base * 1000 / 1001.0) < 0.005:
            return fractions.Fraction(base * 1000, 1001)
    return fractions.Fraction(n).limit_denominator(1001)


def is_ntsc(fps):
    """Vrai pour les cadences « vidéo US » (n×1000/1001 : 23,976 · 29,97 · 59,94…)."""
    if isinstance(fps, fractions.Fraction) and fps.denominator == 1001:
        return True
    f = float(fps)
    return abs(f * 1.001 - round(f * 1.001)) < 0.0002 * f and abs(f - round(f)) > 0.0005 * f


def auto_target(src_fps, choice="auto", ntsc=None):
    """Cadence de sortie (Fraction)."""
    s = nominal_fps(src_fps)
    if ntsc is None:
        ntsc = is_ntsc(s)
    if choice not in ("auto", "", None, "source"):
        base = float(choice)
        if ntsc and base in (24, 30, 60, 120):
            return fractions.Fraction(int(base) * 1000, 1001)
        return fractions.Fraction(base).limit_denominator(1001)
    if choice == "source":
        return to_fraction(s)
    pal = any(abs(s - p) < 0.6 for p in (12.5, 25, 50, 100))
    target = 50 if pal else 60
    if s > target + 1:
        return to_fraction(s)
    if ntsc:
        return fractions.Fraction(target * 1000, 1001)
    return fractions.Fraction(target)


def plan_dims(info, maxdef):
    dw, dh = info["dw"], info["dh"]
    try:
        md = int(maxdef)
    except (TypeError, ValueError):
        md = 0
    short = min(dw, dh)
    if md and short > md:
        f = md / float(short)
        dw, dh = even(dw * f), even(dh * f)
    return dw, dh


# ───────────────────────────── moteur optique ─────────────────────────────
QUALITY = {
    # 3.3 : fwd = un seul flux optique par paire, le sens inverse s'en déduit (≈ 2× moins de calcul de flux ;
    # mesuré sur vraies vidéos : −0,02 à −0,26 dB en moyenne pour « Équilibrée »). « Maximale » garde les deux sens.
    "rapide": dict(side=512, fs=2, ps=8, st=4, gd=16, vr=5, fwd=True),
    "equilibree": dict(side=512, fs=1, ps=8, st=4, gd=16, vr=5, fwd=True),
    "max": dict(side=768, fs=1, ps=8, st=4, gd=25, vr=5),
    # 3.6 : flux dans les deux sens, cohérence avant / arrière (occlusions), flux projeté à l'instant t
    "propre": dict(side=768, fs=1, ps=8, st=4, gd=25, vr=5, occ=True),
}
QUALITY_LABEL = {"rapide": "Rapide", "equilibree": "Équilibrée", "max": "Maximale", "propre": "Ultra-propre"}


def pyr_plan(W, H, side):
    """Nombre de réductions pyramidales + taille de l'image servant au calcul du flux."""
    m = max(W, H)
    l = max(0, int(round(math.log(m / float(side), 2)))) if m > side else 0
    w, h = W, H
    for _ in range(l):
        w, h = (w + 1) // 2, (h + 1) // 2
    if max(w, h) > 1.2 * side:
        f = side / float(max(w, h))
        return l, max(16, int(round(w * f))), max(16, int(round(h * f))), True
    return l, w, h, False


class FlowInterp:
    """Interpolation d'images intermédiaires par flux optique bidirectionnel (DIS).
    Le flux est calculé en basse résolution puis appliqué en pleine résolution sur Y, U et V."""

    def __init__(self, W, H, bits=8, quality="equilibree"):
        q = QUALITY.get(quality, QUALITY["equilibree"])
        self.W, self.H, self.bits = W, H, bits
        self.dt = np.uint16 if bits > 8 else np.uint8
        self.levels, self.fw, self.fh, self.rs = pyr_plan(W, H, q["side"])
        d = cv2.DISOpticalFlow_create(cv2.DISOPTICAL_FLOW_PRESET_FAST)
        d.setFinestScale(q["fs"])
        d.setPatchSize(q["ps"])
        d.setPatchStride(q["st"])
        d.setGradientDescentIterations(q["gd"])
        d.setVariationalRefinementIterations(q["vr"])
        self.dis = d
        self.fwd = bool(q.get("fwd"))
        self.ysz = W * H
        self.cw, self.ch = W // 2, H // 2
        self.csz = self.cw * self.ch
        self.size = self.ysz + 2 * self.csz
        self.alpha = 255.0 / ((1 << bits) - 1) if bits > 8 else 1.0
        fx, fy = np.meshgrid(np.arange(self.fw, dtype=np.float32), np.arange(self.fh, dtype=np.float32))
        self.grid = np.dstack((fx, fy)).astype(np.float32)
        self.PY = self._plane_setup(W, H, fx, fy)
        self.PC = self._plane_setup(self.cw, self.ch, fx, fy)
        self._gk = np.ones((7, 7), np.uint8)
        self._gk2 = np.ones((41, 41), np.uint8)

    def _plane_setup(self, w, h, fx, fy):
        # grille basse résolution exprimée en coordonnées pleine résolution : resize(flux·s + LG) = grille + flux,
        # exact à l'intérieur ; les quelques colonnes/lignes de bord (bornage du resize) sont corrigées.
        sx, sy = w / float(self.fw), h / float(self.fh)
        LG = np.dstack(((fx + 0.5) * sx - 0.5, (fy + 0.5) * sy - 0.5)).astype(np.float32)
        R = cv2.resize(LG, (w, h), interpolation=cv2.INTER_LINEAR)
        cx = np.arange(w, dtype=np.float32) - R[0, :, 0]
        cy = np.arange(h, dtype=np.float32) - R[:, 0, 1]
        bx = np.nonzero(np.abs(cx) > 1e-4)[0]
        by = np.nonzero(np.abs(cy) > 1e-4)[0]
        L = int(max([i for i in bx if i < w // 2] or [-1])) + 1
        Rr = w - int(min([i for i in bx if i >= w // 2] or [w]))
        T = int(max([i for i in by if i < h // 2] or [-1])) + 1
        B = h - int(min([i for i in by if i >= h // 2] or [h]))
        return dict(w=w, h=h, s=np.array([sx, sy], np.float32), LG=LG, L=L, R=Rr, T=T, B=B,
                    cxl=cx[:L].copy(), cxr=cx[w - Rr:].copy(), cyt=cy[:T, None].copy(), cyb=cy[h - B:, None].copy())

    def _map(self, P, F):
        M = cv2.resize(F * P["s"] + P["LG"], (P["w"], P["h"]), interpolation=cv2.INTER_LINEAR)
        if P["L"]:
            M[:, :P["L"], 0] += P["cxl"]
        if P["R"]:
            M[:, P["w"] - P["R"]:, 0] += P["cxr"]
        if P["T"]:
            M[:P["T"], :, 1] += P["cyt"]
        if P["B"]:
            M[P["h"] - P["B"]:, :, 1] += P["cyb"]
        return M if M.dtype == np.float32 else M.astype(np.float32)   # 4.2.1 : remap n'accepte que du float32

    def planes(self, buf):
        a = np.frombuffer(buf, self.dt, self.size)
        Y = a[:self.ysz].reshape(self.H, self.W)
        U = a[self.ysz:self.ysz + self.csz].reshape(self.ch, self.cw)
        V = a[self.ysz + self.csz:].reshape(self.ch, self.cw)
        return Y, U, V

    def small(self, Y):
        s = Y
        for _ in range(self.levels):
            s = cv2.pyrDown(s)
        if self.rs:
            s = cv2.resize(s, (self.fw, self.fh), interpolation=cv2.INTER_AREA)
        if self.bits > 8:
            s = cv2.convertScaleAbs(s, alpha=self.alpha)
        return s

    # ── 4.3.1 : liseré et bandes noires au bord de l'image ──
    # Une image intermédiaire lit ses points là d'où ils viennent ; pendant un mouvement de caméra, ceux du bord
    # viennent de hors du cadre, où le point du bord est répété. Si ce bord est un liseré noir (1 à 4 points laissés
    # par une capture ou un recadrage) ou une bande noire, c'est du noir qui entrait dans l'image : une bande sombre
    # de 20 à 50 points à chaque panoramique, avec des morceaux d'image arrachés. Le cadre noir est donc mesuré,
    # rempli par le bord de l'image utile le temps du calcul, puis remis tel quel dans l'image produite.

    def _bord1(self, S, axis):
        """Largeur du bord noir d'une bande S dont la 1re ligne (axis=1) ou colonne (axis=0) est le bord de l'image.
        None : tout est sombre jusqu'à la limite, impossible de conclure."""
        k = float(BORD_NOIR / self.alpha)
        moy = cv2.reduce(S, axis, cv2.REDUCE_AVG, dtype=cv2.CV_32F).ravel()
        mx = cv2.reduce(S, axis, cv2.REDUCE_MAX).ravel()
        clair = np.nonzero((moy > k) | (mx > BORD_MAX_PT * k))[0]
        if not len(clair):
            return None
        n = int(clair[0])
        for _ in range(2):                       # lignes de transition, à moitié noires (bord entre deux points)
            if n + 2 < len(moy) and moy[n] < BORD_DEMI * moy[n + 2]:
                n += 1
        return n

    def _bords(self, Y):
        """Bords noirs (gauche, droite, haut, bas) d'une image, en points de luminance."""
        H, W = Y.shape
        out = []
        for lim, axis, cut in ((W // 4, 0, lambda n: Y[:, :n]), (W // 4, 0, lambda n: Y[:, W - n:][:, ::-1]),
                               (H // 4, 1, lambda n: Y[:n]), (H // 4, 1, lambda n: Y[H - n:][::-1])):
            v = self._bord1(np.ascontiguousarray(cut(min(16, lim))), axis)
            if v is None and lim > 16:           # plus de 16 points noirs : vraie bande noire, on regarde plus loin
                v = self._bord1(np.ascontiguousarray(cut(lim)), axis)
            out.append(v)
        return out

    def cadre(self, PA, PB):
        """Cadre noir commun aux deux images : (gauche, droite, haut, bas) en points pairs, ou None s'il n'y en a pas.
        Un bord qui n'a pas la même largeur dans les deux images n'est pas un cadre (zone sombre du décor qui bouge) :
        il est laissé tel quel, comme avant la 4.3.1."""
        if not BORDS:
            return None
        m = []
        for x, y in zip(self._bords(PA[0]), self._bords(PB[0])):
            if x is None or y is None:
                n = 0
            elif max(x, y) > 16:                 # bande noire épaisse : exactement la même dans les deux images
                n = x if x == y else 0
            else:                                # liseré : à 2 points près (ligne de transition plus ou moins nette)
                n = max(x, y) if abs(x - y) <= 2 else 0
            m.append((n + 1) // 2 * 2)
        return tuple(m) if any(m) else None

    def _plein(self, P, m):
        """Plans Y, U, V dont le cadre noir est remplacé par le bord de l'image utile (copies : la source est gardée)."""
        l, r, t, b = m
        out = []
        for i, p in enumerate(P):
            if i:
                l, r, t, b = m[0] // 2, m[1] // 2, m[2] // 2, m[3] // 2
            h, w = p.shape
            out.append(cv2.copyMakeBorder(np.ascontiguousarray(p[t:h - b, l:w - r]), t, b, l, r, cv2.BORDER_REPLICATE))
        return out

    def _rend(self, out, src, m):
        """Remet dans l'image produite le cadre noir de l'image source."""
        l, r, t, b = m
        for i, (o, s) in enumerate(zip(self.planes(out), self.planes(src))):
            if i == 1:
                l, r, t, b = m[0] // 2, m[1] // 2, m[2] // 2, m[3] // 2
            h, w = o.shape
            if l:
                o[:, :l] = s[:, :l]
            if r:
                o[:, w - r:] = s[:, w - r:]
            if t:
                o[:t] = s[:t]
            if b:
                o[h - b:] = s[h - b:]
        return out

    def _sans_cadre(self, a, b):
        """Plans des deux images prêts pour le calcul, et le cadre noir à remettre ensuite (None : aucun)."""
        PA, PB = self.planes(a), self.planes(b)
        m = self.cadre(PA, PB)
        if m:
            PA, PB = self._plein(PA, m), self._plein(PB, m)
        return PA, PB, m

    # ── 4.3.2 : garde-fou local ──
    # Quand un objet entre vite dans l'image (ou en sort, ou passe devant un autre), le mouvement calculé est faux à
    # cet endroit : l'image créée y montrait des morceaux arrachés. Les deux images source, amenées à l'instant t,
    # doivent se ressembler ; là où elles ne se ressemblent pas, on garde l'image d'origine la plus proche (l'objet
    # avance à la cadence d'origine à cet endroit seulement, entier), avec un raccord progressif.
    _s = None                                    # (sa, sb, plans A, plans B) de la paire en cours de calcul

    def _hors(self, Ft):
        """Points de l'image créée (grille du flux) dont la lecture dans une image source tombe hors de l'image."""
        x = self.grid[..., 0] + Ft[..., 0]
        y = self.grid[..., 1] + Ft[..., 1]
        return (x < -0.5) | (x > self.fw - 0.5) | (y < -0.5) | (y > self.fh - 0.5)

    def _entrant(self, out, Ft0, Ft1, maps=None):
        """Bord où l'image entre ou sort (panoramique, zoom) : ce qui apparaît n'existe que dans une des deux images
        source ; l'autre n'y a que son bord répété, qui bavait sur l'image créée. On n'y garde que la bonne."""
        if self._s is None or not GARDE:
            return None
        h0, h1 = self._hors(Ft0), self._hors(Ft1)
        ex = h0 != h1
        if not ex.any():
            return None
        NA, NB = self._s[2], self._s[3]
        L, R = cv2.INTER_LINEAR, cv2.BORDER_REPLICATE
        fw, fh = self.fw, self.fh
        cols, rows = ex.any(0), ex.any(1)
        zones = []                               # bandes (x0, x1, y0, y1) en fraction de l'image, une par côté touché
        c = np.nonzero(cols[:fw // 2])[0]
        if len(c):
            zones.append((0.0, (c[-1] + 3.0) / fw, 0.0, 1.0))
        c = np.nonzero(cols[fw // 2:])[0]
        if len(c):
            zones.append(((fw // 2 + c[0] - 2.0) / fw, 1.0, 0.0, 1.0))
        r = np.nonzero(rows[:fh // 2])[0]
        if len(r):
            zones.append((0.0, 1.0, 0.0, (r[-1] + 3.0) / fh))
        r = np.nonzero(rows[fh // 2:])[0]
        if len(r):
            zones.append((0.0, 1.0, (fh // 2 + r[0] - 2.0) / fh, 1.0))
        O = self.planes(out)
        for p in range(3):
            P = self.PY if p == 0 else self.PC
            if maps is not None:
                M0, M1 = maps[0 if p == 0 else 1]
            elif p != 2:
                M0, M1 = self._map(P, Ft0), self._map(P, Ft1)
            h, w = O[p].shape
            for fx0, fx1, fy0, fy1 in zones:
                x0, x1 = max(0, int(fx0 * w)), min(w, int(math.ceil(fx1 * w)))
                y0, y1 = max(0, int(fy0 * h)), min(h, int(math.ceil(fy1 * h)))
                if x1 <= x0 or y1 <= y0:
                    continue
                m0 = np.ascontiguousarray(M0[y0:y1, x0:x1])
                m1 = np.ascontiguousarray(M1[y0:y1, x0:x1])
                o0 = (m0[..., 0] < -0.5) | (m0[..., 0] > w - 0.5) | (m0[..., 1] < -0.5) | (m0[..., 1] > h - 0.5)
                o1 = (m1[..., 0] < -0.5) | (m1[..., 0] > w - 0.5) | (m1[..., 1] < -0.5) | (m1[..., 1] > h - 0.5)
                dst = O[p][y0:y1, x0:x1]
                k = o0 & ~o1
                if k.any():
                    dst[k] = cv2.remap(NB[p], m1, None, L, borderMode=R)[k]
                k = o1 & ~o0
                if k.any():
                    dst[k] = cv2.remap(NA[p], m0, None, L, borderMode=R)[k]
        return ex

    def _garde(self, out, Ft0, Ft1, t, maps=None):
        if self._s is None or not GARDE:
            return out
        ex = self._entrant(out, Ft0, Ft1, maps)
        sa, sb, NA, NB = self._s
        L, R = cv2.INTER_LINEAR, cv2.BORDER_REPLICATE
        wa = cv2.remap(sa, cv2.add(self.grid, Ft0), None, L, borderMode=R)
        wb = cv2.remap(sb, cv2.add(self.grid, Ft1), None, L, borderMode=R)
        wb = cv2.add(wb, (cv2.mean(sa)[0] - cv2.mean(sb)[0], 0, 0, 0))      # un fondu ou un flash n'est pas une erreur
        e0 = cv2.blur(cv2.absdiff(wa, wb), (GARDE_ZONE, GARDE_ZONE))
        e = e0
        if ex is not None:                       # bord entrant : déjà traité, ce n'est pas une erreur de mouvement
            e = e0.copy()
            e[cv2.dilate(ex.astype(np.uint8), self._gk) > 0] = 0
        if cv2.minMaxLoc(e)[1] <= GARDE_BAS:
            return out
        N = NA if t < 0.5 else NB
        O = self.planes(out)
        # 4.3.3 : trop d'image ratée, ou une part notable pendant un mouvement d'ensemble très rapide (zoom, volet) :
        # un rapiéçage se verrait, toute l'image est reprise de l'origine
        part = cv2.mean(cv2.compare(e, GARDE_BAS, cv2.CMP_GT))[0] / 255.0
        if part > GARDE_TOUT or (part > GARDE_TOUT_VITE and
                                 cv2.mean(cv2.magnitude(Ft0[..., 0] - Ft1[..., 0], Ft0[..., 1] - Ft1[..., 1]))[0] > GARDE_VITE * self.fw):
            for o, n in zip(O, N):
                o[:] = n
            return out

        def masque(x):
            x = cv2.subtract(x.astype(np.float32), GARDE_BAS)
            x = cv2.min(cv2.max(x * np.float32(1.0 / (GARDE_HAUT - GARDE_BAS)), 0.0), 1.0)
            return cv2.GaussianBlur(cv2.dilate(x, self._gk), (0, 0), 3.0)
        m = masque(e)
        if ex is not None:                       # …sauf s'il touche une zone ratée : c'est le même objet, repris en entier
            m = cv2.max(m, cv2.min(masque(e0), cv2.dilate(m, self._gk2)))
        # seule la zone touchée est retouchée (le plus souvent une petite partie de l'image)
        ys, xs = np.nonzero(cv2.compare(m, 0.004, cv2.CMP_GT))
        if not len(ys):
            return out
        fx0, fx1 = xs.min() / float(self.fw), (xs.max() + 1.0) / self.fw
        fy0, fy1 = ys.min() / float(self.fh), (ys.max() + 1.0) / self.fh
        hi = float((1 << self.bits) - 1)
        for o, n in zip(O, N):
            h, w = o.shape
            x0, x1 = int(fx0 * w), min(w, int(math.ceil(fx1 * w)))
            y0, y1 = int(fy0 * h), min(h, int(math.ceil(fy1 * h)))
            # carte du raccord à la taille du plan, calculée pour cette zone seulement
            mx = (np.arange(x0, x1, dtype=np.float32) + 0.5) * (self.fw / float(w)) - 0.5
            my = (np.arange(y0, y1, dtype=np.float32) + 0.5) * (self.fh / float(h)) - 0.5
            M = cv2.remap(m, np.tile(mx, (y1 - y0, 1)), np.tile(my[:, None], (1, x1 - x0)), L, borderMode=R)
            d, nn = o[y0:y1, x0:x1], np.ascontiguousarray(n[y0:y1, x0:x1])
            if self.bits <= 8:
                d[:] = cv2.blendLinear(nn, np.ascontiguousarray(d), M, 1.0 - M + 1e-6)
            else:
                y = cv2.blendLinear(nn.astype(np.float32), d.astype(np.float32), M, 1.0 - M + 1e-6)
                d[:] = np.clip(y + 0.5, 0, hi).astype(self.dt)
        return out

    def flows(self, sa, sb):
        """Flux A→B et B→A (None si déduit de A→B : préréglages « fwd »)."""
        f01 = self.dis.calc(sa, sb, None)
        return f01, (None if self.fwd else self.dis.calc(sb, sa, None))

    def run(self, a, b, ts):
        """Images intermédiaires aux instants ts (0–1) entre a et b : liste d'octets."""
        PA, PB, m = self._sans_cadre(a, b)
        sa, sb = self.small(PA[0]), self.small(PB[0])
        f01, f10 = self.flows(sa, sb)
        self._s = (sa, sb, PA, PB)
        try:
            outs = [self.interp(PA, PB, f01, f10, t) for t in ts]
        finally:
            self._s = None
        if m:
            for t, o in zip(ts, outs):
                self._rend(o, a if t < 0.5 else b, m)
        return [o.tobytes() for o in outs]

    def broken(self, sa, sb, f01, floor=None):
        """4.0 — garde-fou : vrai si le mouvement calculé n'explique pas le changement entre les deux images
        (changement de plan). Mesuré : un mouvement d'ensemble laisse 3 à 40 % de l'écart après compensation, une
        coupe 75 à 100 % — mais un mouvement très confus (vraies vidéos de sport) peut atteindre 60 à 75 % : ce test
        n'est donc consulté que pour les paires où le fil principal a vu un changement brusque (voir fluidify),
        ou quand l'écart est énorme (floor = CUT_BIG : les vraies coupes mesurées vont de 40 à 66, le mouvement
        confus ne dépasse pas 29). L'écart de luminosité moyenne est retiré d'abord : un fondu au noir ou
        un coup de flash sur une scène qui bouge reste un mouvement (16 à 50 %), pas une coupe."""
        return self._broken(sa, sb, cv2.add(self.grid, f01), floor)

    @staticmethod
    def _broken(sa, sb, gmap, floor=None):
        sb = cv2.add(sb, (cv2.mean(sa)[0] - cv2.mean(sb)[0], 0, 0, 0))
        es = cv2.mean(cv2.absdiff(sa, sb))[0]
        if es < (CUT_MIN if floor is None else floor):
            return False
        wb = cv2.remap(sb, gmap, None, cv2.INTER_LINEAR, borderMode=cv2.BORDER_REPLICATE)
        return cv2.mean(cv2.absdiff(sa, wb))[0] > CUT_RATIO * es

    def run_into(self, a, b, ts, outs, guard=True):
        """Comme run(), mais écrit chaque image dans outs[i] (tableau numpy, mémoire partagée).
        Renvoie True si la paire est une coupe : les images produites sont alors des copies de a ou de b.
        guard=False : pas de changement brusque vu par le fil principal — seule une différence énorme compte."""
        PA, PB, m = self._sans_cadre(a, b)
        sa, sb = self.small(PA[0]), self.small(PB[0])
        f01, f10 = self.flows(sa, sb)
        if self.broken(sa, sb, f01, None if guard else CUT_BIG):
            for t, o in zip(ts, outs):
                o[:] = np.frombuffer(a if t < 0.5 else b, self.dt, self.size)
            return True
        self._s = (sa, sb, PA, PB)
        try:
            for t, o in zip(ts, outs):
                self.interp(PA, PB, f01, f10, t, o)
                if m:
                    self._rend(o, a if t < 0.5 else b, m)
        finally:
            self._s = None
        return False

    def interp(self, PA, PB, f01, f10, t, out=None):
        t = float(t)                        # 4.2.1 : un numpy.float64 (numpy 2) passait les cartes en float64
        L, R = cv2.INTER_LINEAR, cv2.BORDER_REPLICATE
        if f10 is None:
            # 4.0 : flux projeté — le déplacement d'un point de l'image intermédiaire est lu là d'où ce point vient
            # (x − t·f), et non au même endroit de l'image de départ : +0,4 dB mesuré, bords d'objets plus nets
            g = cv2.remap(f01, cv2.scaleAdd(f01, -float(t), self.grid), None, L, borderMode=R)
            Ft0 = g * np.float32(-t)
            Ft1 = g * np.float32(1.0 - t)
        else:
            # flux approximés de l'instant t vers chaque image (approximation « Super SloMo »)
            Ft0 = f01 * (-(1.0 - t) * t) + f10 * (t * t)
            Ft1 = f01 * ((1.0 - t) * (1.0 - t)) - f10 * (t * (1.0 - t))
        if out is None:
            out = np.empty(self.size, self.dt)
        W, H, cw, ch = self.W, self.H, self.cw, self.ch
        Y0 = self._map(self.PY, Ft0)
        Y1 = self._map(self.PY, Ft1)
        cv2.addWeighted(cv2.remap(PA[0], Y0, None, L, borderMode=R), 1.0 - t,
                        cv2.remap(PB[0], Y1, None, L, borderMode=R), t, 0,
                        dst=out[:self.ysz].reshape(H, W))
        C0 = self._map(self.PC, Ft0)
        C1 = self._map(self.PC, Ft1)
        o = self.ysz
        for p in (1, 2):
            cv2.addWeighted(cv2.remap(PA[p], C0, None, L, borderMode=R), 1.0 - t,
                            cv2.remap(PB[p], C1, None, L, borderMode=R), t, 0,
                            dst=out[o:o + self.csz].reshape(ch, cw))
            o += self.csz
        return self._garde(out, Ft0, Ft1, t, ((Y0, Y1), (C0, C1)))


class FlowInterpGPU(FlowInterp):
    """Même algorithme exécuté sur la carte graphique : OpenCL via les UMat d'OpenCV
    (Metal/Apple, NVIDIA, AMD, Intel — Mac, Windows et Linux)."""

    def __init__(self, W, H, bits=8, quality="equilibree"):
        cv2.ocl.setUseOpenCL(True)
        super().__init__(W, H, bits, quality)
        for P in (self.PY, self.PC):
            P["uLG"] = cv2.UMat(P["LG"])
            corr = np.zeros((P["h"], P["w"], 2), np.float32)
            if P["L"]:
                corr[:, :P["L"], 0] = P["cxl"]
            if P["R"]:
                corr[:, P["w"] - P["R"]:, 0] = P["cxr"]
            if P["T"]:
                corr[:P["T"], :, 1] = P["cyt"]
            if P["B"]:
                corr[P["h"] - P["B"]:, :, 1] = P["cyb"]
            P["ucorr"] = cv2.UMat(corr) if (P["L"] or P["R"] or P["T"] or P["B"]) else None
            P["sc4"] = (float(P["s"][0]), float(P["s"][1]), 0.0, 0.0)
        self.ugrid = cv2.UMat(self.grid)

    def _umap(self, P, F):
        M = cv2.resize(cv2.add(cv2.multiply(F, P["sc4"]), P["uLG"]), (P["w"], P["h"]),
                       interpolation=cv2.INTER_LINEAR)
        return cv2.add(M, P["ucorr"]) if P["ucorr"] is not None else M

    def _prep(self, a, b):
        test = os.environ.get("FLUID_TEST_GPU") if getattr(self, "warm", False) else None
        if test == "plantage":                                   # tests de robustesse uniquement
            os._exit(3)
        if test == "erreur":
            raise cv2.error("erreur OpenCL simulée")
        NA, NB, m = self._sans_cadre(a, b)                       # 4.3.1 : cadre noir retiré avant le calcul
        PA = [cv2.UMat(np.ascontiguousarray(p)) for p in NA]
        PB = [cv2.UMat(np.ascontiguousarray(p)) for p in NB]
        sa, sb = self.small(PA[0]), self.small(PB[0])
        f01, f10 = self.flows(sa, sb)
        self._s = (sa.get(), sb.get(), NA, NB) if GARDE else None   # 4.3.2 : garde-fou local, calculé sur le processeur
        return PA, PB, sa, sb, f01, f10, m

    def run(self, a, b, ts):
        PA, PB, sa, sb, f01, f10, m = self._prep(a, b)
        outs = [self.uinterp(PA, PB, f01, f10, t) for t in ts]
        if m:
            for t, o in zip(ts, outs):
                self._rend(o, a if t < 0.5 else b, m)
        return [o.tobytes() for o in outs]

    def broken(self, sa, sb, f01, floor=None):
        return self._broken(sa, sb, cv2.add(self.ugrid, f01), floor)

    def run_into(self, a, b, ts, outs, guard=True):
        PA, PB, sa, sb, f01, f10, m = self._prep(a, b)
        if self.broken(sa, sb, f01, None if guard else CUT_BIG):
            for t, o in zip(ts, outs):
                o[:] = np.frombuffer(a if t < 0.5 else b, self.dt, self.size)
            return True
        for t, o in zip(ts, outs):
            self.uinterp(PA, PB, f01, f10, t, o)
            if m:
                self._rend(o, a if t < 0.5 else b, m)
        return False

    def uinterp(self, PA, PB, f01, f10, t, out=None):
        t = float(t)                        # 4.2.1
        L, R = cv2.INTER_LINEAR, cv2.BORDER_REPLICATE
        if f10 is None:
            g = cv2.remap(f01, cv2.addWeighted(self.ugrid, 1.0, f01, -t, 0), None, L, borderMode=R)   # flux projeté (4.0)
            Ft0 = cv2.addWeighted(g, -t, g, 0.0, 0)
            Ft1 = cv2.addWeighted(g, 1.0 - t, g, 0.0, 0)
        else:
            Ft0 = cv2.addWeighted(f01, -(1.0 - t) * t, f10, t * t, 0)
            Ft1 = cv2.addWeighted(f01, (1.0 - t) * (1.0 - t), f10, -t * (1.0 - t), 0)
        if out is None:
            out = np.empty(self.size, self.dt)
        Y = cv2.addWeighted(cv2.remap(PA[0], self._umap(self.PY, Ft0), None, L, borderMode=R), 1.0 - t,
                            cv2.remap(PB[0], self._umap(self.PY, Ft1), None, L, borderMode=R), t, 0)
        out[:self.ysz] = Y.get().ravel()
        C0, C1 = self._umap(self.PC, Ft0), self._umap(self.PC, Ft1)
        o = self.ysz
        for p in (1, 2):
            X = cv2.addWeighted(cv2.remap(PA[p], C0, None, L, borderMode=R), 1.0 - t,
                                cv2.remap(PB[p], C1, None, L, borderMode=R), t, 0)
            out[o:o + self.csz] = X.get().ravel()
            o += self.csz
        return self._garde(out, Ft0.get(), Ft1.get(), t) if self._s is not None else out


_WORKER = None
_WORKER_GPU = False
_WSHM = None          # 4.0 : mémoire partagée attachée dans chaque processus de calcul (bloc, taille d'une image)
WATCHDOG = float(os.environ.get("FLUID_WATCHDOG", "40"))   # s sans réponse d'un calcul → bascule processeur
CUT_MIN = 9.0         # 4.0 — garde-fou : écart moyen (niveaux 0–255) en dessous duquel on ne soupçonne rien
CUT_BIG = 34.0        # …sauf écart énorme : alors le garde-fou est consulté même sans changement brusque repéré
STALL = float(os.environ.get("FLUID_STALL", "120"))   # 4.1 : s sans réponse du décodeur ou de l'encodeur → arrêt forcé
GARDE = os.environ.get("FLUID_GARDE", "1") != "0"   # 4.3.2 : garde-fou local (0 : comme la 4.3.1)
GARDE_BAS = 16.0      # …écart (0–255) entre les deux images amenées à l'instant t : en dessous, rien à corriger
GARDE_HAUT = 30.0     # …au-dessus, l'image d'origine la plus proche remplace entièrement l'image calculée
GARDE_ZONE = 13       # …côté (points de la grille du flux) de la zone sur laquelle cet écart est moyenné
GARDE_TOUT = 0.25     # …part de l'image (écart > GARDE_BAS) au-delà de laquelle toute l'image est reprise de l'origine
GARDE_TOUT_VITE = 0.10   # …ou cette part seulement, si le mouvement moyen dépasse
GARDE_VITE = 0.04     # …cette fraction de la largeur de l'image entre les deux images d'origine
BORDS = os.environ.get("FLUID_BORDS", "1") != "0"   # 4.3.1 : cadre noir retiré avant le calcul (0 : comme la 4.3.0)
BORD_NOIR = 20.0      # …ligne ou colonne noire : moyenne sous ce niveau (0–255)
BORD_MAX_PT = 3.2     # …et aucun point au-dessus de 3,2 fois ce niveau (64)
BORD_DEMI = 0.6       # …ligne de transition : moins de 60 % de la luminosité de sa deuxième voisine
CUT_RATIO = 0.6       # …et part de cet écart qui doit rester après compensation du mouvement pour conclure à une coupe



class FlowInterpPropre(FlowInterp):
    """3.6 — « Ultra-propre » : flux dans les deux sens, projeté à l'instant t (splatting pondéré par la cohérence
    aller-retour) au lieu de l'approximation aux positions des images source, puis mélange pondéré par la
    fiabilité de chaque côté : plus de doubles contours ni de halos autour des objets qui bougent vite.
    Mesuré (objets rapides, fond texturé) : +2 dB en moyenne, jusqu'à +5 dB sur les images à occlusions."""

    def __init__(self, W, H, bits=8, quality="propre"):
        FlowInterp.__init__(self, W, H, bits, quality)
        self.fwd = False
        self.npx = self.fw * self.fh
        self.tau = max(1.5, 0.0026 * max(self.fw, self.fh))

    @staticmethod
    def _norm(F):
        return np.sqrt(F[..., 0] * F[..., 0] + F[..., 1] * F[..., 1])

    def _consistency(self, f01, f10):
        """Cohérence aller-retour (0–1) des flux, sur la grille de A et sur celle de B.
        4.1 : calculée une fois par paire d'images (et non plus pour chaque image intermédiaire)."""
        ck = getattr(self, "_ck", None)              # paire en cours (références gardées : pas de confusion d'objets)
        if ck is not None and ck[0] is f01 and ck[1] is f10:
            return self._cc
        L, R = cv2.INTER_LINEAR, cv2.BORDER_REPLICATE
        f10w = cv2.remap(f10, cv2.add(self.grid, f01), None, L, borderMode=R)
        f01w = cv2.remap(f01, cv2.add(self.grid, f10), None, L, borderMode=R)
        e0 = self._norm(f01 + f10w)
        e1 = self._norm(f10 + f01w)
        t0 = self.tau + 0.1 * self._norm(f01)
        t1 = self.tau + 0.1 * self._norm(f10)
        self._cc = (cv2.exp(-(e0 / t0) ** 2).astype(np.float32), cv2.exp(-(e1 / t1) ** 2).astype(np.float32))
        self._ck = (f01, f10)
        return self._cc

    def _splat(self, F, dest, w, fallback):
        """Projette le champ F (grille source) aux positions `dest` (grille + déplacement jusqu'à t), pondéré par w,
        réparti sur 4 voisins ; les trous reçoivent `fallback` ; léger lissage médian.
        4.1 : grille bordée d'une case (plus aucun tri des voisins hors image) et une seule accumulation par
        composante pour les 4 voisins : 1,3× plus rapide, résultat identique."""
        h, wd = self.fh, self.fw
        x, y = dest[..., 0].ravel(), dest[..., 1].ravel()
        ww = w.ravel()
        fx, fy = F[..., 0].ravel(), F[..., 1].ravel()
        ok = (x > -1) & (x < wd) & (y > -1) & (y < h)
        if not ok.all():
            x, y, ww, fx, fy = x[ok], y[ok], ww[ok], fx[ok], fy[ok]
        x0 = np.floor(x)
        y0 = np.floor(y)
        dx, dy = x - x0, y - y0
        ex, ey = 1.0 - dx, 1.0 - dy
        Wp = wd + 2
        base = (y0.astype(np.int32) + 1) * Wp + (x0.astype(np.int32) + 1)
        idx = np.concatenate((base, base + 1, base + Wp, base + Wp + 1))
        wt = np.concatenate((ex * ey * ww, dx * ey * ww, ex * dy * ww, dx * dy * ww))
        n = (h + 2) * Wp
        accw = np.bincount(idx, wt, n).reshape(h + 2, Wp)[1:h + 1, 1:wd + 1]
        accx = np.bincount(idx, wt * np.tile(fx, 4), n).reshape(h + 2, Wp)[1:h + 1, 1:wd + 1]
        accy = np.bincount(idx, wt * np.tile(fy, 4), n).reshape(h + 2, Wp)[1:h + 1, 1:wd + 1]
        hole = accw < 1e-3
        accw[hole] = 1.0
        out = np.empty((h, wd, 2), np.float32)
        out[..., 0] = accx / accw
        out[..., 1] = accy / accw
        if hole.any():
            out[hole] = fallback[hole]
        if max(h, wd) >= 8:
            out[..., 0] = cv2.medianBlur(np.ascontiguousarray(out[..., 0]), 3)
            out[..., 1] = cv2.medianBlur(np.ascontiguousarray(out[..., 1]), 3)
        return out

    def interp(self, PA, PB, f01, f10, t, out=None):
        if f10 is None:
            return FlowInterp.interp(self, PA, PB, f01, f10, t, out)
        L, R = cv2.INTER_LINEAR, cv2.BORDER_REPLICATE
        W, H, cw, ch = self.W, self.H, self.cw, self.ch
        t = float(t)
        v0, v1 = self._consistency(f01, f10)
        A0 = cv2.addWeighted(f01, -(1.0 - t) * t, f10, t * t, 0)               # approximations (repli pour les trous)
        A1 = cv2.addWeighted(f01, (1.0 - t) * (1.0 - t), f10, -t * (1.0 - t), 0)
        Ft0 = self._splat(f01 * np.float32(-t), cv2.scaleAdd(f01, t, self.grid), v0 + np.float32(0.2), A0)
        Ft1 = self._splat(f10 * np.float32(-(1.0 - t)), cv2.scaleAdd(f10, 1.0 - t, self.grid), v1 + np.float32(0.2), A1)
        # fiabilité de chaque côté, à l'endroit lu : le pixel de A lu en p doit bien arriver ici à l'instant t
        e0 = cv2.scaleAdd(cv2.remap(f01, cv2.add(self.grid, Ft0), None, L, borderMode=R), t, Ft0)
        e1 = cv2.scaleAdd(cv2.remap(f10, cv2.add(self.grid, Ft1), None, L, borderMode=R), 1.0 - t, Ft1)
        k = np.float32(-1.0 / (self.tau * self.tau))
        w0 = cv2.exp((e0[..., 0] * e0[..., 0] + e0[..., 1] * e0[..., 1]) * k) * np.float32(1.0 - t) + np.float32(0.02)
        w1 = cv2.exp((e1[..., 0] * e1[..., 0] + e1[..., 1] * e1[..., 1]) * k) * np.float32(t) + np.float32(0.02)
        # 4.1 : mélange pondéré en une seule passe (blendLinear normalise les poids) au lieu d'une dizaine de passes
        # en virgule flottante sur l'image entière : 1,5× plus rapide pour « Ultra-propre »
        Wy = (cv2.resize(w0, (W, H), interpolation=L), cv2.resize(w1, (W, H), interpolation=L))
        Wc = (cv2.resize(w0, (cw, ch), interpolation=L), cv2.resize(w1, (cw, ch), interpolation=L))
        MY = (self._map(self.PY, Ft0), self._map(self.PY, Ft1))
        MC = (self._map(self.PC, Ft0), self._map(self.PC, Ft1))
        if out is None:
            out = np.empty(self.size, self.dt)
        hi = float((1 << self.bits) - 1)
        for p, (o, n, shp, M, Wt) in enumerate(((0, self.ysz, (H, W), MY, Wy),
                                                 (self.ysz, self.csz, (ch, cw), MC, Wc),
                                                 (self.ysz + self.csz, self.csz, (ch, cw), MC, Wc))):
            a = cv2.remap(PA[p], M[0], None, L, borderMode=R)
            b = cv2.remap(PB[p], M[1], None, L, borderMode=R)
            dst = out[o:o + n].reshape(shp)
            if self.bits <= 8:
                cv2.blendLinear(a, b, Wt[0], Wt[1], dst=dst)
            else:
                y = cv2.blendLinear(a.astype(np.float32), b.astype(np.float32), Wt[0], Wt[1])
                y += 0.5
                np.clip(y, 0, hi, out=y)
                dst[:] = y.astype(self.dt)
        return self._garde(out, Ft0, Ft1, t, (MY, MC))


def _winit(W, H, bits, quality, counters=None, n_gpu=0, shm_name=None, fsize=0):
    """Initialise un processus de calcul : les n_gpu premiers utilisent la carte graphique, les autres le processeur.
    counters = [index, GPU prêts, GPU en échec] partagés avec le processus principal.
    shm_name : bloc de mémoire partagée où se trouvent les images (4.0)."""
    global _WORKER, _WORKER_GPU, _WSHM
    lower_priority()
    load_engine()
    cv2.setNumThreads(1)
    if shm_name:
        try:
            try:
                m = _shm_mod.SharedMemory(name=shm_name, track=False)      # Python ≥ 3.13
            except TypeError:
                m = _shm_mod.SharedMemory(name=shm_name)
            _WSHM = (m, int(fsize))
        except Exception:
            _WSHM = None
    idx = 0
    if counters is not None:
        with counters.get_lock():
            idx = counters[0]
            counters[0] += 1
    if idx < n_gpu and quality != "propre":          # 3.6 : « Ultra-propre » tourne sur le processeur (occlusions)
        try:
            w = FlowInterpGPU(W, H, bits, quality)
            z = np.zeros(w.size, w.dt).tobytes()
            w.run(z, z, [0.5])                   # compile les noyaux OpenCL avant le 1er vrai calcul
            w.warm = True
            _WORKER, _WORKER_GPU = w, True
            if counters is not None:
                with counters.get_lock():
                    counters[1] += 1
            return
        except Exception:
            if counters is not None:
                with counters.get_lock():
                    counters[2] += 1
    try:
        cv2.ocl.setUseOpenCL(False)
    except Exception:
        pass
    _WORKER, _WORKER_GPU = (FlowInterpPropre(W, H, bits, quality) if quality == "propre" else FlowInterp(W, H, bits, quality)), False


def _test_once(var):
    """Essais de robustesse uniquement : FLUID_TEST_x=mode:fichier → vrai une seule fois (le fichier témoin est créé)."""
    v = os.environ.get(var)
    if not v:
        return None
    mode, _, flag = v.partition(":")
    if flag:
        try:
            fd = os.open(flag, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
        except OSError:
            return None
    return mode


def _wtest():
    if os.environ.get("FLUID_TEST_WORKER") and _test_once("FLUID_TEST_WORKER") == "mort":
        os._exit(9)                                         # processus de calcul tué (mémoire saturée…)


def _wtask(a, b, ts, guard=True):
    """Transport classique : les images voyagent par les tubes. Renvoie (coupe, [images])."""
    _wtest()
    try:
        w = _WORKER
        outs = [np.empty(w.size, w.dt) for _ in ts]
        cut = w.run_into(a, b, ts, outs, guard)
        return cut, [o.tobytes() for o in outs]
    except Exception as e:
        raise RuntimeError("%s : %s" % ("calcul GPU" if _WORKER_GPU else "calcul", e))


def _wtask_shm(ia, ib, ts, outs, guard=True):
    """4.0 — mémoire partagée : les images sont lues et écrites sur place (cases ia, ib → cases outs).
    Renvoie True si la paire est une coupe."""
    _wtest()
    try:
        test = os.environ.get("FLUID_TEST_SHM")                 # tests de robustesse uniquement
        if test == "bloque":
            time.sleep(1e6)
        if _WSHM is None or test == "erreur":
            raise RuntimeError("mémoire partagée inaccessible dans le processus de calcul")
        m, fs = _WSHM
        w = _WORKER
        buf = m.buf
        return w.run_into(buf[ia * fs:(ia + 1) * fs], buf[ib * fs:(ib + 1) * fs], ts,
                          [np.frombuffer(buf, w.dt, w.size, o * fs) for o in outs], guard)
    except Exception as e:
        raise RuntimeError("%s : %s" % ("calcul GPU" if _WORKER_GPU else "calcul", e))


def _wcheck(i):
    """Vérifie qu'un processus de calcul voit bien la mémoire partagée (somme de contrôle de la case i)."""
    if _WSHM is None:
        return None
    m, fs = _WSHM
    return int(np.frombuffer(m.buf, np.uint8, min(fs, 4096), i * fs).sum())


class Slots:
    """4.0 — cases d'images en mémoire partagée. Les images décodées y sont lues directement, les processus de
    calcul y écrivent leurs résultats et l'encodeur y est alimenté : plus aucune image ne transite par les tubes
    entre processus (le goulet d'étranglement des versions 3 sur les machines à beaucoup de cœurs)."""

    def __init__(self, n, fsize):
        self.n, self.fsize = int(n), int(fsize)
        self.shm = _shm_mod.SharedMemory(create=True, size=self.n * self.fsize)
        self.name = self.shm.name
        self.free = list(range(self.n - 1, -1, -1))       # pile : les mêmes cases resservent (peu de mémoire touchée)
        self.rc = [0] * self.n
        self.cv = threading.Condition()

    def view(self, i):
        return self.shm.buf[i * self.fsize:(i + 1) * self.fsize]

    def alloc(self, check=None, timeout=120.0):
        waited = 0.0
        with self.cv:
            while not self.free:
                if check:
                    self.cv.release()            # 4.3 : verrou relâché (une pause ne retient plus le fil d'écriture)
                    try:
                        check()
                    finally:
                        self.cv.acquire()
                    if self.free:
                        break
                t = time.time()
                self.cv.wait(0.25)
                waited += min(time.time() - t, 0.5)          # une mise en veille de l'ordinateur ne compte pas
                if waited > timeout:
                    raise RuntimeError("mémoire partagée saturée")
            i = self.free.pop()
            self.rc[i] = 1
            return i

    def ref(self, i):
        with self.cv:
            self.rc[i] += 1

    def unref(self, i):
        with self.cv:
            self.rc[i] -= 1
            if self.rc[i] <= 0:
                self.rc[i] = 0
                self.free.append(i)
                self.cv.notify()

    def close(self):
        try:
            self.shm.close()
        except Exception:
            pass
        try:
            self.shm.unlink()
        except Exception:
            pass


SHM_OFF = [False]     # la mémoire partagée a fait défaut une fois : transport classique jusqu'à la fermeture de l'appli


def shm_ok(nbytes):
    """La mémoire partagée est-elle utilisable pour nbytes octets ? (sous Linux, /dev/shm peut être minuscule)"""
    if _shm_mod is None or os.environ.get("FLUID_NO_SHM") == "1" or SHM_OFF[0]:
        return False
    if not (IS_MAC or IS_WIN):
        try:
            st = os.statvfs("/dev/shm")
            return st.f_bavail * st.f_frsize > nbytes * 1.15 + (32 << 20)
        except OSError:
            return False
    return True


# ───────────────────────────── carte graphique : sonde et choix automatique ─────────────────────────────
GPU = dict(state="inconnu", name="", vendor="", reason="", t_cpu=None, t_gpu=None, psnr_cpu=None, psnr_gpu=None,
           faster=False, opencl="")
GPU_DONE = threading.Event()


def _synthetic_pair(W, H):
    """Paire d'images texturées avec un déplacement connu, et l'image intermédiaire exacte (vérité)."""
    rng = np.random.RandomState(7)
    base = cv2.GaussianBlur(rng.randint(0, 255, (H + 64, W + 64)).astype(np.uint8), (0, 0), 2.2)
    cv2.rectangle(base, (W // 4, H // 4), (W // 2, H // 2), 230, -1)
    cv2.circle(base, (2 * W // 3, H // 2), H // 6, 30, -1)

    def shifted(dx, dy):
        M = np.float32([[1, 0, dx], [0, 1, dy]])
        return cv2.warpAffine(base, M, (W + 64, H + 64), flags=cv2.INTER_LINEAR,
                              borderMode=cv2.BORDER_REFLECT)[32:32 + H, 32:32 + W]
    uv = np.full(W * H // 2, 128, np.uint8)
    A, B, T = shifted(0, 0), shifted(10, 5), shifted(5, 2.5)
    pack = lambda Y: np.concatenate((np.ascontiguousarray(Y).ravel(), uv)).tobytes()  # noqa
    return pack(A), pack(B), T


def gpu_sonde():
    """Exécutée dans un sous-processus (un pilote défaillant ne peut pas faire tomber l'appli)."""
    res = dict(ok=False, reason="", name="", vendor="", opencl="")
    if not load_engine():
        res["reason"] = "moteur optique absent"
        return res
    if not cv2.ocl.haveOpenCL():
        res["reason"] = "OpenCL indisponible sur ce système"
        return res
    cv2.ocl.setUseOpenCL(True)
    u = cv2.UMat(np.zeros((16, 16), np.uint8))
    cv2.add(u, u).get()
    if not cv2.ocl.useOpenCL():
        res["reason"] = "aucune carte graphique compatible (OpenCL)"
        return res
    d = cv2.ocl.Device_getDefault()
    res.update(name=d.name().strip(), vendor=d.vendorName().strip(), opencl=d.version().strip())
    if d.type() == cv2.ocl.Device_TYPE_CPU and os.environ.get("FLUID_OCL_ANY") != "1":
        res["reason"] = "le seul périphérique OpenCL est le processeur"
        return res
    W, H = 1920, 1080
    a, b, truth = _synthetic_pair(W, H)
    cpu = FlowInterp(W, H, 8, "equilibree")
    gpu = FlowInterpGPU(W, H, 8, "equilibree")
    gpu.run(a, b, [0.5])                              # compilation des noyaux
    gpu.run(a, b, [0.5])

    def timeit(fi):
        n, t0 = 0, time.time()
        out = None
        while n < 3 or (time.time() - t0 < 1.0 and n < 20):
            out = fi.run(a, b, [0.5])[0]
            n += 1
        return (time.time() - t0) / n, out
    cv2.setNumThreads(1)
    tc, oc = timeit(cpu)
    tg, og = timeit(gpu)

    def q(o):
        Y = np.frombuffer(o, np.uint8, W * H).reshape(H, W)[40:-40, 40:-40].astype(np.float32)
        m = float(np.mean((Y - truth[40:-40, 40:-40].astype(np.float32)) ** 2))
        return 99.0 if m == 0 else 10 * math.log10(255.0 * 255.0 / m)
    res.update(ok=True, t_cpu=tc, t_gpu=tg, psnr_cpu=q(oc), psnr_gpu=q(og),
               unified=bool(d.hostUnifiedMemory()), units=d.maxComputeUnits())
    return res


def gpu_check(force=False):
    """Teste la carte graphique une fois (résultat mis en cache) et décide si elle accélère le calcul."""
    GPU_DONE.clear()
    try:
        if not load_engine():
            GPU.update(state="non", reason="moteur optique absent")
            return GPU
        cache = os.path.join(DATA_DIR, "gpu.json")
        key = "%s|%s|%s|%s|%s" % (VERSION, cv2.__version__, platform.node(),
                                  re.sub(r"pythonw(\.exe)?$", r"python\1", sys.executable, flags=re.I),   # 3.8 : même Python avec ou sans console
                                  os.environ.get("OPENCV_OPENCL_DEVICE", ""))
        if not force:
            try:
                with open(cache, encoding="utf-8") as f:
                    c = json.load(f)
                if c.get("key") == key and time.time() - c.get("time", 0) < 30 * 86400:
                    GPU.update(c["gpu"])
                    return GPU
            except (OSError, ValueError, KeyError):
                pass
        GPU.update(state="test", reason="")
        log("test de la carte graphique…")
        try:
            env = dict(os.environ, FLUID_SONDE_CHILD="1")
            r = run([sys.executable, os.path.abspath(__file__), "--sonde-gpu"], timeout=240, env=env)
            out = r.stdout.decode("utf-8", "replace")
            line = next((l for l in out.splitlines() if l.startswith("SONDE_GPU ")), None)
            if not line:
                tail = r.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or ["?"]
                raise RuntimeError("le test s'est interrompu (code %s) %s" % (r.returncode, tail[0][:160]))
            d = json.loads(line[10:])
        except subprocess.TimeoutExpired:
            d = dict(ok=False, reason="le test GPU ne répond pas")
        except Exception as e:
            d = dict(ok=False, reason=str(e))
        if d.get("ok"):
            good = d["psnr_gpu"] >= d["psnr_cpu"] - 2.0 and d["psnr_gpu"] > 24
            GPU.update(state="ok" if good else "non", name=d["name"], vendor=d["vendor"], opencl=d["opencl"],
                       t_cpu=d["t_cpu"], t_gpu=d["t_gpu"], psnr_cpu=round(d["psnr_cpu"], 2),
                       psnr_gpu=round(d["psnr_gpu"], 2), faster=d["t_gpu"] < 1.5 * d["t_cpu"],
                       reason="" if good else "résultats GPU inexacts (%.1f dB contre %.1f dB)" % (
                           d["psnr_gpu"], d["psnr_cpu"]))
        else:
            GPU.update(state="non", reason=d.get("reason") or "inutilisable", name=d.get("name", ""),
                       vendor=d.get("vendor", ""), t_gpu=None, faster=False)
        if GPU["state"] == "ok":
            log("GPU : %s (%s) — %.0f ms/image contre %.0f ms sur un cœur → %s" % (
                GPU["name"], GPU["opencl"], GPU["t_gpu"] * 1000, GPU["t_cpu"] * 1000,
                "utilisé" if GPU["faster"] else "plus lent qu'un cœur, non utilisé en Auto"))
        else:
            log("GPU non utilisé :", GPU["reason"])
        try:
            with open(cache, "w", encoding="utf-8") as f:
                json.dump(dict(key=key, time=time.time(), gpu=dict(GPU)), f)
        except OSError:
            pass
        return GPU
    finally:
        GPU_DONE.set()


def gpu_failed(reason):
    """Mémorise un échec de la carte graphique (aussi pour les prochains lancements ; « retester » efface)."""
    if GPU.get("state") != "ok":
        return
    GPU.update(state="non", reason=reason[:200], faster=False)
    try:
        cache = os.path.join(DATA_DIR, "gpu.json")
        with open(cache, encoding="utf-8") as f:
            c = json.load(f)
        c["gpu"] = dict(GPU)
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(c, f)
    except (OSError, ValueError):
        pass


def short_gpu_name(n):
    n = re.sub(r"\((R|TM|r|tm)\)", "", n or "")
    n = re.sub(r"\s*@.*$", "", n)
    n = re.sub(r"\b(Corporation|Graphics Processor|Processor|CPU)\b", "", n)
    n = n.replace("NVIDIA GeForce ", "GeForce ").replace("Apple ", "")
    n = re.sub(r"\s+", " ", n).strip()
    return (n[:24] + "…") if len(n) > 25 else (n or "GPU")


def cores_txt(c):
    return "%d cœur%s" % (c, "s" if c > 1 else "")


def compute_plan(calcul="auto", W=1920, H=1080):
    """Répartition des processus de calcul : (n_gpu, n_cpu, libellé)."""
    total = workers_count()
    usable = GPU.get("state") == "ok"
    if calcul == "cpu" or not usable:
        return 0, total, "processeur · " + cores_txt(total)
    gname = short_gpu_name(GPU.get("name"))
    if calcul == "gpu":
        return 2, 0, "carte graphique (%s)" % gname
    if not GPU.get("faster"):
        return 0, total, "processeur · " + cores_txt(total)
    g = 2 if GPU["t_gpu"] * 2 < GPU["t_cpu"] else 1
    c = max(1, total - 1)
    return g, c, "GPU %s + %s" % (gname, cores_txt(c))


class Cadence:
    """4.0 — retrouve l'horloge d'origine d'une vidéo dont les images sont répétées selon un motif régulier
    (25 ou 50 i/s enregistrés dans un fichier à 30 ou 60 i/s, film 24 i/s diffusé en 60, capture d'un écran TV…).

    Dans un tel fichier, chaque image d'origine apparaît au premier « top » de capture qui suit son vrai instant :
    son horodatage est en retard de 0 à 1 période de capture, et retirer les doublons ne suffit pas — le mouvement
    resterait irrégulier (c'est la saccade de capture). Ici, les images uniques sont recalées sur une horloge
    régulière : image n° j à l'instant j·P + décalage, où P est la période d'origine mesurée sur une fenêtre
    glissante (bande de largeur minimale contenant les horodatages) et le décalage l'enveloppe basse des écarts.

    Le recalage ne s'applique que si le motif est vraiment régulier (tous les écarts tiennent dans une période de
    capture, sur au moins 20 images franchement différentes dont 6 répétitions retirées) ; sinon les horodatages du
    fichier sont conservés tels quels. Une fois le motif trouvé (« verrouillé »), c'est lui qui dit, top par top, si
    une image est nouvelle ou répétée : le bruit de compression et les passages presque immobiles ne le font plus
    décrocher. Seule une image franchement nouvelle qui arrive à contretemps le remet en cause.
    Enregistrement interne : [n°, horodatage, doublons retirés avant, image, époque, instant figé, image faible]."""

    NMIN = 20          # images uniques nécessaires pour verrouiller…
    DMIN = 6           # …dont au moins autant de répétitions retirées (un motif dû au hasard ne tient pas si longtemps)
    STD = (12.0, 12.5, 15.0, 24000 / 1001.0, 24.0, 25.0, 30000 / 1001.0, 30.0, 48.0, 50.0, 60000 / 1001.0, 60.0)

    def __init__(self, q, look=16, window=240, prior=None):
        self.q = float(q)                       # période nominale du fichier (s)
        self.tol = self.q * 1.03 + 0.0012       # largeur de bande admise (1,2 ms : horodatages arrondis des MKV)
        self.low = -(self.q * 0.12 + 0.0012)
        self.eps = self.q * 0.002 + 0.0006
        self.eps2 = self.q * 0.02 + 0.0012
        self.breaks = 0                         # fois où un motif verrouillé a dû être abandonné
        self.exact = False
        self.kwin = 72
        self.margin = self.q * 0.25             # avance exigée du motif pour qu'une image « identique » compte comme nouvelle
        self.out_j = None                       # n° de la dernière image sortie (époque courante)
        self.drops = []
        self.look = max(2, int(look))
        self.pts = collections.deque(maxlen=max(24, int(window)))
        self.pending = collections.deque()
        self.j = 0
        self.P = None
        self.off = 0.0
        self.prior = float(prior) if prior else None   # période supposée (analyse préalable, ou trouvée plus tôt)
        self.locked_n = 0
        self.epoch = 0
        self.tries = 0
        self.last_out = None
        self.retimed = 0
        self.total = 0
        self.dropped = 0
        self.rates = collections.Counter()

    # ── ajustement ──
    @staticmethod
    def _strip(js, cs, P):
        r = cs - js * P
        return float(r.max() - r.min())

    def _index(self, cs, P):
        """Numéros des images pour une période P, en comptant les images d'origine perdues (grands écarts)."""
        js = np.zeros(len(cs), np.float64)
        d = np.diff(cs)
        js[1:] = np.cumsum(np.where(d >= P + self.q * 0.98, 1.0 + np.round((d - P) / P), 1.0))
        return js

    def _fit(self):
        """Cherche la période P pour laquelle tous les horodatages tiennent dans une bande de largeur ≤ q."""
        n = len(self.pts)
        if n < 4:
            return False
        q = self.q
        cs = np.array([p[1] for p in self.pts], np.float64)
        nd = sum(p[2] for p in self.pts)
        span = float(cs[-1] - cs[0])
        if span <= 0:
            return False
        if self.prior and n >= 6 and nd >= 2:    # cadence déjà connue (analyse, ou avant un plan fixe) : il suffit qu'elle convienne
            js = self._index(cs, self.prior)
            if self._strip(js, cs, self.prior) <= self.tol:
                return self._lock(js, self.prior, True)
        if n < self.NMIN or nd < self.DMIN:
            return False
        self.tries += 1
        if self.tries > 8 and self.tries % 4:    # motif introuvable jusqu'ici : un essai sur quatre suffit
            return False
        best = None
        for sfps in self.STD:                    # cadences usuelles d'abord (elles tolèrent des images manquantes)
            Pc = 1.0 / sfps
            if Pc < q * 1.03 or Pc > span / 4.0:
                continue
            js = self._index(cs, Pc)
            if js[-1] - js[0] > 2.2 * (n - 1):              # plus de la moitié des images manqueraient : pas crédible
                continue
            w = self._strip(js, cs, Pc)
            if w <= self.tol and (best is None or w < best[0]):
                best = (w, Pc, js)
        if best is not None:
            return self._lock(best[2], best[1], True)
        P = span / (n - 1)
        for _ in range(3):
            js = self._index(cs, P)
            P = span / max(1.0, js[-1] - js[0])
        if P < q * 1.03:                         # pas (ou presque pas) de répétitions : rien à recaler
            return False
        lo, hi = P * (1 - 1.5 / n), P * (1 + 1.5 / n)
        for _ in range(40):                      # la largeur de bande est une fonction convexe de P : recherche ternaire
            a, b = lo + (hi - lo) / 3.0, hi - (hi - lo) / 3.0
            if self._strip(js, cs, a) <= self._strip(js, cs, b):
                hi = b
            else:
                lo = a
        P = 0.5 * (lo + hi)
        if self._strip(js, cs, P) > self.tol:
            return False
        exact = False
        try:                                      # rapport simple (6/5, 5/2, 25/24…) : horloge exacte, sans dérive
            fr = fractions.Fraction(P / q).limit_denominator(25)
            Ps = q * fr.numerator / float(fr.denominator)
            if abs(Ps - P) / P < 0.5 / n and self._strip(js, cs, Ps) <= self.tol:
                P, exact = Ps, True
        except (ValueError, ZeroDivisionError):
            pass
        return self._lock(js, P, exact)

    def _track(self):
        """Sous verrouillage : vérifie de temps en temps que la période colle toujours ; sinon l'ajuste finement
        (cadence voisine d'une cadence usuelle, horloges d'enregistreur légèrement décalées…)."""
        n = len(self.pts)
        if n < 24:
            return
        js = np.array([p[0] for p in self.pts], np.float64)
        cs = np.array([p[1] for p in self.pts], np.float64)
        P = self.P
        if self.exact and self._strip(js, cs, P) <= self.q * 0.985 + 0.0006:
            return
        lo, hi = P * (1 - 1.0 / n), P * (1 + 1.0 / n)
        for _ in range(40):
            a, b = lo + (hi - lo) / 3.0, hi - (hi - lo) / 3.0
            if self._strip(js, cs, a) <= self._strip(js, cs, b):
                hi = b
            else:
                lo = a
        P2 = 0.5 * (lo + hi)
        if self._strip(js, cs, P2) <= self.tol:
            self.P, self.exact = P2, False
            self._off()

    def _lock(self, js, P, exact=False):
        j0 = self.pts[0][0]
        for p, j in zip(self.pts, js):
            p[0] = j0 + int(j)
            p[4] = self.epoch
        self.j = self.pts[-1][0]
        self.P = P
        self.exact = bool(exact)
        try:                                      # fenêtre de l'enveloppe : deux tours du motif (5/6 → 12 images, 24/25 → 50)
            b = fractions.Fraction(P / self.q).limit_denominator(40).denominator
        except (ValueError, ZeroDivisionError):
            b = 40
        self.kwin = int(max(12, min(72, 2 * b + 2)))
        self.tries = 0
        self.locked_n = 0
        self.out_j = None
        self._off()
        return True

    def _off(self):
        """Décalage de l'horloge : enveloppe basse des écarts, sur les images récentes (suit une lente dérive)."""
        P = self.P
        n = len(self.pts)
        self.off = min(self.pts[i][1] - self.pts[i][0] * P for i in range(max(0, n - self.kwin), n))

    def _freeze(self):
        """Fige l'instant corrigé des images en attente avant d'abandonner le modèle courant."""
        if self.P is None:
            return
        for p in self.pending:
            if p[0] is not None and p[4] == self.epoch and p[5] is None:
                p[5] = p[0] * self.P + self.off

    def reset(self):
        """Plan fixe ou rupture : on repart de zéro (la cadence trouvée reste une hypothèse pour la suite)."""
        self._freeze()
        if self.P:
            self.prior = self.P
        self.pts.clear()
        self.P = None
        self.j = 0
        self.tries = 0
        self.epoch += 1
        self.out_j = None

    def _out(self, flush=False):
        ready = self._ready(flush)
        drop, self.drops = self.drops, []
        return ready, drop

    # ── flux ──
    def tick(self, fr, strong=True, dup=False):
        """Motif verrouillé : toute image décodée passe ici. Renvoie (images prêtes, images à abandonner, gardée ?).
        Une image franchement nouvelle suit la logique de push() ; pour les autres (identiques ou presque à la
        précédente), c'est le motif qui dit si une nouvelle image d'origine est apparue à ce top."""
        if self.P is None or (strong and not dup):
            r, d = self.push(fr, 0, False, strong and not dup)
            return r, d, True
        # période exacte : le motif est fiable au top près ; sinon on exige une avance nette (dérive possible)
        J = int(math.floor((fr[0] - self.off + (self.eps if self.exact else -self.margin)) / self.P))
        if J <= self.j:
            self.drops.append(fr)                 # répétition (même si le bruit de compression la rend un peu différente)
            r, d = self._out()
            return r, d, False
        self.j = J
        if dup:
            fr[3] = True                          # identique à la précédente : rien à interpoler jusqu'à elle
        self.pending.append([J, fr[0], 0, fr, self.epoch, None, False])
        r, d = self._out()
        return r, d, True

    def push(self, fr, ndups=0, static=False, strong=True):
        """Ajoute une image retenue (liste dont [0] est l'horodatage). Renvoie (images prêtes, horodatage corrigé ;
        images à abandonner : répétitions reconnues après coup). strong=False : image à peine différente de la
        précédente — gardée, mais elle ne sert pas de preuve pour chercher le motif."""
        c = fr[0]
        if static:
            self.reset()
            self.pending.append([None, c, 0, fr, -1, None, False])
            return self._out()
        if not strong and self.P is None:
            self.pending.append([None, c, 0, fr, self.epoch, None, True])
            return self._out()
        drop = self.drops
        if self.P is not None:
            q, P = self.q, self.P
            r = c - ((self.j + 1) * P + self.off)
            m = 1
            if r > self.tol:                     # images d'origine perdues ?
                m = 1 + int(round((r - 0.5 * q) / P))
                r = c - ((self.j + m) * P + self.off)
                if m > 1 and r < -self.eps2:     # trop tôt pour l'image suivante, trop tard pour celle-ci : la
                    r = self.tol + 1.0           # phase du motif a changé (reprise, montage) → on repart de zéro
            if r < self.low and len(self.pts) > 2 and self.pending and self.pending[-1][0] == self.j and \
                    self.pending[-1][4] == self.epoch and self.pending[-1] is not self.pts[-1] and \
                    self.low <= c - (self.j * P + self.off) <= self.tol:
                # l'image précédente — admise sur la seule foi du motif — l'a été un top trop tôt : on l'abandonne,
                # celle-ci prend sa place
                last = self.pending.pop()
                drop.append(last[3])
                if self.out_j is not None and self.out_j > self.j - 1:
                    self.out_j = self.j - 1
                self.dropped += 1
                self.j -= 1
                r, m = c - ((self.j + 1) * P + self.off), 1
                ndups += 1
            if self.low <= r <= self.tol:
                self.j += m
                self.locked_n += 1
                rec = [self.j, c, ndups, fr, self.epoch, None, False]
                self.pts.append(rec)
                self.pending.append(rec)
                self._off()
                if self.locked_n % 16 == 0:
                    self._track()
                return self._out()
            # le modèle ne tient plus : on repart de cette image (la cadence reste une hypothèse si elle a tenu un moment)
            keep = self.P if self.locked_n >= 30 else None
            self.breaks += 1
            self.reset()
            self.prior = keep
        self.j += 1
        rec = [self.j, c, ndups, fr, self.epoch, None, False]
        self.pts.append(rec)
        self.pending.append(rec)
        self._fit()
        return self._out()

    def _ready(self, flush=False):
        out = []
        while self.pending and (flush or len(self.pending) > self.look):
            p = self.pending.popleft()
            fr = p[3]
            p[3] = None
            self.total += 1
            t = p[5]
            live = self.P is not None and p[4] == self.epoch
            if t is None and live and p[6]:
                # image faible arrivée avant le verrouillage : le motif dit maintenant si c'était une répétition
                J = int(math.floor((p[1] - self.off + self.eps) / self.P))
                if self.out_j is not None and J <= self.out_j:
                    self.drops.append(fr)
                    self.total -= 1
                    continue
                p[0] = J
            if t is None and p[0] is not None and live:
                t = p[0] * self.P + self.off
                self.out_j = p[0]
            if t is not None and abs(t - fr[0]) <= self.q * 1.3:
                if abs(t - fr[0]) > 1e-4:
                    self.retimed += 1
                fr[0] = t
            if self.last_out is not None and fr[0] <= self.last_out + 1e-4:
                fr[0] = self.last_out + 1e-3
            self.last_out = fr[0]
            if self.P is not None and p[0] is not None:
                self.rates[round(1.0 / self.P, 2)] += 1
            out.append(fr)
        return out

    def flush(self):
        return self._out(True)

    def rate(self):
        """Cadence d'origine (i/s) si au moins 60 % des images ont été placées sur une horloge régulière."""
        if not self.rates or self.total < 8:
            return None
        r, n = self.rates.most_common(1)[0]
        return r if n >= 0.6 * self.total else None


class Thumb:
    """Vignette 160 px de la luminance pour la détection des doublons et des changements de plan."""

    def __init__(self, W, H, bits):
        self.tw = 160 if W >= H else even(160 * W / float(H))
        self.th = even(self.tw * H / float(W))
        self.bw, self.bh = max(2, self.tw // 8), max(2, self.th // 8)
        self.bits = bits
        self.alpha = 255.0 / ((1 << bits) - 1) if bits > 8 else 1.0
        self.dt = np.uint16 if bits > 8 else np.uint8
        self.W, self.H = W, H

    def make(self, buf):
        Y = np.frombuffer(buf, self.dt, self.W * self.H).reshape(self.H, self.W)
        s = cv2.resize(Y, (self.tw, self.th), interpolation=cv2.INTER_AREA)
        if self.bits > 8:
            s = cv2.convertScaleAbs(s, alpha=self.alpha)
        return s

    def diff(self, a, b):
        d = cv2.absdiff(a, b)
        mad = float(cv2.mean(d)[0])
        blk = float(cv2.resize(d, (self.bw, self.bh), interpolation=cv2.INTER_AREA).max())
        return mad, blk


DUP_BLK = 2.6     # aucun bloc 8×8 de la vignette ne bouge plus que ça…
DUP_MAD = 0.7     # …et différence moyenne minuscule → image figée (doublon)
STRONG_BLK = 5.0  # 4.0 — au-delà, l'image est franchement nouvelle (mesuré sur de vraies vidéos recompressées : une
STRONG_MAD = 1.3  # répétition ne dépasse pas 3,0 / 0,94) ; entre les deux seuils, le doute : image « faible »


class Sorter:
    """4.0 — trie les images décodées, pour le traitement comme pour l'analyse : répétitions courtes retirées,
    plans fixes gardés, cadence d'origine retrouvée (Cadence). Une image = [horodatage, données, vignette, plan fixe].
    out(image) reçoit les images retenues dans l'ordre, horodatage corrigé ; drop(image) celles qu'on abandonne."""

    def __init__(self, th, cad, dedup, dup_max, pend_cap, out, drop):
        self.th, self.cad, self.dedup = th, cad, dedup
        self.dup_max, self.pend_cap = dup_max, pend_cap
        self.out, self.drop = out, drop
        self.uniq = None            # dernière image retenue : référence pour reconnaître les répétitions
        self.uniq_t = 0.0
        self.pend = []
        self.static_run = False
        self.n_static = 0
        self.mads = []

    def _route(self, ready, drop):
        for d in drop:
            self.drop(d)
        for r in ready:
            self.out(r)

    def _push(self, fr, nd=0, static=False, strong=True):
        if self.cad is None:
            self.out(fr)
        else:
            self._route(*self.cad.push(fr, nd, static, strong))

    def feed(self, cur):
        t = cur[0]
        if self.uniq is None:
            self.uniq, self.uniq_t = cur, t
            return self._push(cur)
        nd, strong = 0, True
        if self.dedup:
            mad, blk = self.th.diff(self.uniq[2], cur[2])
            isdup = blk < DUP_BLK and mad < DUP_MAD
            strong = mad >= STRONG_MAD or blk >= STRONG_BLK
            cad = self.cad
            if cad is not None and cad.P is not None:            # motif verrouillé : c'est lui qui décide
                for p in self.pend:
                    self._route(*cad.tick(p, False, True)[:2])
                self.pend = []
                self.static_run = False
                ready, drop, kept = cad.tick(cur, strong, isdup)
                if kept:
                    self.uniq, self.uniq_t = cur, t
                    if not isdup:
                        self.mads.append(mad)
                self._route(ready, drop)
                return
            if isdup:
                if self.static_run:
                    cur[3] = True
                    self.uniq, self.uniq_t = cur, t
                    self.n_static += 1
                    return self._push(cur, static=True)
                self.pend.append(cur)
                if t - self.uniq_t > self.dup_max or len(self.pend) >= self.pend_cap:   # pause réelle (plan fixe) : on garde tout
                    self.static_run = True
                    self.n_static += len(self.pend)
                    pend, self.pend = self.pend, []
                    for p in pend:
                        p[3] = True
                        self.uniq, self.uniq_t = p, p[0]
                        self._push(p, static=True)
                return
            self.static_run = False
            self.mads.append(mad)
            nd = len(self.pend)
            for p in self.pend:
                self.drop(p)
            self.pend = []
        self.uniq, self.uniq_t = cur, t
        self._push(cur, nd, False, strong)

    def finish(self):
        pend, self.pend = self.pend, []
        for p in pend:
            p[3] = True
            self.n_static += 1
            self._push(p, static=True)
        if self.cad is not None:
            self._route(*self.cad.flush())


class PtsReader(threading.Thread):
    """Lit stderr du décodeur : horodatage de chaque image (filtre showinfo) + messages d'erreur."""
    RX = re.compile(rb"n:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:\s*(-?[\d.]+(?:e[-+]?\d+)?)")
    RXS = re.compile(rb"\bs:(\d+)x(\d+)\b")
    RXE = re.compile(rb"(?i)error while decoding|corrupt|concealing|invalid data found|missing reference")

    def __init__(self, stream):
        super().__init__(daemon=True)
        self.stream = stream
        self.pts = {}
        self.size = None
        self.done = False
        self.tail = collections.deque(maxlen=25)
        self.errs = 0
        self.cv = threading.Condition()

    def run(self):
        try:
            for line in iter(self.stream.readline, b""):
                m = self.RX.search(line)
                if m:
                    with self.cv:
                        self.pts[int(m.group(1))] = float(m.group(3))
                        if self.size is None:
                            ms = self.RXS.search(line)
                            if ms:
                                self.size = (int(ms.group(1)), int(ms.group(2)))
                        self.cv.notify_all()
                elif b"Parsed_showinfo" not in line and line.strip():
                    self.tail.append(line.decode("utf-8", "replace").rstrip())
                    if self.RXE.search(line):
                        self.errs += 1
        except Exception:
            pass
        with self.cv:
            self.done = True
            self.cv.notify_all()

    def get(self, n, timeout=15.0):
        end = time.time() + timeout
        with self.cv:
            while n not in self.pts and not self.done:
                left = end - time.time()
                if left <= 0:
                    break
                self.cv.wait(min(left, 0.5))
            return self.pts.pop(n, None)

    def error_text(self):
        lines = [l for l in self.tail if not l.startswith(("Input #", "  ", "Stream mapping", "Output #", "Press ["))]
        return " | ".join(lines[-3:])


class Cancelled(Exception):
    pass


class Abort(Exception):
    pass


class Progress:
    """État d'avancement partagé avec l'interface."""

    def __init__(self):
        self.state = "attente"
        self.pct = 0.0
        self.fps = 0.0
        self.speed = 0.0
        self.eta = None
        self.msg = ""
        self.done_frames = 0
        self.total_frames = 0
        self.stats = {}
        self.cancel = threading.Event()
        self.t0 = None
        self.pause = threading.Event()      # 4.3 : pause demandée (le traitement attend, rien n'est perdu)
        self.paused = 0.0                   # secondes passées en pause
        self.can_pause = False

    def elapsed(self):
        return max(0.0, time.time() - self.t0 - self.paused) if self.t0 else 0.0

    def as_dict(self):
        return dict(state=self.state, pct=round(self.pct, 4), fps=round(self.fps, 1), speed=round(self.speed, 2),
                    eta=self.eta, msg=self.msg, stats=self.stats, pause=self.pause.is_set(),
                    can_pause=self.can_pause, elapsed=round(self.elapsed(), 1))


def audio_args(info, start, dur, input_index=1, itsoffset=0.0):
    a = info.get("audio")
    if not a:
        return [], []
    inp = []
    if itsoffset > 0:
        inp += ["-itsoffset", "%.4f" % itsoffset]
    if start and start > 0.0005:
        inp += ["-ss", "%.4f" % start]
    if dur:
        inp += ["-t", "%.3f" % dur]
    inp += ["-i", info["path"]]
    codec = (a.get("codec") or "").lower()
    if codec in ("aac", "mp3", "ac3", "eac3", "alac"):
        enc = ["-c:a", "copy"]
    else:
        enc = ["-c:a", "aac", "-b:a", "192k"]
    return inp, ["-map", "%d:%d" % (input_index, a["index"])] + enc


def color_args(info, bits):
    c = info.get("color") or {}
    a = []
    if c.get("primaries") and c["primaries"] not in ("unknown", "reserved"):
        a += ["-color_primaries", c["primaries"]]
    if c.get("trc") and c["trc"] not in ("unknown", "reserved"):
        a += ["-color_trc", c["trc"]]
    if c.get("space") and c["space"] not in ("unknown", "reserved", "gbr"):
        a += ["-colorspace", c["space"]]
    return a


WORKERS_FORCED = [None]       # 4.3 : --coeurs en ligne de commande


def workers_setting():
    """4.3 — réglage « Cœurs utilisés » : auto, rapides (Mac Apple Silicon : cœurs rapides seulement) ou un nombre."""
    if WORKERS_FORCED[0]:
        return str(WORKERS_FORCED[0]).strip().lower()
    try:
        return str(((Q.settings if Q else None) or {}).get("coeurs") or "auto").strip().lower()
    except Exception:
        return "auto"


def workers_count():
    """Processus de calcul. Auto : tous les cœurs sur 2 cœurs, tous sauf un au-delà (le fil principal, le décodage et
    l'encodage occupent le dernier). 4.3 : le réglage « Cœurs utilisés » peut en imposer moins, pour garder la
    machine disponible (ou fraîche : un portable sans ventilateur ralentit quand tous ses cœurs chauffent)."""
    n = os.cpu_count() or 2
    auto = max(1, n - 1) if n > 2 else n
    v = workers_setting()
    if v == "rapides":
        perf = machine_profile()["perf"]
        return max(1, min(n, perf)) if perf else auto
    if v.isdigit() and int(v) >= 1:
        return max(1, min(n, int(v)))
    return auto


def total_ram():
    """4.1 — mémoire vive de la machine (octets), 0 si inconnue."""
    try:
        if IS_WIN:
            import ctypes

            class MS(ctypes.Structure):
                _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                            ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                            ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                            ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                            ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
            m = MS()
            m.dwLength = ctypes.sizeof(MS)
            if ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
                return int(m.ullTotalPhys)
            return 0
        return int(os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES"))
    except Exception:
        pass
    if IS_MAC:
        try:
            return int(run(["sysctl", "-n", "hw.memsize"], timeout=5).stdout.strip() or 0)
        except Exception:
            pass
    return 0


def mem_budget():
    """4.1 — part de la mémoire vive accordée aux images en attente (cases partagées ou files) : 22 % de la
    machine, au moins 256 Mo. Évite qu'une vidéo 4K 10 bits sur une machine à 4 ou 8 Go ne la fasse « swapper »."""
    try:
        v = float(os.environ.get("FLUID_MEM_MO") or 0)
    except ValueError:
        v = 0
    if v > 0:
        return int(v * (1 << 20))
    ram = total_ram()
    return max(256 << 20, int(0.22 * ram)) if ram else (1 << 30)


def _est_out_bytes(name, W, H, fps, image, bits, dur):
    """Taille probable du fichier produit (débit vidéo des arguments d'encodage + son), pour décider du faststart."""
    try:
        a = enc_args(name, W, H, fps, image, bits)
        kb = None
        if "-b:v" in a:
            v = a[a.index("-b:v") + 1]
            kb = float(v[:-1]) * (1000 if v.endswith("M") else 1) if v[-1] in "kM" else float(v) / 1000.0
        if not kb:
            kb = W * H * float(fps) * 0.10 / 1000.0
        return (kb + 192) * 1000 / 8.0 * float(dur or 0)
    except Exception:
        return 0


ACTIVE_TMP = set()        # 4.0 : fichiers « .encours.mp4 » des traitements en route (nettoyés si l'appli est quittée)
TRACE_DIR = os.path.join(DATA_DIR, "encours")


def _write_json(path, data):
    """4.3 — écriture atomique (fichier provisoire puis remplacement) : jamais de fichier à moitié écrit, même si
    l'ordinateur s'éteint pendant l'écriture."""
    tmp = "%s.%d.tmp" % (path, os.getpid())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
        return True
    except (OSError, TypeError, ValueError):
        safe_unlink(tmp)
        return False


def _read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def trace_active():
    """4.3 — note sur disque ce que ce processus a d'ouvert (fichier « .encours.mp4 », bloc de mémoire partagée).
    Si l'appli est arrêtée brutalement (coupure de courant, processus tué, plantage du système), ces restes sont
    supprimés au lancement suivant au lieu d'encombrer le disque et la mémoire."""
    try:
        items = [({"shm": x.name} if isinstance(x, Slots) else {"tmp": x}) for x in list(ACTIVE_TMP)]
        path = os.path.join(TRACE_DIR, "%d.json" % os.getpid())
        if items:
            _write_json(path, {"pid": os.getpid(), "time": time.time(), "items": items})
        elif os.path.exists(path):
            safe_unlink(path)
    except Exception:
        pass


def pid_alive(pid):
    try:
        pid = int(pid)
        if pid <= 0:
            return False
        if pid == os.getpid():
            return True
        if IS_WIN:
            import ctypes
            k = ctypes.windll.kernel32
            k.OpenProcess.restype = ctypes.c_void_p
            h = k.OpenProcess(0x1000, False, pid)            # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            h = ctypes.c_void_p(h)
            code = ctypes.c_ulong()
            ok = k.GetExitCodeProcess(h, ctypes.byref(code))
            k.CloseHandle(h)
            return bool(ok) and code.value == 259            # STILL_ACTIVE
        os.kill(pid, 0)
        return True
    except PermissionError:
        return True
    except (OSError, ValueError, TypeError):
        return False


def cleanup_leftovers():
    """4.3 — au démarrage : supprime ce qu'un arrêt brutal a laissé (traces des processus qui n'existent plus).
    Renvoie (fichiers supprimés, octets libérés)."""
    n = freed = 0
    for f in glob.glob(os.path.join(TRACE_DIR, "*.json")):
        d = _read_json(f) or {}
        if pid_alive(d.get("pid") or 0):
            continue
        for x in d.get("items") or []:
            tmp = x.get("tmp")
            if tmp and str(tmp).endswith(".encours.mp4") and os.path.isfile(tmp):
                try:
                    size = os.path.getsize(tmp)
                except OSError:
                    size = 0
                safe_unlink(tmp)
                if not os.path.exists(tmp):
                    n += 1
                    freed += size
            name = x.get("shm")
            if name and _shm_mod is not None and not IS_WIN:
                try:
                    m = _shm_mod.SharedMemory(name=name)
                    m.close()
                    m.unlink()
                except Exception:
                    pass
        safe_unlink(f)
    if n:
        log("restes d'un arrêt brutal supprimés : %d fichier%s inachevé%s, %s libérés" % (
            n, "s" if n > 1 else "", "s" if n > 1 else "", size_txt(freed)))
    return n, freed


def cleanup_active(wait=8.0):
    """Appli quittée ou Ctrl+C en plein traitement : laisse aux traitements le temps de s'arrêter proprement, puis
    supprime ce qui resterait (fichier en cours, bloc de mémoire partagée)."""
    end = time.time() + wait
    while ACTIVE_TMP and time.time() < end:
        time.sleep(0.2)
    for x in list(ACTIVE_TMP):
        if isinstance(x, Slots):
            x.close()
        else:
            safe_unlink(x)
        ACTIVE_TMP.discard(x)
    trace_active()


COPY_AUDIO = ("aac", "mp3", "ac3", "eac3", "alac")
TEXT_SUBS = ("subrip", "srt", "ass", "ssa", "mov_text", "webvtt", "text")


def has_extras(info, opt=None):
    """Le fichier a-t-il plus qu'une image et une piste son (autres pistes, sous-titres, chapitres) ?"""
    if opt and opt.get("pistes") == "principale":
        return False
    return len(info.get("audios") or []) > 1 or bool(info.get("subs")) or bool(info.get("chapters"))


def stream_args(info, start, dur, input_index=1, itsoffset=0.0, simple=False):
    """4.0 — tout ce qui accompagne l'image : toutes les pistes son, les sous-titres texte, les chapitres et les
    informations du fichier (titre, date de prise de vue…). simple=True : première piste son seulement, comme les
    versions 3 (repli si le multiplexage échoue). Renvoie (entrée, correspondances, remarques)."""
    audios = info.get("audios") or ([info["audio"]] if info.get("audio") else [])
    subs = [] if simple else [s for s in (info.get("subs") or []) if (s.get("codec") or "").lower() in TEXT_SUBS]
    notes = []
    if simple:
        audios = audios[:1]
    else:
        skipped = len(info.get("subs") or []) - len(subs)
        if skipped:
            notes.append("%d piste%s de sous-titres en images non reprise%s (format impossible en MP4)" % (
                skipped, "s" if skipped > 1 else "", "s" if skipped > 1 else ""))
    if not audios and not subs and (simple or not info.get("chapters")):
        return [], ["-map_metadata", "-1", "-map_chapters", "-1"], notes
    inp = []
    if itsoffset > 0:
        inp += ["-itsoffset", "%.4f" % itsoffset]
    if start and start > 0.0005:
        inp += ["-ss", "%.4f" % start]
    if dur:
        inp += ["-t", "%.3f" % dur]
    inp += ["-i", info["path"]]
    maps = []
    for k, a in enumerate(audios):
        maps += ["-map", "%d:%d" % (input_index, a["index"])]
        if (a.get("codec") or "").lower() in COPY_AUDIO:
            maps += ["-c:a:%d" % k, "copy"]
        else:
            maps += ["-c:a:%d" % k, "aac", "-b:a:%d" % k, "384k" if int(a.get("ch") or 2) > 2 else "192k"]
    for s_ in subs:
        maps += ["-map", "%d:%d" % (input_index, s_["index"])]
    if subs:
        maps += ["-c:s", "mov_text"]
    if simple:
        maps += ["-map_metadata", "-1", "-map_chapters", "-1"]
    else:
        maps += ["-map_metadata", str(input_index), "-map_chapters", str(input_index)]
    return inp, maps, notes


def size_txt(n):
    n = float(n or 0)
    return ("%.1f Go" % (n / 1e9)).replace(".", ",") if n >= 1e9 else "%d Mo" % round(n / 1e6)


def check_space(dst, est):
    """4.0 — refuse de commencer un traitement qui ne tiendra manifestement pas sur le disque."""
    try:
        free = shutil.disk_usage(os.path.dirname(os.path.abspath(dst)) or ".").free
    except OSError:
        return
    if est and free < est * 0.35 + (20 << 20):
        raise RuntimeError("espace disque insuffisant : %s libres, environ %s nécessaires" % (size_txt(free), size_txt(est)))


def bottleneck(tw, el):
    """4.1.1 — ce qui limite la vitesse, d'après les attentes mesurées pendant le traitement.
    4.3 : lecture corrigée. Le fil d'écriture attend tour à tour une image du fil principal (« src »), un calcul
    (« calc ») ou l'encodeur (« enc »). Le temps passé dans l'encodeur est son taux d'occupation, pas un retard :
    occupé à 50 %, il suit sans peine et c'est l'amont qui limite (jusqu'à la 4.2.3, « l'encodeur (50 % du temps) »
    était annoncé à tort). L'encodeur ne limite que s'il est occupé presque sans arrêt, rien n'attendant en amont."""
    el = max(el, 1e-6)
    calc, enc, src = tw["calc"] / el, tw["enc"] / el, tw["src"] / el
    occ = "encodeur occupé à %d %%" % (100 * enc)
    if enc >= 0.8 or (enc > 0.25 and calc + src < 0.12):
        return "l'encodeur (occupé %d %% du temps)" % (100 * enc)
    if calc >= src and calc > 0.12:
        return "le calcul des images (%d %% du temps ; %s)" % (100 * calc, occ)
    if src > 0.12:
        dec = tw["dec"] / el
        if dec > 0.4:
            return "le décodage de la source (%d %% du temps ; %s)" % (100 * dec, occ)
        return "le fil principal (tri des images, %d %% du temps ; %s)" % (100 * src, occ)
    return "partagé (calcul %d %%, encodeur %d %%, lecture %d %%)" % (100 * calc, 100 * enc, 100 * src)


def finalize(tmp, dst, notes=None):
    """4.1 — met le fichier terminé à sa place. Si la destination est occupée (vidéo du même nom ouverte dans un
    lecteur sous Windows, fichier verrouillé…), le résultat est gardé sous un autre nom plutôt que perdu."""
    try:
        os.replace(tmp, dst)
        return dst
    except OSError as e:
        first = e
    for k in range(2, 30):
        alt = "%s_%d.mp4" % (dst[:-4], k)
        if os.path.exists(alt):
            continue
        try:
            os.replace(tmp, alt)
        except OSError:
            continue
        msg = "« %s » était occupé (%s) : résultat enregistré sous « %s »" % (
            os.path.basename(dst), getattr(first, "strerror", None) or first, os.path.basename(alt))
        log("⚠ " + msg)
        if notes is not None:
            notes.append(msg)
        return alt
    raise RuntimeError("impossible d'enregistrer le résultat : %s" % first)


def fluidify(info, dst, opt, prog, preview=False):
    """Traitement principal (moteur optique). opt : dict des réglages. Écrit `dst` (mp4)."""
    if not load_engine():
        raise RuntimeError("moteur optique indisponible : " + ENGINE_ERR)
    src = info["path"]
    start = parse_time(opt.get("start")) or 0.0
    end = parse_time(opt.get("end"))
    if end is not None and end <= start:
        end = None
    total_dur = info["duration"] or 0.0
    if total_dur and start >= total_dur - 0.05:
        raise RuntimeError("le début de l'extrait (%s) dépasse la durée de la vidéo (%s)" % (fmt_dur(start), fmt_dur(total_dur)))
    dur = (end - start) if end is not None else (max(0.0, total_dur - start) if total_dur else None)
    bits = 10 if (info["bits"] > 8 and opt.get("codec") != "h264_8") else 8
    if preview:
        bits = 8
    W, H = plan_dims(info, opt.get("definition"))
    file_fps = info["fps_f"] * (2 if info["interlaced"] else 1)          # cadence du fichier (ses « tops »)
    src_fps = float(opt.get("src_fps") or 0) or file_fps                  # cadence réelle des images (diagnostic)
    fps_out = opt.get("fps_out") or auto_target(src_fps, opt.get("fps", "auto"), is_ntsc(info["fps"]))
    fpsf = float(fps_out)
    per = 1.0 / fpsf
    tol = 0.15 * per
    nominal_iv = 1.0 / src_fps
    file_iv = 1.0 / file_fps
    dedup = opt.get("antifigees", "oui") != "non"
    dup_max = max(0.26, 2.2 * nominal_iv)
    max_gap = max(dup_max + 1.5 * nominal_iv, 2.6 * nominal_iv)
    codec = "hevc" if opt.get("codec") == "hevc" else "h264"
    if preview:
        codec = "h264"
    calcul = opt.get("calcul") or ("cpu" if opt.get("cpu") else "auto")
    sw_enc = calcul == "cpu" or bool(opt.get("_sw_enc"))
    enc_name = opt.get("_force_enc") or FF.pick_encoder(codec, bits, sw_enc)
    if not enc_name and bits > 8:
        bits = 8
        enc_name = FF.pick_encoder(codec, 8, sw_enc)
    if not enc_name:
        raise RuntimeError("aucun encodeur vidéo disponible dans FFmpeg")
    pixfmt = "yuv420p10le" if bits > 8 else "yuv420p"
    bps = 2 if bits > 8 else 1
    fsize = W * H * 3 // 2 * bps
    image = opt.get("image", "standard")
    est_bytes = _est_out_bytes(enc_name, W, H, fpsf, image, bits, (dur if (end is not None and dur) else total_dur))
    if not preview:
        check_space(dst, est_bytes)
    simple = bool(opt.get("_simple")) or opt.get("pistes") == "principale"

    vf = []
    if info["interlaced"]:
        vf.append("bwdif=mode=send_field:deint=all" if "bwdif" in FF.filters else "yadif=mode=send_field")
    vf.append(scale_threads("scale=%d:%d:flags=bicubic" % (W, H)))
    vf += ["setsar=1", "format=" + pixfmt, FF.showinfo]
    seek = ["-ss", "%.3f" % start] if start else []
    tlim = ["-t", "%.3f" % dur] if (end is not None and dur) else []
    dec_calc = "cpu" if opt.get("_sw_dec") else calcul       # 4.1 : décodage matériel en échec → décodage logiciel
    dec_cmd = ([FF.ffmpeg, "-hide_banner", "-nostdin", "-nostats", "-loglevel", "info"] + hwdec_args(info, dec_calc) +
               seek + tlim +
               ["-i", src, "-map", "0:%d" % info["vindex"], "-an", "-sn", "-dn", "-vf", ",".join(vf)] +
               FF.vsync("passthrough") + ["-f", "rawvideo", "-pix_fmt", pixfmt, "pipe:1"])
    tmp = dst[:-4] + ".encours.mp4"
    expected = int(math.ceil((dur if dur else max(1.0, total_dur)) * fpsf))
    prog.total_frames = max(1, expected)
    if calcul != "cpu" and not GPU_DONE.is_set():
        GPU_DONE.wait(240)
    n_gpu, n_cpu, plan_label = compute_plan("cpu" if opt.get("_no_gpu") else calcul, W, H)
    if opt.get("_workers"):                             # 4.1.1 : nombre imposé (banc de mesure)
        n_cpu = max(0 if n_gpu else 1, int(opt["_workers"]) - n_gpu)
        plan_label = re.sub(r"\d+ cœurs?", cores_txt(n_cpu), plan_label) if n_cpu else plan_label
    if opt.get("_max_workers"):                         # 4.1 : repli après l'arrêt brutal d'un processus de calcul
        n_cpu = max(1 if not n_gpu else 0, min(n_cpu, int(opt["_max_workers"]) - n_gpu))
        plan_label = re.sub(r"\d+ cœurs?", cores_txt(n_cpu), plan_label) if n_cpu else plan_label
    nw = n_gpu + n_cpu

    # 4.0 — cadence d'origine (images répétées selon un motif régulier) : recalage sur l'horloge d'origine
    look = int(max(4, min(16, (128 << 20) // fsize)))
    cad = None
    if dedup and opt.get("recalage", "oui") != "non":
        ratio = float(opt.get("cadence") or 0)
        cad = Cadence(file_iv, look, prior=(ratio * file_iv if ratio > 1.02 else None))
    else:
        look = 0
    pend_cap = int(max(4, min(24, (96 << 20) // fsize)))

    # 4.0 — images en mémoire partagée (sinon : transport classique par les tubes)
    slots = None
    maxq = int(max(nw + 2, min(5 * nw, (384 << 20) // fsize)))
    gapn = int(math.ceil(max_gap * fpsf)) + 10
    budget = mem_budget()                                # 4.1 : la réserve d'images tient dans la mémoire de la machine
    while (2 * maxq + look + pend_cap + gapn) * fsize > budget and (maxq > nw + 2 or look > 4 or pend_cap > 4):
        if maxq > nw + 2:
            maxq -= 1
        elif look > 4:
            look -= 1
        else:
            pend_cap -= 1
    if cad is not None:
        cad.look = max(2, look) if look else cad.look
    nslots = 2 * maxq + look + pend_cap + gapn
    if not opt.get("_no_shm") and shm_ok(nslots * fsize):
        try:
            slots = Slots(nslots, fsize)
        except Exception as e:
            log("mémoire partagée indisponible (%s) : transport classique" % e)
            slots = None
    if slots is None:
        maxq = int(max(2 * nw, min(6 * nw, min(700e6, 0.6 * budget) / (3.0 * fsize))))
    log("▶ %s → %s | %dx%d %s→%.3f i/s | qualité %s | calcul : %s | encodeur %s | %s" % (
        info["name"], os.path.basename(dst), W, H, nominal_fps(src_fps), fpsf, opt.get("qualite"), plan_label, enc_name,
        ("mémoire partagée %s" % size_txt(nslots * fsize)) if slots else "transport classique"))

    pool = dec = None
    ACTIVE_TMP.add(tmp)
    if slots is not None:
        ACTIVE_TMP.add(slots)
    trace_active()
    enc_err = collections.deque(maxlen=30)
    encbox = {}
    t0box = [0.0]
    notes = []
    wq = queue.Queue(maxsize=maxq)
    werr = []
    stop = threading.Event()
    stats = dict(frames_in=0, dups=0, interp=0, copies=0, cuts=0, static=0, workers=nw,
                 hwdec=bool(hwdec_args(info, dec_calc)),
                 transport="mémoire partagée" if slots is not None else "classique")
    # 4.1 — surveillance : [instant où le décodeur a commencé à se faire attendre (0 = pas d'attente), idem pour
    # l'encodeur] ; stall[...] = cause d'un arrêt forcé par le surveillant
    waits = [0.0, 0.0]
    stall = {}
    procs = []
    # 4.1.1 — où passe le temps (s) : l'écrivain attend une image à écrire (« src »), un calcul (« calc ») ou
    # l'encodeur (« enc ») ; le fil principal attend le décodeur (« dec ») ou de la place en aval (« aval »)
    tw = dict(src=0.0, calc=0.0, enc=0.0, dec=0.0, aval=0.0)
    pc = time.perf_counter
    prog.stats = stats
    prog.state = "traitement"
    prog.t0 = time.time()
    prog.paused = 0.0
    prog.can_pause = True

    def start_encoder(t0):
        """Démarre l'encodeur une fois la 1re image connue : la grille de sortie et le son sont calés sur elle."""
        a_in, a_map = [], ["-map_metadata", "-1", "-map_chapters", "-1"]
        if not preview:
            a_in, a_map, nt = stream_args(info, start + max(0.0, t0),
                                          (dur - max(0.0, t0)) if (end is not None and dur) else None,
                                          itsoffset=(-t0 if t0 < -0.001 else 0.0), simple=simple)
            notes.extend(nt)
        cmd = ([FF.ffmpeg, "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "rawvideo", "-pix_fmt", pixfmt,
                "-video_size", "%dx%d" % (W, H), "-framerate", str(fps_out), "-i", "pipe:0"] + a_in +
               ["-map", "0:v:0"] + a_map + enc_args(enc_name, W, H, fpsf, image, bits) +
               color_args(info, bits) + faststart_args(est_bytes) + ["-y", tmp])
        if os.environ.get("FLUID_TEST_ENC") and _test_once("FLUID_TEST_ENC") == "bloque":     # essais uniquement
            cmd = [sys.executable, "-c", "import time; time.sleep(600)"]
        p = popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, bufsize=1 << 20)
        encbox["p"] = p

        def _enc_err():
            for line in iter(p.stderr.readline, b""):
                enc_err.append(line.decode("utf-8", "replace").rstrip())
        threading.Thread(target=_enc_err, daemon=True).start()

    def writer():
        n = 0
        buf = None
        try:
            while True:
                t0 = pc()
                it = wq.get()
                tw["src"] += pc() - t0
                if it is None:
                    break
                fut, j, ref, rel = it
                if fut is not None:
                    t0 = pc()
                    waited = last = time.time()
                    while True:
                        if prog.cancel.is_set():
                            raise Cancelled()
                        if stop.is_set():
                            raise Abort()
                        try:
                            res = fut.get(0.5)
                            break
                        except mp.TimeoutError:
                            # chien de garde : un processus de calcul mort (pilote GPU…) ne bloque pas l'appli.
                            # 3.3 : une attente de 0,5 s qui a duré bien plus = l'ordinateur était en veille → non compté
                            now = time.time()
                            if now - last > 8:
                                waited += now - last - 0.5
                            last = now
                            if now - waited > WATCHDOG * (3 if n == 0 else 1):
                                raise RuntimeError("calcul bloqué (%s)" % plan_label)
                            dead = [x for x in procs if x.exitcode is not None]   # 4.1 : processus de calcul tombé
                            if dead and not stop.is_set():
                                raise RuntimeError("%sprocessus de calcul arrêté brutalement (code %s)" % (
                                    "calcul GPU : " if n_gpu else "", dead[0].exitcode))
                            continue
                    tw["calc"] += pc() - t0
                    if slots is not None:
                        cut, buf = res, slots.view(ref)
                    else:
                        cut, buf = res[0], res[1][j]
                    if rel is not None and cut:           # garde-fou : la paire était une coupe → copies, pas d'images créées
                        stats["cuts"] += 1
                        stats["interp"] -= rel[2]
                        stats["copies"] += rel[2]
                else:
                    buf = slots.view(ref) if slots is not None else ref
                waits[1] = time.time()
                t0 = pc()
                encbox["p"].stdin.write(buf)
                tw["enc"] += pc() - t0
                waits[1] = 0.0
                buf = None
                if slots is not None:
                    slots.unref(ref)
                    if rel is not None:
                        slots.unref(rel[0])
                        slots.unref(rel[1])
                n += 1
                now = time.time()
                prog.done_frames = n
                if n % 4 == 0 or n == prog.total_frames:
                    el = now - prog.t0 - prog.paused
                    prog.pct = min(0.999, n / float(prog.total_frames))
                    if el > 0.5:
                        prog.fps = n / el
                        prog.speed = prog.fps / fpsf
                        prog.eta = max(0.0, (prog.total_frames - n) / max(prog.fps, 1e-6))
        except BaseException as e:  # noqa
            buf = None
            waits[1] = 0.0
            werr.append(e)
            stop.set()
            # vide la file pour débloquer le producteur
            try:
                while True:
                    wq.get_nowait()
            except queue.Empty:
                pass

    def check():
        if prog.cancel.is_set():
            raise Cancelled()
        if stop.is_set():
            raise Abort()
        if prog.pause.is_set():
            hold()

    def hold():
        """4.3 — pause : le fil principal cesse de lire la source ; les calculs déjà lancés se terminent (une ou deux
        secondes), puis les processus de calcul, le décodeur et l'encodeur attendent sans consommer de processeur.
        Rien n'est perdu : « Reprendre » continue à l'image près. Le temps de pause ne compte ni dans la vitesse
        affichée ni pour les surveillants (décodeur et encodeur ne sont surveillés que lorsqu'on les attend)."""
        prog.state = "pause"
        log("⏸ pause : %s à %.0f %%" % (info["name"], 100 * prog.pct))
        last = time.time()
        while prog.pause.is_set() and not prog.cancel.is_set() and not stop.is_set():
            time.sleep(0.2)
            now = time.time()
            prog.paused += now - last
            last = now
        prog.state = "traitement"
        if prog.cancel.is_set():
            raise Cancelled()
        if stop.is_set():
            raise Abort()
        log("▶ reprise : %s (pause de %s)" % (info["name"], fmt_dur(prog.paused)))

    def put(item):
        t0 = pc()
        while True:
            check()
            try:
                wq.put(item, timeout=0.5)
                tw["aval"] += pc() - t0
                return
            except queue.Full:
                continue

    def release(ref):
        if slots is not None:
            slots.unref(ref)

    k = 0
    recent = collections.deque(maxlen=8)

    def emit(a, b, until=None):
        """Produit les images de sortie de l'intervalle [a, b[ (a, b : [t, image, vignette, plan fixe])."""
        nonlocal k
        ta, tb = a[0], (b[0] if b is not None else until)
        can = sus = False
        if b is not None:
            gap = tb - ta
            can = 0 < gap <= max_gap and not b[3]
            if can:
                # 4.0 — coupe possible ? Seulement si l'écart entre les deux images bondit par rapport aux précédentes
                # (ou si on n'a pas encore de repère) ; c'est alors le processus de calcul qui tranche, en vérifiant
                # si le mouvement explique le changement. Un mouvement rapide qui dure n'est jamais pris pour une coupe.
                mad = th.diff(a[2], b[2])[0]
                sus = len(recent) < 3 or mad > max(10.0, 1.8 * sorted(recent)[len(recent) // 2])
                recent.append(mad)
        ts, plan = [], []
        while True:
            T = t0box[0] + k * per
            if T >= tb - tol:
                break
            if T - ta <= tol or not can and (b is None or T - ta < tb - T):
                plan.append(a)
            elif not can:
                plan.append(b)
            else:
                plan.append(len(ts))
                ts.append(float((T - ta) / gap))
            k += 1
        if not plan:
            return
        fut = outs = None
        if ts:
            if slots is not None:
                outs = [slots.alloc(check) for _ in ts]
                slots.ref(a[1])
                slots.ref(b[1])
                fut = pool.apply_async(_wtask_shm, (a[1], b[1], ts, outs, sus))
            else:
                fut = pool.apply_async(_wtask, (a[1], b[1], ts, sus))
            stats["interp"] += len(ts)
        for s in plan:
            if isinstance(s, int):
                put((fut, s, outs[s] if outs else None, (a[1], b[1], len(ts)) if s == len(ts) - 1 else None))
            else:
                if slots is not None:
                    slots.ref(s[1])
                stats["copies"] += 1
                put((None, 0, s[1], None))

    prev = None

    def out_frame(fr):
        """Image définitive (horodatage corrigé), dans l'ordre : produit l'intervalle qui la précède."""
        nonlocal prev
        if prev is None:
            t0box[0] = fr[0]
            start_encoder(fr[0])
        else:
            emit(prev, fr)
            release(prev[1])
        prev = fr

    def drop_frame(fr):
        release(fr[1])
        stats["dups"] += 1

    def read_frame():
        if slots is None:
            waits[0] = time.time()
            t0 = pc()
            try:
                b = dec.stdout.read(fsize)
            finally:
                waits[0] = 0.0
                tw["dec"] += pc() - t0
            return b if b and len(b) == fsize else None
        t0 = pc()
        ref = slots.alloc(check)
        t1 = pc()
        tw["aval"] += t1 - t0
        mv = slots.view(ref)
        got = 0
        waits[0] = time.time()
        try:
            while got < fsize:
                r = dec.stdout.readinto(mv[got:])
                if not r:
                    break
                got += r
        finally:
            waits[0] = 0.0
            tw["dec"] += pc() - t1
        mv = None
        if got < fsize:
            slots.unref(ref)
            return None
        return ref

    def guard_procs(get_dec):
        """4.1 — surveillant : une annulation arrête tout de suite le décodeur et l'encodeur (même s'ils ne répondent
        plus) ; un décodeur ou un encodeur bloqué depuis STALL secondes est arrêté et signalé (l'encodeur matériel
        bloqué laisse alors la place à l'encodeur logiciel). Les mises en veille de l'ordinateur ne comptent pas."""
        last = time.time()
        asleep = 0.0
        killed = False
        while True:
            time.sleep(0.5)
            now = time.time()
            if now - last > 8:                        # l'ordinateur sortait de veille
                asleep = now
            last = now
            d, e = get_dec(), encbox.get("p")
            if prog.cancel.is_set() or stop.is_set():
                if not killed:
                    for x in (d, e):
                        try:
                            if x is not None and x.poll() is None:
                                x.kill()
                        except Exception:
                            pass
                    killed = True
                return
            for i, x, what in ((0, d, "dec"), (1, e, "enc")):
                w0 = waits[i]
                if w0 and x is not None and x.poll() is None and now - max(w0, asleep) > STALL:
                    stall[what] = int(now - w0)
                    log("⚠ %s sans réponse depuis %d s : arrêt forcé" % ("décodeur" if i == 0 else "encodeur", now - w0))
                    try:
                        x.kill()
                    except Exception:
                        pass
            if wt is not None and not wt.is_alive() and (d is None or d.poll() is not None):
                return

    wt = None
    try:
        ctx = mp.get_context("spawn")
        counters = ctx.Array("i", 3)
        pool = ctx.Pool(nw, initializer=_winit, initargs=(W, H, bits, opt.get("qualite", "equilibree"), counters, n_gpu,
                                                           slots.name if slots is not None else None, fsize))
        try:
            procs[:] = list(pool._pool)
        except Exception:
            procs[:] = []
        if os.environ.get("FLUID_TEST_DEC") and _test_once("FLUID_TEST_DEC") == "bloque":     # essais uniquement
            dec_cmd = [sys.executable, "-c", "import time; time.sleep(600)"]
        dec = popen(dec_cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, bufsize=1 << 20)
        pts_reader = PtsReader(dec.stderr)
        pts_reader.start()
        wt = threading.Thread(target=writer, daemon=True)
        wt.start()
        threading.Thread(target=guard_procs, args=(lambda: dec,), daemon=True).start()
        th = Thumb(W, H, bits)
        sorter = Sorter(th, cad, dedup, dup_max, pend_cap, out_frame, drop_frame)
        n = 0
        last_t = first_t = None
        pts_off = 0.0
        jumps = 0
        while True:
            check()
            ref = read_frame()
            if ref is None:
                break
            t = pts_reader.get(n)
            if n == 0 and pts_reader.size and pts_reader.size != (W, H):
                raise RuntimeError("taille d'image inattendue %s (attendu %dx%d)" % (pts_reader.size, W, H))
            if t is None:
                t = (last_t + file_iv) if last_t is not None else 0.0
            else:
                t += pts_off
                if last_t is not None and t < last_t - 0.5 * file_iv:
                    # 4.0 : l'horloge du fichier recule (fichiers recollés, enregistrement repris) : on enchaîne
                    pts_off += last_t + file_iv - t
                    t = last_t + file_iv
                    jumps += 1
            if last_t is not None and t <= last_t + 1e-4:
                t = last_t + 1e-3
            last_t = t
            if first_t is None:
                first_t = t
            n += 1
            stats["frames_in"] = n
            sorter.feed([t, ref, th.make(slots.view(ref) if slots is not None else ref), False])
            stats["static"] = sorter.n_static
        check()
        if "dec" in stall:
            raise RuntimeError("décodage bloqué : aucune image reçue de FFmpeg depuis %d s (fichier abîmé ou disque "
                               "injoignable)" % stall["dec"])
        sorter.finish()
        stats["static"] = sorter.n_static
        if prev is None:
            raise RuntimeError("aucune image décodée — " + (pts_reader.error_text() or "fichier illisible"))
        emit(prev, None, until=prev[0] + max(nominal_iv, per))
        release(prev[1])
        put(None)
        while wt.is_alive():
            wt.join(0.5)
            check()
        check()
        enc = encbox["p"]
        enc.stdin.close()
        try:
            rc = enc.wait(timeout=600)
        except subprocess.TimeoutExpired:
            raise RuntimeError("encodeur %s : ne termine pas le fichier (bloqué)" % enc_name)
        if rc != 0:
            raise RuntimeError("encodeur %s : %s" % (enc_name, " | ".join(list(enc_err)[-3:]) or "code %d" % rc))
        if not preview:                      # 4.0 : le fichier produit est relu avant d'être déclaré bon
            try:
                chk = probe(tmp)
            except Exception as e:
                raise RuntimeError("fichier produit illisible (%s)" % e)
            nb = chk.get("nb_frames")
            if (nb is not None and abs(nb - prog.done_frames) > max(2, 0.002 * prog.done_frames)) or \
                    (nb is None and (chk.get("duration") or 0) < prog.done_frames / fpsf - 1.0):
                raise RuntimeError("fichier produit incomplet (%s images au lieu de %d)" % (nb, prog.done_frames))
        dst = finalize(tmp, dst, notes)
        el = max(1e-6, time.time() - prog.t0 - prog.paused)
        tw["src"] = max(0.0, tw["src"] - prog.paused)        # 4.3 : pendant une pause, l'écrivain attendait le fil principal
        if prog.paused >= 1:
            stats["pause"] = round(prog.paused)
        prog.pct = 1.0
        prog.eta = 0
        stats["seconds"] = round(el, 2)
        stats["out_frames"] = prog.done_frames
        stats["encoder"] = enc_name
        if n_gpu and counters[1] == 0:          # aucun processus n'a pu utiliser la carte graphique
            plan_label = "processeur · %s (carte graphique en échec)" % cores_txt(nw)
            log("⚠ la carte graphique n'a pas pu être initialisée : calcul fait sur le processeur")
            gpu_failed("initialisation OpenCL impossible dans les processus de calcul")
        stats["calcul"] = plan_label
        stats["fps_out"] = round(fpsf, 3)
        stats["temps"] = {k: round(v, 2) for k, v in tw.items()}
        stats["goulot"] = bottleneck(tw, el)
        if cad is not None:
            stats["recale"] = cad.retimed
            rate = cad.rate()
            if rate and cad.retimed:
                stats["cadence"] = nominal_fps(rate)
        # 4.0 : ce qui mérite d'être signalé sans être une erreur
        if jumps:
            notes.append("%d saut%s d'horloge en arrière dans le fichier, enchaîné%s sans trou" % (
                jumps, "s" if jumps > 1 else "", "s" if jumps > 1 else ""))
        got = (last_t - first_t + file_iv) if first_t is not None else 0.0
        if dur and got < dur - max(1.5, 0.02 * dur):
            notes.append("la vidéo source s'arrête à %s sur %s annoncés (fichier incomplet ou abîmé) : le résultat s'arrête là"
                         % (fmt_dur(start + got), fmt_dur(start + dur)))
        if pts_reader.errs:
            notes.append("%d erreur%s de décodage dans la source (images abîmées)" % (
                pts_reader.errs, "s" if pts_reader.errs > 1 else ""))
        if notes:
            stats["avert"] = notes
            for x in notes:
                log("  ⚠ " + x)
        log("  %s · %s · encodeur %s · ce qui limite : %s" % (plan_label, stats["transport"], enc_name, stats["goulot"]))
        log("✔ %s en %s%s — %d images (%d créées, %d répétitions retirées, %d recalées%s, %d coupes) — %.1f i/s" % (
            os.path.basename(dst), fmt_dur(el), (" (+ %s de pause)" % fmt_dur(prog.paused)) if prog.paused >= 1 else "",
            prog.done_frames, stats["interp"], stats["dups"], stats.get("recale", 0),
            (" sur %s i/s" % fps_txt(stats["cadence"])) if stats.get("cadence") else "", stats["cuts"],
            prog.done_frames / max(el, 1e-6)))
        return dst
    except Cancelled:
        prog.cancel.set()
        raise
    except BaseException as e:
        stop.set()
        err = e
        if isinstance(e, Abort) and werr and not isinstance(werr[0], (Abort, Cancelled)):
            err = werr[0]
        if prog.cancel.is_set():
            raise Cancelled()
        if "enc" in stall:
            raise RuntimeError("encodeur %s : bloqué depuis %d s, arrêté" % (enc_name, stall["enc"]))
        if "dec" in stall:
            raise RuntimeError("décodage bloqué : aucune image reçue de FFmpeg depuis %d s" % stall["dec"])
        enc = encbox.get("p")
        if enc is not None and (isinstance(err, (OSError, Abort)) or (enc.poll() not in (None, 0))):
            time.sleep(0.3)
            msg = " | ".join(list(enc_err)[-3:])
            if msg or enc.poll() not in (None, 0):
                err = RuntimeError("encodeur %s : %s" % (enc_name, msg or "arrêt inattendu"))
            elif dec is not None and dec.poll() not in (None, 0):
                err = RuntimeError("décodage : " + (pts_reader.error_text() or "échec"))
        if isinstance(err, Abort):
            err = RuntimeError("traitement interrompu")
        raise err
    finally:
        stop.set()
        try:
            if pool is not None:
                pool.terminate()
        except Exception:
            pass
        for p in (dec, encbox.get("p")):
            try:
                if p is not None and p.poll() is None:
                    p.kill()
            except Exception:
                pass
        try:                                  # libère le fil d'écriture s'il attend encore
            while True:
                wq.get_nowait()
        except queue.Empty:
            pass
        try:
            wq.put_nowait(None)
        except queue.Full:
            pass
        if wt is not None:
            wt.join(3)
        werr[:] = []
        sorter = prev = cad = None
        if slots is not None:
            slots.close()
            ACTIVE_TMP.discard(slots)
        safe_unlink(tmp)
        ACTIVE_TMP.discard(tmp)
        trace_active()


def fluidify_ffmpeg(info, dst, opt, prog):
    """Secours sans moteur optique : filtres FFmpeg (fondu ou minterpolate)."""
    src = info["path"]
    start = parse_time(opt.get("start")) or 0.0
    end = parse_time(opt.get("end"))
    if end is not None and end <= start:
        end = None
    dur = (end - start) if end is not None else max(0.0, (info["duration"] or 0) - start)
    W, H = plan_dims(info, opt.get("definition"))
    src_fps = info["fps_f"] * (2 if info["interlaced"] else 1)
    fps_out = opt.get("fps_out") or auto_target(src_fps, opt.get("fps", "auto"), is_ntsc(info["fps"]))
    codec = "hevc" if opt.get("codec") == "hevc" else "h264"
    enc_name = FF.pick_encoder(codec, 8, opt.get("calcul") == "cpu" or opt.get("cpu") or opt.get("_sw_enc"))
    vf = []
    if info["interlaced"]:
        vf.append("bwdif=mode=send_field:deint=all" if "bwdif" in FF.filters else "yadif=mode=send_field")
    vf.append("scale=%d:%d:flags=bicubic" % (W, H))
    vf.append("setsar=1")
    if opt.get("antifigees", "oui") != "non" and "mpdecimate" in FF.filters:
        vf.append("mpdecimate=max=%d" % max(2, int(round(0.25 * src_fps))))
    if opt.get("secours") == "precis" and "minterpolate" in FF.filters:
        vf.append("minterpolate=fps=%s:mi_mode=mci:mc_mode=obmc:me_mode=bilat" % fps_out)
    else:
        vf.append("framerate=fps=%s" % fps_out if "framerate" in FF.filters else "fps=%s" % fps_out)
    vf.append("format=yuv420p")
    seek = ["-ss", "%.3f" % start] if start else []
    tlim = ["-t", "%.3f" % dur] if end is not None else []
    tmp = dst[:-4] + ".encours.mp4"
    a_in, a_map = audio_args(info, 0, None, 0)
    cmd = ([FF.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-progress", "pipe:1", "-nostats"] + seek + tlim +
           ["-i", src, "-map", "0:%d" % info["vindex"]] + (a_map if info.get("audio") else []) +
           ["-vf", ",".join(vf)] + FF.vsync("cfr") + ["-r", str(fps_out)] +
           enc_args(enc_name, W, H, float(fps_out), opt.get("image", "standard"), 8) +
           ["-movflags", "+faststart", "-y", tmp])
    log("▶ (secours FFmpeg) %s" % info["name"])
    prog.state = "traitement"
    prog.t0 = time.time()
    p = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL)
    err = collections.deque(maxlen=20)
    threading.Thread(target=lambda: [err.append(l.decode("utf-8", "replace").rstrip())
                                     for l in iter(p.stderr.readline, b"")], daemon=True).start()
    try:
        for line in iter(p.stdout.readline, b""):
            if prog.cancel.is_set():
                p.kill()
                raise Cancelled()
            m = re.match(rb"out_time_us=(\d+)", line)
            if m and dur:
                t = int(m.group(1)) / 1e6
                el = time.time() - prog.t0
                prog.pct = min(0.999, t / dur)
                prog.speed = t / max(el, 1e-6)
                prog.fps = prog.speed * float(fps_out)
                prog.eta = (dur - t) / max(prog.speed, 1e-6)
        rc = p.wait()
        if prog.cancel.is_set():
            raise Cancelled()
        if rc != 0:
            raise RuntimeError("ffmpeg : " + " | ".join(list(err)[-3:]))
        dst = finalize(tmp, dst)
        prog.pct = 1.0
        prog.stats = dict(seconds=round(time.time() - prog.t0, 2), encoder=enc_name, fps_out=round(float(fps_out), 3))
        return dst
    finally:
        if p.poll() is None:
            p.kill()
        if not os.path.exists(dst):
            safe_unlink(tmp)


def process(info, dst, opt, prog, preview=False):
    """Choisit le moteur et bascule seul sur le processeur si la carte graphique ou l'encodeur matériel échoue."""
    if not load_engine():
        return fluidify_ffmpeg(info, dst, opt, prog)
    try:
        return fluidify(info, dst, opt, prog, preview)
    except RuntimeError as e:
        msg = str(e)
        if prog.cancel.is_set():
            raise
        if "No space left" in msg or "espace insuffisant" in msg.lower():
            raise RuntimeError("le disque de destination est plein — libérez de la place puis relancez")
        if "espace disque insuffisant" in msg:
            raise
        shm_used = (prog.stats or {}).get("transport") == "mémoire partagée"
        if ("mémoire partagée" in msg or ("calcul bloqué" in msg and shm_used)) and not opt.get("_no_shm"):
            # mémoire partagée refusée, ou calcul resté sans réponse alors qu'elle servait : on revient au transport
            # classique (celui des versions 3) pour ce fichier et les suivants
            log("⚠ mémoire partagée en échec, nouvel essai avec le transport classique :", msg)
            SHM_OFF[0] = True
            prog.pct = 0
            return process(info, dst, dict(opt, _no_shm=True), prog, preview)
        st = prog.stats or {}
        if "processus de calcul arrêté" in msg and "GPU" not in msg and not opt.get("_max_workers"):
            # 4.1 : un processus de calcul a été arrêté par le système (mémoire saturée le plus souvent) :
            # on recommence avec deux fois moins de processus
            n = max(1, int(st.get("workers") or workers_count()) // 2)
            log("⚠ processus de calcul arrêté, nouvel essai avec %s :" % cores_txt(n), msg)
            prog.pct = 0
            return process(info, dst, dict(opt, _max_workers=n), prog, preview)
        if ("décodage" in msg or "aucune image décodée" in msg) and st.get("hwdec") and not opt.get("_sw_dec"):
            log("⚠ décodage matériel en échec, nouvel essai en décodage logiciel :", msg)
            prog.pct = 0
            return process(info, dst, dict(opt, _sw_dec=True), prog, preview)
        if ("GPU" in msg or "calcul bloqué" in msg) and not opt.get("_no_gpu"):
            log("⚠ calcul sur carte graphique en échec, nouvel essai sur le processeur :", msg)
            gpu_failed("échec pendant un traitement (%s)" % msg[:120])
            prog.pct = 0
            return process(info, dst, dict(opt, _no_gpu=True), prog, preview)
        if "encodeur" in msg and not preview and not opt.get("_simple") and has_extras(info, opt):
            log("⚠ pistes supplémentaires (son, sous-titres, chapitres) refusées, nouvel essai avec la piste son principale :", msg)
            prog.pct = 0
            return process(info, dst, dict(opt, _simple=True), prog, preview)
        if "encodeur" in msg and not opt.get("_sw_enc") and opt.get("calcul") != "cpu":
            log("⚠ encodeur matériel en échec, nouvel essai sur le processeur :", msg)
            prog.pct = 0
            return process(info, dst, dict(opt, _sw_enc=True), prog, preview)
        raise


# ───────────────────────────── analyse ─────────────────────────────
def analyze(info):
    """Diagnostic rapide : cadence, régularité, images perdues, images figées. Renvoie un dict."""
    d = info["duration"] or 0
    fps = info["fps_f"] * (2 if info["interlaced"] else 1)
    if d <= 0 or d < 50:
        wins = [(0.0, min(d, 40.0) if d else 40.0)]
    else:
        wins = [(d * 0.08, 12.0), (d * 0.45, 12.0), (d * 0.8, 12.0)]
    iv = ",".join("%.2f%%+%.2f" % (s, l) for s, l in wins)
    diffs = []
    try:
        r = run([FF.ffprobe, "-v", "error", "-select_streams", str(info["vindex"]), "-show_entries",
                 "packet=pts_time,dts_time", "-read_intervals", iv, "-of", "csv=p=0", info["path"]], timeout=60)
        segs, cur, lastv = [], [], None
        for line in r.stdout.decode("ascii", "replace").splitlines():
            parts = [p for p in line.strip().split(",") if p not in ("", "N/A")]
            if not parts:
                continue
            try:
                v = float(parts[0])
            except ValueError:
                continue
            if lastv is not None and abs(v - lastv) > 5:
                segs.append(cur)
                cur = []
            cur.append(v)
            lastv = v
        segs.append(cur)
        for sg in segs:
            sg = sorted(set(sg))
            diffs += [b - a for a, b in zip(sg, sg[1:]) if b - a > 1e-5]
    except Exception as e:
        log("analyse horodatages :", e)
    res = dict(fps=round(nominal_fps(fps), 3), irregular=0.0, drops=0.0, dups=0.0, static=0.0, motion=None,
               measured_fps=None, ntsc=is_ntsc(info["fps"]))
    if info["interlaced"]:
        diffs = []
    if len(diffs) > 10:
        sd = sorted(diffs)
        med = sd[len(sd) // 2]
        if med > 0:
            res["measured_fps"] = round(1.0 / med, 3)
            irr = sum(1 for x in diffs if abs(x - med) > 0.22 * med and x < 1.6 * med)
            drops = sum(max(0, int(round(x / med)) - 1) for x in diffs if x >= 1.6 * med)
            res["irregular"] = irr / float(len(diffs))
            res["drops"] = drops / float(len(diffs) + drops)
            if abs(1.0 / med - fps) / fps > 0.05 and 1.0 / med < 400:
                fps = 1.0 / med
                res["fps"] = round(nominal_fps(fps), 3)
    if load_engine():
        try:
            res.update(analyze_frames(info, wins))
        except Exception as e:
            log("analyse images :", e)
    reasons = []
    if res["drops"] > 0.008:
        reasons.append("%s d'images perdues" % pct_txt(res["drops"]))
    if res["irregular"] > 0.03:
        reasons.append("cadence irrégulière (%s)" % pct_txt(res["irregular"]))
    res["file_fps"] = res["fps"]
    ratio = res.get("cadence_ratio")
    if ratio and not info["interlaced"] and res["irregular"] <= 0.03:
        # 4.0 : images répétées selon un motif régulier → la vraie cadence est plus basse que celle du fichier
        true = nominal_fps(fps / ratio)
        res["cadence"] = round(float(true), 3)
        res["fps"] = res["cadence"]
        reasons.append("%s i/s d'origine répétées dans un fichier à %s i/s (saccade de capture)" % (
            fps_txt(true), fps_txt(res["file_fps"])))
    else:
        res.pop("cadence_ratio", None)
        if res["dups"] > 0.02:
            reasons.append("%s d'images figées" % pct_txt(res["dups"]))
    low = res["fps"] < 40
    if low and not res.get("cadence"):
        reasons.append("cadence faible (%s i/s)" % fps_txt(res["fps"]))
    if info["interlaced"]:
        reasons.append("vidéo entrelacée")
        low = True
    still = res.get("motion") is not None and res["motion"] < 0.25 and res["dups"] < 0.02
    need = bool(reasons) and not (still and not low and res["drops"] <= 0.008 and res["irregular"] <= 0.03)
    tgt = auto_target(res["fps"], "auto", res["ntsc"])
    res.update(need=need, reasons=reasons, target=float(tgt),
               verdict=("À fluidifier : " + ", ".join(reasons)) if need else
               ("Déjà fluide (%s i/s régulier)" % fps_txt(res["fps"]) if not still else "Vidéo quasi fixe : rien à fluidifier"))
    return res


def analyze_frames(info, wins):
    """Décode des extraits en 160 px gris : taux d'images figées (doublons courts) et quantité de mouvement."""
    tw = 160
    th = even(160 * info["dh"] / float(info["dw"]))
    fs = tw * th
    fps = info["fps_f"] * (2 if info["interlaced"] else 1)
    total = dupc = 0
    statc = 0
    mads = []
    ratios = []
    for s, l in wins:
        vf = (("bwdif=mode=send_field," if info["interlaced"] and "bwdif" in FF.filters else "") +
              "scale=%d:%d:flags=area,format=gray" % (tw, th))
        cmd = ([FF.ffmpeg, "-hide_banner", "-nostdin", "-v", "error"] + hwdec_args(info) +
               (["-ss", "%.2f" % s] if s > 0 else []) + ["-t", "%.2f" % min(l, 8.0), "-i", info["path"], "-map",
                                                          "0:%d" % info["vindex"], "-an", "-vf", vf] +
               FF.vsync("passthrough") + ["-f", "rawvideo", "pipe:1"])
        r = run(cmd, timeout=120)
        raw = r.stdout
        nfr = len(raw) // fs
        if nfr < 3:
            continue
        frames = np.frombuffer(raw[:nfr * fs], np.uint8).reshape(nfr, th, tw)
        th_ = Thumb(tw, th, 8)
        cad = Cadence(1.0 / fps, look=1 << 30, window=480)       # 4.0 : les répétitions suivent-elles un motif régulier ?
        dropped = [0]
        srt = Sorter(th_, cad, True, max(0.26, 2.2 / fps), 1 << 30, lambda fr: None,
                     lambda fr: dropped.__setitem__(0, dropped[0] + 1))
        verdict = None
        for i in range(nfr):
            srt.feed([i / fps, None, frames[i], False])
            if verdict is None and cad.P is not None and cad.locked_n >= 12:
                verdict = cad.P * fps
        total += nfr - 1
        dupc += dropped[0]
        statc += srt.n_static
        mads += srt.mads
        if verdict is not None:
            ratios.append(verdict)
        elif len(srt.mads) >= 40:                                   # passage animé sans motif régulier
            ratios.append(0.0)
    if not total:
        return {}
    mads.sort()
    res = dict(dups=dupc / float(total), static=statc / float(total),
               motion=(mads[len(mads) // 2] if mads else 0.0))
    good = sorted(r for r in ratios if r > 1.02)
    if good and len(good) * 2 > len(ratios):
        med = good[len(good) // 2]
        if all(abs(r - med) / med < 0.01 for r in good):
            res["cadence_ratio"] = round(med, 6)
    return res


def pct_txt(x):
    v = x * 100
    return ("%.1f %%" % v).replace(".", ",") if v < 10 else "%d %%" % round(v)


def fps_txt(f):
    f = float(f)
    return ("%d" % round(f)) if abs(f - round(f)) < 0.01 else ("%.2f" % f).replace(".", ",")


# ───────────────────────────── estimation de durée ─────────────────────────────
BENCH = {}


def bench():
    """Mesure rapide de la vitesse du moteur sur cette machine (≈1 s)."""
    if not load_engine():
        return {}
    try:
        cache = os.path.join(DATA_DIR, "banc.json")
        key = "%s|%s|%s|%s" % (platform.node(), os.cpu_count(), cv2.__version__, VERSION)
        try:
            with open(cache, encoding="utf-8") as f:
                c = json.load(f)
            if c.get("key") == key:
                BENCH.update(c)
                return BENCH
        except (OSError, ValueError):
            pass
        W, H = 1280, 720
        rng = np.random.RandomState(1)
        base = cv2.GaussianBlur(rng.randint(0, 255, (H + 40, W + 40)).astype(np.uint8), (0, 0), 3)
        frames = []
        for i in range(4):
            Y = np.ascontiguousarray(base[4 * i:4 * i + H, 3 * i:3 * i + W])
            frames.append(np.concatenate((Y.ravel(), np.full(W * H // 2, 128, np.uint8))).tobytes())
        res = {}
        for q in QUALITY:
            fi = FlowInterpPropre(W, H, 8, q) if q == "propre" else FlowInterp(W, H, 8, q)
            cv2.setNumThreads(1)
            fi.run(frames[0], frames[1], [0.5])
            t = time.time()
            PA, PB = fi.planes(frames[1]), fi.planes(frames[2])
            n = 0
            tf = ti = 0.0
            while time.time() - t < 0.35 or n < 2:
                t1 = time.time()
                sa, sb = fi.small(PA[0]), fi.small(PB[0])
                f01, f10 = fi.flows(sa, sb)
                t2 = time.time()
                fi.interp(PA, PB, f01, f10, 0.5)
                t3 = time.time()
                tf += t2 - t1
                ti += t3 - t2
                n += 1
            res[q] = dict(flow=tf / n, interp_mp=(ti / n) / (W * H / 1e6))
        cv2.setNumThreads(-1)
        BENCH.clear()
        BENCH.update(dict(key=key, q=res, workers=workers_count()))
        with open(cache, "w", encoding="utf-8") as f:
            json.dump(BENCH, f)
        log("banc d'essai :", ", ".join("%s %.0f ms flux + %.0f ms/Mpx" % (q, v["flow"] * 1000, v["interp_mp"] * 1000)
                                        for q, v in res.items()))
    except Exception as e:
        log("banc d'essai impossible :", e)
    return BENCH


def estimate(info, opt, diag=None):
    """Durée estimée du traitement (s) ou None."""
    if not BENCH.get("q") or not info:
        return None
    q = BENCH["q"].get(opt.get("qualite", "equilibree")) or list(BENCH["q"].values())[0]
    start = parse_time(opt.get("start")) or 0.0
    end = parse_time(opt.get("end"))
    dur = ((end if end else info["duration"]) or 0) - start
    if dur <= 0:
        return None
    W, H = plan_dims(info, opt.get("definition"))
    src = (diag or {}).get("fps") or info["fps_f"]
    tgt = float(auto_target(src, opt.get("fps", "auto")))
    n_src = dur * src
    n_int = max(0.0, dur * tgt - n_src * 0.98) if tgt > src else dur * tgt * 0.3
    cpu = n_src * q["flow"] + n_int * q["interp_mp"] * W * H / 1e6
    g, c, _ = compute_plan(opt.get("calcul", "auto"), W, H)
    units = c * (0.75 if c > 3 else 0.85)
    if g and GPU.get("t_gpu"):
        units += (GPU["t_cpu"] / GPU["t_gpu"]) * min(g, 1.3) * 0.9
    return cpu / max(units, 0.5) + 1.5


# ───────────────────────────── installation ─────────────────────────────
INSTALL = dict(state="", msg="", pct=0.0, what="")


def install_engine():
    """Installe numpy + OpenCV dans un dossier privé (pip --target). Aucun droit administrateur."""
    INSTALL.update(state="en cours", what="moteur", msg="Téléchargement du moteur optique (≈ 60 Mo, une seule fois)…", pct=0.05)
    os.makedirs(ENGINE_DIR, exist_ok=True)
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-warn-script-location",
           "--upgrade", "--target", ENGINE_DIR, "numpy", "opencv-python-headless"]
    log("installation du moteur :", " ".join(cmd))
    try:
        p = popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
        tail = collections.deque(maxlen=12)
        for line in iter(p.stdout.readline, b""):
            s = line.decode("utf-8", "replace").strip()
            if not s:
                continue
            tail.append(s)
            if s.startswith(("Collecting", "Downloading")):
                INSTALL.update(msg="Moteur optique : " + s[:90], pct=min(0.8, INSTALL["pct"] + 0.12))
            elif s.startswith("Installing"):
                INSTALL.update(msg="Moteur optique : installation…", pct=0.9)
        rc = p.wait()
        if rc != 0:
            if any("No module named pip" in t for t in tail):
                raise RuntimeError("pip est absent de ce Python (" + sys.executable + ")")
            raise RuntimeError(" | ".join(list(tail)[-3:]))
        if not load_engine():
            raise RuntimeError(ENGINE_ERR)
        INSTALL.update(state="ok", msg="Moteur optique installé (OpenCV %s)" % cv2.__version__, pct=1.0)
        log("moteur installé :", cv2.__version__, "numpy", np.__version__)
        threading.Thread(target=bench, daemon=True).start()
        return True
    except Exception as e:
        hint = (" — sous Linux : sudo apt install python3-pip (ou python3-opencv python3-numpy)"
                if not (IS_MAC or IS_WIN) else "")
        INSTALL.update(state="erreur", msg="Installation du moteur impossible : %s%s" % (e, hint), pct=0)
        log("installation du moteur en échec :", e)
        return False


FFMPEG_URLS = {
    "mac-arm64": ["https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/release/ffmpeg.zip",
                  "https://ffmpeg.martin-riedl.de/redirect/latest/macos/arm64/release/ffprobe.zip"],
    "mac-x86_64": ["https://ffmpeg.martin-riedl.de/redirect/latest/macos/amd64/release/ffmpeg.zip",
                   "https://ffmpeg.martin-riedl.de/redirect/latest/macos/amd64/release/ffprobe.zip"],
    "win": ["https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"],
}


def install_ffmpeg():
    INSTALL.update(state="en cours", what="ffmpeg", msg="Téléchargement de FFmpeg…", pct=0.02)
    try:
        if IS_MAC:
            key = "mac-arm64" if platform.machine().lower() in ("arm64", "aarch64") else "mac-x86_64"
        elif IS_WIN:
            key = "win"
        else:
            raise RuntimeError("installez FFmpeg avec votre gestionnaire de paquets (ex. sudo apt install ffmpeg)")
        bindir = os.path.join(DATA_DIR, "bin")
        os.makedirs(bindir, exist_ok=True)
        urls = FFMPEG_URLS[key]
        for i, url in enumerate(urls):
            tmpz = os.path.join(DATA_DIR, "dl_%d.zip" % i)
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Fluidificator/" + VERSION})
                with urllib.request.urlopen(req, timeout=60) as r, open(tmpz, "wb") as f:
                    total = int(r.headers.get("Content-Length") or 0)
                    got = 0
                    while True:
                        b = r.read(1 << 18)
                        if not b:
                            break
                        f.write(b)
                        got += len(b)
                        if total:
                            INSTALL.update(pct=(i + got / float(total)) / len(urls) * 0.9,
                                           msg="Téléchargement de FFmpeg… %d / %d Mo" % (got >> 20, total >> 20))
            except Exception as e:      # certificats SSL absents (Python de python.org) → curl du système
                curl = shutil.which("curl") or ("/usr/bin/curl" if os.path.exists("/usr/bin/curl") else None)
                if not curl:
                    raise
                log("téléchargement via urllib impossible (%s), essai avec curl" % e)
                INSTALL.update(msg="Téléchargement de FFmpeg (%d/%d)…" % (i + 1, len(urls)))
                r = run([curl, "-fsSL", "--retry", "2", "-o", tmpz, url], timeout=900)
                if r.returncode != 0:
                    raise RuntimeError("téléchargement impossible : " + r.stderr.decode("utf-8", "replace")[-200:])
            with zipfile.ZipFile(tmpz) as z:
                for m in z.namelist():
                    base = os.path.basename(m)
                    if base in ("ffmpeg", "ffprobe", "ffmpeg.exe", "ffprobe.exe"):
                        with z.open(m) as zi, open(os.path.join(bindir, base), "wb") as fo:
                            shutil.copyfileobj(zi, fo)
                        os.chmod(os.path.join(bindir, base), 0o755)
            safe_unlink(tmpz)
        if IS_MAC:
            for b in ("ffmpeg", "ffprobe"):
                run(["xattr", "-d", "com.apple.quarantine", os.path.join(bindir, b)], timeout=10)
        FF.refresh()
        if not FF.ok:
            raise RuntimeError("FFmpeg téléchargé mais inutilisable")
        threading.Thread(target=FF.validate, daemon=True).start()
        INSTALL.update(state="ok", msg="FFmpeg installé (%s)" % FF.version, pct=1.0)
        log("FFmpeg installé :", FF.ffmpeg, FF.version)
        return True
    except Exception as e:
        INSTALL.update(state="erreur", msg="Installation de FFmpeg impossible : %s" % e, pct=0)
        log("installation FFmpeg en échec :", e)
        return False


# ───────────────────────────── file d'attente (interface) ─────────────────────────────
def suggest_720(info, opt):
    """4.2.3 : proposer « traiter en 720p » ? Oui sur un PC à 2 cœurs (Acer…) quand la sortie prévue dépasse 720p.
    Le calcul y limite tout (90 %) ; en 720p il y a 2,25× moins de pixels : 1,5× plus vite mesuré (41 → 60 i/s, 2 cœurs)."""
    if not info or not cpu_faible():
        return False
    W, H = plan_dims(info, opt.get("definition"))
    return min(W, H) > 720


DEFAULTS = dict(fps="auto", qualite="equilibree", definition="source", codec="h264", image="standard",
                antifigees="oui", sortie="", calcul="auto", notifier=True, paralleles="auto", encodage="auto",
                pistes="toutes", recalage="oui", coeurs="auto", recents=[])
SETTINGS_PATH = os.path.join(DATA_DIR, "reglages.json")


def load_settings():
    s = dict(DEFAULTS)
    src = SETTINGS_PATH
    if not os.path.exists(src):            # 4.2 : réglages de l'ancien dossier commun repris une seule fois
        old = os.path.join(OLD_DATA_DIR, "reglages.json")
        if os.path.exists(old):
            src = old
    try:
        with open(src, encoding="utf-8") as f:
            s.update({k: v for k, v in json.load(f).items() if k in DEFAULTS})
    except (OSError, ValueError):
        pass
    if src != SETTINGS_PATH and cpu_faible() and s.get("qualite") in ("max", "propre"):
        # 4.2.1 : réglages repris de l'ancien dossier commun sur un PC à 2 cœurs → Maximale / Ultra-propre ramenée UNE
        # fois à Équilibrée (6 à 20× plus lente ici). Un nouveau choix de l'utilisateur est enregistré et respecté.
        log("réglages repris : qualité %s ramenée à Équilibrée sur ce PC à %d cœurs" % (s["qualite"], os.cpu_count() or 1))
        s["qualite"] = "equilibree"
        save_settings(s)
    return s


def save_settings(s):
    try:
        with open(SETTINGS_PATH, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


# ───────────── 4.3 : reprise après un arrêt, diagnostics mémorisés, espace disque, dépôt sans copie ─────────────
RESUME_PATH = os.path.join(DATA_DIR, "reprise.json")
DIAG_PATH = os.path.join(DATA_DIR, "diagnostics.json")
DIAG_TAG = "4.3"                    # à changer si le diagnostic change de sens
_diag_lock = threading.Lock()
_DIAG = {}


def diag_key(path):
    try:
        st = os.stat(path)
        return "%s|%d|%d" % (os.path.abspath(path), st.st_size, int(st.st_mtime))
    except OSError:
        return None


def diag_get(path):
    """Diagnostic déjà fait pour ce fichier (même chemin, même taille, même date) : inutile de le refaire — une
    liste d'épisodes déjà analysés est prête tout de suite après une reprise ou un nouveau lancement."""
    key = diag_key(path)
    if not key:
        return None
    with _diag_lock:
        if not _DIAG:
            d = _read_json(DIAG_PATH) or {}
            _DIAG.update(d.get("d") or {} if d.get("tag") == DIAG_TAG else {})
            _DIAG.setdefault("", None)                  # marque « chargé »
        e = _DIAG.get(key)
    return dict(e["diag"]) if e and isinstance(e.get("diag"), dict) else None


def diag_put(path, diag):
    key = diag_key(path)
    if not key or not diag or diag.get("motion") is None:      # diagnostic partiel (moteur absent) : non mémorisé
        return
    with _diag_lock:
        _DIAG[key] = dict(diag=diag, t=time.time())
        keep = {k: v for k, v in _DIAG.items() if k and v}
        if len(keep) > 400:
            for k in sorted(keep, key=lambda k: keep[k].get("t", 0))[:len(keep) - 400]:
                keep.pop(k)
                _DIAG.pop(k, None)
        _write_json(DIAG_PATH, dict(tag=DIAG_TAG, d=keep))


_DU = {}


def disk_free(d):
    """(octets libres, identifiant du disque) du dossier d — mémorisé 5 s (un disque réseau répond lentement)."""
    now = time.time()
    c = _DU.get(d)
    if c and now - c[0] < 5:
        return c[1]
    try:
        v = (shutil.disk_usage(d).free, os.stat(d).st_dev)
    except OSError:
        v = (None, None)
    _DU[d] = (now, v)
    if len(_DU) > 200:
        _DU.clear()
    return v


def est_size(info, opt):
    """Taille probable du fichier produit (octets), ou None tant que les encodeurs ne sont pas vérifiés."""
    try:
        if not info or not FF.validated.is_set():
            return None
        W, H = plan_dims(info, opt.get("definition"))
        bits = 10 if (info["bits"] > 8 and opt.get("codec") != "h264_8") else 8
        enc = FF.pick_encoder("hevc" if opt.get("codec") == "hevc" else "h264", bits, opt.get("calcul") == "cpu")
        if not enc:
            return None
        start = parse_time(opt.get("start")) or 0.0
        end = parse_time(opt.get("end"))
        dur = ((end if end else info["duration"]) or 0) - start
        if dur <= 0:
            return None
        fps = float(opt.get("fps_out") or auto_target(info["fps_f"], opt.get("fps", "auto")))
        return int(_est_out_bytes(enc, W, H, fps, opt.get("image", "standard"), bits, dur)) or None
    except Exception:
        return None


def locate_files(wanted, dirs, budget=2.0):
    """4.3 — glisser-déposer sans copie. Le navigateur ne donne d'un fichier déposé que son nom, sa taille et sa date,
    jamais son emplacement : jusqu'à la 4.2.3 la vidéo entière était donc recopiée dans le dossier de l'appli
    (plusieurs Go par épisode) et le résultat partait dans Films › Fluidificator. On la retrouve maintenant sur le
    disque (même nom, même taille, même date à 2 s près) dans les dossiers déjà connus de l'appli : dossier de
    l'explorateur, dossiers des vidéos de la liste, dossiers récents, dossier de sortie, dossier Vidéos.
    wanted : [{name, size, mtime}] ; dirs : [(dossier, profondeur)]. Renvoie {indice : chemin}."""
    import unicodedata

    def nfc(x):          # « é » en un ou deux caractères selon le système (Mac) : même nom
        return unicodedata.normalize("NFC", str(x or ""))
    res = {}
    names = {nfc(w.get("name")) for w in wanted}
    end = time.time() + budget
    seen = set()

    def scan(d, depth):
        if len(res) == len(wanted) or time.time() > end:
            return
        d = os.path.abspath(d)
        if d in seen:
            return
        seen.add(d)
        subs = []
        try:
            with os.scandir(d) as itr:
                for e in itr:
                    try:
                        if nfc(e.name) in names:
                            if not e.is_file():
                                continue
                            st = e.stat()
                            for i, w in enumerate(wanted):
                                if (i not in res and nfc(w.get("name")) == nfc(e.name) and int(w.get("size") or -1) == st.st_size
                                        and abs(st.st_mtime - float(w.get("mtime") or 0)) < 2.5):
                                    res[i] = e.path
                        elif depth > 0 and not e.name.startswith(".") and e.is_dir(follow_symlinks=False):
                            subs.append(e.path)
                    except (OSError, ValueError, TypeError):
                        pass
        except OSError:
            return
        for sd in subs:
            scan(sd, depth - 1)

    for d, depth in dirs:
        if d and os.path.isdir(d):
            scan(d, depth)
    return res


FIN_DELAI = float(os.environ.get("FLUID_FIN_DELAI") or 60)     # s laissées pour annuler la veille / l'extinction
FIN_LABEL = {"veille": "mise en veille", "eteindre": "extinction"}


def system_action(what):
    """4.3 — « À la fin de la file » : met l'ordinateur en veille ou l'éteint. Renvoie True si la commande est partie."""
    test = os.environ.get("FLUID_TEST_FIN")
    if test:                                   # essais : l'action est écrite dans un fichier
        with open(test, "a", encoding="utf-8") as fo:
            fo.write(what + "\n")
        return True
    try:
        if what == "veille":
            cmd = (["/usr/bin/pmset", "sleepnow"] if IS_MAC else
                   ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"] if IS_WIN else ["systemctl", "suspend"])
        elif what == "eteindre":
            cmd = (["/usr/bin/osascript", "-e", 'tell application "System Events" to shut down'] if IS_MAC else
                   ["shutdown", "/s", "/t", "20", "/c", "Fluidificator : file terminee"] if IS_WIN else
                   ["systemctl", "poweroff"])
        else:
            return False
        r = run(cmd, timeout=90)
        if r.returncode != 0:
            log("⚠ %s refusée par le système : %s" % (FIN_LABEL.get(what, what),
                                                    (r.stderr or b"").decode("utf-8", "replace").strip()[-200:]))
            if what == "eteindre" and IS_MAC:          # extinction non autorisée (Automatisation) : veille à la place
                return system_action("veille")
            return False
        return True
    except Exception as e:
        log("⚠ %s impossible : %s" % (FIN_LABEL.get(what, what), e))
        return False


class Item:
    def __init__(self, path, uploaded=False):
        self.id = uuid.uuid4().hex[:10]
        self.path = os.path.abspath(path)
        self.name = os.path.basename(path)
        self.uploaded = uploaded
        self.info = None
        self.diag = None
        self.state = "analyse"     # analyse, prêt, attente, traitement, fini, erreur, annulé
        self.error = ""
        self.mode = "auto"         # auto, forcer, ignorer
        self.defn = ""             # 4.2.3 : définition propre à cette vidéo ("" = réglage général, "720", "source")
        self.start = ""
        self.end = ""
        self.out = None
        self.prog = None
        self.result = None

    def wants(self):
        if self.mode == "ignorer" or not self.info:
            return False
        if self.mode == "forcer":
            return True
        return bool(self.diag and self.diag.get("need"))

    def opt(self, settings):
        o = dict(settings)
        o["start"], o["end"] = self.start, self.end
        if self.defn:
            o["definition"] = self.defn
        if self.diag:
            o["src_fps"] = self.diag.get("fps")
            o["cadence"] = self.diag.get("cadence_ratio")
            o["fps_out"] = auto_target(self.diag.get("fps") or self.info["fps_f"], settings.get("fps", "auto"),
                                       self.diag.get("ntsc"))
        return o

    def as_dict(self, settings):
        d = dict(id=self.id, path=self.path, name=self.name, state=self.state, error=self.error, mode=self.mode,
                 start=self.start, end=self.end, out=self.out, uploaded=self.uploaded, result=self.result,
                 defn=self.defn)
        if self.info:
            i = self.info
            W, H = plan_dims(i, self.defn or settings.get("definition"))
            d["info"] = dict(w=i["dw"], h=i["dh"], fps=i["fps_f"], duration=i["duration"], codec=i["codec"],
                             size=i["size"], bits=i["bits"], hdr=i["hdr"], interlaced=i["interlaced"],
                             audio=bool(i["audio"]), out_w=W, out_h=H)
        if self.diag:
            d["diag"] = {k: v for k, v in self.diag.items()}
            o = self.opt(settings)
            d["target"] = float(o.get("fps_out") or auto_target(self.diag["fps"], settings.get("fps")))
            d["estimate"] = estimate(self.info, o, self.diag) if load_engine() else None
            # 4.2.3 : sur un PC à 2 cœurs, le passage en 720p d'une vidéo plus grande est PROPOSÉ (jamais imposé)
            if d["estimate"] and suggest_720(self.info, o):
                d["est720"] = estimate(self.info, dict(o, definition="720"), self.diag)
            d["est_size"] = est_size(self.info, o)           # 4.3 : place que prendra le résultat
        if self.prog:
            d["prog"] = self.prog.as_dict()
        return d


class Queue:
    def __init__(self):
        self.items = []
        self.lock = threading.RLock()
        self.settings = load_settings()
        self.running = False
        self.current = None
        self.preview = dict(state="", msg="", pct=0, avant=None, apres=None, id=None, at=0, fps_in=0, fps_out=0)
        self.prev_prog = None
        self.media = set()
        self.analyzer = queue.Queue()
        # 4.3 — reprise : la file en route est notée sur disque ; si l'appli s'arrête en plein traitement (coupure,
        # fermeture, plantage), le lancement suivant propose de reprendre là où elle en était
        self.closing = False
        self.stopped = False
        self.resume = self._load_resume()
        self.fin = "rien"               # à la fin de la file : rien, veille, eteindre (valable une fois, jamais enregistré)
        self.fin_at = None
        self.fin_what = ""
        self.fin_cancel = threading.Event()
        # 4.1 : sur 8 cœurs et plus, deux diagnostics à la fois (une liste de vidéos est prête deux fois plus vite)
        for _ in range(2 if (os.cpu_count() or 2) >= 8 else 1):
            threading.Thread(target=self._analyze_loop, daemon=True).start()

    def add(self, paths, uploaded=False):
        added = []
        with self.lock:
            have = {it.path for it in self.items}
            for p in paths:
                p = os.path.abspath(p)
                if p in have or not os.path.isfile(p):
                    continue
                it = Item(p, uploaded)
                self.items.append(it)
                self.media.add(p)
                have.add(p)
                added.append(it)
                self.analyzer.put(it)
        if added and not uploaded:
            self._remember_dirs([os.path.dirname(it.path) for it in added])
        return added

    def _remember_dirs(self, dirs):
        """4.3 — dossiers d'où viennent les vidéos (12 derniers) : c'est là qu'un fichier déposé est recherché."""
        try:
            old = [d for d in (self.settings.get("recents") or []) if isinstance(d, str)]
            new = []
            for d in list(dict.fromkeys(dirs)) + old:
                if d and d not in new:
                    new.append(d)
            new = new[:12]
            if new != old:
                self.settings["recents"] = new
                save_settings(self.settings)
        except Exception:
            pass

    def search_dirs(self, cur=None):
        """Dossiers (et profondeur) où chercher un fichier déposé."""
        out = []
        if cur:
            out.append((cur, 1))
        with self.lock:
            out += [(os.path.dirname(it.path), 0) for it in self.items if not it.uploaded]
        out += [(d, 1) for d in (self.settings.get("recents") or []) if isinstance(d, str)]
        if self.settings.get("sortie"):
            out.append((self.settings["sortie"], 0))
        home = os.path.expanduser("~")
        for n in (("Movies",) if IS_MAC else ("Videos", "Vidéos")):
            out.append((os.path.join(home, n), 2))
        return out

    # ── 4.3 : reprise après un arrêt ──
    def _load_resume(self):
        d = _read_json(RESUME_PATH)
        if not isinstance(d, dict):
            return None
        items = [x for x in (d.get("items") or []) if isinstance(x, dict) and x.get("path") and os.path.isfile(x["path"])]
        if not items:
            safe_unlink(RESUME_PATH)
            return None
        d["items"] = items
        return d

    def journal(self):
        """Note sur disque ce qui reste à faire (vidéo en cours + vidéos en attente). Fichier supprimé dès que la
        file est vide : il n'existe donc au démarrage que si la session précédente s'est arrêtée en plein travail."""
        if self.closing:
            return
        with self.lock:
            pend = [dict(path=it.path, uploaded=it.uploaded, mode=it.mode, defn=it.defn, start=it.start, end=it.end,
                         state=it.state) for it in self.items if it.state in ("attente", "traitement")]
        if pend:
            _write_json(RESUME_PATH, dict(version=VERSION, time=time.time(), items=pend))
        elif os.path.exists(RESUME_PATH):
            safe_unlink(RESUME_PATH)

    def resume_info(self):
        d = self.resume
        if not d:
            return None
        its = d["items"]
        cur = next((os.path.basename(x["path"]) for x in its if x.get("state") == "traitement"), "")
        return dict(n=len(its), current=cur, names=[os.path.basename(x["path"]) for x in its][:4], time=d.get("time"))

    def resume_go(self, go=True):
        """« Reprendre » : remet les vidéos dans la liste avec leurs choix (extrait, 720p, forcé…) et relance la file
        dès que les diagnostics sont là (mémorisés : c'est immédiat). « Ignorer » : oublie la file interrompue."""
        d, self.resume = self.resume, None
        safe_unlink(RESUME_PATH)
        if not d or not go:
            return 0
        got = []
        for x in d["items"]:
            new = self.add([x["path"]], bool(x.get("uploaded")))
            it = new[0] if new else next((i for i in self.items if i.path == os.path.abspath(x["path"])), None)
            if it is None or it.state in ("attente", "traitement"):
                continue
            it.mode = x.get("mode") if x.get("mode") in ("auto", "forcer") else "auto"
            it.defn = x.get("defn") if x.get("defn") in ("", "720", "source") else ""
            it.start, it.end = str(x.get("start") or ""), str(x.get("end") or "")
            got.append(it)

        def later():
            end = time.time() + 900
            while time.time() < end and any(it.state == "analyse" for it in got):
                time.sleep(0.3)
            for it in got:                      # elles étaient dans la file : elles y retournent, quoi que dise le diagnostic
                if it.info and it.state == "prêt" and not it.wants():
                    it.mode = "forcer"
            n = self.start(only=got)
            log("reprise de la file interrompue : %d vidéo%s relancée%s" % (n, "s" if n > 1 else "", "s" if n > 1 else ""))
        threading.Thread(target=later, daemon=True).start()
        return len(got)

    def _analyze_loop(self):
        while True:
            it = self.analyzer.get()
            try:
                while not FF.ok:                 # FFmpeg en cours d'installation
                    time.sleep(1)
                FF.validated.wait(60)
                t = time.time()
                it.info = probe(it.path)
                memo = diag_get(it.path) if load_engine() else None      # 4.3 : diagnostic déjà fait pour ce fichier
                it.diag = memo or analyze(it.info)
                if not memo:
                    diag_put(it.path, it.diag)
                if it.state == "analyse":
                    it.state = "prêt"
                log("analyse %s (%s) : %s" % (it.name, "mémorisée" if memo else "%.1f s" % (time.time() - t),
                                              it.diag["verdict"]))
            except Exception as e:
                it.state = "erreur"
                it.error = "Analyse impossible : %s" % e
                log("analyse %s en échec : %s" % (it.name, e))

    def get(self, iid):
        with self.lock:
            for it in self.items:
                if it.id == iid:
                    return it
        return None

    def out_path(self, it):
        o = self.settings
        fps = float(it.opt(o).get("fps_out") or auto_target(it.diag["fps"] if it.diag else it.info["fps_f"],
                                                           o.get("fps")))
        stem = os.path.splitext(it.name)[0]
        d = o.get("sortie") or ""
        if not d:
            d = default_out_dir() if it.uploaded else os.path.dirname(it.path)
        try:
            os.makedirs(d, exist_ok=True)
            probe_w = os.path.join(d, ".fluid_test_%s" % uuid.uuid4().hex[:6])
            open(probe_w, "w").close()
            os.remove(probe_w)
        except OSError:
            d = default_out_dir()
            os.makedirs(d, exist_ok=True)
        return unique_path(os.path.join(d, "%s_fluide%d.mp4" % (stem, round(fps))))

    def start(self, only=None):
        with self.lock:
            todo = [it for it in self.items if it.state in ("prêt", "erreur", "annulé") and it.wants()
                    and (only is None or it in only)]
            for it in todo:
                it.state = "attente"
                it.error = ""
                it.prog = None
            self.stopped = False
            self.fin_cancel.set()                 # une veille / extinction en compte à rebours est abandonnée
            if self.running or not todo:
                self.journal()
                return len(todo)
            self.running = True
        self.journal()
        threading.Thread(target=self._run_loop, daemon=True).start()
        return len(todo)

    def pause(self, on=True):
        """4.3 — met en pause (ou reprend) le traitement en cours. Renvoie True si un traitement est concerné."""
        it = self.current
        if not it or not it.prog or not it.prog.can_pause:
            return False
        if on:
            it.prog.pause.set()
        else:
            it.prog.pause.clear()
        return True

    def _fin(self):
        """4.3 — file terminée : veille ou extinction demandée, après un compte à rebours annulable."""
        what, self.fin = self.fin, "rien"
        if what not in FIN_LABEL:
            return
        self.fin_cancel.clear()
        self.fin_what, self.fin_at = what, time.time() + FIN_DELAI
        log("file terminée : %s dans %d s (annulable dans la fenêtre)" % (FIN_LABEL[what], FIN_DELAI))
        notify("Fluidificator : file terminée", "%s de l'ordinateur dans %d s" % (FIN_LABEL[what].capitalize(), FIN_DELAI))
        try:
            while time.time() < self.fin_at:
                if self.fin_cancel.wait(0.25) or self.closing:
                    log("%s annulée" % FIN_LABEL[what])
                    return
            log("%s de l'ordinateur" % FIN_LABEL[what])
            system_action(what)
        finally:
            self.fin_at, self.fin_what = None, ""

    def _run_loop(self):
        done = 0
        try:
            while True:
                with self.lock:
                    nxt = next((it for it in self.items if it.state == "attente"), None)
                    if nxt is None:
                        break
                    nxt.state = "traitement"
                    nxt.prog = Progress()
                    self.current = nxt
                it = nxt
                done += 1
                self.journal()
                t_start = time.time()
                try:
                    if not os.path.isfile(it.path):            # 4.3 : disque débranché, fichier déplacé depuis l'ajout
                        raise RuntimeError("vidéo source introuvable (déplacée, supprimée ou disque débranché) : %s" % it.path)
                    dst = self.out_path(it)
                    it.out = dst
                    with AWAKE:                          # 3.3 : pas de mise en veille pendant le calcul
                        dst = process(it.info, dst, it.opt(self.settings), it.prog) or dst
                    it.out = dst                         # 4.1 : nom de repli si la destination était occupée
                    it.state = "fini"
                    it.result = dict(it.prog.stats, size=os.path.getsize(dst))
                    self.media.add(dst)
                    notify_long(self.settings, "✔ Fluidification terminée",
                                "%s — %s" % (os.path.basename(dst), fmt_dur(time.time() - t_start)), time.time() - t_start)
                except Cancelled:
                    it.state = "annulé"
                    it.out = None
                    log("annulé :", it.name)
                except Exception as e:
                    it.state = "erreur"
                    it.error = str(e)[:400]
                    it.out = None
                    log("✖ %s : %s" % (it.name, e))
                    notify_long(self.settings, "✖ Fluidification en échec", "%s : %s" % (it.name, str(e)[:140]), time.time() - t_start)
                    log(traceback.format_exc()[-1500:])
                finally:
                    self.current = None
                    self.journal()
        finally:
            self.running = False
            self.journal()
            if done and not self.stopped and not self.closing and self.fin in FIN_LABEL:
                threading.Thread(target=self._fin, daemon=True).start()

    def cancel(self, iid=None):
        with self.lock:
            if not iid:
                self.stopped = True           # « Arrêter » : pas de veille ni d'extinction à la suite
            for it in self.items:
                if iid and it.id != iid:
                    continue
                if it.state == "attente":
                    it.state = "prêt"
                elif it.state == "traitement" and it.prog:
                    it.prog.cancel.set()
        self.journal()

    def remove(self, iid):
        with self.lock:
            it = self.get(iid)
            if not it:
                return
            if it.state == "traitement":
                it.prog.cancel.set()
            self.items.remove(it)
        self.journal()

    def move(self, iid, d):
        with self.lock:
            it = self.get(iid)
            if not it:
                return
            i = self.items.index(it)
            j = max(0, min(len(self.items) - 1, i + d))
            self.items.insert(j, self.items.pop(i))

    def clear_done(self):
        with self.lock:
            self.items = [it for it in self.items if it.state not in ("fini",)]

    def make_preview(self, iid, at=None, length=6.0):
        it = self.get(iid)
        if not it or not it.info:
            raise RuntimeError("vidéo inconnue")
        if self.prev_prog is not None and self.preview.get("state") == "en cours":
            self.prev_prog.cancel.set()
            time.sleep(0.3)
        d = it.info["duration"] or 0
        if at is None:
            at = parse_time(it.start) or (max(0.0, d * 0.33 - length / 2) if d > length * 2 else 0.0)
        at = max(0.0, min(at, max(0.0, d - length)))
        pdir = os.path.join(DATA_DIR, "apercus")
        os.makedirs(pdir, exist_ok=True)
        for f in glob.glob(os.path.join(pdir, "*.mp4")):
            if time.time() - os.path.getmtime(f) > 600:
                safe_unlink(f)
        tag = uuid.uuid4().hex[:8]
        avant = os.path.join(pdir, "avant_%s.mp4" % tag)
        apres = os.path.join(pdir, "apres_%s.mp4" % tag)
        prog = Progress()
        self.prev_prog = prog
        self.preview = dict(state="en cours", msg="Préparation de l'aperçu…", pct=0, avant=None, apres=None, id=iid,
                            at=at, length=length, name=it.name, fps_in=it.diag["fps"] if it.diag else it.info["fps_f"],
                            fps_out=0)

        def work():
            try:
                o = it.opt(self.settings)
                o.update(start=at, end=at + length)
                if o.get("definition") in ("source", "", None) and min(it.info["dw"], it.info["dh"]) > 1080:
                    o["definition"] = "1080"
                W, H = plan_dims(it.info, o.get("definition"))
                calc = o.get("calcul", "auto")
                enc = FF.pick_encoder("h264", 8, calc == "cpu")
                vf = (("bwdif=mode=send_field:deint=all," if it.info["interlaced"] and "bwdif" in FF.filters else "") +
                      "scale=%d:%d:flags=bicubic,setsar=1,format=yuv420p" % (W, H))
                fin = it.info["fps_f"] * (2 if it.info["interlaced"] else 1)
                cmd = ([FF.ffmpeg, "-hide_banner", "-nostdin", "-v", "error"] + hwdec_args(it.info, calc) +
                       ["-ss", "%.3f" % at, "-t", "%.3f" % length, "-i", it.path, "-map", "0:%d" % it.info["vindex"],
                        "-an", "-vf", vf] + FF.vsync("passthrough") + enc_args(enc, W, H, fin, "apercu", 8) +
                       ["-movflags", "+faststart", "-y", avant])
                self.preview["msg"] = "Extrait original…"
                r = run(cmd, timeout=300)
                if r.returncode != 0:
                    raise RuntimeError(r.stderr.decode("utf-8", "replace")[-300:])
                self.media.add(avant)
                self.preview["avant"] = avant
                self.preview["msg"] = "Fluidification de l'extrait…"
                o["image"] = "apercu"
                res = {}

                def runp():
                    try:
                        res["ok"] = process(it.info, apres, o, prog, preview=True)
                    except BaseException as e:  # noqa
                        res["err"] = e
                th = threading.Thread(target=runp, daemon=True)
                th.start()
                while th.is_alive():
                    self.preview["pct"] = prog.pct
                    th.join(0.25)
                if "err" in res:
                    raise res["err"]
                fini = res.get("ok") or apres
                self.media.add(fini)
                self.preview.update(state="prêt", msg="", pct=1, apres=fini,
                                    fps_out=float(o.get("fps_out") or auto_target(fin, o.get("fps"))))
            except Cancelled:
                self.preview.update(state="annulé", msg="")
            except Exception as e:
                self.preview.update(state="erreur", msg="Aperçu impossible : %s" % str(e)[:300])
                log("aperçu en échec :", e)

        threading.Thread(target=work, daemon=True).start()


Q = None
LAST_PING = [0.0]
PAGE = r"""<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Fluidificator</title>
<style>
:root{--bg:#0f1117;--pan:#171a23;--pan2:#1e2230;--line:#2a2f40;--tx:#e7e9f0;--mut:#8b91a7;--acc:#6c8cff;--acc2:#9b6cff;--ok:#3ecf8e;--warn:#f5b041;--err:#ff6b6b;
--r:12px;--grad:linear-gradient(135deg,var(--acc),var(--acc2))}
*{box-sizing:border-box}
html,body{margin:0;height:100%;background:var(--bg);color:var(--tx);font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",Inter,Roboto,Helvetica,Arial,sans-serif}
button,select,input{font:inherit;color:inherit}
button{cursor:pointer;border:1px solid var(--line);background:var(--pan2);border-radius:9px;padding:7px 12px;transition:.15s}
button:hover{border-color:var(--acc);background:#252a3b}
button:disabled{opacity:.45;cursor:default}
button.pri{background:var(--grad);border:0;font-weight:650;color:#fff;padding:11px 22px;font-size:15px;box-shadow:0 6px 22px #6c8cff40}
button.pri:hover{filter:brightness(1.08)}
button.ghost{background:transparent}
button.sm{padding:4px 9px;font-size:12.5px;border-radius:7px}
button.icon{padding:4px 8px;font-size:13px;line-height:1}
select,input[type=text]{background:var(--pan2);border:1px solid var(--line);border-radius:8px;padding:6px 8px}
select:focus,input:focus{outline:2px solid #6c8cff60;border-color:var(--acc)}
a{color:var(--acc)}
.app{display:grid;grid-template-rows:auto auto 1fr auto;height:100vh}
header{display:flex;align-items:center;gap:14px;padding:12px 18px;border-bottom:1px solid var(--line);background:linear-gradient(180deg,#151824,#11131b)}
.logo{width:42px;height:42px;border-radius:12px;background:var(--grad);display:grid;place-items:center;font-size:22px;box-shadow:0 4px 18px #9b6cff40;flex:none}
.ttl h1{margin:0;font-size:18px;letter-spacing:.2px}
.ttl h1 small{font-weight:500;color:var(--mut);font-size:12px;margin-left:6px}
.ttl p{margin:1px 0 0;color:var(--mut);font-size:12.5px}
.chips{display:flex;gap:7px;flex-wrap:wrap;justify-content:flex-end;margin-left:auto;align-items:center;min-width:0}
.chip{font-size:12px;padding:4px 10px;border-radius:99px;background:var(--pan2);border:1px solid var(--line);color:var(--mut);white-space:nowrap;max-width:420px;overflow:hidden;text-overflow:ellipsis}
header>button{white-space:nowrap;flex:none}
.chip.ok{color:var(--ok);border-color:#3ecf8e55}.chip.warn{color:var(--warn);border-color:#f5b04155}.chip.err{color:var(--err);border-color:#ff6b6b55}
.banners{padding:0 18px}
.banner{margin-top:10px;padding:10px 14px;border-radius:10px;display:flex;gap:12px;align-items:center;flex-wrap:wrap;font-size:13.5px}
.banner.err{background:#ff6b6b18;border:1px solid #ff6b6b55}
.banner.warn{background:#f5b04114;border:1px solid #f5b04155}
.banner.info{background:#6c8cff14;border:1px solid #6c8cff55}
.banner code{background:#0008;padding:2px 6px;border-radius:5px}
.banner .bar{flex:1 1 200px;min-width:160px}
main{display:grid;grid-template-columns:330px 1fr;min-height:0}
aside{border-right:1px solid var(--line);background:var(--pan);display:flex;flex-direction:column;min-height:0}
.src-top{padding:14px;display:flex;flex-direction:column;gap:10px;border-bottom:1px solid var(--line)}
.bigpick{width:100%;padding:13px;font-weight:650;font-size:14.5px;background:var(--pan2);border:1px dashed #6c8cff80;border-radius:11px}
.bigpick:hover{background:#6c8cff1a}
.hint{color:var(--mut);font-size:12px;text-align:center}
.places{display:flex;flex-wrap:wrap;gap:5px}
.places button{font-size:12px;padding:3px 8px;border-radius:99px}
.crumb{display:flex;gap:6px;align-items:center;font-size:12px;color:var(--mut);padding:8px 14px 6px}
.crumb .path{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.list{overflow:auto;flex:1;padding:4px 8px 12px}
.row{display:flex;align-items:center;gap:8px;padding:6px 8px;border-radius:8px;cursor:pointer;font-size:13px}
.row:hover{background:var(--pan2)}
.row .n{flex:1;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.row .s{color:var(--mut);font-size:11.5px}
.row.vid .n{color:#cfd5ff}
.row.done{opacity:.55}
.row.added .n::after{content:" ✓";color:var(--ok)}
.addall{margin:6px 8px 0;width:calc(100% - 16px)}
section.work{overflow:auto;padding:16px 20px 24px;min-height:0}
.qhead{display:flex;align-items:center;gap:10px;margin-bottom:12px}
.qhead h2{font-size:15px;margin:0}
.qhead .sp{flex:1}
.empty{display:grid;place-items:center;text-align:center;color:var(--mut);padding:70px 20px;border:1px dashed var(--line);border-radius:16px}
.empty .e{font-size:54px;margin-bottom:8px}
.empty b{color:var(--tx);font-size:16px}
.card{display:grid;grid-template-columns:168px 1fr;gap:14px;background:var(--pan);border:1px solid var(--line);border-radius:var(--r);padding:12px;margin-bottom:12px;position:relative}
.card.run{border-color:#6c8cff80;box-shadow:0 0 0 1px #6c8cff30,0 8px 30px #6c8cff15}
.card.fini{border-color:#3ecf8e60}
.card.err{border-color:#ff6b6b70}
.thumb{width:168px;aspect-ratio:16/9;border-radius:9px;background:#0a0c12 center/cover no-repeat;position:relative;overflow:hidden}
.thumb .badge{position:absolute;left:6px;bottom:6px;background:#000b;font-size:11px;padding:1px 6px;border-radius:5px}
.body{min-width:0;display:flex;flex-direction:column;gap:7px}
.top{display:flex;gap:8px;align-items:flex-start}
.name{font-weight:650;font-size:14.5px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;flex:1}
.tools{display:flex;gap:4px;flex:none}
.tags{display:flex;flex-wrap:wrap;gap:5px}
.tag{font-size:11.5px;padding:2px 8px;border-radius:6px;background:var(--pan2);border:1px solid var(--line);color:#c3c8d8}
.btag{cursor:pointer;font:inherit;font-size:11.5px}.btag:hover{filter:brightness(1.25)}
.tag.o{color:var(--warn);border-color:#f5b04150}
.tag.g{color:var(--ok);border-color:#3ecf8e50}
.tag.b{color:#aebcff;border-color:#6c8cff55}
.diag{font-size:13px;padding:7px 10px;border-radius:8px}
.diag.need{background:#f5b04112;border:1px solid #f5b04140;color:#ffd391}
.diag.fine{background:#3ecf8e10;border:1px solid #3ecf8e40;color:#9ff0c9}
.diag.err{background:#ff6b6b14;border:1px solid #ff6b6b50;color:#ffb3b3}
.diag.ana{color:var(--mut)}
.actions{display:flex;flex-wrap:wrap;gap:6px;align-items:center}
.actions .sp{flex:1}
.cut{display:flex;gap:6px;align-items:center;font-size:12.5px;color:var(--mut)}
.cut input{width:72px;padding:4px 6px}
.prog{display:flex;flex-direction:column;gap:4px}
.bar{height:8px;border-radius:99px;background:#0b0d14;border:1px solid var(--line);overflow:hidden}
.bar i{display:block;height:100%;width:0;background:var(--grad);border-radius:99px;transition:width .35s}
.bar.ind i{width:30%;animation:ind 1.1s infinite ease-in-out}
@keyframes ind{0%{margin-left:-30%}100%{margin-left:100%}}
.pinfo{font-size:12px;color:var(--mut);display:flex;gap:10px;flex-wrap:wrap}
.pinfo b{color:var(--tx)}
.res{font-size:13px;color:#9ff0c9}
.spin{display:inline-block;width:12px;height:12px;border:2px solid #6c8cff55;border-top-color:var(--acc);border-radius:50%;animation:sp .8s linear infinite;vertical-align:-1px;margin-right:6px}
@keyframes sp{to{transform:rotate(360deg)}}
footer{border-top:1px solid var(--line);background:#12141c;padding:10px 18px;display:flex;gap:14px;align-items:flex-end;position:relative}
.gbar{position:absolute;left:0;right:0;top:-2px;height:3px;overflow:hidden;pointer-events:none}
.gbar i{display:block;height:100%;width:0;background:var(--grad);transition:width .6s}
.gbar.paused i{background:var(--warn)}
.opts{display:grid;grid-template-columns:repeat(5,minmax(0,1fr));gap:8px 7px;flex:1;min-width:0}
.card.paused{border-color:#f5b04180}.card.paused .bar i{background:var(--warn)}
.mform{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:14px 20px}
.mform .opt label{font-size:11.5px}
.mform .opt select{padding:7px 8px;font-size:13.5px}
.mform .opt small{color:var(--mut);font-size:12px;line-height:1.4}
.keys{margin-top:16px;padding-top:12px;border-top:1px solid var(--line);color:var(--mut);font-size:12.5px;display:flex;flex-wrap:wrap;gap:6px 18px}
kbd{background:var(--pan2);border:1px solid var(--line);border-bottom-width:2px;border-radius:5px;padding:1px 6px;font:11.5px ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;color:var(--tx)}
.sum b.short{color:var(--err)}
.row.reste{cursor:default;color:var(--warn);background:#f5b04110;border:1px solid #f5b04140;margin:6px 0}
.row.reste:hover{background:#f5b04118}
.row.reste .n{white-space:normal;line-height:1.3}
.adv{align-self:flex-end;white-space:nowrap;flex:none}
.opt{display:flex;flex-direction:column;gap:3px;min-width:0}
.opt label{font-size:11px;color:var(--mut);text-transform:uppercase;letter-spacing:.5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.opt select{padding:5px 4px;font-size:12.5px;width:100%;min-width:0}
select.sm{padding:4px 6px;font-size:12.5px;border-radius:7px}
.go{display:flex;flex-direction:column;align-items:flex-end;gap:4px}
.go .sum{font-size:12px;color:var(--mut)}
.go .row2{display:flex;gap:8px}
.toasts{position:fixed;top:78px;right:16px;display:flex;flex-direction:column;gap:8px;z-index:99}
.toast{background:#22263a;border:1px solid var(--line);border-left:4px solid var(--acc);padding:10px 14px;border-radius:10px;box-shadow:0 8px 30px #0008;max-width:380px;font-size:13px;animation:tin .25s}
.toast.ok{border-left-color:var(--ok)}.toast.err{border-left-color:var(--err)}.toast.warn{border-left-color:var(--warn)}
@keyframes tin{from{transform:translateY(-8px);opacity:0}}
.modal{position:fixed;inset:0;background:#05060acc;backdrop-filter:blur(4px);display:none;align-items:center;justify-content:center;z-index:50;padding:20px}
.modal.on{display:flex}
.mbox{background:var(--pan);border:1px solid var(--line);border-radius:16px;width:min(1280px,100%);max-height:100%;overflow:auto;padding:16px 18px;box-shadow:0 20px 70px #000b}
.mhead{display:flex;align-items:center;gap:10px;margin-bottom:12px}
.mhead h3{margin:0;font-size:16px;flex:1}
.pvgrid{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.pv{background:#000;border-radius:10px;overflow:hidden;position:relative}
.pv video{width:100%;display:block;background:#000;aspect-ratio:16/9}
.pv .lab{position:absolute;top:8px;left:8px;background:#000a;padding:3px 9px;border-radius:7px;font-size:12.5px;font-weight:600}
.pv .lab.a{color:#9ff0c9}
.pvctl{display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin-top:12px}
.pvctl input[type=range]{flex:1;min-width:160px;accent-color:var(--acc)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:9px;overflow:hidden}
.seg button{border:0;border-radius:0;background:var(--pan2);padding:6px 11px}
.seg button.on{background:var(--grad);color:#fff}
.pvwait{padding:60px 20px;text-align:center;color:var(--mut)}
.pvwait .bar{max-width:420px;margin:14px auto 0}
.log{background:#0a0c12;border:1px solid var(--line);border-radius:10px;padding:10px;font:12px/1.5 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;white-space:pre-wrap;max-height:60vh;overflow:auto;color:#c6cbe0}
.dropover{position:fixed;inset:0;border:3px dashed var(--acc);background:#6c8cff14;z-index:60;display:none;align-items:center;justify-content:center;font-size:22px;font-weight:650;pointer-events:none}
.dropover.on{display:flex}
@media (max-width:1180px){footer{flex-wrap:wrap}.go{margin-left:auto}.opts{flex-basis:100%}}
@media (max-width:700px){.opts{grid-template-columns:repeat(3,minmax(0,1fr))}.mform{grid-template-columns:1fr}}
@media (max-width:860px){
  main{grid-template-columns:1fr}
  aside{border-right:0;border-bottom:1px solid var(--line);max-height:42vh}
  .app{height:auto;min-height:100vh}
  section.work{overflow:visible}
  .card{grid-template-columns:1fr}
  .thumb{width:100%}
  .pvgrid{grid-template-columns:1fr}
  header{flex-wrap:wrap}
  .chips{margin-left:0}
}
</style>
</head>
<body>
<div class="app">
  <header>
    <div class="logo">🎞️</div>
    <div class="ttl"><h1>Fluidificator <small id="ver"></small></h1><p>Supprime les saccades · retrouve la cadence d'origine · flux optique sur tous les cœurs</p></div>
    <div class="chips" id="chips"></div>
    <button class="ghost sm" id="btnLog" title="Journal technique (diagnostic)">📜 Journal</button>
    <button class="sm" id="btnQuit" title="Fermer l'application">⏻ Quitter</button>
  </header>
  <div class="banners" id="banners"></div>
  <main>
    <aside>
      <div class="src-top">
        <button class="bigpick" id="btnPick">＋ Choisir des vidéos…</button>
        <div class="hint">ou glissez-déposez des fichiers dans la fenêtre</div>
        <div class="places" id="places"></div>
      </div>
      <div class="crumb"><button class="icon" id="btnUp" title="Dossier parent">⬆</button><span class="path" id="curPath"></span></div>
      <div class="list" id="list"></div>
    </aside>
    <section class="work">
      <div class="qhead"><h2 id="qtitle">File d'attente</h2><span class="sp"></span>
        <button class="sm ghost" id="btnClear" title="Retirer de la liste les vidéos terminées">🧹 Retirer les terminées</button></div>
      <div id="queue"></div>
    </section>
  </main>
  <footer>
    <div class="gbar" id="gbar"><i></i></div>
    <div class="opts">
      <div class="opt"><label for="o_fps">Cadence</label>
        <select id="o_fps" title="Auto : 60 i/s (50 pour les vidéos européennes 25/50 i/s)">
          <option value="auto">Auto (60 / 50) ★</option><option value="source">Comme la source</option>
          <option value="30">30 i/s</option><option value="50">50 i/s</option><option value="60">60 i/s</option><option value="120">120 i/s</option></select></div>
      <div class="opt"><label for="o_q">Mouvement</label>
        <select id="o_q" title="Précision du flux optique : Maximale est plus fine sur les mouvements complexes, Rapide est 2× plus vive">
          <option value="rapide">Rapide</option><option value="equilibree">Équilibrée ★</option><option value="max">Maximale</option><option value="propre">Ultra-propre (lente)</option></select></div>
      <div class="opt"><label for="o_def">Définition</label>
        <select id="o_def" title="Réduire la définition accélère fortement le traitement des vidéos 4K">
          <option value="source">Comme la source</option><option value="2160">4K max</option><option value="1440">1440p max</option><option value="1080">1080p max</option><option value="720">720p max</option></select></div>
      <div class="opt"><label for="o_codec">Format</label>
        <select id="o_codec" title="H.264 se lit partout ; HEVC donne des fichiers environ 2× plus légers">
          <option value="h264">H.264 (compatible)</option><option value="hevc">HEVC (2× plus léger)</option></select></div>
      <div class="opt"><label for="o_out">Enregistrer</label>
        <select id="o_out"><option value="">À côté de l'original</option><option value="__movies">Films › Fluidificator</option><option value="__pick">Choisir un dossier…</option></select></div>
    </div>
    <button class="sm adv" id="btnAdv" title="Calcul, cœurs utilisés, image, images figées, pistes, encodage, notification — et les raccourcis clavier ( ? )">⚙ Avancé</button>
    <div class="go">
      <div class="sum" id="sum"></div>
      <div class="row2">
        <select class="sm" id="o_fin" title="Ce que fait l'ordinateur une fois toute la file traitée (un compte à rebours de 60 s permet d'annuler). Valable pour cette file seulement.">
          <option value="rien">À la fin : rien</option><option value="veille">À la fin : mettre en veille</option><option value="eteindre">À la fin : éteindre</option></select>
        <button id="btnPause" style="display:none" title="Suspendre le traitement sans rien perdre ( P )">⏸ Pause</button>
        <button id="btnStop" style="display:none" title="Arrêter le traitement en cours">⏹ Arrêter</button>
        <button class="pri" id="btnGo" title="Ctrl + Entrée">🚀 Fluidifier</button></div>
    </div>
  </footer>
</div>

<div class="modal" id="advModal"><div class="mbox" style="width:min(820px,100%)">
  <div class="mhead"><h3>⚙ Réglages avancés</h3><span class="chip" id="advProfile"></span><button class="sm" id="advClose">✕ Fermer</button></div>
  <div class="mform">
    <div class="opt"><label for="o_calc">Calcul</label>
      <select id="o_calc" title="Auto : l'appli teste la carte graphique au démarrage et l'utilise (avec les cœurs du processeur) seulement si elle est plus rapide et exacte ; sinon tout se fait sur le processeur">
        <option value="auto">Auto ★</option><option value="cpu">Processeur seul</option><option value="gpu">Carte graphique</option></select>
      <small>Auto n'utilise la carte graphique que si elle est plus rapide et exacte sur cette machine.</small></div>
    <div class="opt"><label for="o_cores">Cœurs utilisés</label>
      <select id="o_cores"><option value="auto">Auto ★</option></select>
      <small id="coresHint">Moins de cœurs : traitement plus long, ordinateur plus disponible et moins chaud.</small></div>
    <div class="opt"><label for="o_img">Image</label>
      <select id="o_img" title="Haute : débit plus élevé, fichiers plus lourds"><option value="standard">Standard</option><option value="haute">Haute</option></select>
      <small>Haute : débit plus élevé, fichiers plus lourds.</small></div>
    <div class="opt"><label for="o_enc">Encodage logiciel</label>
      <select id="o_enc"><option value="auto">Auto ★</option><option value="rapide">Rapide</option><option value="normal">Normal (fichiers plus légers)</option></select>
      <small>Ne joue que sans puce vidéo utilisable. Auto : rapide jusqu'à 4 cœurs.</small></div>
    <div class="opt"><label for="o_dup">Images figées</label>
      <select id="o_dup" title="Retire les images répétées (micro-figements) et les remplace par de vraies images intermédiaires">
        <option value="oui">Retirer ★</option><option value="non">Conserver</option></select>
      <small>Les images répétées sont remplacées par de vraies images intermédiaires.</small></div>
    <div class="opt"><label for="o_recal">Cadence d'origine</label>
      <select id="o_recal"><option value="oui">Retrouver ★</option><option value="non">Ne pas recaler</option></select>
      <small>25 ou 50 i/s enregistrés en 30 ou 60 : les images sont replacées à leur vrai instant.</small></div>
    <div class="opt"><label for="o_tracks">Pistes</label>
      <select id="o_tracks" title="Toutes : garde toutes les pistes son, les sous-titres texte, les chapitres et les informations du fichier. Son principal : première piste son seulement">
        <option value="toutes">Toutes ★</option><option value="principale">Son principal</option></select>
      <small>Toutes : pistes son, sous-titres texte, chapitres et titre conservés.</small></div>
    <div class="opt"><label for="o_notif">Notification</label>
      <select id="o_notif"><option value="oui">À la fin des traitements longs ★</option><option value="non">Jamais</option></select>
      <small>Annonce du système quand une vidéo de plus de 45 s de calcul est prête.</small></div>
  </div>
  <div class="keys"><span><kbd>Ctrl</kbd> + <kbd>O</kbd> choisir des vidéos</span><span><kbd>Ctrl</kbd> + <kbd>Entrée</kbd> fluidifier</span><span><kbd>P</kbd> ou <kbd>Espace</kbd> pause / reprise</span><span><kbd>?</kbd> ce panneau</span><span><kbd>Échap</kbd> fermer</span><span>(sur Mac : <kbd>⌘</kbd> à la place de <kbd>Ctrl</kbd>)</span></div>
</div></div>

<div class="modal" id="pvModal"><div class="mbox">
  <div class="mhead"><h3 id="pvTitle">Aperçu avant / après</h3><button class="sm" id="pvClose">✕ Fermer</button></div>
  <div id="pvBody"></div>
</div></div>
<div class="modal" id="logModal"><div class="mbox" style="width:min(980px,100%)">
  <div class="mhead"><h3>📜 Journal</h3><span class="chip" id="logPath"></span><button class="sm" id="logClose">✕ Fermer</button></div>
  <div class="log" id="logBox"></div>
</div></div>
<div class="toasts" id="toasts"></div>
<div class="dropover" id="dropover">Déposez vos vidéos ici</div>

<script>
(function(){
'use strict';
var $ = function(s){return document.querySelector(s);};
var S = null, cards = {}, lastDir = null, listing = null, pvShown = null;
function esc(s){return String(s==null?'':s).replace(/[&<>"']/g,function(c){return {'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c];});}
function nf(x,d){if(x==null||isNaN(x))return '?';return Number(x).toLocaleString('fr-FR',{maximumFractionDigits:d==null?0:d,minimumFractionDigits:0});}
function fps(x){return Math.abs(x-Math.round(x))<0.01?nf(Math.round(x)):nf(x,2);}
function dur(s){if(s==null||isNaN(s))return '?';s=Math.round(s);if(s<60)return s+' s';if(s<3600)return Math.floor(s/60)+' min '+String(s%60).padStart(2,'0');return Math.floor(s/3600)+' h '+String(Math.floor(s%3600/60)).padStart(2,'0');}
function size(b){if(!b)return '';if(b>=1e9)return nf(b/1e9,1)+' Go';if(b>=1e6)return nf(b/1e6,0)+' Mo';return nf(b/1e3,0)+' ko';}
function tc(s){if(s==null)return '';s=Math.max(0,s);var m=Math.floor(s/60),r=s-m*60;return m+':'+(r<10?'0':'')+r.toFixed(1).replace(/\.0$/,'');}
function store(k,v){try{if(v===undefined)return localStorage.getItem(k);localStorage.setItem(k,v);}catch(e){return null;}}
function clock(sec){var d=new Date(Date.now()+sec*1000);return String(d.getHours()).padStart(2,'0')+':'+String(d.getMinutes()).padStart(2,'0');}
/* 4.3 : le HTML d'une zone n'est réécrit que s'il a changé — un clic ne tombe plus sur un bouton recréé entre-temps */
var htmlCache={};
function setHTML(sel,h){if(htmlCache[sel]===h)return false;htmlCache[sel]=h;$(sel).innerHTML=h;return true;}
function api(path,body){
  var o = body===undefined?{}:{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)};
  return fetch(path,o).then(function(r){return r.json();});
}
function toast(msg,kind,ms){
  var t=document.createElement('div');t.className='toast '+(kind||'');t.innerHTML=msg;$('#toasts').appendChild(t);
  setTimeout(function(){t.style.opacity='0';t.style.transition='.3s';setTimeout(function(){t.remove();},300);},ms||3800);
}

/* ───────── explorateur ───────── */
function browse(p){
  api('/api/ls?path='+encodeURIComponent(p||'')).then(function(d){
    listing=d;lastDir=d.path;store('fluid_dir',d.path);
    var parts=d.path.split(/[\\/]/).filter(Boolean);
    $('#curPath').textContent=parts.length>3?'…/'+parts.slice(-3).join('/'):d.path;$('#curPath').title=d.path;
    $('#btnUp').disabled=!d.parent;
    var pl=$('#places');if(!pl.dataset.done){pl.innerHTML=(d.places||[]).map(function(x){return '<button data-p="'+esc(x.path)+'" title="'+esc(x.path)+'">'+esc(x.label)+'</button>';}).join('');pl.dataset.done=1;}
    renderList();
  });
}
function renderList(){
  var d=listing;if(!d)return;
  var inq={};(S&&S.items||[]).forEach(function(it){inq[it.path]=1;});
  var sep=d.path.indexOf('\\')>=0?'\\':'/';
  var join=function(n){return d.path.replace(/[\\\/]$/,'')+sep+n;};
  var h='';
  if(d.error)h+='<div class="hint">⚠ '+esc(d.error)+'</div>';
  var rs=d.restes||[];
  if(rs.length){var rb=0;rs.forEach(function(r){rb+=r.size;});h+='<div class="row reste" title="Fichier(s) « .encours.mp4 » laissé(s) par un traitement interrompu brutalement : inutilisables, ils ne font qu\'occuper le disque"><span>🧹</span><span class="n">'+rs.length+' traitement'+(rs.length>1?'s':'')+' inachevé'+(rs.length>1?'s':'')+' · '+size(rb)+'</span><button class="sm" id="btnRestes">Supprimer</button></div>';}
  d.dirs.forEach(function(n){h+='<div class="row dir" data-d="'+esc(join(n))+'"><span>📁</span><span class="n">'+esc(n)+'</span></div>';});
  var vids=d.files.filter(function(f){return !f.out;});
  d.files.forEach(function(f){var p=join(f.name);h+='<div class="row vid'+(f.out?' done':'')+(inq[p]?' added':'')+'" data-f="'+esc(p)+'" title="'+(f.out?'Vidéo déjà fluidifiée':'Cliquer pour ajouter')+'"><span>'+(f.out?'✨':'🎬')+'</span><span class="n">'+esc(f.name)+'</span><span class="s">'+size(f.size)+'</span></div>';});
  if(!d.dirs.length&&!d.files.length&&!d.error)h+='<div class="hint" style="padding:20px">Aucune vidéo dans ce dossier</div>';
  if(vids.length>1)h='<button class="addall sm" id="btnAll">＋ Ajouter les '+vids.length+' vidéos du dossier</button>'+h;
  setHTML('#list',h);
}
$('#list').addEventListener('click',function(e){
  var r=e.target.closest('.row'),b=e.target.closest('#btnAll');
  if(b){api('/api/add',{paths:[lastDir]}).then(function(x){toast(x.added+' vidéo(s) ajoutée(s)','ok');refresh();});return;}
  if(e.target.closest('#btnRestes')){
    if(confirm('Supprimer les fichiers inachevés de ce dossier ?\nCe sont des restes de traitements interrompus : ils sont illisibles.'))
      api('/api/restes',{path:lastDir}).then(function(x){toast(x.n?(x.n+' fichier(s) supprimé(s) · '+size(x.freed)+' libérés'):'Rien à supprimer',x.n?'ok':'warn');browse(lastDir);});
    return;
  }
  if(!r||r.classList.contains('reste'))return;
  if(r.dataset.d)browse(r.dataset.d);
  else if(r.dataset.f){api('/api/add',{paths:[r.dataset.f]}).then(function(x){if(x.added)toast('Ajoutée : '+esc(r.dataset.f.split(/[\\\/]/).pop()),'ok',2200);refresh();});}
});
$('#places').addEventListener('click',function(e){var b=e.target.closest('button');if(b)browse(b.dataset.p);});
$('#btnUp').onclick=function(){if(listing&&listing.parent)browse(listing.parent);};
$('#btnPick').onclick=function(){
  var b=this;b.disabled=true;b.textContent='Fenêtre de sélection ouverte…';
  api('/api/pick',{}).then(function(x){
    if(x.unsupported)toast('Sélecteur système indisponible : utilisez l\'explorateur ci-dessous','warn');
    else if(x.added)toast(x.added+' vidéo(s) ajoutée(s)','ok');
    refresh();
  }).catch(function(){}).then(function(){b.disabled=false;b.textContent='＋ Choisir des vidéos…';});
};

/* ───────── glisser-déposer ─────────
   4.3 : le fichier déposé est d'abord recherché sur le disque (nom, taille, date) → ajouté depuis son emplacement,
   sans copie, résultat à côté de l'original. La copie locale ne sert plus que s'il reste introuvable. */
var dragN=0;
window.addEventListener('dragenter',function(e){if(e.dataTransfer&&Array.prototype.indexOf.call(e.dataTransfer.types,'Files')>=0){dragN++;$('#dropover').classList.add('on');}});
window.addEventListener('dragleave',function(){dragN=Math.max(0,dragN-1);if(!dragN)$('#dropover').classList.remove('on');});
window.addEventListener('dragover',function(e){e.preventDefault();});
function uploadFiles(fs){
  (function next(i){
    if(i>=fs.length){refresh();return;}
    var f=fs[i],x=new XMLHttpRequest(),t=document.createElement('div');
    t.className='toast';t.innerHTML='Copie de <b>'+esc(f.name)+'</b>… <span>0 %</span>';$('#toasts').appendChild(t);
    x.upload.onprogress=function(ev){if(ev.lengthComputable)t.querySelector('span').textContent=Math.round(ev.loaded/ev.total*100)+' %';};
    x.onloadend=function(){t.remove();if(x.status===200)toast('Ajoutée (copie) : '+esc(f.name)+'<br><small>Sortie dans '+esc(S?S.out_default:'Films/Fluidificator')+'. Pour éviter la copie : « Choisir des vidéos » ou l\'explorateur à gauche.</small>','ok',6000);else toast('Échec de la copie de '+esc(f.name),'err');next(i+1);};
    x.open('POST','/api/upload?name='+encodeURIComponent(f.name));x.send(f);
  })(0);
}
window.addEventListener('drop',function(e){
  e.preventDefault();dragN=0;$('#dropover').classList.remove('on');
  var fs=[].slice.call(e.dataTransfer.files||[]);
  fs=fs.filter(function(f){return /\.(mp4|mov|m4v|mkv|avi|webm|mts|m2ts|ts|mpg|mpeg|wmv|flv|3gp|mxf|dv|vob|ogv)$/i.test(f.name);});
  if(!fs.length){toast('Aucune vidéo reconnue dans le dépôt','warn');return;}
  var meta=fs.map(function(f){return {name:f.name,size:f.size,mtime:f.lastModified/1000};});
  api('/api/locate',{files:meta,dir:lastDir}).catch(function(){return {found:[]};}).then(function(r){
    var found=r.found||[],rest=fs.filter(function(f,i){return !found[i];}),n=fs.length-rest.length;
    if(n)toast(n+' vidéo'+(n>1?'s':'')+' ajoutée'+(n>1?'s':'')+' depuis '+(n>1?'leur':'son')+' emplacement <small>(aucune copie)</small>','ok',4200);
    refresh();
    if(rest.length)uploadFiles(rest);
  });
});

/* ───────── réglages ───────── */
var OPT={o_calc:'calcul',o_fps:'fps',o_q:'qualite',o_def:'definition',o_codec:'codec',o_img:'image',o_dup:'antifigees',o_tracks:'pistes',o_cores:'coeurs',o_enc:'encodage',o_recal:'recalage'};
$('#o_notif').addEventListener('change',function(){api('/api/settings',{notifier:this.value==='oui'}).then(refresh);});
$('#o_fin').addEventListener('change',function(){var v=this.value;api('/api/fin',{what:v}).then(function(){if(v!=='rien')toast((v==='veille'?'Mise en veille':'Extinction')+' de l\'ordinateur quand la file sera terminée <small>(60 s pour annuler)</small>','warn',5200);refresh();});});
var coresKey='';
function buildCores(){
  var pr=S.profile||{},n=S.cores||2,key=n+'|'+(pr.perf||0)+'|'+S.workers_auto;
  if(key===coresKey)return;coresKey=key;
  var h='<option value="auto">Auto ★ ('+S.workers_auto+')</option>';
  if(pr.perf)h+='<option value="rapides">Cœurs rapides seulement ('+pr.perf+')</option>';
  for(var i=n;i>=1;i--)h+='<option value="'+i+'">'+i+' cœur'+(i>1?'s':'')+'</option>';
  $('#o_cores').innerHTML=h;
  $('#coresHint').textContent=(pr.perf?'Ce Mac a '+pr.perf+' cœurs rapides et '+pr.eff+' économes, nettement plus lents. ':'')+'Moins de cœurs : traitement plus long, ordinateur plus disponible et moins chaud.';
  $('#advProfile').textContent=pr.label||'';
}
Object.keys(OPT).forEach(function(id){$('#'+id).addEventListener('change',function(){var o={};o[OPT[id]]=this.value;api('/api/settings',o).then(refresh);});});
$('#o_out').addEventListener('change',function(){
  var v=this.value,sel=this;
  if(v==='__movies'){api('/api/settings',{sortie:S.out_default}).then(refresh);}
  else if(v==='__pick'){api('/api/pick',{folder:true}).then(function(x){if(x.ok&&x.paths&&x.paths[0])api('/api/settings',{sortie:x.paths[0]}).then(refresh);else{toast('Dossier non modifié','warn');syncOpts(true);}});}
  else if(v===''){api('/api/settings',{sortie:''}).then(refresh);}
});
function syncOpts(force){
  var s=S.settings,g=S.gpu||{},go=$('#o_calc option[value=gpu]');
  go.textContent='Carte graphique'+(g.state==='non'?' (indisponible)':(g.state==='test'?' (test…)':''));
  go.disabled=g.state==='non'&&s.calcul!=='gpu';
  go.title=g.state==='non'?(g.reason||''):(g.name||'');
  buildCores();
  Object.keys(OPT).forEach(function(id){var el=$('#'+id);if(force||document.activeElement!==el)el.value=s[OPT[id]];});
  var nt=$('#o_notif');if(force||document.activeElement!==nt)nt.value=(s.notifier===false||s.notifier==='non'||s.notifier===0)?'non':'oui';
  var fi=$('#o_fin');if(force||document.activeElement!==fi)fi.value=(S.fin||{}).what||'rien';
  var o=$('#o_out');var cust=o.querySelector('option[data-c]');
  if(s.sortie&&s.sortie!==S.out_default){if(!cust){cust=document.createElement('option');cust.dataset.c=1;o.insertBefore(cust,o.options[2]);}cust.value=s.sortie;cust.textContent='📁 '+s.sortie.split(/[\\\/]/).filter(Boolean).pop();cust.title=s.sortie;}
  else if(cust)cust.remove();
  if(force||document.activeElement!==o)o.value=!s.sortie?'':(s.sortie===S.out_default?'__movies':s.sortie);
}

/* ───────── file d'attente ───────── */
function diagHTML(it){
  if(it.state==='analyse')return '<div class="diag ana"><span class="spin"></span>Analyse de la cadence…</div>';
  if(it.state==='erreur')return '<div class="diag err">✖ '+esc(it.error)+'</div>';
  var d=it.diag;if(!d)return '';
  if(it.state==='fini')return '<div class="diag ana">Diagnostic : '+esc(d.verdict)+'</div>';
  var will=it.mode==='forcer'||(it.mode==='auto'&&d.need);
  if(it.mode==='ignorer')return '<div class="diag ana">⏭ Ignorée (choix manuel)</div>';
  if(d.need)return '<div class="diag need">⚠ '+esc(d.verdict)+' → <b>'+fps(it.target)+' i/s</b></div>';
  if(will)return '<div class="diag need">'+esc(d.verdict)+' — traitement forcé → <b>'+fps(it.target)+' i/s</b></div>';
  return '<div class="diag fine">✓ '+esc(d.verdict)+' — sera ignorée</div>';
}
function tagsHTML(it){
  var i=it.info;if(!i)return '';
  var t=[];
  t.push('<span class="tag">'+i.w+'×'+i.h+'</span>');
  t.push('<span class="tag'+(it.diag&&it.diag.need?' o':'')+'">'+fps(it.diag?it.diag.fps:i.fps)+' i/s</span>');
  t.push('<span class="tag">'+dur(i.duration)+'</span>');
  t.push('<span class="tag">'+esc(String(i.codec).toUpperCase())+'</span>');
  if(i.size)t.push('<span class="tag">'+size(i.size)+'</span>');
  if(i.hdr)t.push('<span class="tag b" title="Couleurs HDR 10 bits conservées (sortie HEVC 10 bits)">HDR conservé</span>');
  else if(i.bits>8)t.push('<span class="tag b">'+i.bits+' bits</span>');
  if(i.interlaced)t.push('<span class="tag o">entrelacée</span>');
  if(!i.audio)t.push('<span class="tag">sans son</span>');
  if(i.out_w&&(i.out_w!==i.w||i.out_h!==i.h))t.push('<span class="tag o" title="Définition de sortie">→ '+i.out_w+'×'+i.out_h+'</span>');
  if(it.estimate&&['prêt','attente','annulé','erreur'].indexOf(it.state)>=0&&(it.mode==='forcer'||(it.mode==='auto'&&it.diag&&it.diag.need)))t.push('<span class="tag b" title="Durée de traitement estimée sur cette machine'+(it.est_size?' · place que prendra le résultat':'')+'">⏱ ≈ '+dur(it.estimate)+(it.est_size?' · ≈ '+size(it.est_size):'')+'</span>');
  if(it.uploaded)t.push('<span class="tag" title="Copie déposée par glisser-déposer">copie</span>');
  var idle=['prêt','annulé','erreur'].indexOf(it.state)>=0&&(it.mode==='forcer'||(it.mode==='auto'&&it.diag&&it.diag.need));
  if(idle&&it.est720&&it.estimate)t.push('<button class="tag b btag" data-a="d720" title="Ce PC n\'a que 2 cœurs : le calcul du mouvement limite tout. En 720p : environ 1,5× plus rapide (2,25× moins de pixels), image un peu moins fine. Pour cette vidéo seulement.">⚡ En 720p : ≈ '+dur(it.est720)+'</button>');
  else if(idle&&it.defn==='720')t.push('<button class="tag o btag" data-a="dsrc" title="Revenir au réglage général de définition">↩ Revenir à '+i.h+'p</button>');
  return '<div class="tags">'+t.join('')+'</div>';
}
function cardSig(it){return [it.state,it.mode,it.defn,!!(it.prog&&it.prog.pause),!!(it.prog&&it.prog.can_pause),Math.round((it.est_size||0)/5e7),Math.round(it.est720||0),it.error,it.out,!!it.info,!!it.diag,it.target,Math.round(it.estimate||0),it.start,it.end,JSON.stringify(it.result||''),S.settings.definition,S.settings.fps].join('|');}
function cardHTML(it){
  var st=it.state,h='';
  h+='<div class="thumb" style="background-image:url(/thumb?id='+it.id+(it.info?'&i=1':'')+')">'+(it.info?'<span class="badge">'+dur(it.info.duration)+'</span>':'')+'</div>';
  h+='<div class="body"><div class="top"><div class="name" title="'+esc(it.path)+'">'+esc(it.name)+'</div><div class="tools">';
  h+='<button class="icon" data-a="up" title="Monter">▲</button><button class="icon" data-a="down" title="Descendre">▼</button><button class="icon" data-a="rm" title="Retirer de la liste">✕</button></div></div>';
  h+=tagsHTML(it)+diagHTML(it);
  if(st==='traitement')h+='<div class="prog"><div class="bar"><i></i></div><div class="pinfo"></div></div>';
  else if(st==='attente')h+='<div class="pinfo"><span class="spin"></span>En attente…</div>';
  else if(st==='fini'){var r=it.result||{};
    h+='<div class="res"'+(r.goulot?' title="Ce qui a limité la vitesse : '+esc(r.goulot)+'"':'')+'>✔ Terminé en <b>'+dur(r.seconds)+'</b>'+(r.pause?' <small>(+ '+dur(r.pause)+' de pause)</small>':'')+(r.size?' · '+size(r.size):'')+(r.fps_out?' · '+fps(r.fps_out)+' i/s':'')+(r.interp!=null?' · '+nf(r.interp)+' images créées':'')+(r.dups?' · '+nf(r.dups)+' images figées retirées':'')+(r.cadence?' · <span title="Les images étaient répétées selon un motif régulier : elles ont été replacées sur leur cadence d\'origine">cadence d\'origine '+fps(r.cadence)+' i/s retrouvée</span>':'')+(r.calcul?' · <span title="Répartition du calcul">'+esc(r.calcul)+'</span>':'')+'</div>';
    (r.avert||[]).forEach(function(a){h+='<div class="diag need">⚠ '+esc(a)+'</div>';});
    h+='<div class="actions"><button class="sm" data-a="open">▶ Lire</button><button class="sm" data-a="reveal">📂 Afficher dans '+(S.platform==='mac'?'le Finder':'l\'explorateur')+'</button><span class="pinfo" title="'+esc(it.out)+'">'+esc((it.out||'').split(/[\\\/]/).pop())+'</span></div>';
  }
  if(st!=='traitement'&&st!=='attente'&&st!=='analyse'&&it.info){
    h+='<div class="actions"><select class="sm" data-a="mode" title="Auto : suit le diagnostic"><option value="auto">Auto</option><option value="forcer">Forcer le traitement</option><option value="ignorer">Ignorer</option></select>';
    h+='<button class="sm" data-a="cut" title="Ne traiter qu\'un passage">✂ Extrait</button>';
    h+='<span class="cut" style="display:'+((it.start||it.end)?'flex':'none')+'">de <input type="text" data-k="start" placeholder="0:00" value="'+esc(it.start)+'"> à <input type="text" data-k="end" placeholder="fin" value="'+esc(it.end)+'"></span>';
    h+='<span class="sp"></span><button class="sm" data-a="preview" title="Comparer 6 secondes avant / après">👁 Aperçu avant/après</button>';
    if(st==='erreur'||st==='annulé')h+='<button class="sm" data-a="retry">↻ Relancer</button>';
    h+='</div>';
  }
  if(st==='traitement'){var pz=it.prog&&it.prog.pause;
    h+='<div class="actions"><span class="sp"></span>'+(it.prog&&it.prog.can_pause?'<button class="sm" data-a="pause" title="'+(pz?'Reprendre là où le traitement s\'est arrêté':'Suspendre sans rien perdre : l\'ordinateur redevient disponible en une ou deux secondes')+' ( P )">'+(pz?'▶ Reprendre':'⏸ Pause')+'</button>':'')+'<button class="sm" data-a="cancel">⏹ Annuler</button></div>';}
  return h+'</div>';
}
function renderQueue(){
  var q=$('#queue'),items=S.items,ids={};
  if(!items.length){
    q.innerHTML='<div class="empty"><div><div class="e">🎬</div><b>Ajoutez des vidéos saccadées</b><p>Bouton « Choisir des vidéos », explorateur à gauche ou glisser-déposer.<br>Chaque vidéo est analysée : le traitement adapté est choisi automatiquement.</p></div></div>';
    cards={};return;
  }
  var em=q.querySelector('.empty');if(em)em.remove();
  items.forEach(function(it,idx){
    ids[it.id]=1;
    var c=cards[it.id];
    if(!c){c={el:document.createElement('div'),sig:''};c.el.className='card';c.el.dataset.id=it.id;cards[it.id]=c;}
    var sig=cardSig(it);
    var focused=c.el.contains(document.activeElement)&&document.activeElement.tagName==='INPUT';
    if(sig!==c.sig&&!focused){c.el.innerHTML=cardHTML(it);c.sig=sig;var m=c.el.querySelector('select[data-a=mode]');if(m)m.value=it.mode;}
    c.el.className='card'+(it.state==='traitement'?' run':'')+(it.state==='fini'?' fini':'')+(it.state==='erreur'?' err':'')+(it.state==='traitement'&&it.prog&&it.prog.pause?' paused':'');
    if(q.children[idx]!==c.el)q.insertBefore(c.el,q.children[idx]||null);
    if(it.state==='traitement'&&it.prog){
      var p=it.prog,b=c.el.querySelector('.bar i'),inf=c.el.querySelector('.prog .pinfo'),bar=c.el.querySelector('.prog .bar');
      if(b){b.style.width=(p.pct*100).toFixed(1)+'%';bar.classList.toggle('ind',p.pct<=0);}
      if(inf){var st=p.stats||{};inf.innerHTML=p.pause?('<b>'+nf(p.pct*100,1)+' %</b><span style="color:var(--warn)">⏸ En pause — rien n\'est perdu, « Reprendre » continue à l\'image près</span>'):(p.pct>0?('<b>'+nf(p.pct*100,1)+' %</b><span>'+nf(p.fps)+' i/s</span><span>×'+nf(p.speed,1)+' temps réel</span>'+(p.eta!=null?'<span>reste '+dur(p.eta)+'</span><span>fin vers '+clock(p.eta)+'</span>':'')+(p.elapsed>=60?'<span>écoulé '+dur(p.elapsed)+'</span>':'')+(st.dups?'<span>'+nf(st.dups)+' figées retirées</span>':'')):'<span><span class="spin"></span>Démarrage du calcul ('+esc((S.plan||{}).label||'')+')…</span>');}
    }
  });
  Object.keys(cards).forEach(function(id){if(!ids[id]){cards[id].el.remove();delete cards[id];}});
}
$('#queue').addEventListener('click',function(e){
  var b=e.target.closest('[data-a]');if(!b||b.tagName==='SELECT')return;
  var card=b.closest('.card'),id=card.dataset.id,a=b.dataset.a,it=S.items.filter(function(x){return x.id===id;})[0];
  if(a==='up'||a==='down')api('/api/move',{id:id,dir:a==='up'?-1:1}).then(refresh);
  else if(a==='rm')api('/api/remove',{id:id}).then(refresh);
  else if(a==='cancel')api('/api/cancel',{id:id}).then(refresh);
  else if(a==='pause')togglePause();
  else if(a==='open')api('/api/open',{path:it.out});
  else if(a==='reveal')api('/api/reveal',{path:it.out});
  else if(a==='retry')api('/api/start',{}).then(refresh);
  else if(a==='cut'){var c=card.querySelector('.cut');c.style.display=c.style.display==='none'?'flex':'none';if(c.style.display==='flex')c.querySelector('input').focus();}
  else if(a==='preview')openPreview(id);
  else if(a==='d720'||a==='dsrc')api('/api/item',{id:id,defn:a==='d720'?'720':''}).then(refresh);   // 4.2.3
});
$('#queue').addEventListener('change',function(e){
  var t=e.target,card=t.closest('.card');if(!card)return;var id=card.dataset.id;
  if(t.dataset.a==='mode')api('/api/item',{id:id,mode:t.value}).then(refresh);
  else if(t.dataset.k){var o={id:id};o[t.dataset.k]=t.value.trim();api('/api/item',o).then(refresh);}
});
$('#btnClear').onclick=function(){api('/api/clear',{}).then(refresh);};
$('#btnGo').onclick=function(){
  var sp=S&&S.space;
  if(sp&&sp.short&&!confirm('Place insuffisante pour toute la file :\n≈ '+size(sp.need)+' nécessaires, '+size(sp.free)+' libres sur le disque de destination.\n\nLancer quand même ? (les vidéos qui ne tiendront pas seront refusées une à une)'))return;
  api('/api/start',{}).then(function(x){if(!x.ok)toast(esc(x.error||'Impossible de démarrer'),'err');else if(!x.n)toast('Aucune vidéo à traiter','warn');refresh();});};
$('#btnStop').onclick=function(){
  var n=S?S.items.filter(function(it){return it.state==='traitement'||it.state==='attente';}).length:0;
  if(n>1&&!confirm('Arrêter toute la file ('+n+' vidéos) ?\nLe traitement en cours est perdu ; pour suspendre sans rien perdre, utilisez « Pause ».'))return;
  api('/api/cancel',{}).then(refresh);};
function togglePause(){
  if(!S)return;var cur=S.items.filter(function(it){return it.state==='traitement'&&it.prog&&it.prog.can_pause;})[0];if(!cur)return;
  var on=!cur.prog.pause;
  api('/api/pause',{on:on}).then(function(x){if(x.ok)toast(on?'⏸ Pause : l\'ordinateur redevient disponible dans une ou deux secondes':'▶ Reprise du traitement',on?'warn':'ok',3200);refresh();});
}
$('#btnPause').onclick=togglePause;
$('#btnAdv').onclick=function(){$('#advModal').classList.add('on');};
$('#advClose').onclick=function(){$('#advModal').classList.remove('on');};

/* ───────── aperçu avant / après ───────── */
var pvA=null,pvB=null,pvRate=1,pvTimer=null;
function openPreview(id){
  pvShown=null;$('#pvModal').classList.add('on');
  $('#pvBody').innerHTML='<div class="pvwait"><span class="spin"></span>Préparation de l\'aperçu…</div>';
  api('/api/preview',{id:id}).then(refresh);
}
function closePreview(){
  $('#pvModal').classList.remove('on');
  if(pvA){pvA.pause();pvB.pause();}
  if(S&&S.preview&&S.preview.state==='en cours')api('/api/preview_cancel',{});
  clearInterval(pvTimer);pvShown=null;
}
$('#pvClose').onclick=closePreview;
function renderPreview(){
  if(!$('#pvModal').classList.contains('on'))return;
  var p=S.preview;
  $('#pvTitle').textContent='Aperçu avant / après'+(p.name?' — '+p.name:'')+(p.at!=null&&p.length?' ('+nf(p.length)+' s à partir de '+tc(p.at)+')':'');
  if(p.state==='en cours'){
    var bw=$('#pvBody .pvwait .bar i');
    if(!bw){$('#pvBody').innerHTML='<div class="pvwait"><div id="pvMsg"></div><div class="bar"><i></i></div></div>';bw=$('#pvBody .pvwait .bar i');}
    $('#pvMsg').innerHTML='<span class="spin"></span>'+esc(p.msg||'Calcul…');bw.style.width=Math.round((p.pct||0)*100)+'%';pvShown=null;return;
  }
  if(p.state==='erreur'){$('#pvBody').innerHTML='<div class="pvwait" style="color:var(--err)">✖ '+esc(p.msg)+'</div>';pvShown=null;return;}
  if(p.state!=='prêt'||pvShown===p.apres)return;
  pvShown=p.apres;
  var u=function(x){return '/media?path='+encodeURIComponent(x);};
  $('#pvBody').innerHTML='<div class="pvgrid"><div class="pv"><span class="lab">Avant · '+fps(p.fps_in)+' i/s</span><video id="pvA" muted playsinline preload="auto" src="'+u(p.avant)+'"></video></div>'+
    '<div class="pv"><span class="lab a">Après · '+fps(p.fps_out)+' i/s</span><video id="pvB" muted playsinline preload="auto" src="'+u(p.apres)+'"></video></div></div>'+
    '<div class="pvctl"><button id="pvPlay">⏸ Pause</button><span class="seg" id="pvSpeed"><button data-r="1">×1</button><button data-r="0.5">×½</button><button data-r="0.25">×¼ ralenti</button></span>'+
    '<input type="range" id="pvPos" min="0" max="1000" value="0"><span class="chip" id="pvT">0:00</span>'+
    '<span class="cut">passage à <input type="text" id="pvAt" value="'+tc(p.at)+'"> <button class="sm" id="pvRe">↻ Recalculer</button></span></div>'+
    '<p class="hint" style="text-align:left;margin:10px 2px 0">Astuce : le ralenti ×¼ montre nettement les saccades d\'origine et les images créées.</p>';
  pvA=$('#pvA');pvB=$('#pvB');
  var setRate=function(r){pvRate=r;pvA.playbackRate=r;pvB.playbackRate=r;[].forEach.call(document.querySelectorAll('#pvSpeed button'),function(b){b.classList.toggle('on',+b.dataset.r===r);});};
  setRate(store('fluid_rate')?+store('fluid_rate'):0.5);
  $('#pvSpeed').onclick=function(e){var b=e.target.closest('button');if(b){setRate(+b.dataset.r);store('fluid_rate',b.dataset.r);}};
  var play=function(){pvB.currentTime=pvA.currentTime;var a=pvA.play(),b=pvB.play();if(a&&a.catch)a.catch(function(){});if(b&&b.catch)b.catch(function(){});$('#pvPlay').textContent='⏸ Pause';};
  var pause=function(){pvA.pause();pvB.pause();$('#pvPlay').textContent='▶ Lecture';};
  $('#pvPlay').onclick=function(){if(pvA.paused)play();else pause();};
  pvA.addEventListener('ended',function(){pvA.currentTime=0;pvB.currentTime=0;play();});
  pvB.addEventListener('ended',function(){pvB.pause();});
  var ready=0;[pvA,pvB].forEach(function(v){v.addEventListener('loadeddata',function(){if(++ready===2){setRate(pvRate);play();}},{once:true});});
  $('#pvPos').oninput=function(){var d=pvA.duration||1;pvA.currentTime=pvB.currentTime=this.value/1000*d;};
  $('#pvRe').onclick=function(){api('/api/preview',{id:p.id,at:$('#pvAt').value}).then(refresh);pvShown=null;$('#pvBody').innerHTML='<div class="pvwait"><span class="spin"></span>Recalcul…</div>';};
  clearInterval(pvTimer);
  pvTimer=setInterval(function(){if(!pvA)return;if(!pvA.paused&&Math.abs(pvA.currentTime-pvB.currentTime)>0.05)pvB.currentTime=pvA.currentTime;
    var d=pvA.duration||1;$('#pvPos').value=Math.round(pvA.currentTime/d*1000);$('#pvT').textContent=tc(p.at+pvA.currentTime);},120);
}

/* ───────── en-tête, bandeaux, pied ───────── */
function renderTop(){
  $('#ver').textContent=S.version;
  var c=[];
  var e=S.engine,ins=S.install||{};
  if(e.ok)c.push('<span class="chip ok" title="numpy + OpenCV '+esc(e.version)+'">⚡ Moteur optique</span>');
  else if(ins.state==='en cours'&&ins.what==='moteur')c.push('<span class="chip warn">⏳ Installation du moteur…</span>');
  else c.push('<span class="chip err" title="'+esc(e.error)+'">Moteur optique absent</span>');
  if(S.ffmpeg.ok)c.push('<span class="chip'+(S.encoder.name&&S.encoder.name.indexOf('lib')!==0?' ok':'')+'" title="FFmpeg '+esc(S.ffmpeg.version)+'">🎛 Encodage : '+esc(S.ffmpeg.validated?S.encoder.label:'détection…')+'</span>');
  var g=S.gpu||{},pl=S.plan||{},calc=S.settings.calcul;
  var gt=g.state==='ok'?('Carte graphique : '+g.name+(g.speed?' — '+nf(g.speed,1)+'× un cœur':'')+(g.faster?'':' (plus lente qu\'un cœur : non utilisée en Auto)')):('Carte graphique : '+(g.state==='test'?'test en cours':(g.reason||'non testée')));
  if(g.state==='test'&&calc!=='cpu')c.push('<span class="chip warn" id="chipCalc" title="'+esc(gt)+'"><span class="spin"></span>Test de la carte graphique…</span>');
  else c.push('<span class="chip'+(pl.gpu?' ok':'')+'" id="chipCalc" style="cursor:pointer" title="'+esc((S.profile||{}).label||'')+' — '+esc(gt)+' — cliquer pour retester">⚙ Calcul : '+esc(pl.label||'')+'</span>');
  setHTML('#chips',c.join(''));
  var b='';
  var rz=S.resume;
  if(rz)b+='<div class="banner info">↩ <span><b>La dernière session s\'est arrêtée en plein travail.</b> '+rz.n+' vidéo'+(rz.n>1?'s restaient':' restait')+' à traiter'+(rz.current?' (dont « '+esc(rz.current)+' », en cours à ce moment-là)':'')+'.</span><button class="sm" data-i="resume">▶ Reprendre</button><button class="sm ghost" data-i="noresume">Ignorer</button></div>';
  var fn=S.fin||{};
  if(fn.left!=null)b+='<div class="banner warn">⏻ <span><b>File terminée : '+(fn.doing==='eteindre'?'extinction':'mise en veille')+' de l\'ordinateur dans <span id="finLeft"></span> s</b></span><button class="sm" data-i="fincancel">Annuler</button></div>';
  if(!S.ffmpeg.ok){
    if(ins.state==='en cours'&&ins.what==='ffmpeg')b+='<div class="banner info"><span class="spin"></span><span>'+esc(ins.msg)+'</span><div class="bar"><i style="width:'+Math.round(ins.pct*100)+'%"></i></div></div>';
    else b+='<div class="banner err">✖ <b>FFmpeg est introuvable.</b> '+(S.platform!=='linux'?'<button class="sm" data-i="ffmpeg">⬇ Installer automatiquement</button>':'')+'<span>ou dans un Terminal : <code>'+(S.platform==='mac'?'brew install ffmpeg':(S.platform==='win'?'winget install Gyan.FFmpeg':'sudo apt install ffmpeg'))+'</code></span><button class="sm" data-i="retry">↻ Réessayer</button>'+(ins.state==='erreur'&&ins.what==='ffmpeg'?'<span style="color:var(--err)">'+esc(ins.msg)+'</span>':'')+'</div>';
  }
  if(!e.ok){
    if(ins.state==='en cours'&&ins.what==='moteur')b+='<div class="banner info"><span class="spin"></span><span><b>Première utilisation</b> — '+esc(ins.msg)+'</span><div class="bar"><i style="width:'+Math.round(ins.pct*100)+'%"></i></div></div>';
    else b+='<div class="banner warn">⚠ <span><b>Moteur optique non installé</b> : l\'appli fonctionne en mode secours (bien plus lent). '+(ins.state==='erreur'?esc(ins.msg):'')+'</span><button class="sm" data-i="moteur">⬇ Installer le moteur (≈ 60 Mo)</button></div>';
  }
  if(calc==='gpu'&&g.state==='non')b+='<div class="banner warn">⚠ <span><b>Carte graphique indisponible</b> ('+esc(g.reason)+') : le calcul se fait sur le processeur.</span><button class="sm" data-i="gputest">↻ Retester</button></div>';
  if(ins.state==='ok'&&ins.msg&&!window._insOk){window._insOk=1;toast('✔ '+esc(ins.msg),'ok',5000);}
  setHTML('#banners',b);
  var fl=$('#finLeft');if(fl)fl.textContent=fn.left;
}
$('#banners').addEventListener('click',function(e){var b=e.target.closest('[data-i]');if(!b)return;var w=b.dataset.i;
  if(w==='gputest'){api('/api/gpu_test',{}).then(refresh);return;}
  if(w==='resume'||w==='noresume'){api('/api/resume',{go:w==='resume'}).then(function(x){if(w==='resume')toast(x.n?('↩ '+x.n+' vidéo'+(x.n>1?'s':'')+' remise'+(x.n>1?'s':'')+' dans la file : le traitement reprend'):'Plus rien à reprendre',x.n?'ok':'warn',4500);refresh();});return;}
  if(w==='fincancel'){api('/api/fin',{cancel:true}).then(function(){toast('Annulé : l\'ordinateur reste allumé','ok');refresh();});return;}
  if(w==='retry')api('/api/retry_ffmpeg',{}).then(function(x){toast(x.ok?'FFmpeg détecté ✔':'FFmpeg toujours introuvable',x.ok?'ok':'err');refresh();});
  else{window._insOk=0;api('/api/install',{what:w}).then(refresh);}});
var runSet={};
function globalProg(){
  /* 4.3 : avancement de toute la file lancée (pondéré par la durée estimée de chaque vidéo), temps restant corrigé
     par la vitesse réellement constatée depuis le début de la file */
  var act=S.items.filter(function(it){return it.state==='traitement'||it.state==='attente';});
  if(!act.length){runSet={};return null;}
  act.forEach(function(it){runSet[it.id]=1;});
  var all=S.items.filter(function(it){return runSet[it.id];});
  var tot=0,done=0,nDone=0,cur=null,wait=0,realS=0,estS=0;
  all.forEach(function(it){
    var w=it.estimate||((it.info&&it.info.duration)||60);tot+=w;
    if(it.state==='traitement'){cur=it;done+=w*((it.prog&&it.prog.pct)||0);}
    else if(it.state==='attente')wait+=w;
    else{done+=w;nDone++;if(it.state==='fini'&&it.result&&it.result.seconds&&it.estimate){realS+=it.result.seconds;estS+=it.estimate;}}
  });
  var p=cur&&cur.prog,k=1;
  if(p&&p.pct>0.03&&cur.estimate&&p.elapsed>5){realS+=p.elapsed;estS+=cur.estimate*p.pct;}
  if(estS>0)k=Math.min(8,Math.max(0.2,realS/estS));
  var eta=(p&&p.eta!=null)?p.eta+wait*k:null;
  if(cur&&!p)eta=null;
  return {pct:tot?done/tot:0,n:all.length,i:Math.min(all.length,nDone+1),eta:eta,paused:!!(p&&p.pause)};
}
function renderFoot(){
  var todo=S.items.filter(function(it){return ['prêt','erreur','annulé'].indexOf(it.state)>=0&&(it.mode==='forcer'||(it.mode==='auto'&&it.diag&&it.diag.need));});
  var running=S.items.filter(function(it){return it.state==='traitement'||it.state==='attente';});
  var ana=S.items.filter(function(it){return it.state==='analyse';}).length;
  var est=0,known=true;todo.forEach(function(it){if(it.estimate)est+=it.estimate;else known=false;});
  $('#btnGo').disabled=!todo.length||!S.ffmpeg.ok;
  $('#btnGo').textContent=running.length&&!todo.length?'⏳ Traitement en cours…':'🚀 Fluidifier'+(todo.length?' ('+todo.length+')':'');
  $('#btnStop').style.display=running.length?'':'none';
  var cur=S.items.filter(function(it){return it.state==='traitement'&&it.prog&&it.prog.can_pause;})[0];
  var bp=$('#btnPause');bp.style.display=cur?'':'none';if(cur)bp.textContent=cur.prog.pause?'▶ Reprendre':'⏸ Pause';
  var g=globalProg(),gb=$('#gbar');
  gb.querySelector('i').style.width=g?(g.pct*100).toFixed(1)+'%':'0';gb.classList.toggle('paused',!!(g&&g.paused));
  document.title=g?((g.paused?'⏸ ':'')+Math.round(g.pct*100)+' % · Fluidificator'):'Fluidificator';
  var s=[];
  if(g)s.push('<b>'+(g.n>1?'Vidéo '+g.i+' / '+g.n+' · ':'')+Math.round(g.pct*100)+' %</b>'+(g.paused?' · en pause':(g.eta!=null?' · reste ≈ '+dur(g.eta)+' · fin vers '+clock(g.eta):'')));
  if(ana)s.push('<span class="spin"></span>'+ana+' en analyse');
  if(todo.length)s.push(todo.length+' à traiter'+(est&&known?' · ≈ '+dur(est):''));
  var sp=S.space||{};
  if(sp.need&&sp.free!=null&&(todo.length||running.length))s.push('<span title="Place que prendront les résultats, et place libre sur le disque de destination'+(sp.dir?' ('+esc(sp.dir)+')':'')+'">≈ '+size(sp.need)+' · '+(sp.short?'<b class="short">⚠ '+size(sp.free)+' libres seulement</b>':size(sp.free)+' libres')+'</span>');
  var fine=S.items.filter(function(it){return it.state==='prêt'&&it.mode==='auto'&&it.diag&&!it.diag.need;}).length;
  if(fine&&!g)s.push(fine+' déjà fluide'+(fine>1?'s':''));
  setHTML('#sum',s.join(' · '));
  var n=S.items.length;$('#qtitle').textContent='File d\'attente'+(n?' ('+n+')':'');
  $('#btnClear').style.display=S.items.some(function(it){return it.state==='fini';})?'':'none';
}

/* ───────── journal ───────── */
$('#chips').addEventListener('click',function(e){if(e.target.closest('#chipCalc')&&S.gpu.state!=='test'){api('/api/gpu_test',{}).then(function(){toast('Test de la carte graphique…');refresh();});}});
$('#btnLog').onclick=function(){api('/api/log').then(function(d){$('#logBox').textContent=d.lines.join('\n');$('#logPath').textContent=d.path||'';$('#logModal').classList.add('on');var lb=$('#logBox');lb.scrollTop=lb.scrollHeight;});};
$('#logClose').onclick=function(){$('#logModal').classList.remove('on');};
$('#btnQuit').onclick=function(){
  var busy=S&&S.items.some(function(it){return it.state==='traitement';});
  if(busy&&!confirm('Un traitement est en cours. Quitter quand même ?'))return;
  api('/api/quit',{}).catch(function(){}).then(function(){document.body.innerHTML='<div style="display:grid;place-items:center;height:100vh;color:#8b91a7;font:16px -apple-system,sans-serif;background:#0f1117">Fluidificator est fermé. Vous pouvez fermer cette fenêtre.</div>';setTimeout(function(){window.close();},400);});
};
document.addEventListener('keydown',function(e){
  var tag=(e.target&&e.target.tagName)||'',typing=/^(INPUT|SELECT|TEXTAREA)$/.test(tag),mod=e.ctrlKey||e.metaKey;
  var modal=document.querySelector('.modal.on');
  if(e.key==='Escape'){if($('#pvModal').classList.contains('on'))closePreview();$('#logModal').classList.remove('on');$('#advModal').classList.remove('on');}
  else if(mod&&(e.key==='o'||e.key==='O')){e.preventDefault();if(!$('#btnPick').disabled)$('#btnPick').click();}
  else if(mod&&e.key==='Enter'){e.preventDefault();if(!$('#btnGo').disabled)$('#btnGo').click();}
  else if(!typing&&!mod&&!e.altKey&&!modal&&(e.key==='p'||e.key==='P'||(e.key===' '&&tag!=='BUTTON'))){e.preventDefault();togglePause();}
  else if(!typing&&!mod&&e.key==='?'){$('#advModal').classList.toggle('on');}
});

/* ───────── boucle ───────── */
var prevStates={},fails=0;
function refresh(){
  return api('/api/state').then(function(s){
    fails=0;S=s;
    s.items.forEach(function(it){var p=prevStates[it.id];
      if(p&&p!==it.state){if(it.state==='fini')toast('✔ <b>'+esc(it.name)+'</b> fluidifiée','ok',5000);else if(it.state==='erreur'&&p==='traitement')toast('✖ '+esc(it.name)+' : '+esc(it.error),'err',7000);}
      prevStates[it.id]=it.state;});
    renderTop();syncOpts();renderQueue();renderFoot();renderPreview();
    if(listing)renderList();
  }).catch(function(){if(++fails===4)toast('Connexion perdue avec l\'appli — relancez « Lancer le Fluidificator »','err',8000);});
}
/* 4.1.1 : sur une machine à 2 cœurs, chaque milliseconde compte — rafraîchissement espacé pendant un traitement,
   et quasi suspendu quand la fenêtre est cachée */
(function loop(){
  var busy=S&&S.items&&S.items.some(function(it){return it.state==='traitement';});
  var slow=(navigator.hardwareConcurrency||4)<=2;
  var ms=document.hidden?3000:(busy&&slow?1200:600);
  setTimeout(function(){refresh().then(loop,loop);},ms);
})();
document.addEventListener('visibilitychange',function(){if(!document.hidden)refresh();});
refresh().then(function(){browse(store('fluid_dir')||'');});
})();
</script>
</body>
</html>
"""


# ───────────────────────────── explorateur & sélecteur natif ─────────────────────────────
def places():
    home = os.path.expanduser("~")
    out = [dict(label="🏠 Accueil", path=home)]
    for lab, names in (("🖥 Bureau", ("Desktop", "Bureau")), ("⬇ Téléchargements", ("Downloads", "Téléchargements")),
                       ("🎬 Vidéos", ("Movies", "Videos", "Vidéos")), ("📄 Documents", ("Documents",))):
        for n in names:
            p = os.path.join(home, n)
            if os.path.isdir(p):
                out.append(dict(label=lab, path=p))
                break
    if IS_MAC and os.path.isdir("/Volumes"):
        for v in sorted(os.listdir("/Volumes")):
            p = os.path.join("/Volumes", v)
            if os.path.isdir(p) and not os.path.islink(p) and v != "Macintosh HD":
                out.append(dict(label="💽 " + v, path=p))
    elif IS_WIN:
        import string
        for L in string.ascii_uppercase:
            p = L + ":\\"
            if os.path.exists(p):
                out.append(dict(label="💽 " + L + ":", path=p))
    out.append(dict(label="📁 Dossier de l'appli", path=APP_DIR))
    return out


def list_dir(path):
    path = os.path.abspath(os.path.expanduser(path or "~"))
    if not os.path.isdir(path):
        path = os.path.dirname(path) if os.path.isdir(os.path.dirname(path)) else os.path.expanduser("~")
    dirs, files, restes = [], [], []
    try:
        with os.scandir(path) as itr:
            for e in itr:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_dir():
                        dirs.append(e.name)
                    elif e.name.endswith(".encours.mp4"):
                        # 4.3 : reste d'un traitement interrompu brutalement (rien n'est en cours dessus) → signalé
                        st = e.stat()
                        if e.path not in ACTIVE_TMP and time.time() - st.st_mtime > LEFTOVER_AGE:
                            restes.append(dict(name=e.name, size=st.st_size))
                    elif os.path.splitext(e.name)[1].lower() in VIDEO_EXT:
                        st = e.stat()
                        files.append(dict(name=e.name, size=st.st_size, out=bool(OUT_RX.search(e.name))))
                except OSError:
                    pass
    except OSError as e:
        return dict(path=path, parent=os.path.dirname(path), dirs=[], files=[], restes=[], error=str(e))
    dirs.sort(key=natkey)
    files.sort(key=lambda f: natkey(f["name"]))
    parent = os.path.dirname(path)
    return dict(path=path, parent=parent if parent != path else None, dirs=dirs, files=files, restes=restes)


LEFTOVER_AGE = float(os.environ.get("FLUID_LEFTOVER_AGE") or 120)     # s sans écriture avant de parler d'un « reste »


def remove_leftovers(path):
    """4.3 — supprime du dossier les fichiers « .encours.mp4 » qu'aucun traitement n'écrit plus. Renvoie (n, octets)."""
    n = freed = 0
    d = list_dir(path)
    for r in d.get("restes") or []:
        fp = os.path.join(d["path"], r["name"])
        safe_unlink(fp)
        if not os.path.exists(fp):
            n += 1
            freed += r["size"]
    if n:
        log("%d fichier%s inachevé%s supprimé%s dans %s (%s)" % (n, "s" if n > 1 else "", "s" if n > 1 else "",
                                                             "s" if n > 1 else "", d["path"], size_txt(freed)))
    return n, freed


def native_pick(folder=False):
    """Boîte de dialogue système. Renvoie une liste de chemins (vide si annulé), ou None si impossible."""
    try:
        if IS_MAC:
            if folder:
                scr = ['tell me to activate', 'POSIX path of (choose folder with prompt "Dossier de sortie")']
            else:
                scr = ['tell me to activate',
                       'set fs to choose file with prompt "Vidéos à fluidifier" with multiple selections allowed',
                       'set o to ""', 'repeat with f in fs', 'set o to o & POSIX path of f & linefeed', 'end repeat',
                       'return o']
            cmd = ["osascript"]
            for l in scr:
                cmd += ["-e", l]
            r = run(cmd, timeout=900)
            if r.returncode != 0:
                return [] if b"-128" in r.stderr else None
            return [l for l in r.stdout.decode("utf-8").splitlines() if l.strip()]
        if IS_WIN:
            if folder:
                ps = ("Add-Type -AssemblyName System.Windows.Forms;$d=New-Object System.Windows.Forms.FolderBrowserDialog;"
                      "$f=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
                      "if($d.ShowDialog($f) -eq 'OK'){[Console]::OutputEncoding=[Text.Encoding]::UTF8;$d.SelectedPath}")
            else:
                ps = ("Add-Type -AssemblyName System.Windows.Forms;$d=New-Object System.Windows.Forms.OpenFileDialog;"
                      "$d.Multiselect=$true;$d.Title='Vidéos à fluidifier';"
                      "$d.Filter='Vidéos|" + ";".join("*" + e for e in sorted(VIDEO_EXT)) + "|Tous les fichiers|*.*';"
                      "$f=New-Object System.Windows.Forms.Form -Property @{TopMost=$true};"
                      "if($d.ShowDialog($f) -eq 'OK'){[Console]::OutputEncoding=[Text.Encoding]::UTF8;$d.FileNames -join \"`n\"}")
            r = run(["powershell", "-NoProfile", "-STA", "-Command", ps], timeout=900)
            return [l.strip() for l in r.stdout.decode("utf-8", "replace").splitlines() if l.strip()]
        z = shutil.which("zenity")
        if z:
            cmd = [z, "--file-selection"] + (["--directory"] if folder else ["--multiple", "--separator=\n"])
            r = run(cmd, timeout=900)
            return [l for l in r.stdout.decode("utf-8").splitlines() if l.strip()]
        k = shutil.which("kdialog")
        if k:
            home = os.path.expanduser("~")
            cmd = [k, "--getexistingdirectory", home] if folder else [k, "--getopenfilename", home, "--multiple",
                                                                       "--separate-output"]
            r = run(cmd, timeout=900)
            return [l for l in r.stdout.decode("utf-8").splitlines() if l.strip()]
    except Exception as e:
        log("sélecteur natif :", e)
    return None


def thumb_path(path, info):
    st = os.stat(path)
    key = hashlib.md5(("%s|%d|%d" % (path, st.st_size, int(st.st_mtime))).encode("utf-8")).hexdigest()
    d = os.path.join(tempfile.gettempdir(), "fluidificator_vignettes")
    os.makedirs(d, exist_ok=True)
    out = os.path.join(d, key + ".jpg")
    if not os.path.exists(out):
        at = (info["duration"] or 0) * 0.3 if info else 0
        cmd = [FF.ffmpeg, "-hide_banner", "-v", "error", "-ss", "%.2f" % at, "-i", path, "-frames:v", "1", "-vf",
               "scale=320:-2", "-q:v", "5", "-y", out]
        run(cmd, timeout=60)
        if not os.path.exists(out) and at:
            run(cmd[:4] + ["-ss", "0"] + cmd[6:], timeout=60)
    return out if os.path.exists(out) else None


# ───────────────────────────── serveur HTTP ─────────────────────────────
class QuietServer(ThreadingHTTPServer):
    """3.9 : une connexion coupée par le navigateur (onglet fermé, lecture interrompue) n'est pas une erreur du moteur :
    plus de trace d'erreur dans le journal pour cela."""
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        ThreadingHTTPServer.handle_error(self, request, client_address)


class Handler(BaseHTTPRequestHandler):
    server_version = "Fluidificator/" + VERSION
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    # 4.2 : seule la fenêtre du Fluidificator (même origine, 127.0.0.1) est servie. Les pages ouvertes en file://
    # (Atelier Multimédia) ou venant d'ailleurs sont refusées : le Fluidificator n'est plus le moteur de l'atelier.
    def _origin_file(self):
        org = self.headers.get("Origin") or ""
        return org == "null" or org.startswith("file://")

    def _host_ok(self):
        host = (self.headers.get("Host") or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            return False
        org = self.headers.get("Origin")
        if org and (self._origin_file() or urllib.parse.urlparse(org).hostname not in ("127.0.0.1", "localhost")):
            return False
        return True

    def _cors(self):
        return

    def do_OPTIONS(self):
        self.send_response(403)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except ValueError:
            return {}

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, {"error": "refusé"})
        u = urllib.parse.urlparse(self.path)
        qs = dict(urllib.parse.parse_qsl(u.query))
        try:
            if u.path in ("/", "/index.html"):
                return self._send(200, PAGE, "text/html; charset=utf-8")
            if u.path == "/favicon.ico":
                return self._send(204, b"", "image/x-icon")
            if u.path == "/api/ping":
                return self._send(200, {"app": APP_ID, "nom": APP, "autonome": True, "version": VERSION, "pid": os.getpid(),
                                        "ffmpeg": FF.ok, "engine": load_engine(), "cores": os.cpu_count(),
                                        "busy": bool(Q.running)})
            if u.path == "/api/state":
                LAST_PING[0] = time.time()
                return self._send(200, state_dict())
            if u.path == "/api/ls":
                return self._send(200, dict(list_dir(qs.get("path")), places=places()))
            if u.path == "/api/log":
                return self._send(200, {"lines": list(LOG_TAIL)[-200:], "path": LOG_PATH})
            if u.path == "/thumb":
                it = Q.get(qs.get("id", ""))
                if not it or not FF.ok:
                    return self._send(404, b"", "image/jpeg")
                p = thumb_path(it.path, it.info)
                if not p:
                    return self._send(404, b"", "image/jpeg")
                with open(p, "rb") as f:
                    return self._send(200, f.read(), "image/jpeg", {"Cache-Control": "max-age=3600"})
            if u.path == "/media":
                return self._media(qs.get("path", ""))
            return self._send(404, {"error": "introuvable"})
        except ConnectionError:            # + ConnectionAbortedError (WinError 10053)
            pass
        except Exception as e:
            log("GET %s : %s" % (u.path, e))
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    do_HEAD = do_GET

    def _media(self, path):
        path = os.path.abspath(path)
        if path not in Q.media or not os.path.isfile(path):
            return self._send(404, {"error": "fichier non autorisé"})
        size = os.path.getsize(path)
        rng = self.headers.get("Range")
        start, end = 0, size - 1
        code = 200
        if rng:
            m = re.match(r"bytes=(\d*)-(\d*)", rng)
            if m:
                if m.group(1):
                    start = int(m.group(1))
                    if m.group(2):
                        end = min(size - 1, int(m.group(2)))
                elif m.group(2):
                    start = max(0, size - int(m.group(2)))
                code = 206
        if start >= size:
            self.send_response(416)
            self.send_header("Content-Range", "bytes */%d" % size)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        length = end - start + 1
        self.send_response(code)
        ext = os.path.splitext(path)[1].lower()
        self.send_header("Content-Type", {".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/quicktime",
                                          ".webm": "video/webm", ".mkv": "video/x-matroska"}.get(ext, "video/mp4"))
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(length))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Cache-Control", "no-store")
        self._cors()
        self.end_headers()
        if self.command == "HEAD":
            return
        with open(path, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                b = f.read(min(left, 1 << 20))
                if not b:
                    break
                self.wfile.write(b)
                left -= len(b)

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, {"error": "refusé"})
        u = urllib.parse.urlparse(self.path)
        qs = dict(urllib.parse.parse_qsl(u.query))
        try:
            if u.path == "/api/upload":
                return self._upload(qs)
            d = self._json()
            p = u.path
            if p == "/api/add":
                paths = []
                for x in d.get("paths") or []:
                    if os.path.isdir(x):
                        for f in sorted(os.listdir(x), key=natkey):
                            fp = os.path.join(x, f)
                            if (os.path.splitext(f)[1].lower() in VIDEO_EXT and not OUT_RX.search(f)
                                    and not f.startswith(".") and os.path.isfile(fp)):
                                paths.append(fp)
                    else:
                        paths.append(x)
                added = Q.add(paths)
                return self._send(200, {"added": len(added)})
            if p == "/api/pick":
                res = native_pick(folder=bool(d.get("folder")))
                if res is None:
                    return self._send(200, {"ok": False, "unsupported": True})
                if d.get("folder"):
                    return self._send(200, {"ok": True, "paths": res})
                added = Q.add(res)
                return self._send(200, {"ok": True, "added": len(added)})
            if p == "/api/settings":
                for k, v in d.items():
                    if k in DEFAULTS:
                        Q.settings[k] = v
                save_settings(Q.settings)
                return self._send(200, {"ok": True})
            if p == "/api/item":
                it = Q.get(d.get("id", ""))
                if it:
                    for k in ("mode", "start", "end"):
                        if k in d:
                            setattr(it, k, str(d[k]))
                    if str(d.get("defn", "-")) in ("", "720", "source"):     # 4.2.3
                        it.defn = str(d["defn"])
                return self._send(200, {"ok": bool(it)})
            if p == "/api/start":
                if not FF.ok:
                    return self._send(200, {"ok": False, "error": "FFmpeg est introuvable"})
                n = Q.start()
                return self._send(200, {"ok": True, "n": n})
            if p == "/api/cancel":
                Q.cancel(d.get("id"))
                return self._send(200, {"ok": True})
            if p == "/api/pause":                       # 4.3
                return self._send(200, {"ok": Q.pause(bool(d.get("on", True)))})
            if p == "/api/resume":                      # 4.3 : file interrompue → reprendre ou oublier
                return self._send(200, {"ok": True, "n": Q.resume_go(bool(d.get("go", True)))})
            if p == "/api/fin":                         # 4.3 : à la fin de la file
                if d.get("cancel"):
                    Q.fin_cancel.set()
                elif d.get("what") in ("rien", "veille", "eteindre"):
                    Q.fin = d["what"]
                return self._send(200, {"ok": True, "what": Q.fin})
            if p == "/api/locate":                      # 4.3 : fichiers déposés retrouvés sur le disque (sans copie)
                files = [f for f in (d.get("files") or []) if isinstance(f, dict)][:200]
                found = locate_files(files, Q.search_dirs(d.get("dir")))
                added = Q.add([found[i] for i in sorted(found)])
                if found:
                    log("dépôt : %d vidéo%s retrouvée%s sur le disque (aucune copie)" % (
                        len(found), "s" if len(found) > 1 else "", "s" if len(found) > 1 else ""))
                return self._send(200, {"found": [i in found for i in range(len(files))], "added": len(added)})
            if p == "/api/restes":                      # 4.3 : supprimer les fichiers inachevés d'un dossier
                n, freed = remove_leftovers(d.get("path") or "")
                return self._send(200, {"ok": True, "n": n, "freed": freed})
            if p == "/api/remove":
                Q.remove(d.get("id", ""))
                return self._send(200, {"ok": True})
            if p == "/api/move":
                Q.move(d.get("id", ""), int(d.get("dir", 0)))
                return self._send(200, {"ok": True})
            if p == "/api/clear":
                Q.clear_done()
                return self._send(200, {"ok": True})
            if p == "/api/preview":
                Q.make_preview(d.get("id", ""), parse_time(d.get("at")))
                return self._send(200, {"ok": True})
            if p == "/api/preview_cancel":
                if Q.prev_prog:
                    Q.prev_prog.cancel.set()
                Q.preview["state"] = ""
                return self._send(200, {"ok": True})
            if p == "/api/reveal":
                reveal(d.get("path", ""))
                return self._send(200, {"ok": True})
            if p == "/api/open":
                path = d.get("path", "")
                if path in Q.media:
                    open_file(path)
                return self._send(200, {"ok": True})
            if p == "/api/install":
                what = d.get("what")
                if INSTALL.get("state") != "en cours":
                    threading.Thread(target=install_ffmpeg if what == "ffmpeg" else install_engine, daemon=True).start()
                return self._send(200, {"ok": True})
            if p == "/api/gpu_test":
                if GPU.get("state") != "test":
                    threading.Thread(target=gpu_check, args=(True,), daemon=True).start()
                return self._send(200, {"ok": True})
            if p == "/api/retry_ffmpeg":
                FF.refresh()
                if FF.ok:
                    threading.Thread(target=FF.validate, daemon=True).start()
                return self._send(200, {"ok": FF.ok})
            if p == "/api/quit":
                self._send(200, {"ok": True})
                threading.Thread(target=lambda: (time.sleep(0.3), shutdown()), daemon=True).start()
                return
            return self._send(404, {"error": "introuvable"})
        except ConnectionError:            # + ConnectionAbortedError (WinError 10053)
            pass
        except Exception as e:
            log("POST %s : %s" % (u.path, e))
            try:
                self._send(500, {"error": str(e)})
            except Exception:
                pass

    def _upload(self, qs):
        name = os.path.basename(qs.get("name") or "video.mp4").replace("/", "_").replace("\\", "_") or "video.mp4"
        n = int(self.headers.get("Content-Length") or 0)
        d = os.path.join(DATA_DIR, "imports", uuid.uuid4().hex[:8])
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, name)
        left = n
        with open(path, "wb") as f:
            while left > 0:
                b = self.rfile.read(min(left, 1 << 20))
                if not b:
                    break
                f.write(b)
                left -= len(b)
        if left > 0:
            safe_unlink(path)
            return self._send(400, {"error": "transfert incomplet"})
        Q.add([path], uploaded=True)
        return self._send(200, {"ok": True})


def queue_space(items):
    """4.3 — place nécessaire pour tout ce qui reste à traiter, par disque de destination, et place libre.
    short = au moins un disque n'a pas assez de place pour sa part de la file."""
    need, per = 0, {}
    s = Q.settings
    for d in items:
        if d.get("state") not in ("prêt", "attente", "annulé", "erreur") or not d.get("est_size"):
            continue
        diag = d.get("diag") or {}
        if d.get("state") != "attente" and not (d.get("mode") == "forcer" or (d.get("mode") == "auto" and diag.get("need"))):
            continue
        out = s.get("sortie") or (default_out_dir() if d.get("uploaded") else os.path.dirname(d["path"]))
        while out and not os.path.isdir(out) and os.path.dirname(out) != out:
            out = os.path.dirname(out)
        free, dev = disk_free(out)
        need += d["est_size"]
        if free is not None:
            e = per.setdefault(dev, [0, free, out])
            e[0] += d["est_size"]
    short = [e for e in per.values() if e[0] > e[1] - (200 << 20)]
    worst = min(per.values(), key=lambda e: e[1] - e[0]) if per else None
    return dict(need=need, free=(worst[1] if worst else None), short=bool(short), dir=(worst[2] if worst else ""))


def state_dict():
    s = Q.settings
    with Q.lock:
        items = [it.as_dict(s) for it in Q.items]
    pv = dict(Q.preview)
    if Q.prev_prog is not None and pv.get("state") == "en cours":
        pv["pct"] = Q.prev_prog.pct
    enc8 = FF.pick_encoder(s.get("codec", "h264"), 8, s.get("calcul") == "cpu") if FF.validated.is_set() else None
    g, c, plan_label = compute_plan(s.get("calcul", "auto"))
    cur = Q.current
    fin_at = Q.fin_at
    return dict(
        profile=machine_profile(), space=queue_space(items), resume=Q.resume_info(),
        paused=bool(cur and cur.prog and cur.prog.pause.is_set()),
        fin=dict(what=Q.fin, doing=Q.fin_what, left=(max(0, int(round(fin_at - time.time()))) if fin_at else None)),
        version=VERSION, platform="mac" if IS_MAC else ("win" if IS_WIN else "linux"),
        ffmpeg=dict(ok=FF.ok, version=FF.version, path=FF.ffmpeg, validated=FF.validated.is_set()),
        engine=dict(ok=np is not None, version=(cv2.__version__ if cv2 is not None else ""),
                    error=ENGINE_ERR, python=sys.executable),
        install=INSTALL, encoder=dict(name=enc8, label=enc_label(enc8)), cores=os.cpu_count(),
        workers=workers_count(), workers_auto=(max(1, (os.cpu_count() or 2) - 1) if (os.cpu_count() or 2) > 2 else (os.cpu_count() or 2)),
        bench=bool(BENCH.get("q")), settings=s, items=items, running=Q.running,
        gpu=dict(state=GPU.get("state"), name=GPU.get("name"), vendor=GPU.get("vendor"), reason=GPU.get("reason"),
                 faster=GPU.get("faster"), speed=(round(GPU["t_cpu"] / GPU["t_gpu"], 2) if GPU.get("t_gpu") else None)),
        plan=dict(gpu=g, cpu=c, label=plan_label),
        preview=pv, out_default=default_out_dir(),
    )


HTTPD = None


def shutdown():
    log("arrêt demandé")
    try:
        Q.closing = True          # 4.3 : la file en route reste notée sur disque → reprise proposée au prochain lancement
        Q.cancel()
        if Q.prev_prog:
            Q.prev_prog.cancel.set()
    except Exception:
        pass
    time.sleep(0.4)
    try:
        cleanup_active(6.0)
    except Exception:
        pass
    os._exit(0)


def find_port(start=PORT_BASE):
    for port in range(start, start + 40):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)   # 3.7 : comme le serveur — sans quoi
            # les connexions en TIME_WAIT d'un moteur tout juste évincé bloquent le port ~60 s (dérive 8766, 8767…)
            s.bind(("127.0.0.1", port))
            s.close()
            return port
        except OSError:
            continue
    raise RuntimeError("aucun port libre")


def stop_old_instance(port=PORT_BASE):
    """Ferme une ancienne instance de CE Fluidificator (autonome) restée ouverte. 4.2 : rien d'autre n'est touché
    (ni l'Atelier Multimédia, ni les Fluidificator 4.1 et plus anciens, qui vivent sur d'autres ports)."""
    try:
        with urllib.request.urlopen("http://127.0.0.1:%d/api/ping" % port, timeout=1.5) as r:
            d = json.loads(r.read().decode("utf-8"))
        if d.get("app") != APP_ID:
            return None
        if d.get("busy") and os.environ.get("FLUID_REMPLACER") != "1":
            # 4.3 : elle est en plein traitement (fenêtre fermée par mégarde, appli relancée pour voir où elle en
            # est…) → on ne l'arrête surtout pas : sa fenêtre est simplement rouverte
            return "http://127.0.0.1:%d/" % port
        req = urllib.request.Request("http://127.0.0.1:%d/api/quit" % port, data=b"{}", method="POST",
                                     headers={"Content-Type": "application/json", "Origin": "http://127.0.0.1:%d" % port})
        urllib.request.urlopen(req, timeout=2).read()
        log("ancienne instance (pid %s) fermée" % d.get("pid"))
        time.sleep(1.0)
    except Exception:
        pass
    return None


def open_window(url):
    """Ouvre l'interface dans une fenêtre d'appli (Chrome/Edge/Brave), sinon le navigateur par défaut."""
    prof = os.path.join(DATA_DIR, "fenetre")
    cands = []
    if IS_MAC:
        for app in ("Google Chrome", "Microsoft Edge", "Brave Browser", "Chromium", "Vivaldi"):
            for root in ("/Applications", os.path.expanduser("~/Applications")):
                p = os.path.join(root, app + ".app", "Contents", "MacOS", app)
                if os.path.isfile(p):
                    cands.append(p)
    elif IS_WIN:
        for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env)
            if not base:
                continue
            for rel in (r"Google\Chrome\Application\chrome.exe", r"Microsoft\Edge\Application\msedge.exe",
                        r"BraveSoftware\Brave-Browser\Application\brave.exe"):
                p = os.path.join(base, rel)
                if os.path.isfile(p):
                    cands.append(p)
    else:
        for n in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "brave-browser"):
            p = shutil.which(n)
            if p:
                cands.append(p)
    for c in cands:
        try:
            popen([c, "--app=" + url, "--user-data-dir=" + prof, "--no-first-run", "--no-default-browser-check",
                   "--window-size=1440,920", "--autoplay-policy=no-user-gesture-required"],
                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            log("fenêtre :", os.path.basename(c))
            return
        except Exception as e:
            log("fenêtre %s impossible : %s" % (c, e))
    webbrowser_open(url)


def webbrowser_open(url):
    import webbrowser
    try:
        if IS_MAC:
            popen(["open", url])
        else:
            webbrowser.open(url)
        log("navigateur par défaut :", url)
    except Exception as e:
        log("navigateur impossible :", e)


def cleanup_data():
    """Supprime les copies déposées et les aperçus de plus d'un jour."""
    now = time.time()
    for d in glob.glob(os.path.join(DATA_DIR, "imports", "*")):
        try:
            if now - os.path.getmtime(d) > 86400:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass
    for f in glob.glob(os.path.join(DATA_DIR, "apercus", "*.mp4")):
        try:
            if now - os.path.getmtime(f) > 3600:
                os.remove(f)
        except OSError:
            pass


def gui(no_browser=False):
    global Q, HTTPD
    busy_url = stop_old_instance()
    if busy_url:
        log("Fluidificator déjà ouvert et en plein traitement : sa fenêtre est rouverte (%s)" % busy_url)
        if not (no_browser or os.environ.get("APP_NO_BROWSER") == "1"):
            open_window(busy_url)
        print("\n  Fluidificator tourne déjà (traitement en cours) : sa fenêtre a été rouverte.\n  Adresse : %s\n" % busy_url,
              flush=True)
        return
    cleanup_data()
    cleanup_leftovers()
    port = find_port()
    Q = Queue()
    HTTPD = QuietServer(("127.0.0.1", port), Handler)
    HTTPD.daemon_threads = True
    url = "http://127.0.0.1:%d/" % port
    log("═" * 60)
    log("%s %s — %s" % (APP, VERSION, url))
    log("Python %s (%s) · %s %s · %d cœurs" % (platform.python_version(), sys.executable, platform.system(),
                                                platform.machine(), os.cpu_count() or 0))
    log("machine : %s · %.0f Go de mémoire · calcul sur %s" % (machine_profile()["label"], total_ram() / 2.0 ** 30,
                                                            cores_txt(workers_count())))
    if Q.resume:
        log("la session précédente s'est arrêtée en plein travail : %d vidéo(s) à reprendre" % len(Q.resume["items"]))

    def on_signal(signum, frame):           # 4.3 : arrêt du système, terminal fermé → arrêt propre (ou poursuite)
        def act():
            if signum == getattr(signal, "SIGHUP", -1) and Q.running:
                log("terminal fermé pendant un traitement : l'appli continue (bouton « Quitter » pour l'arrêter)")
                return
            log("arrêt demandé par le système (signal %d)" % signum)
            shutdown()
        threading.Thread(target=act, daemon=True).start()
    for name in ("SIGTERM", "SIGHUP", "SIGBREAK"):
        try:
            signal.signal(getattr(signal, name), on_signal)
        except (AttributeError, ValueError, OSError):
            pass
    log("FFmpeg :", FF.ffmpeg or "INTROUVABLE", FF.version)
    log("moteur optique :", ("OpenCV %s · numpy %s" % (cv2.__version__, np.__version__)) if load_engine() else
        "absent (%s)" % ENGINE_ERR)
    if FF.ok:
        threading.Thread(target=FF.validate, daemon=True).start()
    def engine_tasks():
        bench()
        gpu_check()
    if load_engine():
        threading.Thread(target=engine_tasks, daemon=True).start()
    elif os.environ.get("APP_NO_INSTALL") != "1":
        threading.Thread(target=lambda: install_engine() and gpu_check(), daemon=True).start()
    else:
        GPU.update(state="non", reason="moteur optique absent")
        GPU_DONE.set()
    if not FF.ok and os.environ.get("APP_NO_INSTALL") != "1" and (IS_MAC or IS_WIN):
        threading.Thread(target=install_ffmpeg, daemon=True).start()
    if not (no_browser or os.environ.get("APP_NO_BROWSER") == "1"):
        threading.Thread(target=open_window, args=(url,), daemon=True).start()

        def watchdog():
            time.sleep(12)
            if LAST_PING[0] == 0:
                log("aucune fenêtre ne s'est connectée : ouverture du navigateur par défaut")
                webbrowser_open(url)
        threading.Thread(target=watchdog, daemon=True).start()
    if no_browser or os.environ.get("APP_NO_BROWSER") == "1":
        print("\n  Fluidificator %s prêt, sans fenêtre.  Adresse : %s\n  (laissez ce terminal ouvert ; Ctrl+C pour arrêter)\n"
              % (VERSION, url), flush=True)
    else:
        print("\n  Fluidificator est ouvert dans sa fenêtre.  Adresse : %s\n  (laissez ce terminal ouvert — "
              "bouton ⏻ Quitter dans l'appli pour fermer)\n" % url, flush=True)
    try:
        HTTPD.serve_forever()
    except KeyboardInterrupt:
        shutdown()


# ───────────────────────────── banc de mesure complet (4.1.1) ─────────────────────────────
def drift_verdict(first, last, seuil=0.15):
    """4.2.2 : compare la vitesse des réglages par défaut au début et à la fin du banc → (écart relatif, phrase).
    Un PC qui chauffe (ou que l'antivirus / Windows Update occupe) ralentit en cours de banc : les comparaisons
    de la partie 4 ne sont alors pas fiables."""
    if not first or not last:
        return None, "contrôle impossible (un des deux passages a échoué)"
    d = (last - first) / float(first)
    if d <= -seuil:
        return d, ("⚠ le PC a ralenti de %d %% pendant le banc (%.0f puis %.0f i/s au même réglage) : chauffe "
                   "(ventilateur, poussière), antivirus ou Windows Update. Les comparaisons de la partie 4 ne sont pas "
                   "fiables ; relancez le banc PC au repos, ou nettoyez le ventilateur." % (round(-d * 100), first, last))
    if d >= seuil:
        return d, ("⚠ le PC allait %d %% plus vite à la fin du banc (%.0f puis %.0f i/s au même réglage) : une autre "
                   "tâche l'occupait au début. Les comparaisons de la partie 4 ne sont pas fiables." % (
                       round(d * 100), first, last))
    return d, "✓ vitesse stable (%.0f puis %.0f i/s, écart %+d %%)" % (first, last, round(d * 100))


def wrap_txt(txt, width=104, indent="   "):
    out, cur = [], indent
    for w in txt.split():
        if len(cur) + len(w) + 1 > width and cur.strip():
            out.append(cur.rstrip())
            cur = indent
        cur += w + " "
    if cur.strip():
        out.append(cur.rstrip())
    return out


def mesure(seconds=10):
    """Mesure chaque étage sur CETTE machine (décodage, encodeurs, calcul) puis le traitement complet sous plusieurs
    réglages, et dit ce qui limite. Rapport : essais/mesure_<machine>_<date>.txt (lancé par « Mesurer la vitesse »)."""
    import tempfile
    lines = []

    def say(x=""):
        print(x, flush=True)
        lines.append(x)

    def cpu_now():
        try:
            import resource
            a, b = resource.getrusage(resource.RUSAGE_SELF), resource.getrusage(resource.RUSAGE_CHILDREN)
            return a.ru_utime + a.ru_stime + b.ru_utime + b.ru_stime
        except Exception:
            return None

    ncpu = os.cpu_count() or 1
    say("Fluidificator %s — banc de mesure du %s" % (VERSION, time.strftime("%Y-%m-%d %H:%M")))
    say("machine : %s · %s %s · %d cœurs · %.1f Go de mémoire · Python %s" % (
        platform.node(), platform.system(), platform.machine(), ncpu, total_ram() / 2 ** 30, platform.python_version()))
    say("profil : %s · calcul sur %s en réglage automatique" % (machine_profile()["label"], cores_txt(workers_count())))
    if not FF.ok or not load_engine():
        say("✖ FFmpeg ou le moteur optique manque : %s" % (ENGINE_ERR or "FFmpeg introuvable"))
        return 1
    FF.validate()
    say("FFmpeg %s · OpenCV %s · numpy %s" % (FF.version, cv2.__version__, np.__version__))
    gpu_check()
    say("carte graphique : %s" % ("%s, %.0f ms/image contre %.0f sur un cœur%s" % (
        GPU["name"], GPU["t_gpu"] * 1000, GPU["t_cpu"] * 1000, "" if GPU["faster"] else " (plus lente : non utilisée)")
        if GPU.get("state") == "ok" else (GPU.get("reason") or "non utilisée")))
    encs = [n for n in ENC_LADDER["h264"] + ENC_LADDER["hevc"] if FF.working.get(n, {}).get("8")]
    say("encodeurs qui fonctionnent : %s" % ", ".join(encs))
    tmp = tempfile.mkdtemp(prefix="fluid_mesure_")
    t_all = time.time()
    try:
        # 1. vidéo d'essai : 1080p, 30 i/s, panoramique sur une mire texturée (mouvement partout), léger grain
        src = os.path.join(tmp, "essai_1080p30.mp4")
        venc = (["-c:v", "libx264", "-preset", "veryfast", "-crf", "20"] if "libx264" in FF.encoders else
                ["-c:v", "mpeg4", "-q:v", "3"])
        r = run([FF.ffmpeg, "-hide_banner", "-v", "error", "-y", "-f", "lavfi", "-i",
                 "testsrc2=s=2300x1300:r=30:d=%d" % seconds, "-vf",
                 "crop=1920:1080:x='t*30':y='t*14',noise=alls=4:allf=t,format=yuv420p"] + venc +
                ["-g", "60", src], timeout=300)
        if r.returncode != 0 or not os.path.exists(src):
            say("✖ vidéo d'essai impossible : " + r.stderr.decode("utf-8", "replace")[-300:])
            return 1
        info = probe(src)
        fs = 1920 * 1080 * 3 // 2
        say("")
        say("1) DÉCODAGE (1080p, lu par Python comme pendant un traitement)")
        variants = [("logiciel", [])]
        hw = hwdec_args(dict(info, h=2160), "auto")
        if hw:
            variants.append(("matériel " + hw[-1], hw))
        for label, hwa in variants:
            t = time.time()
            p = popen([FF.ffmpeg, "-hide_banner", "-nostdin", "-v", "error"] + hwa + ["-i", src, "-an", "-f", "rawvideo",
                      "-pix_fmt", "yuv420p", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, bufsize=1 << 20)
            n = 0
            while True:
                b = p.stdout.read(fs)
                if not b or len(b) < fs:
                    break
                n += 1
            p.wait()
            say("   %-24s %6.0f i/s" % (label, n / max(time.time() - t, 1e-6)))
        # 2. encodeurs : 3 s d'images brutes à 60 i/s, relues 2 fois
        raw = os.path.join(tmp, "brut.yuv")
        run([FF.ffmpeg, "-hide_banner", "-v", "error", "-y", "-i", src, "-frames:v", "90", "-f", "rawvideo",
             "-pix_fmt", "yuv420p", raw], timeout=120)
        say("")
        say("2) ENCODAGE 1080p60 (seul)")
        g = globals()
        old_speed = g["enc_speed"]
        tests = []
        for n in encs:
            if n in ("libx264", "libx265"):
                tests += [(n, "normal"), (n, "rapide")]
            else:
                tests.append((n, None))
        for n, sp in tests:
            try:
                if sp:
                    g["enc_speed"] = (lambda v: (lambda: v))(sp)
                out = os.path.join(tmp, "enc.mp4")
                t = time.time()
                r = run([FF.ffmpeg, "-hide_banner", "-nostdin", "-v", "error", "-y", "-stream_loop", "1", "-f", "rawvideo",
                         "-pix_fmt", "yuv420p", "-s", "1920x1080", "-r", "60", "-i", raw] + enc_args(n, 1920, 1080, 60) +
                        [out], timeout=300)
                el = time.time() - t
                size = os.path.getsize(out) if os.path.exists(out) else 0
                say("   %-24s %6.0f i/s   %5.1f Mo/min%s" % (enc_label(n) if not sp else "%s %s" % (n, sp), 180 / el,
                    size / 3.0 * 60 / 1e6, "" if r.returncode == 0 else "  ✖ " + r.stderr.decode("utf-8", "replace")[-120:]))
            finally:
                g["enc_speed"] = old_speed
        safe_unlink(raw)
        # 3. calcul seul, sur un cœur
        say("")
        say("3) CALCUL D'UNE IMAGE 1080p SUR UN CŒUR (flux + interpolation)")
        BENCH.clear()
        safe_unlink(os.path.join(DATA_DIR, "banc.json"))
        b = bench()
        for q, v in (b.get("q") or {}).items():
            ms = v["flow"] * 1000 + v["interp_mp"] * 2.0736 * 1000
            say("   %-24s %6.1f ms  → %4.0f images créées/s avec %d processus" % (
                q, ms, 1000.0 / ms * workers_count(), workers_count()))
        # 4. traitement complet
        say("")
        say("4) TRAITEMENT COMPLET 1080p 30 → 60 i/s (%d s de vidéo)" % seconds)
        base = dict(qualite="equilibree", fps="60", calcul="auto", antifigees="oui", recalage="oui")
        runs = [("réglages par défaut", {}, None),
                ("tous les cœurs (%d)" % ncpu, dict(_workers=ncpu), None),
                ("transport classique", {}, "FLUID_NO_SHM"),
                ("décodage logiciel", dict(_sw_dec=True), None),
                ("encodeur logiciel", dict(_sw_enc=True), None),
                ("qualité Rapide", dict(qualite="rapide"), None)]
        if GPU.get("state") == "ok":
            runs.append(("carte graphique imposée", dict(calcul="gpu"), None))
        if machine_profile()["perf"]:                                        # 4.3 : Mac Apple Silicon
            runs.append(("cœurs rapides seuls (%d)" % machine_profile()["perf"], dict(_workers=machine_profile()["perf"]), None))
        runs.append(("définition 720p", dict(definition="720"), None))       # 4.2.3 : ce que gagne l'option 720p
        runs.append(("défaut, contrôle final", {}, None))                    # 4.2.2 : le PC a-t-il ralenti ?
        best, speeds = None, {}
        for label, o, env in runs:
            if env:
                os.environ[env] = "1"
            prog = Progress()
            dst = os.path.join(tmp, "sortie.mp4")
            c0, t = cpu_now(), time.time()
            try:
                process(info, dst, dict(base, **o), prog)
                el = time.time() - t
                st = prog.stats or {}
                c1 = cpu_now()
                cpu = (" · processeur occupé à %d %%" % (100 * (c1 - c0) / el / ncpu)) if c0 is not None else ""
                fps = prog.done_frames / el
                say("   %-24s %6.0f i/s  (%.1f× le temps réel)%s" % (label, fps, fps / 60.0, cpu))
                say("   %-24s %s · %s · %s" % ("", st.get("calcul"), enc_label(st.get("encoder")), st.get("transport")))
                say("   %-24s ce qui limite : %s" % ("", st.get("goulot")))
                speeds[label] = fps
                if label not in ("défaut, contrôle final", "définition 720p") and (best is None or fps > best[1]):
                    best = (label, fps)
            except Exception as e:
                say("   %-24s ✖ %s" % (label, str(e)[:200]))
            finally:
                if env:
                    os.environ.pop(env, None)
                safe_unlink(dst)
        say("")
        say("5) STABILITÉ DE LA MACHINE")
        drift, verdict = drift_verdict(speeds.get("réglages par défaut"), speeds.get("défaut, contrôle final"))
        for ln in wrap_txt(verdict):
            say(ln)
        say("")
        if best:
            say("le plus rapide : %s, %.0f i/s%s" % (best[0], best[1],
                "  (à confirmer : vitesse instable)" if drift is not None and abs(drift) >= 0.15 else ""))
        a, b = speeds.get("réglages par défaut"), speeds.get("définition 720p")
        if a and b:
            say("option 720p : %.0f i/s contre %.0f en 1080p, soit %.1f× plus vite%s" % (
                b, a, b / a, " (proposée sur ce PC à 2 cœurs pour les vidéos 1080p)" if cpu_faible() else ""))
        say("durée du banc : %s" % fmt_dur(time.time() - t_all))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        for d in (os.path.join(APP_DIR, "essais"), DATA_DIR):
            try:
                os.makedirs(d, exist_ok=True)
                path = os.path.join(d, "mesure_%s_%s.txt" % (re.sub(r"[^\w.-]+", "_", platform.node())[:40] or "machine",
                                                             time.strftime("%Y%m%d_%H%M")))
                with open(path, "w", encoding="utf-8") as f:
                    f.write("\n".join(lines) + "\n")
                print("\nRapport enregistré : " + path, flush=True)
                break
            except OSError:
                continue
    return 0


# ───────────────────────────── ligne de commande ─────────────────────────────
def cli(args):
    global QUIET
    if not FF.ok:
        print("FFmpeg est introuvable. Mac : brew install ffmpeg · Windows : winget install Gyan.FFmpeg")
        return 2
    if args.installer_moteur:
        return 0 if install_engine() else 1
    QUIET = True
    if args.mesure:
        return mesure()
    FF.validate()
    if args.calcul != "cpu":
        gpu_check(force=args.sonde_gpu)
        if GPU["state"] == "ok":
            print("Carte graphique : %s — %.0f ms/image (un cœur : %.0f ms)%s" % (
                GPU["name"], GPU["t_gpu"] * 1000, GPU["t_cpu"] * 1000, "" if GPU["faster"] else " → plus lente, non utilisée en auto"))
        else:
            print("Carte graphique non utilisée :", GPU["reason"])
        if args.sonde_gpu and not args.videos:
            return 0
    else:
        GPU_DONE.set()
    if args.bench:
        BENCH.clear()
        safe_unlink(os.path.join(DATA_DIR, "banc.json"))
        b = bench()
        for q, v in (b.get("q") or {}).items():
            print("%-10s flux %.1f ms/image · interpolation %.1f ms/Mpx" % (q, v["flow"] * 1000, v["interp_mp"] * 1000))
        print("processus de calcul :", workers_count())
        return 0
    if not load_engine():
        print("⚠ moteur optique absent (%s) → mode secours FFmpeg. Installez-le : python3 %s --installer-moteur"
              % (ENGINE_ERR, os.path.basename(__file__)))
    else:
        bench()
    opt = dict(DEFAULTS)
    opt.update(fps=args.fps, qualite=args.qualite, definition=args.definition, codec=args.codec, image=args.image,
               antifigees=args.antifigees, calcul=args.calcul, start=args.debut, end=args.fin,
               pistes=args.pistes, recalage=args.recalage)
    print("Calcul :", compute_plan(args.calcul)[2])
    files = []
    for v in args.videos:
        if os.path.isdir(v):
            files += [os.path.join(v, f) for f in sorted(os.listdir(v), key=natkey)
                      if os.path.splitext(f)[1].lower() in VIDEO_EXT and not OUT_RX.search(f)]
        else:
            files.append(v)
    rc = 0
    for f in files:
        try:
            info = probe(f)
        except Exception as e:
            print("✖ %s : %s" % (f, e))
            rc = 1
            continue
        diag = analyze(info)
        print("● %s — %dx%d · %s i/s · %s" % (info["name"], info["dw"], info["dh"], fps_txt(diag["fps"]),
                                             fmt_dur(info["duration"])))
        print("  Diagnostic :", diag["verdict"])
        if args.analyse:
            continue
        if not diag["need"] and not args.forcer:
            print("  → ignorée (ajoutez --forcer pour la traiter quand même)")
            continue
        o = dict(opt, src_fps=diag["fps"], cadence=diag.get("cadence_ratio"),
                 fps_out=auto_target(diag["fps"], args.fps, diag["ntsc"]))
        fps = float(o.get("fps_out") or auto_target(diag["fps"], args.fps))
        outdir = args.sortie or os.path.dirname(os.path.abspath(f))
        os.makedirs(outdir, exist_ok=True)
        dst = unique_path(os.path.join(outdir, "%s_fluide%d.mp4" % (os.path.splitext(info["name"])[0], round(fps))))
        prog = Progress()
        res = {}

        def work():
            try:
                res["ok"] = process(info, dst, o, prog)
            except BaseException as e:  # noqa
                res["err"] = e
        t = threading.Thread(target=work, daemon=True)
        t.start()
        try:
            while t.is_alive():
                t.join(0.5)
                eta = (" · reste " + fmt_dur(prog.eta)) if prog.eta else ""
                sys.stdout.write("\r  %5.1f %% · %.0f i/s · ×%.2f temps réel%s     " % (
                    prog.pct * 100, prog.fps, prog.speed, eta))
                sys.stdout.flush()
        except KeyboardInterrupt:
            prog.cancel.set()
            t.join(30)
            cleanup_active(2.0)
            print("\n  annulé")
            return 130
        print()
        if "err" in res:
            print("  ✖ échec :", res["err"])
            rc = 1
        else:
            dst = res.get("ok") or dst
            st = prog.stats
            if "interp" in st:
                print("  ✔ %s (%s) — %d images dont %d interpolées, %d images figées retirées%s — calcul %s — encodeur %s" % (
                    dst, fmt_dur(st.get("seconds")), st.get("out_frames", 0), st.get("interp", 0), st.get("dups", 0),
                    (", cadence d'origine %s i/s retrouvée (%d images recalées)" % (fps_txt(st["cadence"]), st.get("recale", 0)))
                    if st.get("cadence") else "", st.get("calcul", "?"), enc_label(st.get("encoder"))))
                for x in st.get("avert") or []:
                    print("    ⚠ " + x)
            else:
                print("  ✔ %s (%s, mode secours) — encodeur %s" % (dst, fmt_dur(st.get("seconds")),
                                                                enc_label(st.get("encoder"))))
    return rc


def main():
    mp.freeze_support()
    for st in (sys.stdout, sys.stderr):        # consoles Windows non UTF-8 : jamais de plantage sur ✔ ⚠ é
        try:
            st.reconfigure(errors="replace")
        except Exception:
            pass
    ap = argparse.ArgumentParser(prog="fluidificator", description="Fluidificator %s — supprime les saccades des "
                                                                  "vidéos et les passe à 50/60 i/s." % VERSION)
    ap.add_argument("videos", nargs="*", help="fichiers ou dossiers à traiter")
    ap.add_argument("--gui", nargs="?", const=True, help="ouvrir l'interface (défaut sans argument)")
    ap.add_argument("--navigateur", action="store_true", help="ne pas ouvrir de fenêtre automatiquement")
    ap.add_argument("--fps", default="auto", help="cadence de sortie : auto, source, 30, 50, 60, 120…")
    ap.add_argument("--qualite", default="equilibree", choices=list(QUALITY), help="précision du mouvement")
    ap.add_argument("--definition", default="source", help="source, 2160, 1440, 1080, 720")
    ap.add_argument("--codec", default="h264", choices=["h264", "hevc"])
    ap.add_argument("--image", default="standard", choices=["standard", "haute"], help="débit d'encodage")
    ap.add_argument("--antifigees", default="oui", choices=["oui", "non"], help="retirer les images figées")
    ap.add_argument("--recalage", default="oui", choices=["oui", "non"],
                    help="recaler les images sur leur cadence d'origine quand elles sont répétées selon un motif régulier")
    ap.add_argument("--pistes", default="toutes", choices=["toutes", "principale"],
                    help="toutes : garder toutes les pistes son, les sous-titres texte et les chapitres ; "
                         "principale : première piste son seulement")
    ap.add_argument("--debut", help="début de l'extrait (s ou m:ss)")
    ap.add_argument("--fin", help="fin de l'extrait (s ou m:ss)")
    ap.add_argument("--sortie", help="dossier de sortie (défaut : à côté de l'original)")
    ap.add_argument("--analyse", action="store_true", help="diagnostic seul")
    ap.add_argument("--forcer", action="store_true", help="traiter même les vidéos déjà fluides")
    ap.add_argument("--calcul", default="auto", choices=["auto", "cpu", "gpu"],
                    help="auto : carte graphique si elle accélère, sinon processeur ; cpu : processeur seul "
                         "(aucune accélération matérielle) ; gpu : carte graphique")
    ap.add_argument("--cpu", action="store_true", help="raccourci de --calcul cpu")
    ap.add_argument("--coeurs", default="auto",
                    help="processus de calcul : auto (tous les cœurs sauf un ; les 2 sur un PC à 2 cœurs), un nombre, ou "
                         "« rapides » (Mac Apple Silicon : cœurs rapides seulement)")
    ap.add_argument("--sonde-gpu", action="store_true", help="(re)tester la carte graphique")
    ap.add_argument("--bench", action="store_true", help="mesurer la vitesse du moteur")
    ap.add_argument("--mesure", action="store_true", help="banc de mesure complet de cette machine (rapport dans essais/)")
    ap.add_argument("--installer-moteur", action="store_true", help="installer numpy + OpenCV")
    args = ap.parse_args()
    if args.cpu:
        args.calcul = "cpu"
    if str(args.coeurs).strip().lower() not in ("", "auto"):
        WORKERS_FORCED[0] = args.coeurs
    if args.sonde_gpu and os.environ.get("FLUID_SONDE_CHILD") == "1":
        try:
            res = gpu_sonde()
        except Exception as e:
            res = dict(ok=False, reason="%s: %s" % (type(e).__name__, e))
        print("SONDE_GPU " + json.dumps(res), flush=True)
        sys.exit(0)
    FF.refresh()
    if args.videos or args.bench or args.installer_moteur or args.sonde_gpu or args.mesure:
        sys.exit(cli(args))
    gui(no_browser=args.navigateur)


if __name__ == "__main__":
    main()
