"""Permisos de Windows (NTFS) leídos desde el montaje SMB y evaluación por usuario.

Principio: ante cualquier duda, DENEGAR (fail closed). Un fragmento solo se usa para
responder a un usuario si el descriptor de seguridad del archivo le concede lectura.

- leer_descriptor(ruta): bytes del descriptor de seguridad vía xattr system.cifs_acl.
- analizar_descriptor(bytes): DACL normalizada (lista de ACE) o None si no se puede usar.
- huella_acl(dacl): identificador estable de una DACL (muchos archivos comparten la misma).
- puede_leer(dacl, sids_usuario): evaluación con el algoritmo de Windows.

Limitaciones conocidas (documentadas, no silenciosas):
- Los permisos del RECURSO COMPARTIDO (no NTFS) no se ven aquí; deben permitir lectura a
  los usuarios del RAG o el resultado sería más permisivo que el real.
- ACE condicionales (callback) y de objeto: se tratan de forma restrictiva.
- Sin DACL (permite todo en Windows) o DACL ilegible: se DENIEGA.
"""
from __future__ import annotations

import hashlib
import json
import os
import struct
from dataclasses import dataclass

# Tipos de ACE
ACCESS_ALLOWED = 0x00
ACCESS_DENIED = 0x01
ACCESS_ALLOWED_OBJECT = 0x05
ACCESS_DENIED_OBJECT = 0x06
ACCESS_ALLOWED_CALLBACK = 0x09
ACCESS_DENIED_CALLBACK = 0x0A
ACCESS_ALLOWED_CALLBACK_OBJECT = 0x0B
ACCESS_DENIED_CALLBACK_OBJECT = 0x0C

# Flags de ACE
INHERIT_ONLY = 0x08
INHERITED = 0x10

# Flags de control del descriptor
SE_DACL_PRESENT = 0x0004

# Derechos que implican poder LEER el contenido de un archivo
FILE_READ_DATA = 0x00000001
GENERIC_ALL = 0x10000000
GENERIC_READ = 0x80000000
MASCARA_LECTURA = FILE_READ_DATA | GENERIC_ALL | GENERIC_READ

# SID que Windows añade al token de cualquier usuario del dominio que accede por red
SIDS_IMPLICITOS = frozenset({
    "S-1-1-0",        # Todos (Everyone)
    "S-1-5-2",        # NETWORK (acceso por la red, como SMB)
    "S-1-5-11",       # Usuarios autentificados
    "S-1-5-32-545",   # BUILTIN\Usuarios (incluye Usuarios del dominio)
})

ATRIBUTOS_XATTR = ("system.cifs_acl", "system.smb3_acl")


@dataclass(frozen=True)
class ACE:
    tipo: int
    flags: int
    mascara: int
    sid: str

    @property
    def concede_lectura(self) -> bool:
        return bool(self.mascara & MASCARA_LECTURA)


def sid_a_texto(datos: bytes, pos: int = 0) -> tuple[str, int]:
    """Convierte un SID binario en 'S-1-5-21-...'. Devuelve (texto, longitud)."""
    revision, n_sub = datos[pos], datos[pos + 1]
    autoridad = int.from_bytes(datos[pos + 2:pos + 8], "big")
    subs = struct.unpack_from(f"<{n_sub}I", datos, pos + 8)
    return "-".join(["S", str(revision), str(autoridad), *map(str, subs)]), 8 + 4 * n_sub


def sid_texto_a_binario(sid: str) -> bytes:
    """Inversa de sid_a_texto (se usa en pruebas y con objectSid de LDAP)."""
    partes = sid.split("-")
    revision, autoridad, subs = int(partes[1]), int(partes[2]), [int(x) for x in partes[3:]]
    return (bytes([revision, len(subs)]) + autoridad.to_bytes(6, "big")
            + struct.pack(f"<{len(subs)}I", *subs))


