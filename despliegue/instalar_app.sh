#!/usr/bin/env bash
# =============================================================================
# Aplicación de consulta del RAG como servicio (rag-app) con HTTPS. Ejecutar como administrador.
#
#   sudo bash instalar_app.sh                    -> instala/actualiza el servicio (se puede repetir)
#   sudo bash instalar_app.sh estado             -> servicio, certificado y reglas del cortafuegos
#   sudo bash instalar_app.sh ca ARCHIVO.cer     -> instala el certificado raíz EJEMPLO-Root-CA (para
#                                                   el inicio de sesión LDAPS) y prueba el DC
#   sudo bash instalar_app.sh certificado ARCHIVO.cer
#                                                -> instala el certificado del servidor firmado por
#                                                   la CA interna (sustituye al autofirmado)
#   sudo bash instalar_app.sh abrir IP [IP...]   -> permite entrar a la aplicación (443) desde esas IP
#   sudo bash instalar_app.sh cerrar IP [IP...]  -> retira ese permiso
#   sudo bash instalar_app.sh ordenes            -> (re)instala solo rag-usuarios y rag-permisos
#
# Qué hace la instalación:
#   - Clave privada y certificado en /etc/ssl/rag (la clave solo la leen root y ragsvc). Si no hay
#     certificado, crea uno AUTOFIRMADO temporal (el navegador avisará) y una solicitud (CSR) para
#     que TI la firme con la CA interna. Nunca sobrescribe una clave existente.
#   - Servicio rag-app: Streamlit como 'ragsvc' (sin privilegios) en https://<servidor>:443,
#     con el sistema en solo lectura salvo /var/lib/rag. Se reinicia solo si falla.
#   - 'ragsvc' puede arrancar/parar/reiniciar rag-app (como los demás servicios del RAG).
#   - Orden 'rag-usuarios' para gestionar quién puede entrar y 'rag-permisos' para comprobar
#     cuántos documentos vería cada usuario (solo recuentos).
#   - NO abre el cortafuegos: hasta usar 'abrir', solo se llega desde la propia VM.
# No borra nada: lo que sustituye lo copia antes con fecha.
# =============================================================================
set -euo pipefail

USUARIO=ragsvc
NOMBRE=rag01.EJEMPLO.local
CORTO=rag01
IP_VM=192.0.2.41
PUERTO=443
TLS=/etc/ssl/rag
CLAVE=$TLS/rag01.key
CERT=$TLS/rag01.crt
CSR=$TLS/rag01.csr
CA_PEM=/var/lib/rag/EJEMPLO-Root-CA.pem
CONFIG=/var/lib/rag/config.json
FECHA=$(date +%Y%m%d_%H%M%S)

[ "$(id -u)" -eq 0 ] || { echo "Ejecuta con: sudo bash $0 [estado|ca|certificado|abrir|cerrar]"; exit 1; }

copia_de() {   # copia con fecha antes de sustituir un archivo
    [ -e "$1" ] || return 0
    install -d -m 750 -o root -g "$USUARIO" "$TLS/copias"
    cp -a "$1" "$TLS/copias/$(basename "$1").$FECHA"
    echo "   copia de seguridad: $TLS/copias/$(basename "$1").$FECHA"
}

a_pem() {      # $1 entrada (DER o PEM)  $2 salida PEM
    if openssl x509 -in "$1" -noout 2>/dev/null; then
        openssl x509 -in "$1" -out "$2"
    elif openssl x509 -inform der -in "$1" -noout 2>/dev/null; then
        openssl x509 -inform der -in "$1" -out "$2"
    else
        echo "ERROR: $1 no es un certificado X.509 (ni PEM ni DER)."; exit 1
    fi
}

valida_ip() {
    python3 -c 'import ipaddress,sys; ipaddress.ip_network(sys.argv[1], strict=True)' "$1" 2>/dev/null \
        || { echo "ERROR: '$1' no es una IP (o red) válida."; exit 1; }
}

cfg() {        # lee una clave de config.json
    python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get(sys.argv[2], ""))' "$CONFIG" "$1"
}

