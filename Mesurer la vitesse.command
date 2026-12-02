#!/bin/bash
# Fluidificator (Mac) — banc de mesure : décodage, encodeurs, calcul, traitement complet. Rapport dans essais/.
cd "$(dirname "$0")" || exit 1
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
PY=""
for c in python3 /opt/homebrew/bin/python3 /usr/local/bin/python3 /usr/bin/python3; do
  if command -v "$c" >/dev/null 2>&1 && "$c" -c 'import sys; sys.exit(0 if sys.version_info >= (3, 8) else 1)' 2>/dev/null; then
    PY="$c"; break
  fi
done
if [ -z "$PY" ]; then
  echo "  Python 3 est introuvable. Dans le Terminal, tapez :  xcode-select --install"
  read -r -p "  Appuyez sur Entrée pour fermer."; exit 1
fi
echo ""
echo "  Mesure de la vitesse du Fluidificator sur ce Mac (2 à 4 minutes, ne rien lancer d'autre)…"
echo ""
"$PY" fluidificator.py --mesure
echo ""
read -r -t 600 -p "  Terminé. Appuyez sur Entrée pour fermer."
