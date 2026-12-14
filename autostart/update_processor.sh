#!/bin/bash
# Actualiza el processor desde git y reinicia el servicio si hubo cambios.
# Lo ejecuta automatica-vending-update.service (como root), disparado por el timer.
# Si despues de reiniciar la app no responde, vuelve al commit anterior.

set -u

REPO_DIR="${REPO_DIR:-/home/rasp/automatica-vending/expend-machine-processor}"
REPO_USER="${REPO_USER:-rasp}"
BRANCH="${UPDATE_BRANCH:-main}"
SERVICE="${SERVICE:-automatica-vending}"
HEALTH_URL="${HEALTH_URL:-http://127.0.0.1:5001/}"
HEALTH_TIMEOUT="${HEALTH_TIMEOUT:-120}"  # segundos esperando que la app levante

log() { echo "[update] $*"; }

# git corre como el usuario dueño del repo (usa sus claves ssh)
git_rasp() { runuser -u "$REPO_USER" -- git -C "$REPO_DIR" "$@"; }

wait_healthy() {
    local waited=0
    while [ "$waited" -lt "$HEALTH_TIMEOUT" ]; do
        if curl -fsS -m 5 "$HEALTH_URL" >/dev/null 2>&1; then
            return 0
        fi
        sleep 5
        waited=$((waited + 5))
    done
    return 1
}

# No pisar cambios hechos a mano en la maquina
if [ -n "$(git_rasp status --porcelain --untracked-files=no)" ]; then
    log "hay cambios locales sin commitear en $REPO_DIR, no se actualiza"
    git_rasp status --short --untracked-files=no
    exit 1
fi

if ! git_rasp fetch --quiet origin "$BRANCH"; then
    log "no se pudo hacer fetch de origin/$BRANCH (sin internet o sin acceso al repo)"
    exit 1
fi

PREV=$(git_rasp rev-parse HEAD)
TARGET=$(git_rasp rev-parse "origin/$BRANCH")

if [ "$PREV" = "$TARGET" ]; then
    log "sin cambios ($PREV)"
    exit 0
fi

log "actualizando $PREV -> $TARGET"
git_rasp log --oneline "$PREV..$TARGET"

if ! git_rasp merge --ff-only --quiet "$TARGET"; then
    log "no se puede avanzar con fast-forward (la rama local diverge de origin/$BRANCH)"
    exit 1
fi

# run.sh ya hace pip install y las migraciones corren al iniciar la app
systemctl restart "$SERVICE"

if wait_healthy; then
    log "ok, $SERVICE responde en $TARGET"
    exit 0
fi

log "la app no respondio en ${HEALTH_TIMEOUT}s, volviendo a $PREV"
git_rasp reset --hard --quiet "$PREV"
systemctl restart "$SERVICE"

if wait_healthy; then
    log "rollback ok, $SERVICE responde en $PREV"
else
    log "rollback hecho pero $SERVICE sigue sin responder, revisar: journalctl -u $SERVICE"
fi
exit 1
