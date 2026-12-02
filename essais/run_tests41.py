#!/usr/bin/env python3
"""Suite d'essais du Fluidificator 4.3.4 (ligne de commande + serveur local).

    python3 run_tests41.py [chemin/vers/fluidificator.py] [filtre]      ("" pour le chemin par défaut : ../fluidificator.py)
    filtre : texte que le nom de l'essai doit contenir ; plusieurs filtres séparés par | (« 4.1|4.2 »)

Fabrique ses vidéos d'essai (gen.py, vérité terrain) dans ./t720, lance les traitements dans un dossier de
données jetable et vérifie les résultats (ffprobe, PSNR contre la vérité). Code de sortie 0 si tout passe."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
FLUID = os.path.abspath(sys.argv[1]) if len(sys.argv) > 1 and sys.argv[1] else next(
    (p for p in (os.path.join(HERE, "..", "fluidificator.py"), os.path.join(HERE, "..", "..", "..", "moteur", "fluidificator.py"),
                 os.path.join(HERE, "fluidificator.py"))
     if os.path.isfile(p)), os.path.join(HERE, "fluidificator.py"))
FLUID = os.path.abspath(FLUID)
ONLY = [x for x in (sys.argv[2] if len(sys.argv) > 2 else "").split("|") if x]     # 4.3 : plusieurs filtres, séparés par |
T = os.path.join(HERE, "t720")
WORK = tempfile.mkdtemp(prefix="fluid_essais_")
ENV = dict(os.environ, XDG_DATA_HOME=os.path.join(WORK, "data"), APP_NO_BROWSER="1", APP_NO_INSTALL="1",
           FLUID_NOTIFY_MIN="99999")
sys.path.insert(0, HERE)
import psnr as PS  # noqa: E402
import numpy as np  # noqa: E402

RES = []


def sh(cmd, **kw):
    return subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **kw)


def ff(*a):
    r = sh(["ffmpeg", "-v", "error", "-y"] + list(a))
    assert r.returncode == 0, r.stdout.decode()[-600:]


def probe(p):
    r = subprocess.run(["ffprobe", "-v", "error", "-print_format", "json", "-show_format", "-show_streams",
                        "-show_chapters", p], stdout=subprocess.PIPE)
    return json.loads(r.stdout.decode() or "{}")


def fluid(src, *args, env=None, out=None):
    out = out or os.path.join(WORK, "out_%d" % len(os.listdir(WORK)))
    os.makedirs(out, exist_ok=True)
    r = sh([sys.executable, FLUID, src, "--calcul", "cpu", "--sortie", out] + list(args), env=env or ENV)
    txt = r.stdout.decode("utf-8", "replace").replace("\r", "\n")
    files = sorted(f for f in os.listdir(out) if f.endswith(".mp4"))
    return txt, (os.path.join(out, files[-1]) if files else None), r.returncode


def test(name):
    def deco(fn):
        if ONLY and not any(x in name for x in ONLY):
            return fn
        t = time.time()
        try:
            msg = fn() or ""
            RES.append((True, name, msg, time.time() - t))
            print("  ✔ %-46s %s (%.0f s)" % (name, msg, time.time() - t), flush=True)
        except Exception as e:  # noqa
            RES.append((False, name, "%s: %s" % (type(e).__name__, e), time.time() - t))
            print("  ✖ %-46s %s: %s" % (name, type(e).__name__, str(e)[:700]), flush=True)
        return fn
    return deco


def need_media():
    if not os.path.exists(os.path.join(T, "cap24in60.mp4")):
        print("fabrication des vidéos d'essai…", flush=True)
        r = sh([sys.executable, os.path.join(HERE, "gen.py"), T, "1280", "720", "4"])
        assert r.returncode == 0, r.stdout.decode()[-500:]


def truth(name):
    return os.path.join(T, name + ".mp4")


def psnr(out, ref):
    return PS.compare(out, truth(ref))


need_media()
print("Fluidificator testé :", FLUID)


# ───────────── qualité contre la vérité terrain ─────────────
def quality(src, ref, fps, mini, p5min, *args):
    txt, out, rc = fluid(truth(src), "--fps", fps, "--forcer", *args)
    assert rc == 0 and out, txt[-500:]
    m, p5, mn, shift, na, nb = psnr(out, ref)
    assert m >= mini and p5 >= p5min, "PSNR %.2f dB (5e centile %.2f) < %.1f / %.1f\n%s" % (m, p5, mini, p5min, txt[-300:])
    return "%.1f dB (p5 %.1f)" % (m, p5), txt


@test("30 → 60 i/s (interpolation simple)")
def _():
    return quality("src30", "verite60", "60", 37.0, 34.0)[0]


@test("25 → 60 i/s")
def _():
    return quality("src25", "verite60", "60", 35.8, 33.5)[0]


@test("capture 50 i/s dans 60 → 60 (cadence retrouvée)")
def _():
    m, txt = quality("cap50in60", "verite60", "60", 37.3, 36.0)
    assert "50 i/s d'origine" in txt and "cadence d'origine 50 i/s retrouvée" in txt, txt[-400:]
    return m


@test("capture 50 dans 60 → auto = 50 i/s, images d'origine")
def _():
    txt, out, rc = fluid(truth("cap50in60"))
    assert rc == 0 and out and out.endswith("_fluide50.mp4"), txt[-400:]
    m, p5, mn, *_ = psnr(out, "verite50")
    assert m > 39 and p5 > 38.5, (m, p5)
    assert "dont 0 interpolées" in txt, txt[-300:]
    return "%.1f dB (p5 %.1f), aucune image inventée" % (m, p5)


@test("capture 25 i/s dans 30 → 60")
def _():
    return quality("cap25in30", "verite60", "60", 35.8, 33.5)[0]


@test("capture 25 i/s dans 60 → 60")
def _():
    return quality("cap25in60", "verite60", "60", 35.8, 33.5)[0]


@test("film 24 i/s dans 60 (3:2) → 60")
def _():
    return quality("cap24in60", "verite60", "60", 35.6, 33.0)[0]


@test("30 i/s doublé dans 60 → 60")
def _():
    return quality("cap30in60", "verite60", "60", 37.0, 34.0)[0]


@test("recalage désactivé (--recalage non) : comme la 3.9")
def _():
    txt, out, rc = fluid(truth("cap50in60"), "--fps", "60", "--forcer", "--recalage", "non")
    assert rc == 0 and out
    m = psnr(out, "verite60")[0]
    assert 26 < m < 31, m
    return "%.1f dB (saccade de capture conservée, comme attendu)" % m


@test("transport classique (FLUID_NO_SHM=1) : même résultat")
def _():
    a = fluid(truth("cap25in30"), "--fps", "60", "--forcer")[1]
    b = fluid(truth("cap25in30"), "--fps", "60", "--forcer", env=dict(ENV, FLUID_NO_SHM="1"))[1]
    A, B = PS.frames(a), PS.frames(b)
    assert len(A) == len(B)
    d = max(float(abs(A[i] - B[i]).max()) for i in range(len(A)))
    assert d <= 1.0, d
    return "%d images identiques" % len(A)


@test("mémoire partagée en panne (erreur, puis blocage) : repli automatique")
def _():
    out = []
    for mode in ("erreur", "bloque"):
        txt, o, rc = fluid(truth("cap25in30"), "--fps", "60", "--forcer", env=dict(ENV, FLUID_TEST_SHM=mode, FLUID_WATCHDOG="2"))
        assert rc == 0 and o, txt[-400:]
        m = psnr(o, "verite60")[0]
        assert m > 35.8, (mode, m)
        log = open(os.path.join(os.path.dirname(FLUID), "fluidificator.log"), encoding="utf-8").read().splitlines()[-6:]
        assert any("transport classique" in x for x in log), log
        out.append("%s %.1f dB" % (mode, m))
    return " · ".join(out)


@test("qualités rapide / max / propre")
def _():
    r = []
    for q, mini in (("rapide", 36.0), ("max", 36.5), ("propre", 37.5)):
        txt, out, rc = fluid(truth("src30"), "--fps", "60", "--forcer", "--qualite", q)
        assert rc == 0 and out, txt[-300:]
        m = psnr(out, "verite60")[0]
        assert m >= mini, (q, m)
        r.append("%s %.1f" % (q, m))
    return " · ".join(r) + " dB"


# ───────────── coupes, plans fixes, extraits ─────────────
@test("changements de plan : aucune image mélangée")
def _():
    src = os.path.join(WORK, "coupes.mp4")
    lst = os.path.join(WORK, "c.txt")
    parts = []
    # quatre plans vraiment différents (comme dans une vraie vidéo, un changement de plan change bien plus l'image
    # que le mouvement) : scène d'essai adoucie, mire animée, la scène en négatif, mire classique
    for i, inp in enumerate((["-ss", "0", "-i", truth("src30"), "-vf", "gblur=sigma=5,format=yuv420p"],
                             ["-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30", "-vf", "format=yuv420p"],
                             ["-ss", "2", "-i", truth("src30"), "-vf", "negate,gblur=sigma=5,format=yuv420p"],
                             ["-f", "lavfi", "-i", "testsrc=s=1280x720:r=30", "-vf", "format=yuv420p"])):
        p = os.path.join(WORK, "p%d.mp4" % i)
        ff(*(inp + ["-frames:v", "30", "-an", "-c:v", "libx264", "-crf", "12", p]))
        parts.append(p)
    open(lst, "w").write("".join("file '%s'\n" % p for p in parts))
    ff("-f", "concat", "-safe", "0", "-i", lst, "-c", "copy", src)
    txt, out, rc = fluid(src, "--fps", "60", "--forcer")
    assert rc == 0 and out, txt[-400:]
    A, S = PS.frames(out), PS.frames(src)
    assert abs(len(A) - 2 * len(S)) <= 2, (len(A), len(S))
    bad = []
    for cutf in (30, 60, 90):                 # image source après laquelle le plan change
        for k in (2 * cutf - 2, 2 * cutf - 1, 2 * cutf):
            best = max(PS.psnr(A[k], S[j]) for j in (cutf - 1, cutf))
            if best < 30:                     # ni l'une ni l'autre : image mélangée
                bad.append((k, round(best, 1)))
    assert not bad, "images mélangées aux coupes : %s" % bad
    log = open(os.path.join(os.path.dirname(FLUID), "fluidificator.log"), encoding="utf-8").read().splitlines()[-1]
    assert "3 coupes" in log, log
    return "3 coupes reconnues, images nettes de part et d'autre"


@test("départ en plein mouvement rapide (bogue 3.9 des « fausses coupes »)")
def _():
    txt, out, rc = fluid(truth("src30"), "--fps", "60", "--forcer", "--fin", "1.2")
    assert rc == 0 and out
    A, B = PS.frames(out), PS.frames(truth("verite60"))
    v = [PS.psnr(A[i], B[i]) for i in range(1, 60, 2)]
    assert min(v) > 31, min(v)
    return "images créées dès la 1re paire (min %.1f dB ; 18 dB en 3.9)" % min(v)


@test("plan fixe au milieu + cadence 50 dans 60")
def _():
    src = os.path.join(WORK, "fixe.mp4")
    # 1,5 s animée, 1 s figée (image répétée), 1 s animée
    ff("-i", truth("cap50in60"), "-filter_complex",
       "[0:v]trim=0:1.5,setpts=PTS-STARTPTS[a];[0:v]trim=1.5:1.52,setpts=PTS-STARTPTS,loop=59:1:0,setpts=N/60/TB[b];"
       "[0:v]trim=1.5:2.5,setpts=PTS-STARTPTS[c];[a][b][c]concat=n=3:v=1,format=yuv420p[v]", "-map", "[v]", "-r", "60",
       "-c:v", "libx264", "-crf", "12", src)
    txt, out, rc = fluid(src, "--fps", "60", "--forcer")
    assert rc == 0 and out, txt[-400:]
    n = int(probe(out)["streams"][0]["nb_frames"])
    assert abs(n - 210) <= 3, n
    A, B = PS.frames(out), PS.frames(truth("verite60"))
    v1 = [PS.psnr(A[i], B[i]) for i in range(10, 80)]
    v3 = [max(PS.psnr(A[i], B[i - 60 + s]) for s in (-1, 0, 1)) for i in range(165, 200)]
    # après la pause, le motif repart avec une autre phase : quelques images le temps de le retrouver
    assert min(v1) > 34 and min(v3) > 31 and sum(v3) / len(v3) > 35.5, (min(v1), min(v3), sum(v3) / len(v3))
    return "avant %.1f dB, après la pause %.1f dB (min)" % (min(v1), min(v3))


@test("extrait (--debut / --fin) avec son")
def _():
    txt, out, rc = fluid(truth("src30"), "--fps", "60", "--forcer", "--debut", "1", "--fin", "2.5")
    assert rc == 0 and out
    p = probe(out)
    v = [s for s in p["streams"] if s["codec_type"] == "video"][0]
    a = [s for s in p["streams"] if s["codec_type"] == "audio"]
    assert abs(int(v["nb_frames"]) - 90) <= 2 and a and abs(float(a[0]["duration"]) - 1.5) < 0.15, (v["nb_frames"], a)
    m = PS.compare(out, truth("verite60"), 60)[0]
    assert m > 36, m
    return "90 images, son 1,5 s, %.1f dB" % m


# ───────────── pistes, sous-titres, chapitres ─────────────
def make_multi():
    src = os.path.join(WORK, "multi.mkv")
    if os.path.exists(src):
        return src
    srt = os.path.join(WORK, "s.srt")
    open(srt, "w").write("1\n00:00:00,500 --> 00:00:01,500\nBonjour\n\n2\n00:00:02,000 --> 00:00:03,000\nFluide !\n")
    meta = os.path.join(WORK, "m.txt")
    open(meta, "w").write(";FFMETADATA1\ntitle=Essai Fluidificator\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=2000\n"
                          "title=Début\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=2000\nEND=4000\ntitle=Fin\n")
    ff("-i", truth("src25"), "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=48000", "-i", srt, "-i", meta,
       "-map", "0:v", "-map", "0:a", "-map", "1:a", "-map", "2:s", "-map_metadata", "3", "-map_chapters", "3",
       "-c:v", "copy", "-c:a:0", "copy", "-c:a:1", "libvorbis", "-c:s", "srt", "-metadata:s:a:0", "language=fra",
       "-metadata:s:a:1", "language=eng", "-metadata:s:s:0", "language=fra", "-shortest", "-t", "4", src)
    return src


@test("MKV : 2 pistes son + sous-titres + chapitres + titre conservés")
def _():
    txt, out, rc = fluid(make_multi(), "--forcer")
    assert rc == 0 and out, txt[-500:]
    p = probe(out)
    kinds = [s["codec_type"] for s in p["streams"]]
    au = [s for s in p["streams"] if s["codec_type"] == "audio"]
    assert kinds.count("audio") == 2 and kinds.count("subtitle") == 1, kinds
    assert [s["codec_name"] for s in au] == ["aac", "aac"], [s["codec_name"] for s in au]
    assert [(s.get("tags") or {}).get("language") for s in au] == ["fra", "eng"]
    assert len(p.get("chapters") or []) == 2 and (p["format"].get("tags") or {}).get("title") == "Essai Fluidificator"
    return "2 sons (fra, eng), 1 sous-titre, 2 chapitres, titre"


@test("--pistes principale : une seule piste son")
def _():
    txt, out, rc = fluid(make_multi(), "--forcer", "--pistes", "principale")
    assert rc == 0 and out
    p = probe(out)
    kinds = [s["codec_type"] for s in p["streams"]]
    assert kinds.count("audio") == 1 and "subtitle" not in kinds and not p.get("chapters"), kinds
    return "1 son, ni sous-titre ni chapitre"


# ───────────── robustesse ─────────────
@test("source tronquée : résultat partiel signalé")
def _():
    src = os.path.join(WORK, "tronque.mkv")
    full = os.path.join(WORK, "plein.mkv")
    ff("-i", truth("src30"), "-c", "copy", full)
    data = open(full, "rb").read()
    open(src, "wb").write(data[:int(len(data) * 0.45)])
    txt, out, rc = fluid(src, "--fps", "60", "--forcer")
    assert rc == 0 and out, txt[-500:]
    assert "s'arrête à" in txt, txt[-500:]
    n = int(probe(out)["streams"][0].get("nb_frames") or 0)
    assert 60 < n < 200, n
    return "%d images produites, avertissement affiché" % n


@test("fichier illisible : erreur claire, rien de laissé")
def _():
    src = os.path.join(WORK, "faux.mp4")
    open(src, "wb").write(os.urandom(200000))
    txt, out, rc = fluid(src, "--forcer")
    assert rc != 0 and out is None and "✖" in txt, txt[-300:]
    return "refusé proprement"


@test("disque trop petit : refus avant de commencer")
def _():
    sys.path.insert(0, os.path.dirname(FLUID))
    import importlib
    F = importlib.import_module(os.path.splitext(os.path.basename(FLUID))[0])
    try:
        F.check_space(os.path.join(WORK, "x.mp4"), 10 ** 15)
    except RuntimeError as e:
        assert "espace disque insuffisant" in str(e)
        F.check_space(os.path.join(WORK, "x.mp4"), 1000)
        return str(e)[:60]
    raise AssertionError("pas de refus")


@test("HEVC 10 bits : 10 bits conservés")
def _():
    src = os.path.join(WORK, "hevc10.mp4")
    ff("-i", truth("src30"), "-t", "2", "-c:v", "libx265", "-preset", "ultrafast", "-crf", "16", "-pix_fmt",
       "yuv420p10le", "-x265-params", "log-level=error", "-tag:v", "hvc1", "-c:a", "copy", src)
    txt, out, rc = fluid(src, "--fps", "60", "--forcer", "--codec", "hevc")
    assert rc == 0 and out, txt[-400:]
    v = probe(out)["streams"][0]
    assert v["codec_name"] == "hevc" and "10" in v["pix_fmt"], v["pix_fmt"]
    m = PS.compare(out, truth("verite60"))[0]
    assert m > 35, m
    return "%s, %.1f dB" % (v["pix_fmt"], m)


@test("entrelacé 25i → 50 i/s")
def _():
    src = os.path.join(WORK, "entrelace.ts")
    ff("-i", truth("verite50"), "-t", "3", "-vf", "interlace,format=yuv420p", "-c:v", "mpeg2video", "-flags",
       "+ilme+ildct", "-b:v", "12M", "-c:a", "mp2", src)
    txt, out, rc = fluid(src)
    assert rc == 0 and out and out.endswith("_fluide50.mp4"), txt[-400:]
    v = probe(out)["streams"][0]
    assert v.get("field_order", "progressive") == "progressive" and abs(int(v["nb_frames"]) - 150) <= 4, v
    return "%s images progressives" % v["nb_frames"]


@test("cadence variable avec images perdues")
def _():
    src = os.path.join(WORK, "vfr.mkv")
    ff("-i", truth("verite60"), "-vf", "select='not(eq(mod(n,7),3))*not(eq(mod(n,23),11))',format=yuv420p", "-vsync", "vfr",
       "-an", "-c:v", "libx264", "-crf", "12", src)
    txt, out, rc = fluid(src, "--fps", "60", "--forcer")
    assert rc == 0 and out, txt[-400:]
    m, p5, *_ = psnr(out, "verite60")
    assert m > 37 and p5 > 33.5, (m, p5)
    return "%.1f dB (p5 %.1f)" % (m, p5)


@test("doublons au hasard (jeu qui saccade) : pas de faux recalage")
def _():
    src = os.path.join(WORK, "hasard.mp4")
    import random
    random.seed(5)
    idx = set(random.sample(range(10, 230), 26))
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", truth("verite60"), "-f", "rawvideo", "-pix_fmt", "yuv420p", "pipe:1"],
                       stdout=subprocess.PIPE)
    fs = 1280 * 720 * 3 // 2
    fr = [r.stdout[i * fs:(i + 1) * fs] for i in range(len(r.stdout) // fs)]
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "yuv420p", "-video_size", "1280x720",
                          "-framerate", "60", "-i", "pipe:0", "-c:v", "libx264", "-crf", "12", src], stdin=subprocess.PIPE)
    for i in range(len(fr)):
        p.stdin.write(fr[i - 1] if i in idx else fr[i])       # image figée : la précédente est répétée
    p.stdin.close()
    p.wait()
    txt, out, rc = fluid(src, "--fps", "60", "--forcer")
    assert rc == 0 and out, txt[-400:]
    assert "cadence d'origine" not in txt, txt[-300:]
    m, p5, *_ = psnr(out, "verite60")
    assert m > 38, m
    return "%.1f dB, horodatages du fichier conservés" % m


@test("annulation : fichiers et mémoire partagée nettoyés")
def _():
    out = os.path.join(WORK, "annule")
    os.makedirs(out, exist_ok=True)
    before = set(os.listdir("/dev/shm")) if os.path.isdir("/dev/shm") else set()
    p = subprocess.Popen([sys.executable, FLUID, truth("src30"), "--fps", "120", "--forcer", "--qualite", "propre",
                          "--calcul", "cpu", "--sortie", out], env=ENV, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(6)
    import signal
    p.send_signal(signal.SIGINT)
    p.wait(timeout=40)
    time.sleep(1)
    left = os.listdir(out)
    after = set(os.listdir("/dev/shm")) if os.path.isdir("/dev/shm") else set()
    assert not left, left
    assert not [x for x in after - before if x.startswith("psm_")], after - before
    return "code %d, rien de laissé" % p.returncode


# ───────────── 4.1 : robustesse ─────────────
@test("4.1 · processus de calcul tué : relancé avec moins de cœurs")
def _():
    flag = os.path.join(WORK, "flag_worker")
    txt, o, rc = fluid(truth("cap25in30"), "--fps", "60", "--forcer", env=dict(ENV, FLUID_TEST_WORKER="mort:" + flag))
    assert rc == 0 and o and os.path.exists(flag), txt[-400:]
    m = psnr(o, "verite60")[0]
    assert m > 35.8, m
    log = open(os.path.join(os.path.dirname(FLUID), "fluidificator.log"), encoding="utf-8").read().splitlines()[-8:]
    assert any("processus de calcul arrêté" in x for x in log), log
    return "%.1f dB après repli" % m


@test("4.1 · décodeur ou encodeur bloqués : arrêt net, rien de laissé")
def _():
    r = []
    for var in ("FLUID_TEST_DEC", "FLUID_TEST_ENC"):
        out = os.path.join(WORK, "bloque_" + var[-3:])
        os.makedirs(out, exist_ok=True)
        t = time.time()
        txt, o, rc = fluid(truth("cap25in30"), "--fps", "60", "--forcer", out=out,
                           env=dict(ENV, FLUID_STALL="3", **{var: "bloque:" + os.path.join(WORK, "f" + var)}))
        el = time.time() - t
        assert rc != 0 and "bloqué" in txt and el < 40, (var, rc, el, txt[-300:])
        assert not os.listdir(out), os.listdir(out)
        r.append("%s %.0f s" % ("décodeur" if var.endswith("DEC") else "encodeur", el))
    return " · ".join(r)


@test("4.1 · peu de mémoire (FLUID_MEM_MO=48) : même résultat")
def _():
    txt, o, rc = fluid(truth("cap25in30"), "--fps", "60", "--forcer", env=dict(ENV, FLUID_MEM_MO="48"))
    assert rc == 0 and o, txt[-400:]
    m = psnr(o, "verite60")[0]
    assert m > 35.8, m
    return "%.1f dB" % m


@test("4.1 · destination occupée : résultat gardé sous un autre nom")
def _():
    sys.path.insert(0, os.path.dirname(FLUID))
    import importlib
    F = importlib.import_module(os.path.splitext(os.path.basename(FLUID))[0])
    d = os.path.join(WORK, "occupe")
    os.makedirs(os.path.join(d, "x_fluide60.mp4"))          # un dossier du même nom : remplacement impossible
    tmp = os.path.join(d, "x_fluide60.encours.mp4")
    open(tmp, "wb").write(b"abc")
    notes = []
    got = F.finalize(tmp, os.path.join(d, "x_fluide60.mp4"), notes)
    assert got.endswith("x_fluide60_2.mp4") and open(got, "rb").read() == b"abc" and notes, (got, notes)
    return os.path.basename(got)


@test("4.1 · annulation pendant un décodage bloqué : immédiate")
def _():
    out = os.path.join(WORK, "annule2")
    os.makedirs(out, exist_ok=True)
    env = dict(ENV, FLUID_TEST_DEC="bloque", FLUID_STALL="600")
    p = subprocess.Popen([sys.executable, FLUID, truth("src30"), "--fps", "60", "--forcer", "--calcul", "cpu",
                          "--sortie", out], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    time.sleep(5)
    import signal
    t = time.time()
    p.send_signal(signal.SIGINT)
    p.wait(timeout=40)
    el = time.time() - t
    assert el < 8 and not os.listdir(out), (el, os.listdir(out))
    return "arrêt en %.1f s, code %d" % (el, p.returncode)


@test("4.2 · indépendant de l'Atelier Multimédia")
def _():
    import http.server
    import threading
    hits = []

    class H(http.server.BaseHTTPRequestHandler):       # faux moteur d'atelier, PLUS récent, sur le port de l'atelier
        def _ok(self):
            hits.append((self.command, self.path))
            b = json.dumps({"app": "Fluidificator", "atelier": True, "version": "99.0", "pid": 1}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)
        do_GET = do_POST = _ok

        def log_message(self, *a):
            pass
    fake = http.server.ThreadingHTTPServer(("127.0.0.1", 8765), H)
    threading.Thread(target=fake.serve_forever, daemon=True).start()
    p = subprocess.Popen([sys.executable, FLUID, "--navigateur"], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    try:
        own = None
        for _ in range(60):
            try:
                own = json.loads(urllib.request.urlopen("http://127.0.0.1:8790/api/ping", timeout=0.5).read())
                break
            except Exception:
                time.sleep(0.5)
        assert own and own.get("autonome") and own["version"].startswith("4.") and p.poll() is None, own
        assert not any(m == "POST" or "quit" in u for m, u in hits), hits      # l'atelier n'est ni fermé ni piloté

        def code(method, path, origin):
            req = urllib.request.Request("http://127.0.0.1:8790" + path, method=method, data=b"{}" if method == "POST" else None,
                                         headers={"Origin": origin, "Content-Type": "application/json"})
            try:
                return urllib.request.urlopen(req, timeout=5).status
            except urllib.error.HTTPError as e:
                return e.code
        refused = [code("GET", "/api/state", "null"), code("OPTIONS", "/api/state", "null"),
                   code("POST", "/api/add", "file://"), code("GET", "/api/state", "http://exemple.fr")]
        assert refused == [403, 403, 403, 403], refused
        assert code("GET", "/api/state", "http://127.0.0.1:8790") == 200
        assert code("POST", "/api/quit", "http://127.0.0.1:8790") == 200
        p.wait(timeout=20)
        return "port 8790, atelier 8765 ignoré et intact, pages file:// refusées"
    finally:
        if p.poll() is None:
            p.kill()
        fake.shutdown()
        fake.server_close()


def inproc(code):
    """Exécute `code` avec le module fluidificator importé sous le nom F ; renvoie la dernière ligne imprimée."""
    pre = ("import sys, os; sys.path.insert(0, %r); import fluidificator as F\n" % os.path.dirname(FLUID))
    r = sh([sys.executable, "-c", pre + code], env=ENV)
    txt = r.stdout.decode("utf-8", "replace").strip()
    assert r.returncode == 0, txt[-900:]
    return txt.splitlines()[-1] if txt else ""


@test("4.2.1 · instants numpy.float64 (qualité Maximale)")
def _():
    return inproc("""
