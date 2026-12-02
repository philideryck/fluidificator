"""Essais unitaires du recalage de cadence (classe Cadence du Fluidificator 4), avec un producteur simulé identique à
celui du moteur.   python3 test_cadence.py [dossier contenant fluidificator.py]"""
import math
import os
import random
import sys

import numpy as np

HERE = os.path.dirname(os.path.abspath(__file__))
CAND = [sys.argv[1]] if len(sys.argv) > 1 else [os.path.join(HERE, ".."), os.path.join(HERE, "..", "..", "..", "moteur"), HERE]
for d in CAND:
    if os.path.isfile(os.path.join(d, "fluidificator.py")):
        sys.path.insert(0, os.path.abspath(d))
        break
import fluidificator as F  # noqa: E402

F.load_engine()
Cadence = F.Cadence
print("Fluidificator", F.VERSION, "—", os.path.dirname(os.path.abspath(F.__file__)))


def ticks(src, cap, n, weak_rep=0.0, calm=(), lost=(), jitter=0.0, switch=None):
    """[(c, n° vrai, vrai instant, classe)] — classe : 'dup', 'weak', 'strong' telle que les vignettes la donneraient."""
    q = 1.0 / cap; out = []; last = None; base_j = 0; base_t = 0.0
    for i in range(n):
        t = i * q
        if switch and i == switch[0]:
            base_j = last + 1; base_t = t; src = switch[1]
        j = base_j + math.floor((t - base_t) * src + 1e-9)
        if j in lost: j -= 1
        tt = base_t + (j - base_j) / src
        if j == last:
            kind = 'weak' if random.random() < weak_rep else 'dup'
        else:
            kind = 'strong'
            for a, b, k in calm:                 # passage calme : les vraies images se voient à peine (ou pas du tout)
                if a <= i < b: kind = k
        out.append((t + random.uniform(-jitter, jitter), j, tt, kind)); last = j
    return out

def simulate(seq, cap, look=16, prior=None, dup_max_s=0.26):
    q = 1.0 / cap
    C = Cadence(q, look, prior=prior)
    res = []; pend = []; static_run = False; uniq_t = None; ndrop = 0
    def route(ready, drop):
        nonlocal ndrop
        res.extend(ready); ndrop += len(drop)
    for c, j, tt, kind in seq:
        fr = [c, j, tt, False]
        if uniq_t is None:
            uniq_t = c; route(*C.push(fr)); continue
        if C.P is not None:
            for p in pend: route(*C.tick(p, False, True)[:2])
            pend = []; static_run = False
            r, d, kept = C.tick(fr, kind == 'strong', kind == 'dup'); route(r, d)
            if kept: uniq_t = c
            continue
        nd = 0
        if kind == 'dup':
            if static_run:
                fr[3] = True; uniq_t = c; route(*C.push(fr, static=True)); continue
            pend.append(fr)
            if c - uniq_t > dup_max_s:
                static_run = True
                for p in pend: p[3] = True; uniq_t = p[0]; route(*C.push(p, static=True))
                pend = []
            continue
        static_run = False
        nd = len(pend); ndrop += nd; pend = []
        uniq_t = c
        route(*C.push(fr, nd, False, kind == 'strong'))
    for p in pend: route(*C.push(p, static=True))
    route(*C.flush())
    assert all(b[0] > a[0] for a, b in zip(res, res[1:])), 'ordre'
    return C, res

FAIL = []
def run(name, src, cap, n=600, look=16, prior=None, maxj=0.02, start=40, expect=True, **kw):
    random.seed(1)
    seq = ticks(src, cap, n, **kw)
    C, res = simulate(seq, cap, look, prior)
    q = 1.0 / cap
    e = np.array([f[0] - f[2] for f in res]) / q
    raw = np.array([c - tt for c, j, tt, k in seq if k == 'strong']) / q
    js = [f[1] for f in res]
    stut = sum(1 for a, b in zip(js, js[1:]) if a == b and not res[js.index(b)][3])
    tail = e[start:] - np.median(e[start:]) if len(e) > start + 5 else np.array([0.0])
    ok = (np.abs(tail).max() <= maxj) if expect else (C.retimed == 0)
    print('%s %-44s sorties %4d  recalées %4d  cadence %-6s gigue avant %.2f q → après %.3f q (max %.3f, début %.2f)  doublons sortis %d' % (
        '✔' if ok else '✖', name, len(res), C.retimed, C.rate(), np.abs(raw - np.median(raw)).max(), tail.std(), np.abs(tail).max(),
        np.abs(e[:start] - np.median(e[start:])).max() if len(e) > start > 0 else 0, stut))
    if not ok: FAIL.append(name)
    return C, res

