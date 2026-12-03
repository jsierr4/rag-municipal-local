"""OCR de PDF escaneados con OCRmyPDF + Tesseract (español), en la propia VM.

- Se ejecuta con prioridad baja (nice/ionice) para no frenar al resto del sistema.
- Solo reconoce las páginas SIN texto (--skip-text).
- El texto reconocido se guarda en una caché por huella de contenido
  (/var/lib/rag/ocr/<huella>.txt, solo legible por el usuario de servicio): un mismo
  documento nunca se procesa dos veces. El PDF intermedio se descarta.
- El original no se toca: se lee desde el montaje de solo lectura.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from .extraccion import ErrorExtraccion, Extraccion

IDIOMA = "spa"
TIEMPO_MAX_DOCUMENTO = 3600          # segundos
TIEMPO_MAX_PAGINA = 180


def ocr_disponible() -> bool:
    return shutil.which("ocrmypdf") is not None and shutil.which("tesseract") is not None


def _desde_texto(texto: str) -> Extraccion:
    """El 'sidecar' de OCRmyPDF separa las páginas con salto de página (\\f)."""
    r = Extraccion()
    for i, pagina in enumerate(texto.split("\f")):
        pagina = pagina.strip()
        if pagina and "[OCR skipped on page" not in pagina:
            r.partes.append((pagina, i))
    return r


def ocr_pdf(ruta: str, huella: str, dir_cache: str | Path, hilos: int = 2) -> tuple[Extraccion, bool]:
    """Devuelve (extracción, venía_de_caché)."""
    dir_cache = Path(dir_cache)
    dir_cache.mkdir(parents=True, exist_ok=True, mode=0o700)
    cache = dir_cache / f"{huella}.txt"
    if cache.exists():
        return _desde_texto(cache.read_text(encoding="utf-8")), True
    if not ocr_disponible():
        raise ErrorExtraccion("OCRmyPDF/Tesseract no instalados")

    with tempfile.TemporaryDirectory(prefix="rag_ocr_") as tmp:
        entrada = os.path.join(tmp, "entrada.pdf")
        shutil.copyfile(ruta, entrada)                 # copia local: el original no se toca
        sidecar = os.path.join(tmp, "texto.txt")
        orden = ["ocrmypdf", "-l", IDIOMA, "--skip-text", "--rotate-pages",
                 "--optimize", "0", "--output-type", "pdf", "--jobs", str(hilos),
                 "--tesseract-timeout", str(TIEMPO_MAX_PAGINA), "--quiet",
                 "--sidecar", sidecar, entrada, os.path.join(tmp, "salida.pdf")]
        if shutil.which("ionice"):
            orden = ["ionice", "-c", "3"] + orden
        orden = ["nice", "-n", "19"] + orden
        try:
            proc = subprocess.run(orden, capture_output=True, timeout=TIEMPO_MAX_DOCUMENTO, check=False)
        except subprocess.TimeoutExpired as e:
            raise ErrorExtraccion("OCR demasiado lento (tiempo máximo superado)") from e
        # 0 = bien; 6 = ya tenía texto (no es error para nosotros)
        if proc.returncode not in (0, 6) or not os.path.exists(sidecar):
            raise ErrorExtraccion(f"OCR fallido (código {proc.returncode})")
        texto = Path(sidecar).read_text(encoding="utf-8", errors="replace")

    temporal = cache.with_suffix(f".tmp{os.getpid()}")
    temporal.write_text(texto, encoding="utf-8")
    os.chmod(temporal, 0o600)
    os.replace(temporal, cache)                        # escritura atómica de la caché
    return _desde_texto(texto), False


def medir(ruta: str, huella: str, dir_cache: str | Path, hilos: int = 2) -> dict:
    """Utilidad para estimar velocidad: segundos y páginas (sin mostrar texto)."""
    t = time.time()
    r, de_cache = ocr_pdf(ruta, huella, dir_cache, hilos)
    return {"segundos": round(time.time() - t, 1), "paginas_con_texto": len(r.partes),
            "caracteres": r.caracteres, "de_cache": de_cache}