assert F.load_engine(), F.ENGINE_ERR
np = F.np
A, B, T = F._synthetic_pair(320, 192)
a, b = np.frombuffer(A, np.uint8), np.frombuffer(B, np.uint8)
for q in ("max", "equilibree", "propre"):
    fi = (F.FlowInterpPropre if q == "propre" else F.FlowInterp)(320, 192, quality=q)
    out = fi.run(a, b, [np.float64(0.5), np.float64(0.25)])
    assert len(out) == 2 and len(out[0]) == 320 * 192 * 3 // 2, q
print("Maximale, Équilibrée, Ultra-propre acceptent des instants float64")""")


@test("4.2.2 · banc : contrôle final de stabilité")
def _():
    return inproc("""
d, t = F.drift_verdict(22, 12); assert d < -0.4 and "ralenti de 45 %" in t, t
d, t = F.drift_verdict(20, 26); assert d > 0.25 and "plus vite" in t, t
d, t = F.drift_verdict(41, 41); assert d == 0 and t.startswith("✓"), t
d, t = F.drift_verdict(None, 41); assert d is None and "impossible" in t, t
assert all(len(l) <= 104 for l in F.wrap_txt(F.drift_verdict(22, 12)[1]))
print("ralenti, accéléré, stable, impossible")""")


@test("4.2.3 · 720p proposé sur 2 cœurs seulement")
def _():
    return inproc("""