espera_app() {
    for _ in $(seq 1 30); do
        if curl -sk -m 2 "https://127.0.0.1:$PUERTO/_stcore/health" | grep -q ok; then
            echo "Aplicación (rag-app): EN MARCHA en https://$NOMBRE/"; return 0
        fi
        sleep 2
    done
    echo "AVISO: la aplicación no responde; revisa: journalctl -u rag-app -n 50"; return 1
}

# ------------------------------------------------------------------ instalar
instalar() {
    [ -f /opt/rag/app/ragsrv/app.py ] || { echo "ERROR: falta /opt/rag/app/ragsrv/app.py"; exit 1; }
    [ -x /opt/rag/venv/bin/streamlit ] || { echo "ERROR: falta Streamlit en /opt/rag/venv"; exit 1; }

    # Carpeta legible (el CSR y el certificado son públicos); la clave se protege con sus propios permisos.
    install -d -m 755 -o root -g root "$TLS"
    if [ ! -f "$CLAVE" ]; then
        echo "Creando la clave privada del servidor..."
        (umask 077; openssl genpkey -algorithm RSA -pkeyopt rsa_keygen_bits:3072 -out "$CLAVE" 2>/dev/null)
    fi
    chown root:"$USUARIO" "$CLAVE"; chmod 640 "$CLAVE"

    SAN="subjectAltName=DNS:$NOMBRE,DNS:$CORTO,IP:$IP_VM"
    if [ ! -f "$CSR" ]; then
        openssl req -new -key "$CLAVE" -out "$CSR" -subj "/CN=$NOMBRE/O=Ayuntamiento" -addext "$SAN"
        chmod 644 "$CSR"
        echo "Solicitud de certificado para TI: $CSR"
    fi
    if [ ! -f "$CERT" ]; then
        echo "Creando un certificado AUTOFIRMADO temporal (1 año)..."
        openssl req -x509 -key "$CLAVE" -out "$CERT" -days 365 -subj "/CN=$NOMBRE/O=Ayuntamiento (temporal)" \
            -addext "$SAN" -addext "basicConstraints=critical,CA:FALSE" -addext "extendedKeyUsage=serverAuth"
        chmod 644 "$CERT"
    fi

    cat > /etc/systemd/system/rag-app.service <<EOF
[Unit]
Description=RAG: aplicación de consulta (HTTPS)
After=network-online.target ollama.service rag-chroma.service
Wants=network-online.target rag-chroma.service

[Service]
Type=simple
User=$USUARIO
Group=$USUARIO
Environment=ANONYMIZED_TELEMETRY=False
Environment=HOME=/var/lib/rag/home
WorkingDirectory=/opt/rag/app
ExecStart=/opt/rag/venv/bin/streamlit run /opt/rag/app/ragsrv/app.py \\
    --server.address 0.0.0.0 --server.port $PUERTO --server.headless true \\
    --server.sslCertFile $CERT --server.sslKeyFile $CLAVE \\
    --server.fileWatcherType none --server.runOnSave false --server.maxUploadSize 1 \\
    --browser.gatherUsageStats false --client.toolbarMode minimal \\
    --client.showErrorDetails none --global.developmentMode false --logger.level warning
Restart=always
RestartSec=5
# Solo puede abrir el puerto 443; ningún otro privilegio.
AmbientCapabilities=CAP_NET_BIND_SERVICE
CapabilityBoundingSet=CAP_NET_BIND_SERVICE
NoNewPrivileges=true
PrivateTmp=true
ProtectSystem=strict
ProtectHome=read-only
ReadWritePaths=/var/lib/rag
RestrictAddressFamilies=AF_INET AF_INET6 AF_UNIX

[Install]
WantedBy=multi-user.target
EOF

    SUDOERS=/etc/sudoers.d/rag-app
    cat > "$SUDOERS.tmp" <<EOF
$USUARIO ALL=(root) NOPASSWD: /usr/bin/systemctl start rag-app.service, /usr/bin/systemctl stop rag-app.service, /usr/bin/systemctl restart rag-app.service
EOF
    chmod 440 "$SUDOERS.tmp"
    if visudo -cf "$SUDOERS.tmp" >/dev/null; then mv "$SUDOERS.tmp" "$SUDOERS"
    else echo "ERROR: la regla de sudoers no es válida; no se instala."; exit 1; fi

    ordenes

    systemctl daemon-reload
    systemctl enable rag-app.service >/dev/null
    systemctl restart rag-app.service
    echo; espera_app || true
    echo
    echo "Cortafuegos: la aplicación solo es accesible desde las IP que autorices con:"
    echo "   sudo bash $0 abrir IP_DEL_USUARIO"
}

