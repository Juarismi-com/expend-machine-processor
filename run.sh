. .venv/bin/activate

# Actualizacion a pedido (services/auto_update_service.py): si la version nueva no
# llega a contactar la api despues de varios arranques, vuelve al commit anterior.
if [ -f .update_pending ]; then
    INTENTOS=$(( $(cat .update_attempts 2>/dev/null || echo 0) + 1 ))
    echo "$INTENTOS" > .update_attempts
    if [ "$INTENTOS" -gt 3 ]; then
        ANTES=$(python3 -c 'import json; print(json.load(open(".update_pending"))["antes"])' 2>/dev/null)
        if [ -n "$ANTES" ]; then
            echo "[run.sh] la version nueva no arranco en $((INTENTOS - 1)) intentos, vuelvo a $ANTES"
            git reset --hard --quiet "$ANTES"
        fi
        rm -f .update_pending .update_attempts
    fi
fi

pip3 install -r ./requirements.txt
flask run --host 0.0.0.0 --port 5001 --debug