info = dict(dw=1920, dh=1080)
F.os.cpu_count = lambda: 2
assert F.suggest_720(info, dict(definition="source"))
assert not F.suggest_720(info, dict(definition="720"))
assert not F.suggest_720(dict(dw=1280, dh=720), dict(definition="source"))
assert not F.suggest_720(dict(dw=1080, dh=1920), dict(definition="720"))      # vidéo verticale déjà à 720 de large
F.os.cpu_count = lambda: 8
assert not F.suggest_720(info, dict(definition="source"))
it = F.Item(F.__file__); it.info = info
assert it.opt(dict(F.DEFAULTS))["definition"] == "source"
it.defn = "720"
assert it.opt(dict(F.DEFAULTS))["definition"] == "720" and F.plan_dims(info, "720") == (1280, 720)
print("2 cœurs oui, 8 cœurs non, déjà 720p non, choix propre à la vidéo")""")


@test("4.2.3 · serveur : bouton 720p d'une vidéo 1080p")
def _():
    if (os.cpu_count() or 2) > 2:
        return "ignoré (machine de plus de 2 cœurs)"
    src = os.path.join(WORK, "hd1080.mp4")
    ff("-f", "lavfi", "-i", "testsrc2=s=1920x1080:r=30:d=2", "-vf", "format=yuv420p", "-c:v", "libx264",
       "-preset", "ultrafast", src)
    port = 8790
    srv = subprocess.Popen([sys.executable, FLUID, "--navigateur"], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def api(path, data=None):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=(json.dumps(data).encode() if data is not None else None),
                                     headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
    try:
        for _ in range(60):
            try:
                api("/api/ping")
                break
            except Exception:
                time.sleep(0.5)
        out = os.path.join(WORK, "srv720")
        os.makedirs(out, exist_ok=True)
        api("/api/settings", {"sortie": out, "calcul": "cpu", "definition": "source"})
        api("/api/add", {"paths": [src]})
        it = None
        for _ in range(240):
            it = api("/api/state")["items"][0]
            if it.get("est720"):
                break
            time.sleep(0.5)
        assert it.get("est720") and it["est720"] < it["estimate"], it
        e720, e1080 = it["est720"], it["estimate"]
        api("/api/item", {"id": it["id"], "defn": "720", "mode": "forcer"})
        it = api("/api/state")["items"][0]
        assert it["defn"] == "720" and it["info"]["out_h"] == 720 and not it.get("est720"), it
        api("/api/item", {"id": it["id"], "defn": "n'importe quoi"})                 # valeur refusée
        assert api("/api/state")["items"][0]["defn"] == "720"
        assert api("/api/start", {})["n"] == 1
        for _ in range(240):
            s = api("/api/state")
            if not s["running"]:
                break
            time.sleep(0.5)
        r = s["items"][0]
        assert r["state"] == "fini", r
        v = [x for x in probe(r["out"])["streams"] if x["codec_type"] == "video"][0]
        assert (v["width"], v["height"]) == (1280, 720), v
        page = urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=10).read().decode()
        assert 'data-a="d720"' in page
        return "≈ %.1f s en 720p contre %.1f s, sortie 1280×720" % (e720, e1080)
    finally:
        try:
            api("/api/quit", {})
        except Exception:
            pass
        try:
            srv.wait(timeout=10)
        except Exception:
            srv.kill()


# ───────────── 4.3.1 : liseré noir au bord de l'image ─────────────
@test("4.3.1 · liseré noir : pas de bande sombre en panoramique")
def _():
    d = os.path.join(WORK, "lisere")
    os.makedirs(d, exist_ok=True)
    img, v50, s25 = (os.path.join(d, n) for n in ("large.png", "verite50.mp4", "src25.mp4"))
    ff("-i", truth("verite50"), "-vf", "select='eq(n,20)+eq(n,120)',tile=2x1", "-frames:v", "1", img)
    lis = ("drawbox=x=0:y=0:w=1:h=ih:color=black@0.6:t=fill,drawbox=x=iw-3:y=0:w=3:h=ih:color=black:t=fill,"
           "drawbox=x=0:y=ih-4:w=iw:h=4:color=black:t=fill")
    ff("-loop", "1", "-framerate", "50", "-i", img, "-t", "2", "-vf",
       "crop=1280:720:'40+t*600':0," + lis + ",format=yuv420p", "-c:v", "libx264", "-crf", "10", "-preset", "fast", v50)
    ff("-i", v50, "-vf", "select='not(mod(n,2))',setpts=N/25/TB", "-r", "25", "-c:v", "libx264", "-crf", "10",
       "-preset", "fast", s25)
    V = PS.frames(v50, 1280, 720)
    res = {}
    for mode in ("0", "1"):
        txt, out, rc = fluid(s25, "--fps", "50", "--forcer", env=dict(ENV, FLUID_BORDS=mode))
        assert rc == 0 and out, txt[-500:]
        A = PS.frames(out, 1280, 720)
        k = range(5, min(len(A), len(V)) - 5, 2)                       # images créées
        res[mode] = (float(np.mean([PS.psnr(A[i][:, -60:], V[i][:, -60:]) for i in k])),
                     float(np.mean([A[i][:, -30:-4].mean() - V[i][:, -30:-4].mean() for i in k])),
                     float(np.mean([np.abs(A[i][:, -3:] - V[i][:, -3:]).mean() for i in k])))
    (p0, d0, _), (p1, d1, c1) = res["0"], res["1"]
    assert p1 >= p0 + 5 and p1 >= 26, "bord droit %.1f dB (4.3.0 : %.1f)" % (p1, p0)
    assert abs(d1) < 2.5, "bord encore assombri de %.1f niveaux" % -d1
    assert c1 < 6, "liseré d'origine non remis (écart %.1f)" % c1
    return "bord %.1f → %.1f dB, assombrissement %.1f → %.1f niveaux" % (p0, p1, -d0, -d1)


# ───────────── 4.3.2 : garde-fou local ─────────────
@test("4.3.2 · objet qui entre vite par le bord : pas de morceau arraché")
def _():
    d = os.path.join(WORK, "garde")
    os.makedirs(d, exist_ok=True)
    fond, carte, v50, s25 = (os.path.join(d, n) for n in ("fond.png", "carte.png", "verite50.mp4", "src25.mp4"))
    ff("-i", truth("verite50"), "-vf", "select='eq(n,20)',gblur=sigma=6", "-frames:v", "1", fond)
    ff("-i", truth("verite50"), "-vf", "select='eq(n,120)',crop=300:420:500:150,drawbox=t=8:color=white", "-frames:v", "1", carte)
    ff("-loop", "1", "-framerate", "50", "-i", fond, "-loop", "1", "-framerate", "50", "-i", carte, "-t", "1.6",
       "-filter_complex", "[0][1]overlay=x='-320+t*2600':y='140+t*120',format=yuv420p", "-c:v", "libx264", "-crf", "10",
       "-preset", "fast", v50)
    ff("-i", v50, "-vf", "select='not(mod(n,2))',setpts=N/25/TB", "-r", "25", "-c:v", "libx264", "-crf", "10",
       "-preset", "fast", s25)
    V = PS.frames(v50, 1280, 720)

    def pire(A):
        # pire bloc de 32 points d'une image créée, comparé à ce qu'elle a le droit de montrer : la vérité, ou l'une
        # des deux images d'origine voisines (repli du garde-fou). Un morceau arraché ne ressemble à aucune des trois.
        v = []
        for i in range(5, min(len(A), len(V)) - 5, 2):
            e = [((A[i] - V[j]) ** 2)[:704].reshape(22, 32, 40, 32).mean((1, 3)) for j in (i, i - 1, i + 1)]
            v.append(float(np.minimum(np.minimum(e[0], e[1]), e[2]).max()))
        return 10 * np.log10(255.0 ** 2 / max(1e-6, float(np.mean(v))))
    res = {}
    for mode in ("0", "1"):
        txt, out, rc = fluid(s25, "--fps", "50", "--forcer", env=dict(ENV, FLUID_GARDE=mode))
        assert rc == 0 and out, txt[-500:]
        res[mode] = pire(PS.frames(out, 1280, 720))
    assert res["1"] >= res["0"] + 3, "pire bloc %.1f dB (4.3.1 : %.1f)" % (res["1"], res["0"])
    return "pire bloc %.1f → %.1f dB" % (res["0"], res["1"])


# ───────────── 4.3 : pause, reprise après un arrêt, restes, dépôt sans copie, fin de file ─────────────
class Server:
    """Lance l'appli sans fenêtre dans un dossier de données à elle (réglages et journaux isolés des autres essais)."""

    def __init__(self, tag, **env):
        self.env = dict(ENV, XDG_DATA_HOME=os.path.join(WORK, "data_" + tag), **env)
        self.p = None

    def __enter__(self):
        self.p = subprocess.Popen([sys.executable, FLUID, "--navigateur"], env=self.env, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT)
        for _ in range(80):
            try:
                self.api("/api/ping")
                return self
            except Exception:
                time.sleep(0.5)
        raise AssertionError("le serveur ne répond pas")

    def api(self, path, data=None):
        req = urllib.request.Request("http://127.0.0.1:8790" + path,
                                     data=(json.dumps(data).encode() if data is not None else None),
                                     headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=20).read().decode())

    def wait(self, cond, seconds=120, step=0.3):
        s = None
        for _ in range(int(seconds / step)):
            s = self.api("/api/state")
            if cond(s):
                return s
            time.sleep(step)
        raise AssertionError("attente dépassée : %s" % json.dumps(s, ensure_ascii=False)[:600])

    def __exit__(self, *a):
        if self.p.poll() is None:
            try:
                self.api("/api/quit", {})
                self.p.wait(timeout=10)
            except Exception:
                self.p.kill()
                self.p.wait(timeout=10)