# ------------------------------------------------------------------ órdenes de administración
envoltorio() {   # $1 orden  $2 módulo  $3 descripción
    cat > "/usr/local/bin/$1.tmp" <<EOF
#!/bin/sh
# $3
# Se ejecuta como '$USUARIO' (sin privilegios); el administrador que la lanza queda en la auditoría.
cd /opt/rag/app || exit 1
OPERADOR="\${SUDO_USER:-\$(id -un)}"
if [ "\$(id -un)" = $USUARIO ]; then
    exec env RAG_OPERADOR="\$OPERADOR" /opt/rag/venv/bin/python -m $2 "\$@"
fi
[ "\$(id -u)" -eq 0 ] || { echo "Ejecuta con: sudo $1 \$*"; exit 1; }
exec sudo -u $USUARIO env RAG_OPERADOR="\$OPERADOR" /opt/rag/venv/bin/python -m $2 "\$@"
EOF
    chmod 755 "/usr/local/bin/$1.tmp"
    mv "/usr/local/bin/$1.tmp" "/usr/local/bin/$1"
    echo "Orden instalada: sudo $1"
}

ordenes() {
    envoltorio rag-usuarios ragsrv.usuarios \
        "Usuarios autorizados en la aplicación del RAG:  sudo rag-usuarios listar|anadir|quitar [usuario...]"
    envoltorio rag-permisos ragsrv.pruebas_permisos \
        "Prueba de permisos (solo recuentos por carpeta):  sudo rag-permisos usuario [usuario...]"
}

# ------------------------------------------------------------------ estado
estado() {
    echo "Servicio rag-app: $(systemctl is-active rag-app 2>/dev/null || true)"
    curl -sk -m 3 "https://127.0.0.1:$PUERTO/_stcore/health" | grep -q ok \
        && echo "Responde por HTTPS: sí" || echo "Responde por HTTPS: NO"
    if [ -f "$CERT" ]; then
        echo "Certificado del servidor:"
        openssl x509 -in "$CERT" -noout -subject -issuer -enddate | sed 's/^/   /'
        openssl x509 -in "$CERT" -noout -ext subjectAltName 2>/dev/null | tail -n +2 | sed 's/^ */   SAN: /'
    fi
    if [ -f "$CA_PEM" ]; then echo "Certificado raíz de la CA: instalado ($CA_PEM)"
    else echo "Certificado raíz de la CA: FALTA (sudo bash $0 ca EJEMPLO-Root-CA.cer)"; fi
    echo "Usuarios autorizados: $(python3 -c 'import json,sys; print(len(json.load(open(sys.argv[1])).get("usuarios_app", [])))' "$CONFIG")"
    echo "Reglas de entrada a la aplicación ($PUERTO):"
    ufw status | grep -E "^$PUERTO(/tcp)? " | sed 's/^/   /' || echo "   ninguna (solo accesible desde la VM)"
}

