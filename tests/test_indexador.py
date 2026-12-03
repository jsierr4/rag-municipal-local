"""Prueba de principio a fin con una carpeta FICTICIA: escanear -> extraer -> OCR -> indexar
-> buscar con permisos -> modificar -> desaparecer -> retirar del índice.

Los archivos que "desaparecen" se MUEVEN fuera (no se borran).
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from ragsrv import extraccion          # noqa: E402
from ragsrv import indexador as idx    # noqa: E402
from ragsrv import inventario as inv   # noqa: E402
from ragsrv import permisos as p       # noqa: E402
from ragsrv.indice import Indice       # noqa: E402
from test_indice import embeber_falso  # noqa: E402
from utilidades import escribir_docx, escribir_pdf  # noqa: E402

D = "S-1-5-21-9-9-9"
ANA, CULTURA, URBANISMO = f"{D}-1101", f"{D}-2001", f"{D}-2002"
HAY_OCR = all(shutil.which(h) for h in ("soffice", "gs", "ocrmypdf", "tesseract"))


class PruebaCompleta(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        t = Path(self.tmp.name)
        self.base, self.fuera = t / "montaje", t / "fuera"
        (self.base / "Cultura").mkdir(parents=True)
        (self.base / "Urbanismo").mkdir(parents=True)
        self.fuera.mkdir()
        self.conn = inv.conectar(t / "rag.sqlite")
        self.indice = Indice(self.conn, t / "chroma", embeber=embeber_falso)
        self.cache = t / "ocr"

        escribir_pdf(self.base / "Cultura" / "festival.pdf", [
            ["1. Programa", "El festival ficticio se celebra en la Plaza Mayor Imaginaria."] * 3])
        escribir_docx(self.base / "Cultura" / "convocatoria.docx")
        escribir_pdf(self.base / "Urbanismo" / "obras.pdf", [
            ["La licencia de obras ficticia del expediente 2024-77 vence en seis meses."] * 3])
        (self.base / "Cultura" / "foto.jpg").write_bytes(b"\xff\xd8 imagen ficticia")

    def tearDown(self):
        del self.indice
        self.conn.close()
        self.tmp.cleanup()

    def lector_acl(self, ruta):
        grupo = URBANISMO if f"{os.sep}Urbanismo{os.sep}" in ruta else CULTURA
        return [p.ACE(p.ACCESS_ALLOWED, 0, 0x1200A9, grupo)]

    def ciclo(self):
        r = inv.escanear(self.conn, str(self.base), [""], lector_acl=self.lector_acl, requiere_montaje=False)
        c = idx.procesar_pendientes(self.conn, self.indice, str(self.base))
        return r, c

    def rutas(self, pregunta, sids):
        return {r.ruta for r in self.indice.buscar(pregunta, set(sids))}

    def test_ciclo_completo(self):
        r, c = self.ciclo()
        self.assertEqual((r.nuevos, r.ignorados), (3, 1))
        self.assertEqual((c["indexados"], c["errores"]), (3, 0))
        cultura = os.path.join("Cultura", "festival.pdf")
        obras = os.path.join("Urbanismo", "obras.pdf")
        self.assertEqual(self.rutas("¿Dónde se celebra el festival?", {ANA, CULTURA}) & {cultura, obras}, {cultura})
        self.assertEqual(self.rutas("expediente 2024-77", {ANA, CULTURA}), set())
        self.assertEqual(self.rutas("expediente 2024-77", {ANA, URBANISMO}), {obras})

        # Segundo ciclo sin cambios: no hace nada.
        r, c = self.ciclo()
        self.assertEqual((r.nuevos, r.cambiados, c["indexados"]), (0, 0, 0))

        # Cambia el contenido de un documento: se reindexa y desaparece lo antiguo.
        escribir_pdf(self.base / "Cultura" / "festival.pdf", [
            ["El festival ficticio se traslada al Auditorio Inventado."] * 3])
        r, c = self.ciclo()
        self.assertEqual((r.cambiados, c["indexados"]), (1, 1))
        textos = " ".join(x.texto for x in self.indice.buscar("festival plaza auditorio", {CULTURA}))
        self.assertIn("Auditorio", textos)
        self.assertNotIn("Plaza Mayor", textos)

        # Desaparece: tras 3 ciclos sale del ÍNDICE (el archivo solo se ha movido).
        os.replace(self.base / "Urbanismo" / "obras.pdf", self.fuera / "obras.pdf")
        for _ in range(inv.ESCANEOS_PARA_RETIRAR):
            r, c = self.ciclo()
        self.assertEqual(c["retirados"], 1)
        self.assertEqual(self.rutas("expediente 2024-77", {URBANISMO}), set())
        self.assertTrue((self.fuera / "obras.pdf").exists())

    def pendiente_ocr(self, relativa, lineas):
        """Simula un escaneado: el archivo existe y el inventario lo deja esperando OCR."""
        escribir_pdf(self.base / relativa, [lineas])
        inv.escanear(self.conn, str(self.base), [""], lector_acl=self.lector_acl, requiere_montaje=False)
        ruta = os.path.join(*relativa.split("/"))
        self.conn.execute("UPDATE archivos SET estado='pendiente_ocr' WHERE ruta=?", (ruta,))
        self.conn.commit()
        return ruta

    def huellas(self, ruta):
        return {r[0] for r in self.conn.execute("SELECT huella FROM fragmentos WHERE ruta=?", (ruta,))}

    def test_fichas_por_nombre_de_los_escaneados(self):
        self.ciclo()
        (self.base / "Urbanismo" / "Planos").mkdir()
        plano = self.pendiente_ocr("Urbanismo/Planos/Plano de la nave ficticia.pdf", ["Escala 1:100"])
        acta = self.pendiente_ocr("Cultura/Acta escaneada ficticia del festival.pdf", ["x"] * 40)

        c = idx.crear_fichas(self.conn, self.indice)
        self.assertEqual(c, {"fichas": 2, "permisos": 0})
        texto = self.conn.execute("SELECT texto FROM fragmentos WHERE ruta=?", (plano,)).fetchone()[0]
        self.assertIn("Archivo: Plano de la nave ficticia. Carpeta: Urbanismo / Planos.", texto)
        # Se encuentra por el nombre, solo con permiso, y ya se puede pedir (está en documentos).
        self.assertIn(plano, self.rutas("planos de la nave", {ANA, URBANISMO}))
        self.assertNotIn(plano, self.rutas("planos de la nave", {ANA, CULTURA}))
        self.assertTrue(self.conn.execute("SELECT 1 FROM documentos WHERE ruta=?", (plano,)).fetchone())
        # Repetir no hace nada (ni vuelve a calcular).
        self.assertEqual(idx.crear_fichas(self.conn, self.indice), {"fichas": 0, "permisos": 0})

        # Le cambian los permisos mientras espera el OCR: la ficha los sigue.
        acl_cultura = self.conn.execute("SELECT acl_id FROM archivos WHERE ruta=?", (acta,)).fetchone()[0]
        self.conn.execute("UPDATE archivos SET acl_id=? WHERE ruta=?", (acl_cultura, plano))
        self.assertEqual(idx.crear_fichas(self.conn, self.indice), {"fichas": 0, "permisos": 1})
        self.assertIn(plano, self.rutas("planos de la nave", {CULTURA}))
        self.assertNotIn(plano, self.rutas("planos de la nave", {URBANISMO}))

        # El OCR va primero a lo que no es plano, aunque el plano pese menos.
        self.assertLess(os.path.getsize(self.base / plano), os.path.getsize(self.base / acta))
        self.assertEqual([r[0] for r in inv.pendientes_ocr(self.conn)], [acta, plano])

        # El OCR sustituye la ficha por el texto; si no saca nada, queda una ficha «sin texto».
        leidos = {acta: [("El acta ficticia recoge el festival de la Plaza Inventada.", 1)], plano: []}

        def ocr_falso(absoluta, huella, cache, hilos):
            return extraccion.Extraccion(partes=leidos[os.path.relpath(absoluta, self.base)]), False

        with mock.patch.object(idx.ocr, "ocr_pdf", ocr_falso):
            c = idx.procesar_ocr(self.conn, self.indice, str(self.base), str(self.cache), hilos=1)
        self.assertEqual((c["indexados"], c["errores"]), (2, 0))
        huella_acta = self.conn.execute("SELECT huella FROM archivos WHERE ruta=?", (acta,)).fetchone()[0]
        self.assertEqual(self.huellas(acta), {huella_acta})
        self.assertFalse(any(h.startswith(idx.FICHA) for h in self.huellas(plano)))
        texto = self.conn.execute("SELECT texto FROM fragmentos WHERE ruta=?", (plano,)).fetchone()[0]
        self.assertIn("sin texto legible", texto)
        self.assertIn(plano, self.rutas("planos de la nave", {CULTURA}))
        self.assertEqual(idx.crear_fichas(self.conn, self.indice), {"fichas": 0, "permisos": 0})

    @unittest.skipUnless(HAY_OCR, "herramientas de OCR solo en la VM")
    def test_escaneado_pasa_por_ocr_y_se_indexa(self):
        d = Path(self.tmp.name)
        subprocess.run(["soffice", f"-env:UserInstallation=file://{d}/perfil", "--headless",
                        "--convert-to", "pdf", "--outdir", str(d), str(self.base / "Cultura" / "convocatoria.docx")],
                       capture_output=True, timeout=180, check=True)
        subprocess.run(["gs", "-q", "-sDEVICE=pdfimage24", "-r200", "-o",
                        str(self.base / "Cultura" / "escaneado.pdf"), str(d / "convocatoria.pdf")],
                       capture_output=True, timeout=180, check=True)
        _, c = self.ciclo()
        self.assertEqual(c["a_ocr"], 1)
        c = idx.procesar_ocr(self.conn, self.indice, str(self.base), str(self.cache), hilos=2)
        self.assertEqual((c["indexados"], c["errores"]), (1, 0))
        escaneado = os.path.join("Cultura", "escaneado.pdf")
        self.assertIn(escaneado, self.rutas("convocatoria plazo", {CULTURA}))
        self.assertNotIn(escaneado, self.rutas("convocatoria plazo", {URBANISMO}))


if __name__ == "__main__":
    unittest.main()