def long_src():
    """12 s de vidéo 720p 30 i/s (la source d'essai trois fois de suite) : assez pour agir en cours de traitement.
    Réencodée à cadence constante : recollée sans réencodage, FFmpeg 4.4 laisse un trou d'une image à chaque raccord
    (362 images au lieu de 360) et le nombre d'images attendu en sortie dépendrait de la version de FFmpeg."""
    p = os.path.join(WORK, "long30.mp4")
    if not os.path.exists(p):
        ff("-stream_loop", "2", "-i", truth("src30"), "-vf", "fps=30", "-c:v", "libx264", "-preset", "ultrafast",
           "-crf", "18", "-an", p)
        assert frames(p) == 360, frames(p)
    return p


def frames(path):
    v = [x for x in probe(path)["streams"] if x["codec_type"] == "video"][0]
    return int(v["nb_frames"])


@test("4.3 · ce qui limite : l'encodeur seulement s'il sature")
def _():
    return inproc("""
b = F.bottleneck
assert b(dict(calc=3.0, enc=5.0, src=2.0, dec=0.2, aval=0), 10).startswith("le calcul"), b(dict(calc=3.0, enc=5.0, src=2.0, dec=0.2, aval=0), 10)
assert "occupé à 50 %" in b(dict(calc=3.0, enc=5.0, src=2.0, dec=0.2, aval=0), 10)
assert b(dict(calc=0.4, enc=9.0, src=0.3, dec=0.1, aval=8), 10).startswith("l'encodeur")
assert b(dict(calc=1.0, enc=3.0, src=6.0, dec=7.0, aval=0), 10).startswith("le décodage")
assert b(dict(calc=1.0, enc=3.0, src=6.0, dec=1.0, aval=0), 10).startswith("le fil principal")
print("calcul (encodeur à 50 %), encodeur saturé, décodage, fil principal")""")


