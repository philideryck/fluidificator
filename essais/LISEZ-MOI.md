# Essais du Fluidificator 4.3.4

Tout se lance depuis ce dossier ; rien n'est écrit ailleurs que dans `t720/` (vidéos d'essai, fabriquées une fois) et un dossier temporaire.

| Fichier | Rôle |
|---|---|
| `gen.py` | fabrique les vidéos d'essai **avec vérité terrain** : une scène synthétique rendue à n'importe quel instant → `verite60`, `verite50`, sources 24 / 25 / 30 i/s, et les captures saccadées `cap50in60`, `cap25in30`, `cap25in60`, `cap24in60`, `cap30in60`, `cap50in30` |
| `psnr.py` | compare image par image un résultat à la vérité (PSNR moyen, 5ᵉ centile, minimum) |
| `run_tests41.py` | 45 essais de bout en bout (garde-fou local : objet qui entre vite par le bord (4.3.2) + liseré noir au bord pendant un panoramique (4.3.1) + les 27 de la 4.0 + 5 de robustesse 4.1 + indépendance vis-à-vis de l'Atelier Multimédia (4.2) + instants float64 (4.2.1) + contrôle de stabilité du banc (4.2.2) + 720p proposé sur 2 cœurs, dont un essai serveur ignoré sur plus de 2 cœurs (4.2.3) + 6 essais 4.3 : lecture de « ce qui limite », profil machine et cœurs utilisés (PC 2 cœurs, Mac 4 + 4), dépôt sans copie et restes, pause / reprise à l'image près et second lancement écarté, arrêt brutal (SIGKILL) puis reprise de la file, veille / extinction en fin de file ; processus de calcul tué, décodeur / encodeur bloqués, peu de mémoire, destination occupée, annulation pendant un blocage) : qualité contre la vérité, cadence retrouvée, coupes, plan fixe, extrait, pistes / sous-titres / chapitres, source tronquée, fichier illisible, disque plein, mémoire partagée en panne, HEVC 10 bits, entrelacé, cadence variable, doublons au hasard, annulation, serveur local |
| `test_cadence.py` | essais unitaires du recalage (classe `Cadence`) avec un producteur simulé : 30 cas (motifs usuels, bruit de compression, passages calmes, images perdues, changement de cadence, phase décalée, hasard) |

```
python3 run_tests41.py                      # teste ../fluidificator.py
python3 run_tests41.py /chemin/fluidificator.py "cadence"     # un autre fichier, seulement les essais dont le nom contient « cadence »
python3 run_tests41.py "" "4.1|4.2|4.3"     # plusieurs filtres séparés par | (utile par tranches de moins de 3 min dans la machine virtuelle du Mac)
python3 test_cadence.py                     # ≈ 2 s
```

Il faut `ffmpeg`, `ffprobe`, numpy et OpenCV (ceux du moteur conviennent). Durée : ≈ 7 min sur 2 cœurs, ≈ 5 min sur 4.
À lancer au premier plan : lancée en arrière-plan (`&`), la suite hérite d'un Ctrl+C ignoré et les deux essais d'annulation échouent à tort.
Avant de livrer une nouvelle version : les deux suites à 100 %, ici **et** dans la machine virtuelle du Mac. Depuis la 4.2, le Fluidificator est indépendant de l'Atelier Multimédia : les suites du moteur de l'atelier ne le concernent plus.

Valeurs de référence (4.0, « Équilibrée », processeur) : 30 → 60 : 37,7 dB · 25 → 60 : 36,6 · capture 50 dans 60 → 60 : 38,3 (28,5 en 3.9) · 25 dans 30 → 60 : 36,5 (26,9) · 25 dans 60 → 60 : 36,5 (27,4) · 24 dans 60 → 60 : 36,5 (29,8).

`run_tests40.py` : ancienne suite (4.0), gardée pour comparaison.

Banc de mesure d'une machine : `python3 ../fluidificator.py --mesure` (ou « Mesurer la vitesse » dans le dossier) → `mesure_<machine>_<date>.txt` ici.