run('50 dans 60', 50, 60)
run('25 dans 30', 25, 30)
run('25 dans 60', 25, 60)
run('24 dans 60 (3:2)', 24, 60)
run('24 dans 30', 24, 30)
run('24 dans 25', 24, 25, n=1500, start=200)
run('23,976 dans 59,94', 24000/1001., 60000/1001.)
run('25 dans 59,94', 25, 60000/1001., maxj=0.12)
run('30 dans 60 (déjà régulier)', 30, 60)
run('60 dans 60 (rien à faire)', 60, 60, expect=False)
run('29,97 dans 30 (1 doublon / 33 s)', 30000/1001., 30, n=3000, expect=False)
run('50 dans 60, horodatages MKV (± 0,5 ms)', 50, 60, jitter=0.0005, maxj=0.08)
run('50 dans 60, 5 images perdues', 50, 60, lost={100, 230, 300, 420, 500}, maxj=1.25)
run('50 dans 60, cadence connue (analyse)', 50, 60, prior=1/50., start=0)
run('25 dans 30, cadence connue', 25, 30, prior=1/25., start=0)
run('24 dans 25, cadence connue', 24, 25, n=1500, prior=1/24., start=60)
run('25 dans 60, 8 % de répétitions bruitées', 25, 60, weak_rep=0.08, prior=1/25., start=0)
run('25 dans 60, bruitées, sans analyse', 25, 60, weak_rep=0.08, start=60)
run('50 dans 60, 10 % bruitées', 50, 60, weak_rep=0.10, prior=1/50., start=0)
run('25 dans 30, passage calme (images faibles)', 25, 30, calm=[(200, 320, 'weak')], prior=1/25., start=0)
run('25 dans 30, passage immobile (tout identique)', 25, 30, calm=[(200, 320, 'dup')], prior=1/25., start=0)
run('25 dans 60, calme + bruit, sans analyse', 25, 60, weak_rep=0.06, calm=[(150, 260, 'weak'), (400, 430, 'dup')], start=60)
C, res = run('25 → 50 dans 60 en cours de route', 25, 60, n=900, switch=(420, 50), prior=1/25., start=0, maxj=1.3)
e = np.array([f[0] - f[2] for f in res]) * 60
a = e[:150] - np.median(e[:150]); b = e[-200:] - np.median(e[-200:])
ok = np.abs(a).max() < 0.02 and np.abs(b).max() < 0.02
print('%s    avant le changement : gigue max %.3f q · bien après : %.3f q · cadences vues : %s' % ('✔' if ok else '✖', np.abs(a).max(), np.abs(b).max(), dict(C.rates)))
if not ok: FAIL.append('changement de cadence')
# plan fixe d'une seconde, puis le motif repart avec une autre phase (montage, reprise d'enregistrement)
for phase in (0.0, 0.2, 0.5, 0.8, 1.1):
    cap, sfps = 60, 50; q = 1 / 60.
    seq = ticks(sfps, cap, 90)
    jl, tl = seq[-1][1], seq[-1][2]
    for i in range(90, 150): seq.append((i * q, jl, tl, 'dup'))
    t0 = 150 * q - phase * q; last = None
    for i in range(150, 300):
        j = jl + 1 + math.floor((i * q - t0) * sfps + 1e-9)
        seq.append((i * q, j, t0 + (j - jl - 1) / sfps, 'dup' if j == last else 'strong')); last = j
    C, res = simulate(seq, cap, prior=1 / 50.)
    e = np.array([(f[0] - f[2]) / q for f in res if f[1] > jl])
    ok = np.abs(e[2:] - np.median(e[30:])).max() < 0.02
    print('%s plan fixe puis phase décalée de %.1f q : gigue max %.2f q (2 premières images), %.3f q ensuite' % (
        '✔' if ok else '✖', phase, np.abs(e[:2] - np.median(e[30:])).max(), np.abs(e[2:] - np.median(e[30:])).max()))
    if not ok: FAIL.append('phase %.1f' % phase)
# doublons au hasard : ne doit pas verrouiller
random.seed(3); seq = []; last = -1; j = 0
for i in range(1200):
    if random.random() < 0.12: seq.append((i/60., j, j/60., 'dup'))
    else: j += 1; seq.append((i/60., j, i/60., 'strong'))
C, res = simulate(seq, 60)
ok = C.retimed <= 0.03 * C.total
print('%s doublons au hasard 12 %% : recalées %d / %d' % ('✔' if ok else '✖', C.retimed, C.total))
if not ok: FAIL.append('hasard')
print('ÉCHECS : %s' % FAIL if FAIL else 'TOUT PASSE')
sys.exit(1 if FAIL else 0)