@test("4.3 · profil machine et cœurs utilisés (PC 2 cœurs, Mac 4 + 4)")
def _():
    return inproc("""
F.os.environ["FLUID_TEST_PERF"] = "4+4"
F.os.cpu_count = lambda: 8
p = F.machine_profile()
assert p["perf"] == 4 and p["eff"] == 4 and p["kind"] == "4c" and "4 cœurs rapides + 4 économes" in p["label"], p
assert F.workers_count() == 7
for v, n in (("rapides", 4), ("3", 3), ("99", 8), ("auto", 7), ("zéro", 7)):
    F.WORKERS_FORCED[0] = v
    assert F.workers_count() == n, (v, F.workers_count())
    assert F.compute_plan("cpu")[1] == n
F.os.environ.pop("FLUID_TEST_PERF")
F.os.cpu_count = lambda: 2
p = F.machine_profile()
assert p["perf"] == 0 and p["kind"] == "2c" and p["label"].endswith("2 cœurs"), p
F.WORKERS_FORCED[0] = None
assert F.workers_count() == 2
F.WORKERS_FORCED[0] = "rapides"
assert F.workers_count() == 2                       # pas de cœurs « rapides » distincts : réglage automatique
F.WORKERS_FORCED[0] = "1"
assert F.workers_count() == 1
print("Mac 4+4 : auto 7, rapides 4 · PC 2 cœurs : auto 2, limitable à 1")""")


