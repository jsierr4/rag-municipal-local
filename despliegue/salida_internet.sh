#!/usr/bin/env bash
# =============================================================================
# Controla la salida a Internet de la VM del RAG (cortafuegos ufw de la propia VM).
#
#   sudo bash salida_internet.sh cerrar   -> sin Internet; solo DC y servidor de ficheros
#   sudo bash salida_internet.sh abrir    -> abre Internet (HTTP/HTTPS) para actualizar
#   sudo bash salida_internet.sh estado   -> muestra cómo está
#
# Con la salida cerrada la VM solo puede hablar con:
#   - el controlador de dominio: DNS, Kerberos, LDAP/LDAPS y hora
#   - el servidor de ficheros: SMB (carpeta de solo lectura)
# Las conexiones ENTRANTES (SSH desde tu PC y, más adelante, la aplicación) no cambian.
# No borra archivos: solo cambia reglas del cortafuegos de esta VM.
# =============================================================================
set -euo pipefail

DC=192.0.2.11          # controlador de dominio (DNS, Kerberos, LDAP, hora)
FS=192.0.2.13          # servidor de ficheros (SMB)

[ "$(id -u)" -eq 0 ] || { echo "Ejecuta con: sudo bash $0 cerrar|abrir|estado"; exit 1; }

case "${1:-estado}" in
cerrar)
    ufw allow OpenSSH >/dev/null                      # que no se corte tu acceso
    ufw allow out to "$DC" port 53  comment 'RAG DNS'      >/dev/null
    ufw allow out to "$DC" port 88  comment 'RAG Kerberos' >/dev/null
    ufw allow out to "$DC" port 389 comment 'RAG LDAP'     >/dev/null
    ufw allow out to "$DC" port 636 comment 'RAG LDAPS'    >/dev/null
    ufw allow out to "$DC" port 123 proto udp comment 'RAG hora' >/dev/null
    ufw allow out to "$FS" port 445 proto tcp comment 'RAG SMB'  >/dev/null
    ufw --force delete allow out 80/tcp  >/dev/null 2>&1 || true   # quita la apertura temporal, si la hay
    ufw --force delete allow out 443/tcp >/dev/null 2>&1 || true
    ufw default deny outgoing >/dev/null
    ufw --force enable >/dev/null
    echo "Salida a Internet: CERRADA"
    if curl -s -m 5 -o /dev/null https://ollama.com; then
        echo "  AVISO: todavía se llega a Internet (¿regla previa?). Revisa: sudo ufw status numbered"
    else
        echo "  Comprobado: no se llega a Internet."
    fi
    if mountpoint -q /mnt/ayto && ls /mnt/ayto >/dev/null 2>&1; then
        echo "  Carpeta de red: accesible."
    else
        echo "  AVISO: la carpeta de red no responde; revisa el montaje."
    fi
    ;;
abrir)
    ufw allow out 80/tcp  comment 'RAG temporal actualizaciones' >/dev/null
    ufw allow out 443/tcp comment 'RAG temporal actualizaciones' >/dev/null
    echo "Salida a Internet: ABIERTA (HTTP/HTTPS) para actualizar."
    echo "  Cuando termines: sudo bash $0 cerrar"
    ;;
estado)
    echo "Política de salida: $(ufw status verbose | awk -F', ' '/Default:/ {print $2}')"
    if curl -s -m 5 -o /dev/null https://ollama.com; then echo "Internet: SÍ llega"; else echo "Internet: NO llega"; fi
    ;;
*)
    echo "Uso: sudo bash $0 cerrar|abrir|estado"; exit 1 ;;
esac
