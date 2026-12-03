"""Extracción de texto de PDF, DOCX y DOC, y fragmentación para el índice.

- PDF: texto por página (para citar la página). Si casi no tiene texto, se marca para OCR.
- DOCX: párrafos y tablas en orden, más encabezados y pies (como la app del piloto).
- DOC: LibreOffice (sin interfaz) lo convierte a DOCX en una carpeta temporal PROPIA
  y se extrae como un DOCX. El original no se toca; el temporal se descarta al acabar.

Nada de esto envía datos fuera de la VM.
"""
from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field

# pypdf avisa de fuentes que no puede analizar del todo; no afecta al texto y llena el registro.
logging.getLogger("pypdf").setLevel(logging.ERROR)

MAX_PAGINAS_PDF = 2000
MAX_CARACTERES = 3_000_000           # por documento; más de esto se trunca y se avisa
MIN_CARACTERES_POR_PAGINA = 40       # por debajo, el PDF se considera escaneado -> OCR
TIEMPO_MAX_LIBREOFFICE = 180         # segundos por documento

TAMANO_FRAGMENTO = 500
SOLAPE_FRAGMENTO = 100
PATRON_SECCION = re.compile(r"(?m)(?=^[ \t]*\d+\.[ \t]+[A-ZÁÉÍÓÚÑ])")


class ErrorExtraccion(Exception):
    """El documento no se puede leer (cifrado, dañado, demasiado grande...)."""


@dataclass
class Extraccion:
    partes: list[tuple[str, int | None]] = field(default_factory=list)   # (texto, página o None)
    necesita_ocr: bool = False
    avisos: list[str] = field(default_factory=list)

    @property
    def caracteres(self) -> int:
        return sum(len(t) for t, _ in self.partes)


# ----------------------------------------------------------------------------- PDF
def extraer_pdf(ruta: str) -> Extraccion:
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        with open(ruta, "rb") as f:
            lector = PdfReader(f)
            if lector.is_encrypted:
                try:
                    if not lector.decrypt(""):
                        raise ErrorExtraccion("PDF cifrado con contraseña")
                except Exception as e:
                    raise ErrorExtraccion("PDF cifrado con contraseña") from e
            n = len(lector.pages)
            if n > MAX_PAGINAS_PDF:
                raise ErrorExtraccion(f"PDF con demasiadas páginas ({n})")
            resultado = Extraccion()
            total = 0
            for i, pagina in enumerate(lector.pages):
                try:
                    texto = (pagina.extract_text() or "").strip()
                except Exception:
                    texto = ""
                if texto:
                    resultado.partes.append((texto, i))
                    total += len(texto)
                if total > MAX_CARACTERES:
                    resultado.avisos.append("texto truncado por tamaño")
                    break
    except ErrorExtraccion:
        raise
    except (PdfReadError, OSError, ValueError, KeyError) as e:
        raise ErrorExtraccion(f"PDF ilegible ({type(e).__name__})") from e

    if n and total / n < MIN_CARACTERES_POR_PAGINA:
        resultado.necesita_ocr = True
        resultado.partes = []
    return resultado


# ---------------------------------------------------------------------------- DOCX
def _parrafos_y_tablas(documento):
    """Texto de párrafos, tablas y encabezados/pies de un DOCX, en orden."""
    from docx.oxml.table import CT_Tbl
    from docx.oxml.text.paragraph import CT_P
    from docx.table import Table
    from docx.text.paragraph import Paragraph

    for elemento in documento.element.body.iterchildren():
        if isinstance(elemento, CT_P):
            texto = Paragraph(elemento, documento).text.strip()
            if texto:
                yield texto
        elif isinstance(elemento, CT_Tbl):
            filas = list(Table(elemento, documento).rows)
            cabecera = [c.text.strip() for c in filas[0].cells] if filas else []
            for n, fila in enumerate(filas):
                valores = [c.text.strip() for c in fila.cells]
                if n > 0 and len(cabecera) == len(valores) and any(cabecera):
                    partes = [f"{k}: {v}" if k else v for k, v in zip(cabecera, valores) if v]
                else:
                    partes = [v for v in valores if v]
                if partes:
                    yield " | ".join(dict.fromkeys(partes))   # celdas combinadas repetidas

    vistos = set()
    for seccion in documento.sections:
        for titulo, zona in (("Encabezado", seccion.header), ("Pie de página", seccion.footer)):
            textos = [p.text.strip() for p in zona.paragraphs]
            textos += [" | ".join(c.text.strip() for c in fila.cells if c.text.strip())
                       for tabla in zona.tables for fila in tabla.rows]
            for texto in textos:
                if texto and (titulo, texto) not in vistos:
                    vistos.add((titulo, texto))
                    yield f"{titulo}: {texto}"