@test("4.3 · dépôt sans copie et restes d'un traitement interrompu")
def _():
    d = os.path.join(WORK, "depot")
    os.makedirs(os.path.join(d, "saison 1"), exist_ok=True)
    a = os.path.join(d, "saison 1", "épisode 01.mkv")
    b = os.path.join(d, "autre.mp4")
    open(a, "wb").write(b"x" * 5000)
    open(b, "wb").write(b"y" * 700)
    old = os.path.join(d, "épisode 00_fluide50.encours.mp4")
    new = os.path.join(d, "épisode 02_fluide50.encours.mp4")
    open(old, "wb").write(b"z" * 4096)
    open(new, "wb").write(b"z" * 10)
    os.utime(old, (time.time() - 900, time.time() - 900))
    return inproc("""
import os, time
d, a, b, old, new = %r, %r, %r, %r, %r
st = os.stat(a)
want = [dict(name=os.path.basename(a), size=st.st_size, mtime=st.st_mtime + 1.2),      # date à 2 s près (clé USB, exFAT)
        dict(name="autre.mp4", size=701, mtime=os.stat(b).st_mtime),                   # même nom, autre taille
        dict(name="absent.mp4", size=3, mtime=0)]
assert F.locate_files(want, [(d, 1)]) == {0: a}, F.locate_files(want, [(d, 1)])
assert F.locate_files(want, [(d, 0)]) == {}                                            # profondeur respectée
l = F.list_dir(d)
assert [r["name"] for r in l["restes"]] == [os.path.basename(old)], l["restes"]       # le fichier récent n'est pas un reste
assert not any(f["name"].endswith(".encours.mp4") for f in l["files"])
F.QUIET = True
n, freed = F.remove_leftovers(d)
assert (n, freed) == (1, 4096) and not os.path.exists(old) and os.path.exists(new)
print("fichier retrouvé à 2 s près, homonyme écarté ; 1 reste supprimé, traitement récent épargné")""" % (d, a, b, old, new))