# ------------------------------------------------------------------ ca
instalar_ca() {
    [ -f "${1:-}" ] || { echo "Uso: sudo bash $0 ca /ruta/EJEMPLO-Root-CA.cer"; exit 1; }
    TMP=$(mktemp); a_pem "$1" "$TMP"
    if ! openssl x509 -in "$TMP" -noout -ext basicConstraints 2>/dev/null | grep -q "CA:TRUE"; then
        echo "ERROR: ese certificado no es de una autoridad certificadora (CA:TRUE)."; rm -f "$TMP"; exit 1
    fi
    echo "Certificado recibido:"; openssl x509 -in "$TMP" -noout -subject -enddate | sed 's/^/   /'
    if [ -f "$CA_PEM" ]; then cp -a "$CA_PEM" "$CA_PEM.$FECHA"; echo "   copia de seguridad: $CA_PEM.$FECHA"; fi
    install -m 644 -o "$USUARIO" -g "$USUARIO" "$TMP" "$CA_PEM"; rm -f "$TMP"
    echo "Instalado en $CA_PEM"
    [ "$(cfg ca_certificado)" = "$CA_PEM" ] || echo "AVISO: config.json apunta a '$(cfg ca_certificado)', no a $CA_PEM."

    DC=$(cfg ldap_servidor)
    echo "Probando LDAPS con $DC:636 y este certificado..."
    if openssl s_client -connect "$DC:636" -servername "$DC" -CAfile "$CA_PEM" -verify_return_error \
            -verify_hostname "$DC" </dev/null >/dev/null 2>&1; then
        echo "   LDAPS: certificado del DC VERIFICADO. El inicio de sesión ya debería funcionar."
    else
        echo "   LDAPS: NO se pudo verificar el certificado del DC con esta CA."
        echo "   Detalle: openssl s_client -connect $DC:636 -CAfile $CA_PEM -verify_return_error </dev/null"
    fi
}

# ------------------------------------------------------------------ certificado firmado
instalar_cert() {
    [ -f "${1:-}" ] || { echo "Uso: sudo bash $0 certificado /ruta/rag01.cer"; exit 1; }
    TMP=$(mktemp); a_pem "$1" "$TMP"
    if [ "$(openssl x509 -in "$TMP" -noout -pubkey)" != "$(openssl pkey -in "$CLAVE" -pubout)" ]; then
        echo "ERROR: el certificado no corresponde a la clave de este servidor ($CLAVE)."
        echo "       Hay que firmar la solicitud $CSR, no otra."; rm -f "$TMP"; exit 1
    fi
    openssl x509 -in "$TMP" -noout -ext subjectAltName 2>/dev/null | grep -qi "DNS:$NOMBRE" \
        || echo "AVISO: el certificado no incluye $NOMBRE en el SAN; el navegador puede quejarse."
    if [ -f "$CA_PEM" ]; then
        openssl verify -CAfile "$CA_PEM" "$TMP" >/dev/null 2>&1 \
            && echo "Firmado por la CA interna: verificado." \
            || echo "AVISO: no se verifica con $CA_PEM (¿hay una CA intermedia?)."
    fi
    copia_de "$CERT"
    install -m 644 -o root -g root "$TMP" "$CERT"; rm -f "$TMP"
    openssl x509 -in "$CERT" -noout -subject -issuer -enddate | sed 's/^/   /'
    systemctl restart rag-app.service; espera_app || true
}

# ------------------------------------------------------------------ cortafuegos
abrir() {
    [ $# -ge 1 ] || { echo "Uso: sudo bash $0 abrir IP [IP...]"; exit 1; }
    for ip in "$@"; do
        valida_ip "$ip"
        ufw allow proto tcp from "$ip" to any port "$PUERTO" comment 'RAG app' >/dev/null
        echo "Permitido: $ip -> $PUERTO/tcp"
    done
    echo "Recuerda: también hace falta la regla en el cortafuegos corporativo (la puerta de enlace)."
}

cerrar() {
    [ $# -ge 1 ] || { echo "Uso: sudo bash $0 cerrar IP [IP...]"; exit 1; }
    for ip in "$@"; do
        valida_ip "$ip"
        ufw delete allow proto tcp from "$ip" to any port "$PUERTO" >/dev/null 2>&1 \
            && echo "Retirado: $ip" || echo "No había regla para $ip"
    done
}

ORDEN="${1:-instalar}"; shift || true
case "$ORDEN" in
    instalar)    instalar ;;
    estado)      estado ;;
    ca)          instalar_ca "$@" ;;
    certificado) instalar_cert "$@" ;;
    abrir)       abrir "$@" ;;
    cerrar)      cerrar "$@" ;;
    ordenes)     ordenes ;;
    *) echo "Orden desconocida: $ORDEN (instalar|estado|ca|certificado|abrir|cerrar|ordenes)"; exit 1 ;;
esac
