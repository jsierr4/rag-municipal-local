"""Pruebas de extracción y fragmentación con documentos FICTICIOS."""
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ragsrv import extraccion as ex  # noqa: E402
from utilidades import escribir_docx, escribir_pdf  # noqa: E402


class PruebasExtraccion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_pdf_con_texto_y_paginas(self):
        pdf = escribir_pdf(self.dir / "a.pdf", [
            ["1. Programa ficticio", "Inauguracion el 13 de abril en la Plaza Mayor Imaginaria."] * 3,
            ["2. Presupuesto", "El presupuesto inventado asciende a 1000 euros."] * 3])
        r = ex.extraer(str(pdf), "pdf")
        self.assertFalse(r.necesita_ocr)
        self.assertEqual([pag for _, pag in r.partes], [0, 1])
        frags = ex.fragmentar(r)
        self.assertTrue(any("1000 euros" in f["texto"] and f["pagina"] == 1 for f in frags))
        self.assertTrue(all(len(f["texto"]) <= ex.TAMANO_FRAGMENTO for f in frags))

    def test_pdf_escaneado_va_a_ocr(self):
        pdf = escribir_pdf(self.dir / "escaneado.pdf", [[], [], []])
        r = ex.extraer(str(pdf), "pdf")
        self.assertTrue(r.necesita_ocr)
        self.assertEqual(r.partes, [])

    def test_pdf_con_contrasena_y_pdf_danado(self):
        from pypdf import PdfReader, PdfWriter
        original = escribir_pdf(self.dir / "b.pdf", [["Texto ficticio protegido"] * 5])
        w = PdfWriter()
        for pagina in PdfReader(str(original)).pages:
            w.add_page(pagina)
        w.encrypt("clave-ficticia")
        cifrado = self.dir / "cifrado.pdf"
        with open(cifrado, "wb") as f:
            w.write(f)
        with self.assertRaises(ex.ErrorExtraccion):
            ex.extraer(str(cifrado), "pdf")
        danado = self.dir / "danado.pdf"
        danado.write_bytes(b"%PDF-1.4\nesto no es un pdf")
        with self.assertRaises(ex.ErrorExtraccion):
            ex.extraer(str(danado), "pdf")

    def test_docx_tablas_y_encabezado(self):
        r = ex.extraer(str(escribir_docx(self.dir / "c.docx")), "docx")
        texto = r.partes[0][0]
        self.assertIn("Concepto: Coste total ficticio | Importe: 45.300,00 €", texto)
        self.assertIn("Encabezado: Servicio ficticio de cultura. Tel. 000 111 222", texto)
        secciones = {f["seccion"] for f in ex.fragmentar(r)}
        self.assertIn("1. Objeto de la convocatoria ficticia", secciones)
        self.assertIn("2. Plazo de presentación", secciones)

    def test_docx_danado(self):
        malo = self.dir / "malo.docx"
        malo.write_bytes(b"PK\x03\x04 no es un docx")
        with self.assertRaises(ex.ErrorExtraccion):
            ex.extraer(str(malo), "docx")

    @unittest.skipUnless(shutil.which("soffice"), "LibreOffice no instalado (solo en la VM)")
    def test_doc_antiguo_con_libreoffice(self):
        docx = escribir_docx(self.dir / "origen.docx")
        subprocess.run(["soffice", f"-env:UserInstallation=file://{self.dir}/perfil", "--headless",
                        "--convert-to", "doc", "--outdir", str(self.dir), str(docx)],
                       capture_output=True, timeout=180, check=True)
        doc = self.dir / "origen.doc"
        self.assertTrue(doc.exists())
        r = ex.extraer(str(doc), "doc")
        texto = r.partes[0][0]
        self.assertIn("45.300,00", texto)
        self.assertIn("diez días hábiles", texto)


if __name__ == "__main__":
    unittest.main()
