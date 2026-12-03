"""Prueba de OCR con un PDF escaneado FICTICIO (solo imagen). Solo se ejecuta en la VM."""
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ragsrv import extraccion as ex  # noqa: E402
from ragsrv import ocr               # noqa: E402
from utilidades import escribir_docx  # noqa: E402

HAY_HERRAMIENTAS = all(shutil.which(h) for h in ("soffice", "gs", "ocrmypdf", "tesseract"))


def normal(t):
    t = unicodedata.normalize("NFKD", t.lower())
    return "".join(c for c in t if not unicodedata.combining(c))


@unittest.skipUnless(HAY_HERRAMIENTAS, "LibreOffice/Ghostscript/OCRmyPDF solo están en la VM")
class PruebasOCR(unittest.TestCase):
    def test_pdf_solo_imagen_se_reconoce_y_se_cachea(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            docx = escribir_docx(d / "ficticio.docx")
            subprocess.run(["soffice", f"-env:UserInstallation=file://{d}/perfil", "--headless",
                            "--convert-to", "pdf", "--outdir", str(d), str(docx)],
                           capture_output=True, timeout=180, check=True)
            escaneado = d / "escaneado.pdf"
            subprocess.run(["gs", "-q", "-sDEVICE=pdfimage24", "-r200", "-o", str(escaneado),
                            str(d / "ficticio.pdf")], capture_output=True, timeout=180, check=True)

            self.assertTrue(ex.extraer(str(escaneado), "pdf").necesita_ocr)

            t = time.time()
            r, de_cache = ocr.ocr_pdf(str(escaneado), "huella_ficticia", d / "cache")
            segundos = time.time() - t
            texto = normal(" ".join(t for t, _ in r.partes))
            self.assertFalse(de_cache)
            self.assertIn("convocatoria", texto)
            self.assertIn("plazo", texto)
            self.assertEqual(r.partes[0][1], 0)                       # página 1
            print(f"\n    OCR de 1 página ficticia: {segundos:.1f} s", file=sys.stderr)

            r2, de_cache2 = ocr.ocr_pdf(str(escaneado), "huella_ficticia", d / "cache")
            self.assertTrue(de_cache2)
            self.assertEqual(r2.partes, r.partes)


if __name__ == "__main__":
    unittest.main()