def analizar_descriptor(sd: bytes) -> list[ACE] | None:
    """Devuelve la DACL como lista de ACE, o None si no hay DACL usable (=> denegar)."""
    try:
        _, _, control, _, _, _, off_dacl = struct.unpack_from("<BBHIIII", sd, 0)
        if not (control & SE_DACL_PRESENT) or off_dacl == 0:
            return None
        _, _, _, n_ace, _ = struct.unpack_from("<BBHHH", sd, off_dacl)
        pos = off_dacl + 8
        aces = []
        for _ in range(n_ace):
            tipo, flags, tam = struct.unpack_from("<BBH", sd, pos)
            if tam < 8:
                return None
            if tipo in (ACCESS_ALLOWED, ACCESS_DENIED, ACCESS_ALLOWED_CALLBACK, ACCESS_DENIED_CALLBACK):
                (mascara,) = struct.unpack_from("<I", sd, pos + 4)
                sid, _ = sid_a_texto(sd, pos + 8)
            elif tipo in (ACCESS_ALLOWED_OBJECT, ACCESS_DENIED_OBJECT,
                          ACCESS_ALLOWED_CALLBACK_OBJECT, ACCESS_DENIED_CALLBACK_OBJECT):
                mascara, obj_flags = struct.unpack_from("<II", sd, pos + 4)
                desplaz = 12 + (16 if obj_flags & 1 else 0) + (16 if obj_flags & 2 else 0)
                sid, _ = sid_a_texto(sd, pos + desplaz)
            else:
                # Tipo desconocido (auditoría, etiquetas...): no concede nada.
                pos += tam
                continue
            aces.append(ACE(tipo, flags, mascara, sid))
            pos += tam
        return aces
    except (struct.error, IndexError):
        return None


def leer_descriptor(ruta: str) -> bytes | None:
    for atributo in ATRIBUTOS_XATTR:
        try:
            return os.getxattr(ruta, atributo)
        except OSError:
            continue
    return None


def leer_dacl(ruta: str) -> list[ACE] | None:
    sd = leer_descriptor(ruta)
    return analizar_descriptor(sd) if sd else None


def huella_acl(dacl: list[ACE] | None) -> str:
    """Identificador estable de la DACL efectiva; 'sin_acl' si no hay DACL usable."""
    if dacl is None:
        return "sin_acl"
    normal = [(a.tipo, a.flags & ~INHERITED, a.mascara, a.sid) for a in dacl
              if not a.flags & INHERIT_ONLY]
    return hashlib.sha256(json.dumps(normal).encode()).hexdigest()[:32]


def dacl_a_json(dacl: list[ACE] | None) -> str:
    return json.dumps(None if dacl is None else
                      [[a.tipo, a.flags, a.mascara, a.sid] for a in dacl])


def dacl_desde_json(texto: str) -> list[ACE] | None:
    datos = json.loads(texto)
    return None if datos is None else [ACE(*x) for x in datos]


def puede_leer(dacl: list[ACE] | None, sids_usuario: set[str] | frozenset[str]) -> bool:
    """Algoritmo de Windows para el derecho de lectura, restrictivo ante lo dudoso.

    Recorre las ACE en orden; la primera que afecta al usuario y menciona lectura decide:
    denegar -> False, permitir -> True. Sin ninguna -> False.
    """
    if dacl is None:
        return False
    sids = set(sids_usuario) | SIDS_IMPLICITOS
    for ace in dacl:
        if ace.flags & INHERIT_ONLY:
            continue                      # solo se aplica a los hijos, no a este objeto
        if ace.sid not in sids or not ace.concede_lectura:
            continue
        if ace.tipo in (ACCESS_DENIED, ACCESS_DENIED_OBJECT,
                        ACCESS_DENIED_CALLBACK, ACCESS_DENIED_CALLBACK_OBJECT):
            return False                  # las denegaciones (también condicionales) mandan
        if ace.tipo in (ACCESS_ALLOWED, ACCESS_ALLOWED_OBJECT):
            return True
        # Permitir condicional: no podemos evaluar la condición -> no concede.
    return False
