"""Descarga del original y vista de una página, con los MISMOS permisos que en Windows.

Cada descarga se comprueba en el momento contra el archivo real (no contra el índice):
  1. el documento tiene que estar en el índice (solo se ofrecen documentos indexados);
  2. la ruta tiene que quedar dentro de la carpeta de red montada (sin trucos con '..' o enlaces);
  3. los permisos NTFS ACTUALES del archivo tienen que dar lectura al usuario (si han cambiado
     desde el último escaneo, manda lo actual);
  4. el archivo no puede superar el tamaño máximo (por defecto 200 MB).
Si algo falla, no se entrega nada. El montaje es de solo lectura: nunca se modifica el original.

Limitación (la misma que el resto del RAG): se evalúan los permisos NTFS, no los del recurso
compartido; TI debe confirmar que el recurso no es más restrictivo que las NTFS.
"""
from __future__ import annotations

import shutil
import sqlite3
import subprocess
from pathlib import Path

from . import permisos

TAMANO_MAXIMO_MB = 200
TIPOS = {".pdf": "application/pdf",
         ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
         ".doc": "application/msword"}


class ErrorDescarga(Exception):
    """Mensaje apto para mostrar al usuario."""


def comprobar(ruta: str, sids: set[str], cfg: dict, conn: sqlite3.Connection,
              lector_acl=permisos.leer_dacl) -> Path:
    """Devuelve la ruta real del archivo si el usuario puede descargarlo; si no, ErrorDescarga."""
    if not cfg.get("descargas", True):
        raise ErrorDescarga("Las descargas están desactivadas.")
    if not conn.execute("SELECT 1 FROM fragmentos WHERE ruta=? LIMIT 1", (ruta,)).fetchone():
        raise ErrorDescarga("El documento no está en el índice.")
    try:
        base = Path(cfg["base"]).resolve(strict=True)
        real = (base / ruta).resolve(strict=True)
    except (OSError, KeyError, RuntimeError):
        raise ErrorDescarga("El documento ya no está en la carpeta de red.") from None
    if base not in real.parents or not real.is_file():
        raise ErrorDescarga("Ruta no válida.")
    if not permisos.puede_leer(lector_acl(str(real)), set(sids)):
        raise ErrorDescarga("No tienes permiso para descargar este documento.")
    maximo = int(cfg.get("descarga_max_mb", TAMANO_MAXIMO_MB)) * 1024 * 1024
    if real.stat().st_size > maximo:
        raise ErrorDescarga("El archivo es demasiado grande para descargarlo desde aquí; "
                            "ábrelo desde la carpeta de red.")
    return real


def leer(ruta: str, sids: set[str], cfg: dict, conn: sqlite3.Connection,
         lector_acl=permisos.leer_dacl) -> bytes:
    """Vuelve a comprobarlo todo justo antes de leer (entre mostrar el botón y pulsarlo pueden
    pasar minutos) y devuelve el contenido."""
    return comprobar(ruta, sids, cfg, conn, lector_acl).read_bytes()


def tipo_mime(ruta: str) -> str:
    return TIPOS.get(Path(ruta).suffix.lower(), "application/octet-stream")


# --------------------------------------------------------------- ver una página
LADO_MAXIMO_PX = 1600      # la imagen de la página no pasa de esto por su lado mayor (planos A0...)


def hay_ghostscript() -> bool:
    return shutil.which("gs") is not None


def se_puede_ver(ruta: str, pagina) -> bool:
    return pagina is not None and Path(ruta).suffix.lower() == ".pdf" and hay_ghostscript()


def renderizar_pagina(real: Path, pagina: int, lado_max: int = LADO_MAXIMO_PX) -> bytes:
    """PNG de UNA página (0 = la primera) con Ghostscript en modo seguro (-dSAFER), sin
    escribir nada en disco. La resolución se ajusta para que un plano grande no sea enorme."""
    try:
        from pypdf import PdfReader
        caja = PdfReader(str(real)).pages[pagina].mediabox
        ancho, alto = float(caja.width), float(caja.height)
    except Exception:
        ancho, alto = 612.0, 792.0                  # si no se puede leer el tamaño: A4/carta
    ppp = max(30, min(150, int(lado_max * 72 / max(ancho, alto, 1))))
    try:
        r = subprocess.run(
            ["gs", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-dQUIET", "-sstdout=%stderr",
             "-sDEVICE=png16m", f"-r{ppp}", "-dTextAlphaBits=4", "-dGraphicsAlphaBits=4",
             f"-dFirstPage={pagina + 1}", f"-dLastPage={pagina + 1}", "-sOutputFile=-", str(real)],
            capture_output=True, timeout=90)
    except (OSError, subprocess.TimeoutExpired):
        raise ErrorDescarga("No se ha podido mostrar esta página.") from None
    if r.returncode != 0 or not r.stdout.startswith(b"\x89PNG"):
        raise ErrorDescarga("No se ha podido mostrar esta página.")
    return r.stdout


def pagina_png(ruta: str, pagina: int, sids: set[str], cfg: dict, conn: sqlite3.Connection,
               lector_acl=permisos.leer_dacl, render=renderizar_pagina) -> bytes:
    """Imagen de una página del original, con las MISMAS comprobaciones que la descarga."""
    real = comprobar(ruta, sids, cfg, conn, lector_acl)
    if pagina is None or real.suffix.lower() != ".pdf":
        raise ErrorDescarga("Solo se pueden ver páginas de documentos PDF.")
    return render(real, int(pagina))
