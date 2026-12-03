#!/usr/bin/env bash
# =============================================================================
# Preparación de la VM Ubuntu Server (26.04 o 24.04 LTS) para el RAG municipal (100 % local).
#
# Ejecutar UNA sola vez, en la consola de la VM, con un usuario administrador:
#     sudo bash preparar_servidor.sh
#
# Qué hace:
#   1. Instala paquetes: Python, LibreOffice (convertir .doc), OCR en español,
#      cliente SMB, utilidades LDAP y SSH.
#   2. Crea el usuario de servicio 'ragsvc' SIN sudo y autoriza la clave SSH de
#      despliegue (solo esa clave; 'ragsvc' no tiene contraseña). Es distinto
#      de tu usuario administrador.
#   3. Instala Ollama escuchando SOLO en 127.0.0.1 y descarga los modelos.
#   4. Monta la carpeta de red en SOLO LECTURA con la cuenta de servicio.
#      La contraseña se pide aquí y se guarda en /etc/rag/smb.cred (solo root).
#   5. Activa el cortafuegos dejando pasar únicamente SSH.
#
# Nada de esto envía documentos fuera: Ollama solo descarga modelos.
# =============================================================================
set -euo pipefail

CLAVE_SSH='ssh-ed25519 PON_AQUI_TU_CLAVE_PUBLICA rag-despliegue'
USUARIO=ragsvc
MONTAJE=/mnt/ayto
CRED=/etc/rag/smb.cred
MODELOS="qwen3-embedding:0.6b qwen2.5:1.5b-instruct qwen2.5:7b-instruct"

if [ "$(id -u)" -ne 0 ]; then echo "Ejecuta con: sudo bash $0"; exit 1; fi
. /etc/os-release
case "${VERSION_ID:-}" in
    24.04|26.04) ;;
    *) echo "AVISO: pensado para Ubuntu 24.04 o 26.04 LTS (esta VM tiene ${VERSION_ID:-?})." ;;
esac

echo
echo "== 1/5 Paquetes del sistema"
export DEBIAN_FRONTEND=noninteractive
apt-get update -q
apt-get install -y -q \
    openssh-server python3-venv python3-dev build-essential git curl sqlite3 \
    cifs-utils smbclient ldap-utils \
    libreoffice-writer-nogui ocrmypdf tesseract-ocr-spa ufw
systemctl enable --now ssh

echo
echo "== 2/5 Usuario de servicio '$USUARIO' (sin sudo, sin contraseña, solo clave SSH)"
id -u "$USUARIO" >/dev/null 2>&1 || useradd --create-home --shell /bin/bash "$USUARIO"
if id -nG "$USUARIO" | tr ' ' '\n' | grep -qxE 'sudo|admin|wheel'; then
    echo "ERROR: '$USUARIO' tiene permisos de administrador; el usuario de servicio no debe tenerlos."
    exit 1
fi
install -d -o "$USUARIO" -g "$USUARIO" -m 700 "/home/$USUARIO/.ssh"
touch "/home/$USUARIO/.ssh/authorized_keys"
grep -qxF "$CLAVE_SSH" "/home/$USUARIO/.ssh/authorized_keys" || echo "$CLAVE_SSH" >> "/home/$USUARIO/.ssh/authorized_keys"
chown "$USUARIO:$USUARIO" "/home/$USUARIO/.ssh/authorized_keys"
chmod 600 "/home/$USUARIO/.ssh/authorized_keys"
# /opt/rag: código   /var/lib/rag: índice y textos extraídos (solo 'ragsvc' puede leerlos)
install -d -o "$USUARIO" -g "$USUARIO" -m 750 /opt/rag /var/lib/rag

echo
echo "== 3/5 Ollama (solo accesible desde la propia VM)"
if ! command -v ollama >/dev/null 2>&1; then
    curl -fsSL https://ollama.com/install.sh | sh
fi
install -d /etc/systemd/system/ollama.service.d
cat > /etc/systemd/system/ollama.service.d/rag.conf <<'EOF'
[Service]
Environment="OLLAMA_HOST=127.0.0.1:11434"
Environment="OLLAMA_KEEP_ALIVE=30m"
Environment="OLLAMA_NUM_PARALLEL=2"
EOF
systemctl daemon-reload
systemctl enable ollama
systemctl restart ollama
sleep 5
for m in $MODELOS; do
    echo "   descargando $m ..."
    ollama pull "$m"
done

