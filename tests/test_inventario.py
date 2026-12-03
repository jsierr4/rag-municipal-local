"""Pruebas del inventario con archivos FICTICIOS en una carpeta temporal.

Los archivos que "desaparecen" se MUEVEN fuera de la carpeta escaneada (no se borran).
"""
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import inventario as inv  # noqa: E402
from ragsrv import permisos as p      # noqa: E402

G = "S-1-5-21-1-2-3-2001"
OTRO = "S-1-5-21-1-2-3-2002"


class PruebasInventario(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name) / "montaje"
        self.fuera = Path(self.tmp.name) / "fuera"
        (self.base / "Cultura" / "2024").mkdir(parents=True)
        (self.base / "Urbanismo").mkdir(parents=True)
        self.fuera.mkdir()
        self.acl = {}
        self.conn = inv.conectar(Path(self.tmp.name) / "inv.sqlite")

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def escribir(self, rel, contenido=b"contenido ficticio"):
        ruta = self.base / rel
        ruta.write_bytes(contenido)
        return ruta

    def lector(self, ruta):
        rel = os.path.relpath(ruta, self.base)
        return [p.ACE(p.ACCESS_ALLOWED, 0, 0x1200A9, self.acl.get(rel, G))]

    def escanear(self, carpetas=("",)):
        return inv.escanear(self.conn, str(self.base), list(carpetas),
                            lector_acl=self.lector, requiere_montaje=False)

    def estado(self, rel):
        fila = self.conn.execute("SELECT estado, escaneos_ausente FROM archivos WHERE ruta=?",
                                 (os.path.normpath(rel),)).fetchone()
        return fila

    def marcar_todo_indexado(self):
        for (ruta,) in self.conn.execute("SELECT ruta FROM archivos").fetchall():
            inv.marcar(self.conn, ruta, "indexado")
        self.conn.commit()

    def mover_fuera(self, rel):
        destino = self.fuera / Path(rel).name
        os.replace(self.base / rel, destino)
        return destino

    def test_primer_escaneo_y_filtros(self):
        self.escribir("Cultura/a.pdf")
        self.escribir("Cultura/2024/b.docx")
        self.escribir("Urbanismo/c.doc")
        self.escribir("Cultura/foto.jpg")
        self.escribir("Cultura/~$temporal.docx")
        self.escribir("Urbanismo/vacio.pdf", b"")
        r = self.escanear()
        self.assertEqual((r.vistos, r.nuevos, r.ignorados), (3, 3, 3))
        indexar, _, _ = inv.pendientes(self.conn)
        self.assertEqual(len(indexar), 3)

    def test_sin_cambios_no_recalcula_huellas(self):
        self.escribir("Cultura/a.pdf")
        self.escanear()
        r = self.escanear()
        self.assertEqual((r.nuevos, r.cambiados, r.huellas_calculadas), (0, 0, 0))
        self.assertEqual(self.estado("Cultura/a.pdf")[0], "nuevo")      # sigue pendiente

    def test_contenido_cambiado_y_solo_fecha(self):
        self.escribir("Cultura/a.pdf")
        b = self.escribir("Urbanismo/b.docx")
        self.escanear()
        self.marcar_todo_indexado()
        time.sleep(0.05)
        self.escribir("Cultura/a.pdf", b"contenido ficticio MODIFICADO")
        os.utime(b, (time.time() + 60, time.time() + 60))             # solo cambia la fecha
        r = self.escanear()
        self.assertEqual(r.cambiados, 1)
        self.assertEqual(self.estado("Cultura/a.pdf")[0], "cambiado")
        self.assertEqual(self.estado("Urbanismo/b.docx")[0], "indexado")

    def test_permisos_cambiados(self):
        self.escribir("Urbanismo/c.doc")
        self.escanear()
        self.marcar_todo_indexado()
        self.acl["Urbanismo/c.doc".replace("/", os.sep)] = OTRO
        r = self.escanear()
        self.assertEqual(r.permisos, 1)
        self.assertEqual(self.estado("Urbanismo/c.doc")[0], "permisos_cambiados")
        _, actualizar, _ = inv.pendientes(self.conn)
        self.assertEqual(len(actualizar), 1)

    def test_pendiente_ocr_sigue_pendiente_aunque_cambien_permisos(self):
        self.escribir("Urbanismo/escaneado.pdf")
        self.escanear()
        inv.marcar(self.conn, os.path.normpath("Urbanismo/escaneado.pdf"), "pendiente_ocr")
        self.acl[os.path.normpath("Urbanismo/escaneado.pdf")] = OTRO
        self.escanear()
        self.assertEqual(self.estado("Urbanismo/escaneado.pdf")[0], "pendiente_ocr")
        self.assertEqual(len(inv.pendientes_ocr(self.conn)), 1)

    def test_ausente_retirar_y_reaparecer(self):
        for i in range(5):
            self.escribir(f"Cultura/doc{i}.pdf", f"ficticio {i}".encode())
        self.escanear()
        self.marcar_todo_indexado()
        destino = self.mover_fuera("Cultura/doc0.pdf")
        for n in range(1, inv.ESCANEOS_PARA_RETIRAR + 1):
            self.escanear()
            self.assertEqual(self.estado("Cultura/doc0.pdf")[1], n)
        _, _, retirar = inv.pendientes(self.conn)
        self.assertEqual(retirar, [os.path.normpath("Cultura/doc0.pdf")])
        inv.marcar(self.conn, retirar[0], "retirado")
        os.replace(destino, self.base / "Cultura" / "doc0.pdf")          # vuelve
        self.escanear()
        self.assertEqual(self.estado("Cultura/doc0.pdf"), ("cambiado", 0))

    def test_pendiente_que_desaparece_un_momento_sigue_pendiente(self):
        for i in range(5):
            self.escribir(f"Cultura/doc{i}.pdf", f"ficticio {i}".encode())
        self.escanear()
        destino = self.mover_fuera("Cultura/doc1.pdf")
        self.escanear()
        os.replace(destino, self.base / "Cultura" / "doc1.pdf")
        self.escanear()
        self.assertEqual(self.estado("Cultura/doc1.pdf"), ("nuevo", 0))

    def test_caida_masiva_no_marca_ausencias(self):
        for i in range(30):
            self.escribir(f"Cultura/doc{i}.pdf", f"ficticio {i}".encode())
        self.escanear()
        for i in range(20):
            self.mover_fuera(f"Cultura/doc{i}.pdf")
        r = self.escanear()
        self.assertTrue(r.avisos)
        self.assertEqual(r.ausentes, 0)
        self.assertEqual(self.estado("Cultura/doc0.pdf")[1], 0)

    def test_solo_marca_ausentes_dentro_de_lo_escaneado(self):
        self.escribir("Cultura/a.pdf")
        self.escribir("Urbanismo/b.pdf")
        self.escanear()
        self.escanear(carpetas=["Cultura"])
        self.assertEqual(self.estado("Urbanismo/b.pdf")[1], 0)

    def test_aborta_si_no_hay_montaje_o_carpeta(self):
        with self.assertRaises(inv.EscaneoAbortado):
            inv.escanear(self.conn, str(self.base), [""], lector_acl=self.lector, requiere_montaje=True)
        with self.assertRaises(inv.EscaneoAbortado):
            self.escanear(carpetas=["NoExiste"])

    def test_orden_de_la_cola_por_coste(self):
        mb = 1_000_000
        filas = [("grande.pdf", "pdf", 40 * mb), ("viejo.doc", "doc", 1 * mb), ("chico.pdf", "pdf", 2 * mb),
                 ("viejo_grande.doc", "doc", 9 * mb), ("chico.docx", "docx", 1 * mb), ("medio.pdf", "pdf", 6 * mb)]
        self.conn.executemany("INSERT INTO archivos(ruta, formato, tamano, huella, acl_id, estado) "
                              "VALUES (?, ?, ?, 'h', 'a', 'nuevo')", filas)
        indexar, _, _ = inv.pendientes(self.conn)
        self.assertEqual([r[0] for r in indexar],
                         ["chico.docx", "chico.pdf", "viejo.doc", "medio.pdf", "viejo_grande.doc", "grande.pdf"])


if __name__ == "__main__":
    unittest.main()
