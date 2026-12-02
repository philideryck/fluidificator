#!/usr/bin/env python3
"""Fabrique des vidéos d'essai avec vérité terrain : une scène synthétique (fond texturé en travelling + zoom,
objets texturés qui se croisent) rendue à n'importe quel instant.

  gen.py DOSSIER [W H DUREE]
Produit : verite60.mp4, verite50.mp4, src30.mp4, src25.mp4, src24.mp4,
          cap50in60.mp4 (50 i/s réels répétés dans 60), cap25in30.mp4, cap25in60.mp4, cap24in60.mp4 (3:2),
          cap50in30.mp4 (50 i/s échantillonné à 30 : pas de doublon mais pas irrégulier).
"""
import os
import subprocess
import sys

import cv2
import numpy as np


class Scene:
    def __init__(self, W, H, seed=3):
        self.W, self.H = W, H
        r = np.random.RandomState(seed)
        B = 2
        bg = r.randint(0, 255, (H * B // 8, W * B // 8, 3)).astype(np.uint8)
        bg = cv2.resize(bg, (W * B, H * B), interpolation=cv2.INTER_CUBIC)
        fine = r.randint(0, 255, (H * B, W * B, 3)).astype(np.uint8)
        fine = cv2.GaussianBlur(fine, (0, 0), 1.2)
        self.bg = cv2.addWeighted(bg, 0.7, fine, 0.3, 0)
        for i in range(40):                       # traits nets (bords francs)
            p1 = (int(r.randint(0, W * B)), int(r.randint(0, H * B)))
            p2 = (p1[0] + int(r.randint(-300, 300)), p1[1] + int(r.randint(-300, 300)))
            cv2.line(self.bg, p1, p2, tuple(int(x) for x in r.randint(0, 255, 3)), int(r.randint(2, 9)))
        self.objs = []
        for i in range(4):
            s = int(H * (0.14 + 0.08 * i))
            tex = cv2.GaussianBlur(r.randint(0, 255, (s, s, 3)).astype(np.uint8), (0, 0), 2.0)
            cv2.rectangle(tex, (4, 4), (s - 5, s - 5), tuple(int(x) for x in r.randint(0, 255, 3)), 6)
            cv2.putText(tex, "%d" % i, (s // 4, s * 3 // 4), cv2.FONT_HERSHEY_SIMPLEX, s / 60.0, (255, 255, 255), 3)
            mask = np.zeros((s, s), np.uint8)
            if i % 2:
                cv2.circle(mask, (s // 2, s // 2), s // 2 - 2, 255, -1)
            else:
                mask[:] = 255
            self.objs.append((tex, mask, r.uniform(0.1, 0.9), r.uniform(0.2, 0.8),
                              r.uniform(0.25, 0.6) * (1 if i % 2 else -1), r.uniform(-0.15, 0.15)))

    def render(self, t):
        W, H = self.W, self.H
        cx = W + 0.35 * W * np.sin(t * 0.9)          # travelling : jusqu'à ~0,3 W/s
        cy = H + 0.2 * H * np.sin(t * 0.6 + 1)
        z = 1.0 + 0.12 * np.sin(t * 0.7)
        M = np.float32([[z, 0, cx - z * W / 2.0], [0, z, cy - z * H / 2.0]])
        img = cv2.warpAffine(self.bg, M, (W, H), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                             borderMode=cv2.BORDER_REFLECT)
        for tex, mask, x0, y0, vx, vy in self.objs:
            s = tex.shape[0]
            x = ((x0 + vx * t) % 1.3 - 0.15) * W
            y = ((y0 + vy * t) % 1.3 - 0.15) * H
            Mo = np.float32([[1, 0, x - s / 2.0], [0, 1, y - s / 2.0]])
            o = cv2.warpAffine(tex, Mo, (W, H), flags=cv2.INTER_LINEAR)
            m = cv2.warpAffine(mask, Mo, (W, H), flags=cv2.INTER_LINEAR).astype(np.float32)[..., None] / 255.0
            img = (img * (1 - m) + o * m).astype(np.uint8)
        return img


def write(path, scene, times, fps, crf=10):
    W, H = scene.W, scene.H
    p = subprocess.Popen(["ffmpeg", "-v", "error", "-y", "-f", "rawvideo", "-pix_fmt", "bgr24", "-video_size",
                          "%dx%d" % (W, H), "-framerate", str(fps), "-i", "pipe:0", "-f", "lavfi", "-i",
                          "sine=frequency=440:sample_rate=48000", "-shortest", "-c:v", "libx264", "-preset",
                          "veryfast", "-crf", str(crf), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k", path],
                         stdin=subprocess.PIPE)
    cache = {}
    for t in times:
        k = round(t * 1e6)
        if k not in cache:
            cache.clear()
            cache[k] = scene.render(t).tobytes()
        p.stdin.write(cache[k])
    p.stdin.close()
    p.wait()


def main():
    out = sys.argv[1]
    W = int(sys.argv[2]) if len(sys.argv) > 2 else 1280
    H = int(sys.argv[3]) if len(sys.argv) > 3 else 720
    D = float(sys.argv[4]) if len(sys.argv) > 4 else 4.0
    os.makedirs(out, exist_ok=True)
    sc = Scene(W, H)
    only = set(sys.argv[5].split(",")) if len(sys.argv) > 5 else None

    def grid(fps):
        return [i / float(fps) for i in range(int(round(D * fps)))]

    def held(src_fps, cap_fps):
        """Capture : à chaque instant de capture, la dernière image source déjà affichée."""
        return [np.floor(i / float(cap_fps) * src_fps + 1e-9) / float(src_fps) for i in range(int(round(D * cap_fps)))]

    jobs = {
        "verite60": (grid(60), 60), "verite50": (grid(50), 50), "src30": (grid(30), 30), "src25": (grid(25), 25),
        "src24": (grid(24), 24),
        "cap50in60": (held(50, 60), 60), "cap25in30": (held(25, 30), 30), "cap25in60": (held(25, 60), 60),
        "cap24in60": (held(24, 60), 60), "cap50in30": (held(50, 30), 30), "cap30in60": (held(30, 60), 60),
    }
    for name, (times, fps) in jobs.items():
        if only and name not in only:
            continue
        write(os.path.join(out, name + ".mp4"), sc, times, fps)
        print(name, len(times), "images")


if __name__ == "__main__":
    main()
