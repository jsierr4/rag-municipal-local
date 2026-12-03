"""Pruebas de la descarga de originales (carpeta y permisos FICTICIOS)."""
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import descargas as dl  # noqa: E402
from ragsrv.permisos import ACCESS_ALLOWED, ACCESS_DENIED, ACE, FILE_READ_DATA  # noqa: E402

D = "S-1-5-21-9-9-9"
ANA, LUIS, URBANISMO = f"{D}-1101", f"{D}-1102", f"{D}-2002"
SOLO_URBANISMO = [ACE(ACCESS_ALLOWED, 0, FILE_READ_DATA, URBANISMO)]
URBANISMO_SIN_LUIS = [ACE(ACCESS_DENIED, 0, FILE_READ_DATA, LUIS), ACE(ACCESS_ALLOWED, 0, FILE_READ_DATA, URBANISMO)]


class PruebasDescarga(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        raiz = Path(self.tmp.name)
        self.base = raiz / "montaje"
        (self.base / "Urbanismo" / "Planos").mkdir(parents=True)
        (self.base / "Urbanismo" / "Planos" / "plano ficticio.pdf").write_bytes(b"%PDF-ficticio")
        (self.base / "Urbanismo" / "grande ficticio.pdf").write_bytes(b"x" * (2 * 1024 * 1024))
        (raiz / "fuera.pdf").write_bytes(b"secreto ficticio")
        self.cfg = {"base": str(self.base), "descarga_max_mb": 1}
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE fragmentos (id TEXT, ruta TEXT)")
        for r in ("Urbanismo/Planos/plano ficticio.pdf", "Urbanismo/grande ficticio.pdf",
                  "../fuera.pdf", "Urbanismo/borrado ficticio.pdf"):
            self.conn.execute("INSERT INTO fragmentos VALUES ('x', ?)", (r,))
        self.acls = {}

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def lector(self, ruta):
        return self.acls.get(Path(ruta).name, SOLO_URBANISMO)

    def leer(self, ruta, sids, cfg=None):
        return dl.leer(ruta, sids, cfg or self.cfg, self.conn, lector_acl=self.lector)

    def test_con_permiso_descarga_el_original(self):
        self.assertEqual(self.leer("Urbanismo/Planos/plano ficticio.pdf", {ANA, URBANISMO}), b"%PDF-ficticio")
        self.assertEqual(dl.tipo_mime("a/b/Plano.PDF"), "application/pdf")

    def test_sin_permiso_no(self):
        with self.assertRaisesRegex(dl.ErrorDescarga, "permiso"):
            self.leer("Urbanismo/Planos/plano ficticio.pdf", {ANA})

    def test_manda_el_permiso_actual_del_archivo(self):
        self.leer("Urbanismo/Planos/plano ficticio.pdf", {LUIS, URBANISMO})       # hoy sí
        self.acls["plano ficticio.pdf"] = URBANISMO_SIN_LUIS                        # le deniegan
        with self.assertRaises(dl.ErrorDescarga):
            self.leer("Urbanismo/Planos/plano ficticio.pdf", {LUIS, URBANISMO})
        self.acls["plano ficticio.pdf"] = None                                      # ilegible: denegar
        with self.assertRaises(dl.ErrorDescarga):
            self.leer("Urbanismo/Planos/plano ficticio.pdf", {ANA, URBANISMO})

    def test_solo_documentos_del_indice_y_dentro_del_montaje(self):
        (self.base / "Urbanismo" / "no indexado.pdf").write_bytes(b"x")
        for ruta in ("Urbanismo/no indexado.pdf", "../fuera.pdf", "Urbanismo/borrado ficticio.pdf"):
            with self.assertRaises(dl.ErrorDescarga, msg=ruta):
                self.leer(ruta, {ANA, URBANISMO})
        if os.name == "posix":                      # un enlace que apunta fuera tampoco
            os.symlink(Path(self.tmp.name) / "fuera.pdf", self.base / "Urbanismo" / "enlace.pdf")
            self.conn.execute("INSERT INTO fragmentos VALUES ('x', 'Urbanismo/enlace.pdf')")
            with self.assertRaises(dl.ErrorDescarga):
                self.leer("Urbanismo/enlace.pdf", {ANA, URBANISMO})

    def test_tamano_maximo_y_desactivado(self):
        with self.assertRaisesRegex(dl.ErrorDescarga, "grande"):
            self.leer("Urbanismo/grande ficticio.pdf", {ANA, URBANISMO})
        with self.assertRaisesRegex(dl.ErrorDescarga, "desactivadas"):
            self.leer("Urbanismo/Planos/plano ficticio.pdf", {ANA, URBANISMO}, {**self.cfg, "descargas": False})


PS_FICTICIO = b"""%!PS
<< /PageSize [200 300] >> setpagedevice
/Helvetica findfont 20 scalefont setfont
20 150 moveto (Pagina 1) show showpage
20 150 moveto (Pagina 2) show showpage
"""


@unittest.skipUnless(dl.hay_ghostscript(), "sin Ghostscript (solo en la VM)")
class PruebasVerPagina(PruebasDescarga):
    def setUp(self):
        super().setUp()
        import subprocess
        ps = Path(self.tmp.name) / "ficticio.ps"
        ps.write_bytes(PS_FICTICIO)
        self.pdf = self.base / "Urbanismo" / "Planos" / "dos paginas ficticio.pdf"
        subprocess.run(["gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite",
                        f"-sOutputFile={self.pdf}", str(ps)], check=True)
        self.conn.execute("INSERT INTO fragmentos VALUES ('x', 'Urbanismo/Planos/dos paginas ficticio.pdf')")

    def test_imagen_de_la_pagina_pedida(self):
        from io import BytesIO
        from PIL import Image
        png = dl.pagina_png("Urbanismo/Planos/dos paginas ficticio.pdf", 1, {ANA, URBANISMO},
                            self.cfg, self.conn, lector_acl=self.lector)
        img = Image.open(BytesIO(png))
        self.assertEqual(img.format, "PNG")
        self.assertAlmostEqual(img.height, 300 * 150 / 72, delta=3)      # 150 ppp como máximo
        self.assertTrue(dl.se_puede_ver("a/b.PDF", 0))
        self.assertFalse(dl.se_puede_ver("a/b.docx", 0))
        self.assertFalse(dl.se_puede_ver("a/b.pdf", None))

    def test_misma_proteccion_que_la_descarga(self):
        with self.assertRaises(dl.ErrorDescarga):
            dl.pagina_png("Urbanismo/Planos/dos paginas ficticio.pdf", 0, {ANA}, self.cfg, self.conn,
                          lector_acl=self.lector)
        with self.assertRaisesRegex(dl.ErrorDescarga, "mostrar"):         # página que no existe
            dl.pagina_png("Urbanismo/Planos/dos paginas ficticio.pdf", 9, {ANA, URBANISMO}, self.cfg,
                          self.conn, lector_acl=self.lector)

    def test_plano_grande_no_da_imagen_enorme(self):
        from io import BytesIO
        from PIL import Image
        ps = Path(self.tmp.name) / "a0.ps"
        ps.write_bytes(b"%!PS\n<< /PageSize [2384 3370] >> setpagedevice\n0 0 moveto 2384 3370 lineto stroke showpage\n")
        a0 = self.base / "Urbanismo" / "Planos" / "a0 ficticio.pdf"
        import subprocess
        subprocess.run(["gs", "-q", "-dSAFER", "-dBATCH", "-dNOPAUSE", "-sDEVICE=pdfwrite",
                        f"-sOutputFile={a0}", str(ps)], check=True)
        img = Image.open(BytesIO(dl.renderizar_pagina(a0, 0)))
        self.assertLessEqual(max(img.size), dl.LADO_MAXIMO_PX + 50)


if __name__ == "__main__":
    unittest.main()