def extraer_docx(ruta: str) -> Extraccion:
    from docx import Document as WordDocument

    try:
        with open(ruta, "rb") as f:
            documento = WordDocument(f)
        texto = "\n".join(_parrafos_y_tablas(documento))
    except Exception as e:                       # zip dañado, XML inválido...
        raise ErrorExtraccion(f"DOCX ilegible ({type(e).__name__})") from e
    resultado = Extraccion()
    if len(texto) > MAX_CARACTERES:
        texto = texto[:MAX_CARACTERES]
        resultado.avisos.append("texto truncado por tamaño")
    if texto.strip():
        resultado.partes.append((texto, None))
    return resultado


# ----------------------------------------------------------------------------- DOC
def libreoffice_disponible() -> bool:
    return shutil.which("soffice") is not None


def extraer_doc(ruta: str) -> Extraccion:
    """Convierte el .doc a .docx con LibreOffice en una carpeta temporal propia."""
    if not libreoffice_disponible():
        raise ErrorExtraccion("LibreOffice no está instalado")
    with tempfile.TemporaryDirectory(prefix="rag_doc_") as tmp:
        perfil = f"file://{tmp}/perfil"            # perfil aislado: permite varias conversiones
        # Copia local del original (la carpeta de red es de solo lectura y así LibreOffice
        # no intenta crear archivos de bloqueo junto al original).
        copia = os.path.join(tmp, "entrada.doc")
        shutil.copyfile(ruta, copia)
        try:
            proc = subprocess.run(
                ["soffice", f"-env:UserInstallation={perfil}", "--headless", "--norestore",
                 "--nolockcheck", "--convert-to", "docx:MS Word 2007 XML", "--outdir", tmp, copia],
                capture_output=True, timeout=TIEMPO_MAX_LIBREOFFICE, check=False)
        except subprocess.TimeoutExpired as e:
            raise ErrorExtraccion("LibreOffice tardó demasiado") from e
        salida = os.path.join(tmp, "entrada.docx")
        if proc.returncode != 0 or not os.path.exists(salida):
            raise ErrorExtraccion("LibreOffice no pudo convertir el documento")
        return extraer_docx(salida)


# ------------------------------------------------------------------------- general
EXTRACTORES = {"pdf": extraer_pdf, "docx": extraer_docx, "doc": extraer_doc}


def extraer(ruta: str, formato: str) -> Extraccion:
    try:
        extractor = EXTRACTORES[formato]
    except KeyError as e:
        raise ErrorExtraccion(f"formato no soportado: {formato}") from e
    return extractor(ruta)


def fragmentar(extraccion: Extraccion) -> list[dict]:
    """Divide en fragmentos de ~500 caracteres (solape 100), respetando secciones numeradas.

    Devuelve dicts {texto, pagina, seccion, ordinal}.
    """
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    divisor = RecursiveCharacterTextSplitter(chunk_size=TAMANO_FRAGMENTO,
                                             chunk_overlap=SOLAPE_FRAGMENTO)
    fragmentos = []
    for texto, pagina in extraccion.partes:
        for parte in PATRON_SECCION.split(texto):
            parte = parte.strip()
            if not parte:
                continue
            encabezado = re.match(r"^\d+\.[ \t]+[^\n]+", parte)
            seccion = encabezado.group().strip()[:120] if encabezado else ""
            for trozo in divisor.split_text(parte):
                fragmentos.append({"texto": trozo, "pagina": pagina, "seccion": seccion,
                                   "ordinal": len(fragmentos)})
    return fragmentos
