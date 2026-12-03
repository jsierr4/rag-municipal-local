#!/usr/bin/env bash
# =============================================================================
# Servicios del RAG (systemd). Ejecutar como administrador:  sudo bash instalar_servicios.sh
# Se puede volver a ejecutar: actualiza los servicios sin borrar datos.
#
#   rag-chroma     -> servidor del índice vectorial (127.0.0.1:8000, solo local). Permite que
#                     el indexador y la aplicación de consulta usen el índice a la vez.
#   rag-indexador  -> escanea, extrae e indexa SIN límite de tiempo hasta acabar. El
#                     temporizador lo relanza cada día a las 20:00 (si ya está en marcha, no hace nada).
#   rag-ocr        -> cola de escaneados SIN límite; el temporizador lo intenta cada hora y solo
#                     trabaja cuando el indexador ha terminado (comparten bloqueo).
#
# Todo se ejecuta como 'ragsvc' (sin privilegios), con el sistema en solo lectura salvo
# /var/lib/rag, y el indexador se NIEGA a procesar documentos si la VM tiene Internet.
# Además 'ragsvc' puede arrancar/parar SOLO estos tres servicios. No borra nada.
# =============================================================================
set -euo pipefail
[ "$(id -u)" -eq 0 ] || { echo "Ejecuta con: sudo bash $0"; exit 1; }

USUARIO=ragsvc
install -d -o "$USUARIO" -g "$USUARIO" -m 750 /var/lib/rag /var/lib/rag/home

proteccion() {
cat <<EOF
User=$USUARIO
Group=$USUARIO
Environment=ANONYMIZED_TELEMETRY=False
Environment=HOME=/var/lib/rag/home
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/var/lib/rag
EOF
}

cat > /etc/systemd/system/rag-chroma.service <<EOF
[Unit]
Description=RAG: servidor del índice vectorial (Chroma, solo local)
After=network.target

[Service]
Type=simple
$(proteccion)
ExecStart=/opt/rag/venv/bin/chroma run --path /var/lib/rag/chroma --host 127.0.0.1 --port 8000
Restart=on-failure
RestartSec=10
TimeoutStopSec=120

[Install]
WantedBy=multi-user.target
EOF

trabajo() {   # $1 descripción, $2 orden, $3 nice
cat <<EOF
[Unit]
Description=$1
After=network-online.target remote-fs.target ollama.service rag-chroma.service
Wants=network-online.target
Requires=rag-chroma.service

[Service]
Type=oneshot
$(proteccion)
WorkingDirectory=/opt/rag/app
ExecStart=/opt/rag/venv/bin/python -m ragsrv.indexador $2
Nice=$3
IOSchedulingClass=idle
TimeoutStartSec=infinity
TimeoutStopSec=900
KillSignal=SIGTERM
EOF
}
trabajo "RAG: escaneo e indexación" "escanear" 10 > /etc/systemd/system/rag-indexador.service
trabajo "RAG: OCR de PDF escaneados" "ocr" 19 > /etc/systemd/system/rag-ocr.service

cat > /etc/systemd/system/rag-indexador.timer <<'EOF'
[Unit]
Description=RAG: indexación diaria

[Timer]
OnCalendar=*-*-* 20:00
Persistent=true

[Install]
WantedBy=timers.target
EOF

cat > /etc/systemd/system/rag-ocr.timer <<'EOF'
[Unit]
Description=RAG: OCR (se intenta cada hora)

[Timer]
OnCalendar=hourly
RandomizedDelaySec=300

[Install]
WantedBy=timers.target
EOF

SUDOERS=/etc/sudoers.d/rag-ragsvc
cat > "$SUDOERS.tmp" <<EOF
$USUARIO ALL=(root) NOPASSWD: /usr/bin/systemctl start rag-indexador.service, /usr/bin/systemctl stop rag-indexador.service, /usr/bin/systemctl start rag-ocr.service, /usr/bin/systemctl stop rag-ocr.service, /usr/bin/systemctl start rag-chroma.service, /usr/bin/systemctl stop rag-chroma.service, /usr/bin/systemctl restart rag-chroma.service
EOF
chmod 440 "$SUDOERS.tmp"
if visudo -cf "$SUDOERS.tmp" >/dev/null; then
    mv "$SUDOERS.tmp" "$SUDOERS"
else
    echo "ERROR: la regla de sudoers no es válida; no se instala."; exit 1
fi

systemctl daemon-reload
systemctl enable rag-chroma.service rag-indexador.timer rag-ocr.timer
systemctl restart rag-chroma.service

echo
echo "Esperando al servidor del índice..."
for i in $(seq 1 90); do
    if curl -s -m 2 http://127.0.0.1:8000/api/v2/heartbeat >/dev/null; then
        echo "Servidor del índice (rag-chroma): EN MARCHA"; break
    fi
    sleep 2
done
curl -s -m 2 http://127.0.0.1:8000/api/v2/heartbeat >/dev/null || echo "AVISO: el servidor del índice no responde; revisa: journalctl -u rag-chroma -n 30"
echo
systemctl list-timers 'rag-*' --no-pager | sed 's/^/   /'