@test("4.3 · pause, reprise à l'image près, appli relancée en plein traitement")
def _():
    out = os.path.join(WORK, "srv_pause")
    os.makedirs(out, exist_ok=True)
    src = long_src()
    with Server("pause") as S:
        S.api("/api/settings", {"sortie": out, "calcul": "cpu", "fps": "60", "qualite": "max"})
        st = os.stat(truth("verite60"))
        r = S.api("/api/locate", {"files": [{"name": "verite60.mp4", "size": st.st_size, "mtime": st.st_mtime}], "dir": T})
        assert r["found"] == [True] and r["added"] == 1, r
        S.api("/api/add", {"paths": [src]})
        s = S.wait(lambda s: len(s["items"]) == 2 and all(i["state"] != "analyse" for i in s["items"]))
        dep = [i for i in s["items"] if i["name"] == "verite60.mp4"][0]
        assert dep["path"] == truth("verite60") and not dep["uploaded"], dep           # ajoutée depuis son emplacement
        it = [i for i in s["items"] if i["name"] == "long30.mp4"][0]
        S.api("/api/item", {"id": it["id"], "mode": "forcer"})
        s = S.wait(lambda s: s["space"]["need"] > 0)
        assert not s["space"]["short"] and s["space"]["free"] > 0, s["space"]
        assert s["profile"]["cores"] == os.cpu_count() and s["workers_auto"] >= 1, s["profile"]
        assert S.api("/api/pause", {"on": True})["ok"] is False                        # rien en cours : sans effet
        assert S.api("/api/start", {})["n"] == 1
        S.wait(lambda s: (s["items"][1].get("prog") or {}).get("pct", 0) > 0.12)
        assert S.api("/api/pause", {"on": True})["ok"]
        time.sleep(4)                                                                  # les calculs lancés se terminent
        s1 = S.api("/api/state")
        time.sleep(2.5)
        s2 = S.api("/api/state")
        p1, p2 = s1["items"][1]["prog"], s2["items"][1]["prog"]
        assert s1["paused"] and p1["pause"] and p1["state"] == "pause" and p2["pct"] == p1["pct"] < 1, (p1, p2)
        assert abs(p2["elapsed"] - p1["elapsed"]) < 0.3, (p1["elapsed"], p2["elapsed"])     # le temps de pause ne compte pas
        # relancer l'appli pendant un traitement : la nouvelle instance s'efface, l'ancienne continue
        r2 = sh([sys.executable, FLUID, "--navigateur"], env=S.env, timeout=30)
        assert r2.returncode == 0 and "tourne déjà" in r2.stdout.decode("utf-8", "replace"), r2.stdout.decode()[-300:]
        assert S.p.poll() is None and S.api("/api/ping")["busy"]
        assert S.api("/api/pause", {"on": False})["ok"]
        s = S.wait(lambda s: not s["running"], 240)
        r = s["items"][1]
        assert r["state"] == "fini" and r["result"]["pause"] >= 5, r
        n = frames(r["out"])
        assert abs(n - 720) <= 1, n                                                    # 12 s à 60 i/s : aucune image perdue
        assert "occupé" in r["result"]["goulot"] or "partagé" in r["result"]["goulot"], r["result"]["goulot"]
        page = urllib.request.urlopen("http://127.0.0.1:8790/", timeout=10).read().decode()
        for k in ("btnPause", "advModal", "o_cores", "o_fin", "gbar", 'data-i="resume"', "/api/locate"):
            assert k in page, k
        return "pause de %d s, %d images (720 attendues), 2e lancement écarté" % (r["result"]["pause"], n)


