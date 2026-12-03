"""Pruebas del listado de carpetas por usuario (inventario y permisos FICTICIOS)."""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import carpetas  # noqa: E402

FILAS = [  # ruta, acl, estado, escaneos_ausente
    ("Areas/Cultura/a.pdf", "cultura", "indexado", 0),
    ("Areas/Cultura/2024/b.pdf", "cultura", "pendiente_ocr", 0),
    ("Areas/Cultura/secreto.pdf", "alcaldia", "indexado", 0),
    ("Areas/Urbanismo/c.pdf", "urbanismo", "indexado", 0),
    ("Areas/suelto.pdf", "cultura", "nuevo", 0),
    ("Archivo/Cultura/viejo.pdf", "cultura", "indexado", 1),       # ausente: no cuenta
    ("Archivo/Cultura/retirado.pdf", "cultura", "retirado", 0),    # retirado: no cuenta
    ("Solo_OCR/Escaneos/d.pdf", "cultura", "pendiente_ocr", 0),
]


class PruebasCarpetas(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.execute("CREATE TABLE archivos (ruta TEXT, acl_id TEXT, estado TEXT, escaneos_ausente INTEGER)")
        self.conn.executemany("INSERT INTO archivos VALUES (?, ?, ?, ?)", FILAS)
        self.conn.execute("CREATE TABLE fragmentos (ruta TEXT, acl_id TEXT)")
        self.agreg = carpetas.agregados(self.conn)

    def test_cambio_de_permisos_sin_actualizar_en_el_indice(self):
        # Se añade a «nuevo» a la carpeta: el archivo ya tiene la acl nueva; el índice, la antigua.
        self.conn.execute("DELETE FROM archivos")
        self.conn.execute("INSERT INTO archivos VALUES ('Areas/Secretaria/a.pdf', 'acl_nueva', 'permisos_cambiados', 0)")
        self.conn.execute("INSERT INTO fragmentos VALUES ('Areas/Secretaria/a.pdf', 'acl_vieja')")
        ag = carpetas.agregados(self.conn)
        ya_podia = carpetas.visibles(ag, {"acl_vieja", "acl_nueva"})        # sigue consultable
        self.assertEqual(ya_podia, {"Areas": {"Secretaria": (1, 1)}})
        recien_llegado = carpetas.visibles(ag, {"acl_nueva"})               # aún no puede buscarlo
        self.assertEqual(recien_llegado, {"Areas": {"Secretaria": (0, 1)}})
        self.assertEqual(carpetas.visibles(ag, {"acl_vieja"}), {})          # se lo han quitado: no sale

    def test_cambiado_que_nunca_se_indexo_no_es_consultable(self):
        self.conn.execute("DELETE FROM archivos")
        self.conn.execute("INSERT INTO archivos VALUES ('Areas/Cultura/a.pdf', 'cultura', 'cambiado', 0)")
        self.assertEqual(carpetas.visibles(carpetas.agregados(self.conn), {"cultura"}),
                         {"Areas": {"Cultura": (0, 1)}})

    def tearDown(self):
        self.conn.close()

    def test_cada_usuario_solo_ve_sus_carpetas_y_sus_recuentos(self):
        v = carpetas.visibles(self.agreg, {"cultura"})
        self.assertEqual(v, {"Areas": {"": (0, 1), "Cultura": (1, 2)}, "Solo_OCR": {"Escaneos": (0, 1)}})
        self.assertEqual(carpetas.visibles(self.agreg, {"urbanismo"}), {"Areas": {"Urbanismo": (1, 1)}})
        self.assertEqual(carpetas.suma(v["Areas"]), (1, 3))

    def test_sin_permisos_no_se_filtra_ningun_nombre(self):
        self.assertEqual(carpetas.visibles(self.agreg, set()), {})

    def test_varias_acl_de_la_misma_carpeta_se_suman(self):
        self.assertEqual(carpetas.visibles(self.agreg, {"cultura", "alcaldia"})["Areas"]["Cultura"], (2, 3))

    def test_los_nombres_se_muestran_tal_cual(self):
        self.assertEqual(carpetas.escapar_markdown("Obras_2024 [plan] :red: $1"),
                         "Obras\\_2024 \\[plan\\] \\:red\\: \\$1")


if __name__ == "__main__":
    unittest.main()