echo
echo "== 4/5 Carpeta de red en SOLO LECTURA"
install -d -m 750 -o root -g root /etc/rag
if [ ! -s "$CRED" ]; then
    read -rp "   Dominio de Windows (p. ej. AYTO): " DOMINIO
    read -rp "   Usuario de la cuenta de servicio de SOLO LECTURA: " CUENTA
    read -rsp "   Contraseña (no se muestra): " CLAVE; echo
    ( umask 077; printf 'username=%s\npassword=%s\ndomain=%s\n' "$CUENTA" "$CLAVE" "$DOMINIO" > "$CRED" )
    unset CLAVE
    chown root:root "$CRED"
    chmod 600 "$CRED"
fi
install -d -m 755 "$MONTAJE"
if ! grep -q "[[:space:]]$MONTAJE[[:space:]]" /etc/fstab; then
    read -rp "   Recurso a indexar, con barras normales (//servidor/recurso): " RECURSO
    echo "$RECURSO $MONTAJE cifs credentials=$CRED,ro,vers=3.1.1,seal,uid=$(id -u "$USUARIO"),gid=$(id -g "$USUARIO"),file_mode=0440,dir_mode=0550,nofail,_netdev 0 0" >> /etc/fstab
fi
systemctl daemon-reload
mountpoint -q "$MONTAJE" || mount "$MONTAJE"

echo
echo "== 5/5 Cortafuegos (solo SSH por ahora)"
ufw allow OpenSSH >/dev/null
ufw --force enable >/dev/null

echo
echo "================ COMPROBACIONES ================"
if mountpoint -q "$MONTAJE"; then
    echo "Carpeta de red montada: SÍ ($(find "$MONTAJE" -maxdepth 1 -mindepth 1 | wc -l) elementos en la raíz)"
    # Se comprueba por las opciones de montaje: no se escribe nada en la carpeta de red.
    if findmnt -no OPTIONS "$MONTAJE" | tr ',' '\n' | grep -qx ro; then
        echo "Solo lectura: SÍ"
    else
        echo "SOLO LECTURA: NO (¡revisar antes de seguir!)"
    fi
else
    echo "Carpeta de red montada: NO (revisa la ruta, la cuenta o el dominio)"
fi
echo "Modelos en Ollama:"; ollama list | sed 's/^/   /'
echo "Ollama escucha en: $(ss -ltnH 'sport = :11434' | awk '{print $4}' | head -1)"
echo "IP de esta VM (pásamela para conectarme): $(hostname -I | awk '{print $1}')"
echo "================================================="

# ---------------------------------------------------------------------------
# Paso opcional, SIEMPRE el último: fijar la IP estática.
# No borra la configuración del instalador: añade un archivo que tiene prioridad.
# Si estás conectado por SSH, la conexión se cortará al aplicarlo: vuelve a
# entrar con la IP nueva. Si algo falla, la consola de VMware sigue funcionando.
# ---------------------------------------------------------------------------
echo
read -rp "¿Fijar ahora una IP estática? (s/N): " FIJAR
if [ "${FIJAR,,}" = "s" ]; then
    IFACE=$(ip route show default | awk '{print $5; exit}')
    read -rp "   IP fija [192.0.2.45]: " IPFIJA;        IPFIJA=${IPFIJA:-192.0.2.45}
    read -rp "   Máscara en bits [24]: " MASCARA;        MASCARA=${MASCARA:-24}
    read -rp "   Puerta de enlace [192.0.2.1]: " GW;     GW=${GW:-192.0.2.1}
    read -rp "   DNS [192.0.2.11]: " DNS;                DNS=${DNS:-192.0.2.11}
    read -rp "   Dominio de búsqueda [EJEMPLO.local]: " DOM; DOM=${DOM:-EJEMPLO.local}
    if ping -c 2 -W 1 "$IPFIJA" >/dev/null 2>&1 && ! hostname -I | grep -qw "$IPFIJA"; then
        echo "   ¡$IPFIJA responde al ping: parece ocupada! No se cambia nada."
    else
        # Evitar que cloud-init reescriba la red en cada arranque.
        if [ -d /etc/cloud/cloud.cfg.d ]; then
            echo "network: {config: disabled}" > /etc/cloud/cloud.cfg.d/99-rag-red-fija.cfg
        fi
        cat > /etc/netplan/90-rag-ip-fija.yaml <<EOF
network:
  version: 2
  ethernets:
    $IFACE:
      dhcp4: false
      addresses: [$IPFIJA/$MASCARA]
      routes:
        - to: default
          via: $GW
      nameservers:
        addresses: [$DNS]
        search: [$DOM]
EOF
        chmod 600 /etc/netplan/90-rag-ip-fija.yaml
        echo "   Interfaz $IFACE -> $IPFIJA/$MASCARA, puerta $GW, DNS $DNS"
        echo "   Aplicando... (si estás por SSH, reconecta a $IPFIJA)"
        netplan generate && netplan apply
        echo "   IP fija aplicada: $(hostname -I | awk '{print $1}')"
    fi
fi
