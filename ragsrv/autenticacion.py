"""Inicio de sesión contra el Active Directory por LDAPS y obtención de los grupos (SID).

- Se autentica con las credenciales del propio usuario (bind simple sobre LDAPS, TLS
  verificado con el certificado raíz de la CA interna). La contraseña no se guarda.
- Se rechazan contraseñas vacías (en LDAP equivaldrían a un acceso anónimo).
- Solo pueden entrar los usuarios de la lista `usuarios_app` de la configuración, salvo que
  `exigir_lista` sea false: entonces vale cualquier cuenta del dominio.
- Tras varios fallos seguidos con una cuenta se deja de preguntar al DC por ella unos minutos.
- Devuelve el SID del usuario y TODOS sus grupos de seguridad (atributo tokenGroups,
  que incluye grupos anidados y el grupo principal), que es lo que usa el filtro de
  permisos del índice.
"""
from __future__ import annotations

import re
import ssl
import threading
import time
from dataclasses import dataclass, field

from .permisos import sid_a_texto

PATRON_USUARIO = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class ErrorAutenticacion(Exception):
    """Mensaje apto para mostrar al usuario (sin detalles internos)."""


@dataclass
class Usuario:
    cuenta: str
    nombre: str
    sids: set[str] = field(default_factory=set)


def normalizar_cuenta(texto: str) -> str:
    """Acepta 'usuario', 'DOMINIO\\usuario' o 'usuario@dominio' y devuelve 'usuario'."""
    t = (texto or "").strip()
    if "\\" in t:
        t = t.split("\\", 1)[1]
    if "@" in t:
        t = t.split("@", 1)[0]
    return t.lower()


def _conexion_ldaps(cfg: dict, cuenta: str, clave: str):
    from ldap3 import Connection, Server, SIMPLE, Tls

    tls = Tls(validate=ssl.CERT_REQUIRED, ca_certs_file=cfg["ca_certificado"],
              version=ssl.PROTOCOL_TLS_CLIENT)
    servidor = Server(cfg["ldap_servidor"], port=636, use_ssl=True, tls=tls,
                      get_info=None, connect_timeout=8)
    return Connection(servidor, user=f"{cuenta}@{cfg['dominio']}", password=clave,
                      authentication=SIMPLE, auto_bind=False, receive_timeout=10,
                      read_only=True, raise_exceptions=False)


def esta_autorizada(cuenta: str, cfg: dict) -> bool:
    """¿Puede entrar la cuenta (ya normalizada)? Con `"exigir_lista": false` en config.json, vale
    cualquier cuenta del dominio con su contraseña; si no, tiene que estar en `usuarios_app`.
    En los dos casos, los documentos los deciden sus permisos de Windows."""
    if cfg.get("exigir_lista", True) is False:
        return bool(cuenta)
    return cuenta.lower() in {u.lower() for u in cfg.get("usuarios_app", [])}


# Freno por cuenta, común a toda la aplicación (no basta con abrir otra ventana): evita probar
# contraseñas y que desde aquí se bloqueen cuentas del dominio a base de fallos.
MAX_FALLOS, VENTANA_FALLOS = 5, 5 * 60
_fallos: dict[str, list[float]] = {}
_cerrojo = threading.Lock()


def _frenada(cuenta: str, ahora: float) -> bool:
    with _cerrojo:
        recientes = [t for t in _fallos.get(cuenta, []) if ahora - t < VENTANA_FALLOS]
        if recientes:
            _fallos[cuenta] = recientes
        else:
            _fallos.pop(cuenta, None)
        return len(recientes) >= MAX_FALLOS


def _anotar_fallo(cuenta: str, ahora: float) -> None:
    with _cerrojo:
        if len(_fallos) > 5000:                  # nombres inventados: se olvidan los caducados
            for c in [c for c, ts in _fallos.items() if ahora - ts[-1] >= VENTANA_FALLOS]:
                del _fallos[c]
        _fallos.setdefault(cuenta, []).append(ahora)


def escapar_filtro(valor: str) -> str:
    """Escapado de filtros LDAP (RFC 4515). La cuenta ya viene validada, esto es una segunda barrera."""
    return "".join(f"\\{ord(c):02x}" if c in "\\*()\x00" else c for c in valor)


def autenticar(texto_usuario: str, clave: str, cfg: dict, conexion=_conexion_ldaps) -> Usuario:
    cuenta = normalizar_cuenta(texto_usuario)
    if not PATRON_USUARIO.match(cuenta):
        raise ErrorAutenticacion("Usuario no válido.")
    if not clave:
        raise ErrorAutenticacion("Escribe tu contraseña.")
    if not esta_autorizada(cuenta, cfg):
        raise ErrorAutenticacion("Tu usuario no está autorizado a usar esta aplicación.")
    if _frenada(cuenta, time.time()):
        raise ErrorAutenticacion("Demasiados intentos fallidos con este usuario. Espera unos minutos.")

    try:
        c = conexion(cfg, cuenta, clave)
        if not c.bind():
            _anotar_fallo(cuenta, time.time())
            raise ErrorAutenticacion("Usuario o contraseña incorrectos.")
        usuario = leer_cuenta(c, cfg, cuenta)
        c.unbind()
    except ErrorAutenticacion:
        raise
    except Exception as e:                       # red, TLS, certificado...
        raise ErrorAutenticacion("No se puede contactar con el controlador de dominio.") from e
    return usuario


def leer_cuenta(c, cfg: dict, cuenta: str) -> Usuario:
    """Con una conexión ya autenticada, lee el nombre, el SID y TODOS los grupos de `cuenta`.

    La usa el inicio de sesión (cada persona se lee a sí misma) y la herramienta de pruebas
    de permisos (un administrador lee a los usuarios piloto). Falla cerrado: sin grupos, error.
    """
    base = cfg["ldap_base"]
    c.search(base, f"(&(objectClass=user)(sAMAccountName={escapar_filtro(cuenta)}))",
             attributes=["distinguishedName", "displayName"], size_limit=2)
    if len(c.entries) != 1:
        raise ErrorAutenticacion("No se encuentra tu cuenta en el directorio.")
    dn = c.entries[0].entry_dn
    entrada = c.entries[0]
    nombre = (str(entrada.displayName.value or cuenta)
              if "displayName" in entrada.entry_attributes else cuenta)
    c.search(dn, "(objectClass=*)", search_scope="BASE",
             attributes=["objectSid", "tokenGroups"])
    if len(c.entries) != 1:
        raise ErrorAutenticacion("No se pueden leer tus grupos.")
    crudo = c.entries[0].entry_raw_attributes
    sids = {sid_a_texto(s)[0] for s in crudo.get("tokenGroups", [])}
    sids |= {sid_a_texto(s)[0] for s in crudo.get("objectSid", [])}
    if len(sids) < 2:                            # usuario + al menos su grupo principal
        raise ErrorAutenticacion("No se han podido obtener tus permisos.")
    return Usuario(cuenta=cuenta, nombre=nombre or cuenta, sids=sids)
