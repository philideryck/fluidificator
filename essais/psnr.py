#!/usr/bin/env python3
"""psnr.py SORTIE VERITE [decalage_images] → PSNR luminance moyen / 5e centile / min, image par image."""
import subprocess
import sys

import numpy as np


def frames(path, w=640, h=360):
    r = subprocess.run(["ffmpeg", "-v", "error", "-i", path, "-vf", "scale=%d:%d:flags=area,format=gray" % (w, h),
                        "-f", "rawvideo", "pipe:1"], stdout=subprocess.PIPE)
    n = len(r.stdout) // (w * h)
    return np.frombuffer(r.stdout[:n * w * h], np.uint8).reshape(n, h, w).astype(np.float32)


def psnr(a, b):
    m = float(np.mean((a - b) ** 2))
    return 99.0 if m < 1e-6 else 10 * np.log10(255.0 ** 2 / m)


def compare(out, ref, shift=None):
    A, B = frames(out), frames(ref)
    best = None
    for s in ([shift] if shift is not None else range(-3, 4)):
        v = [psnr(A[i], B[i + s]) for i in range(4, min(len(A), len(B)) - 6) if 0 <= i + s < len(B)]
        if v and (best is None or np.mean(v) > best[0]):
            best = (float(np.mean(v)), float(np.percentile(v, 5)), float(np.min(v)), s, len(A), len(B))
    return best


if __name__ == "__main__":
    b = compare(sys.argv[1], sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else None)
    print("PSNR moy %.2f dB · p5 %.2f · min %.2f · décalage %d · %d/%d images" % b)