@test("4.3 · arrêt brutal : restes nettoyés, file reprise au lancement suivant")
def _():
    import signal
    out = os.path.join(WORK, "srv_reprise")
    os.makedirs(out, exist_ok=True)
    src = long_src()
    before = set(os.listdir("/dev/shm")) if os.path.isdir("/dev/shm") else set()
    with Server("reprise") as S:
        S.api("/api/settings", {"sortie": out, "calcul": "cpu", "fps": "60", "qualite": "max"})
        S.api("/api/add", {"paths": [src, truth("cap25in30")]})
        s = S.wait(lambda s: len(s["items"]) == 2 and all(i["state"] != "analyse" for i in s["items"]))
        it = [i for i in s["items"] if i["name"] == "long30.mp4"][0]
        S.api("/api/item", {"id": it["id"], "mode": "forcer", "start": "2", "end": "9"})
        assert S.api("/api/start", {})["n"] == 2
        S.wait(lambda s: (s["items"][0].get("prog") or {}).get("pct", 0) > 0.15)
        tmp = [f for f in os.listdir(out) if f.endswith(".encours.mp4")]
        assert tmp, os.listdir(out)
        S.p.send_signal(signal.SIGKILL)                       # coupure de courant, processus tué…
        S.p.wait(timeout=10)
    time.sleep(2.5)                                           # FFmpeg et les processus de calcul orphelins s'arrêtent seuls
    assert [f for f in os.listdir(out) if f.endswith(".encours.mp4")], "le fichier inachevé aurait dû rester"
    with Server("reprise") as S:
        s = S.api("/api/state")
        assert not os.listdir(out), os.listdir(out)                                    # reste supprimé au démarrage
        after = set(os.listdir("/dev/shm")) if os.path.isdir("/dev/shm") else set()
        assert not [x for x in after - before if x.startswith("psm_")], after - before
        rz = s["resume"]
        assert rz and rz["n"] == 2 and rz["current"] == "long30.mp4" and not s["items"], rz
        assert S.api("/api/resume", {"go": True})["n"] == 2
        s = S.wait(lambda s: len(s["items"]) == 2 and not s["running"] and all(i["state"] == "fini" for i in s["items"]), 240)
        assert s["resume"] is None
        lg = "\n".join(S.api("/api/log")["lines"])
        assert "restes d'un arrêt brutal supprimés" in lg and "mémorisée" in lg and "reprise de la file" in lg, lg[-900:]
        r = [i for i in s["items"] if i["name"] == "long30.mp4"][0]
        n = frames(r["out"])
        assert r["start"] == "2" and r["end"] == "9" and abs(n - 420) <= 1, (r["start"], r["end"], n)   # extrait conservé : 7 s
        assert not os.path.exists(os.path.join(S.env["XDG_DATA_HOME"], "Fluidificator autonome", "reprise.json"))
    with Server("reprise") as S:                              # file terminée : plus rien à reprendre
        assert S.api("/api/state")["resume"] is None
    return "fichier inachevé et mémoire partagée nettoyés, 2 vidéos reprises (extrait 2 → 9 s gardé), diagnostics mémorisés"


@test("4.3 · à la fin de la file : veille après compte à rebours, annulable")
def _():
    out = os.path.join(WORK, "srv_fin")
    os.makedirs(out, exist_ok=True)
    flag = os.path.join(WORK, "fin.txt")
    with Server("fin", FLUID_TEST_FIN=flag, FLUID_FIN_DELAI="3") as S:
        S.api("/api/settings", {"sortie": out, "calcul": "cpu"})
        S.api("/api/add", {"paths": [truth("cap25in30")]})
        S.wait(lambda s: s["items"] and s["items"][0]["state"] == "prêt")
        assert S.api("/api/fin", {"what": "n'importe quoi"})["what"] == "rien"
        assert S.api("/api/fin", {"what": "eteindre"})["what"] == "eteindre"
        S.api("/api/start", {})
        s = S.wait(lambda s: s["fin"]["left"] is not None, 120)
        assert s["fin"]["doing"] == "eteindre" and s["items"][0]["state"] == "fini", s["fin"]
        S.api("/api/fin", {"cancel": True})
        time.sleep(4)
        assert not os.path.exists(flag) and S.api("/api/state")["fin"]["left"] is None        # annulée à temps
        assert S.api("/api/state")["fin"]["what"] == "rien"                                    # valable une seule fois
        S.api("/api/add", {"paths": [truth("cap25in60")]})
        S.wait(lambda s: len(s["items"]) == 2 and s["items"][1]["state"] == "prêt")
        S.api("/api/fin", {"what": "veille"})
        S.api("/api/start", {})
        S.wait(lambda s: s["fin"]["left"] is not None, 120)
        for _ in range(40):
            if os.path.exists(flag):
                break
            time.sleep(0.25)
        assert open(flag).read().split() == ["veille"], open(flag).read() if os.path.exists(flag) else "rien"
    return "extinction annulée pendant le compte à rebours, veille exécutée, réglage non conservé"


# ───────────── serveur local (API de l'interface) ─────────────
@test("serveur : file d'attente, diagnostic, traitement, aperçu")
def _():
    port = 8790
    srv = subprocess.Popen([sys.executable, FLUID, "--navigateur"], env=ENV, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    def api(path, data=None):
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     data=(json.dumps(data).encode() if data is not None else None),
                                     headers={"Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=20).read().decode())
    try:
        for _ in range(60):
            try:
                st = api("/api/ping")
                break
            except Exception:
                time.sleep(0.5)
        assert st["version"].startswith("4."), st
        out = os.path.join(WORK, "srv")
        os.makedirs(out, exist_ok=True)
        api("/api/settings", {"sortie": out, "calcul": "cpu", "fps": "auto"})
        api("/api/add", {"paths": [truth("cap25in30"), truth("verite60"), make_multi()]})
        for _ in range(120):
            s = api("/api/state")
            if all(it["state"] != "analyse" for it in s["items"]):
                break
            time.sleep(0.5)
        by = {it["name"]: it for it in s["items"]}
        d = by["cap25in30.mp4"]["diag"]
        assert d["need"] and d.get("cadence") == 25 and by["cap25in30.mp4"]["target"] == 50, d
        assert not by["verite60.mp4"]["diag"]["need"], by["verite60.mp4"]["diag"]
        api("/api/preview", {"id": by["cap25in30.mp4"]["id"], "at": "1"})
        for _ in range(120):
            pv = api("/api/state")["preview"]
            if pv["state"] in ("prêt", "erreur"):
                break
            time.sleep(0.5)
        assert pv["state"] == "prêt" and pv["fps_out"] == 50, pv
        n = api("/api/start", {})["n"]
        assert n == 2, n
        for _ in range(240):
            s = api("/api/state")
            if not s["running"]:
                break
            time.sleep(0.5)
        by = {it["name"]: it for it in s["items"]}
        r = by["cap25in30.mp4"]
        assert r["state"] == "fini" and r["result"]["cadence"] == 25 and r["result"]["interp"] > 80, r
        assert by["multi.mkv"]["state"] == "fini" and by["verite60.mp4"]["state"] == "prêt"
        m = PS.compare(r["out"], truth("verite50"))[0]
        assert m > 36.5, m
        page = urllib.request.urlopen("http://127.0.0.1:%d/" % port, timeout=10).read().decode()
        assert "o_tracks" in page and "Fluidificator" in page
        return "diagnostic 25 dans 30 → 50 i/s, %.1f dB, aperçu prêt" % m
    finally:
        try:
            api("/api/quit", {})
        except Exception:
            pass
        try:
            srv.wait(timeout=10)
        except Exception:
            srv.kill()


ok = sum(1 for r in RES if r[0])
print("\n%d / %d essais réussis (%.0f s)" % (ok, len(RES), sum(r[3] for r in RES)))
shutil.rmtree(WORK, ignore_errors=True)
sys.exit(0 if ok == len(RES) else 1)
