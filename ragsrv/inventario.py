"""Inventario de la carpeta de red y detección de cambios (SQLite).

Recorre SOLO las carpetas configuradas bajo el montaje de solo lectura y, para cada
documento indexable, guarda: tamaño, fecha, huella SHA-256 del contenido y permisos.
NUNCA borra ni modifica archivos de origen: solo los lee.

Estado del CONTENIDO (columna estado):
  nuevo                -> hay que indexarlo (nunca se ha indexado)
  cambiado             -> contenido distinto o reaparecido tras retirarse: reindexar
  permisos_cambiados   -> mismo contenido, otros permisos: actualizar permisos en el índice
  indexado             -> al día
  pendiente_ocr        -> PDF escaneado: espera a la cola de OCR
  retirado             -> el indexador ya lo sacó del ÍNDICE (el original no se toca)
  error                -> no se pudo leer nunca (se reintenta en el siguiente escaneo)

PRESENCIA (columna escaneos_ausente): 0 = visto en el último escaneo; N = lleva N
escaneos sin aparecer. Con N >= ESCANEOS_PARA_RETIRAR el indexador lo saca del índice.

Protecciones contra falsos "borrados":
  - si el montaje no está o la carpeta raíz no responde, el escaneo se aborta;
  - si se ven muchos menos archivos que la vez anterior, no se marca nada como ausente;
  - un archivo solo pasa a "retirar" tras ESCANEOS_PARA_RETIRAR escaneos sin aparecer.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import permisos

EXTENSIONES = {".pdf": "pdf", ".docx": "docx", ".doc": "doc"}
TAMANO_MAXIMO = 200 * 1024 * 1024          # documentos de más de 200 MB se ignoran
ESCANEOS_PARA_RETIRAR = 3
UMBRAL_GRANDE = 5_000_000          # bytes: los archivos mayores se indexan al final
UMBRAL_CAIDA = 0.5                         # <50 % de los vistos la última vez -> sospechoso

ESQUEMA = """
CREATE TABLE IF NOT EXISTS archivos (
    ruta TEXT PRIMARY KEY,          -- relativa a la raíz del montaje
    formato TEXT NOT NULL,
    tamano INTEGER,
    mtime REAL,
    huella TEXT,
    acl_id TEXT,
    estado TEXT NOT NULL,
    visto_en INTEGER,
    escaneos_ausente INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    actualizado REAL
);
CREATE INDEX IF NOT EXISTS idx_archivos_estado ON archivos(estado);
CREATE TABLE IF NOT EXISTS acls (
    acl_id TEXT PRIMARY KEY,
    dacl_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS escaneos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    inicio REAL, fin REAL,
    vistos INTEGER, nuevos INTEGER, cambiados INTEGER, permisos INTEGER,
    ausentes INTEGER, a_retirar INTEGER, errores INTEGER, ignorados INTEGER,
    resultado TEXT
);
"""


class EscaneoAbortado(RuntimeError):
    pass


@dataclass
class Resumen:
    vistos: int = 0
    nuevos: int = 0
    cambiados: int = 0
    permisos: int = 0
    ausentes: int = 0
    a_retirar: int = 0
    errores: int = 0
    ignorados: int = 0
    huellas_calculadas: int = 0
    avisos: list[str] = field(default_factory=list)


def conectar(ruta_db: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(ruta_db), timeout=60)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(ESQUEMA)
    return conn


def huella_archivo(ruta: str) -> str:
    h = hashlib.sha256()
    with open(ruta, "rb") as f:
        for bloque in iter(lambda: f.read(1024 * 1024), b""):
            h.update(bloque)
    return h.hexdigest()


def _recorrer(base: str, carpetas: list[str], resumen: Resumen):
    """Genera (ruta_absoluta, ruta_relativa, stat, formato) de documentos indexables."""
    pila = [os.path.join(base, c) if c else base for c in carpetas]
    while pila:
        actual = pila.pop()
        try:
            with os.scandir(actual) as it:
                for e in it:
                    try:
                        if e.is_symlink():
                            continue
                        st = e.stat(follow_symlinks=False)
                        if getattr(st, "st_file_attributes", 0) & 0x400:
                            continue
                        if e.is_dir(follow_symlinks=False):
                            pila.append(e.path)
                            continue
                        if not e.is_file(follow_symlinks=False):
                            continue
                    except OSError:
                        resumen.errores += 1
                        continue
                    formato = EXTENSIONES.get(os.path.splitext(e.name)[1].lower())
                    if (formato is None or e.name.startswith("~$")
                            or st.st_size == 0 or st.st_size > TAMANO_MAXIMO):
                        resumen.ignorados += 1
                        continue
                    yield e.path, os.path.relpath(e.path, base), st, formato
        except OSError:
            resumen.errores += 1


def escanear(conn: sqlite3.Connection, base: str, carpetas: list[str],
             lector_acl=permisos.leer_dacl, requiere_montaje: bool = True) -> Resumen:
    """Un escaneo completo de las carpetas indicadas (rutas relativas a `base`)."""
    if requiere_montaje and not os.path.ismount(base):
        raise EscaneoAbortado("La carpeta de red no está montada: no se escanea.")
    for c in carpetas:
        raiz = os.path.join(base, c) if c else base
        try:
            os.listdir(raiz)
        except OSError as e:
            raise EscaneoAbortado(f"No se puede leer una carpeta configurada ({type(e).__name__}).")

    resumen = Resumen()
    inicio = time.time()
    cur = conn.execute("INSERT INTO escaneos(inicio, resultado) VALUES (?, 'en curso')", (inicio,))
    escaneo = cur.lastrowid
    conn.commit()

    anteriores = {r[0]: r for r in conn.execute(
        "SELECT ruta, tamano, mtime, huella, acl_id, estado FROM archivos")}
    vistos_antes = conn.execute(
        "SELECT COUNT(*) FROM archivos WHERE escaneos_ausente = 0 AND estado != 'retirado'").fetchone()[0]

    for absoluta, relativa, st, formato in _recorrer(base, carpetas, resumen):
        resumen.vistos += 1
        previo = anteriores.get(relativa)
        try:
            dacl = lector_acl(absoluta)
            acl_id = permisos.huella_acl(dacl)
            conn.execute("INSERT OR IGNORE INTO acls(acl_id, dacl_json) VALUES (?, ?)",
                         (acl_id, permisos.dacl_a_json(dacl)))
            mismo_tamano_fecha = (previo is not None and previo[1] == st.st_size
                                  and previo[2] == st.st_mtime and previo[3])
            if mismo_tamano_fecha:
                huella = previo[3]
            else:
                huella = huella_archivo(absoluta)
                resumen.huellas_calculadas += 1

            anterior = previo[5] if previo else None
            if anterior is None or anterior == "error":
                estado = "nuevo"                       # nunca indexado
                resumen.nuevos += 1
            elif anterior == "retirado":
                estado = "cambiado"                    # reaparece: volver a indexar
                resumen.cambiados += 1
            elif previo[3] != huella:
                estado = "nuevo" if anterior == "nuevo" else "cambiado"
                resumen.cambiados += estado == "cambiado"
            elif anterior in ("nuevo", "cambiado", "pendiente_ocr"):
                estado = anterior                      # sigue pendiente (indexar u OCR)
            elif previo[4] != acl_id:
                estado = "permisos_cambiados"
                resumen.permisos += 1
            else:
                estado = anterior                      # indexado o permisos_cambiados pendiente

            conn.execute("""
                INSERT INTO archivos(ruta, formato, tamano, mtime, huella, acl_id, estado,
                                     visto_en, escaneos_ausente, error, actualizado)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, NULL, ?)
                ON CONFLICT(ruta) DO UPDATE SET
                    formato=excluded.formato, tamano=excluded.tamano, mtime=excluded.mtime,
                    huella=excluded.huella, acl_id=excluded.acl_id, estado=excluded.estado,
                    visto_en=excluded.visto_en, escaneos_ausente=0, error=NULL,
                    actualizado=excluded.actualizado
            """, (relativa, formato, st.st_size, st.st_mtime, huella, acl_id, estado,
                  escaneo, time.time()))
        except OSError as e:
            resumen.errores += 1
            conn.execute("""
                INSERT INTO archivos(ruta, formato, estado, visto_en, error, actualizado)
                VALUES (?, ?, 'error', ?, ?, ?)
                ON CONFLICT(ruta) DO UPDATE SET visto_en=excluded.visto_en,
                    escaneos_ausente=0, error=excluded.error, actualizado=excluded.actualizado,
                    estado=CASE WHEN archivos.estado IN ('nuevo', 'error') THEN 'error'
                                ELSE archivos.estado END
            """, (relativa, formato, escaneo, type(e).__name__, time.time()))
        if resumen.vistos % 2000 == 0:
            conn.commit()

    # --- Ausencias, con protección frente a cortes de red ---
    sospechoso = vistos_antes > 20 and resumen.vistos < vistos_antes * UMBRAL_CAIDA
    if sospechoso:
        resumen.avisos.append(
            f"Se han visto {resumen.vistos} archivos frente a {vistos_antes} la vez anterior: "
            "no se marca nada como ausente (posible corte de red).")
    else:
        prefijos = [c.rstrip("/\\") for c in carpetas if c]
        filas = conn.execute(
            "SELECT ruta, escaneos_ausente FROM archivos "
            "WHERE (visto_en IS NULL OR visto_en != ?) AND estado != 'retirado'", (escaneo,)).fetchall()
        for ruta, n_ausente in filas:
            if prefijos and not any(ruta == p or ruta.startswith(p + os.sep) for p in prefijos):
                continue                       # fuera de las carpetas escaneadas: no se toca
            n_ausente += 1
            if n_ausente >= ESCANEOS_PARA_RETIRAR:
                resumen.a_retirar += 1
            else:
                resumen.ausentes += 1
            conn.execute("UPDATE archivos SET escaneos_ausente=?, actualizado=? WHERE ruta=?",
                         (n_ausente, time.time(), ruta))

    conn.execute("""UPDATE escaneos SET fin=?, vistos=?, nuevos=?, cambiados=?, permisos=?,
                    ausentes=?, a_retirar=?, errores=?, ignorados=?, resultado=? WHERE id=?""",
                 (time.time(), resumen.vistos, resumen.nuevos, resumen.cambiados, resumen.permisos,
                  resumen.ausentes, resumen.a_retirar, resumen.errores, resumen.ignorados,
                  "sospechoso" if sospechoso else "ok", escaneo))
    conn.commit()
    return resumen


def recuento_por_estado(conn: sqlite3.Connection) -> dict[str, int]:
    """Recuento para informes (sin nombres): estados de contenido + presencia."""
    datos = dict(conn.execute(
        "SELECT estado, COUNT(*) FROM archivos WHERE escaneos_ausente = 0 GROUP BY estado"))
    datos["ausentes"] = conn.execute(
        "SELECT COUNT(*) FROM archivos WHERE escaneos_ausente BETWEEN 1 AND ? AND estado != 'retirado'",
        (ESCANEOS_PARA_RETIRAR - 1,)).fetchone()[0]
    datos["a_retirar_del_indice"] = conn.execute(
        "SELECT COUNT(*) FROM archivos WHERE escaneos_ausente >= ? AND estado != 'retirado'",
        (ESCANEOS_PARA_RETIRAR,)).fetchone()[0]
    return datos


def pendientes(conn: sqlite3.Connection):
    """Lo que el indexador debe hacer: (indexar, actualizar_permisos, retirar_del_indice)."""
    # Orden por coste, para que cuanto antes haya el máximo de documentos consultables:
    #   0) PDF y DOCX pequeños, 1) .doc pequeños (conversión con LibreOffice, ~0,7 s),
    #   2) cualquier archivo grande (> UMBRAL_GRANDE; un PDF grande puede tardar horas).
    indexar = conn.execute("SELECT ruta, formato, huella, acl_id FROM archivos "
                           "WHERE escaneos_ausente = 0 AND estado IN ('nuevo', 'cambiado') "
                           "ORDER BY CASE WHEN tamano > ? THEN 2 WHEN formato = 'doc' THEN 1 ELSE 0 END, "
                           "tamano", (UMBRAL_GRANDE,)).fetchall()
    actualizar = conn.execute("SELECT ruta, acl_id FROM archivos "
                              "WHERE escaneos_ausente = 0 AND estado = 'permisos_cambiados'").fetchall()
    retirar = conn.execute("SELECT ruta FROM archivos WHERE escaneos_ausente >= ? "
                           "AND estado != 'retirado'", (ESCANEOS_PARA_RETIRAR,)).fetchall()
    return indexar, actualizar, [r[0] for r in retirar]


def pendientes_ocr(conn: sqlite3.Connection, limite: int = 50):
    """PDF escaneados presentes que esperan OCR: los más pequeños primero y los planos al final
    (3/12/2026: ya se pueden pedir por su ficha y el OCR saca poco de ellos)."""
    return conn.execute("SELECT ruta, huella, acl_id FROM archivos WHERE escaneos_ausente = 0 "
                        "AND estado = 'pendiente_ocr' ORDER BY lower(ruta) LIKE '%plano%', tamano LIMIT ?",
                        (limite,)).fetchall()


def marcar(conn: sqlite3.Connection, ruta: str, estado: str, error: str | None = None) -> None:
    """El indexador informa del resultado: indexado, retirado o error."""
    conn.execute("UPDATE archivos SET estado=?, error=?, actualizado=? WHERE ruta=?",
                 (estado, error, time.time(), ruta))
