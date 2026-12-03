"""Pruebas de la gestión de usuarios autorizados (config FICTICIA en una carpeta temporal)."""
import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import autenticacion as aut  # noqa: E402
from ragsrv import usuarios  # noqa: E402


class PruebasLogica(unittest.TestCase):
    def test_anadir_normaliza_y_no_duplica(self):
        lista, nuevas = usuarios.anadir(["ana.ficticia"], ["EJEMPLO\\Luis.Ficticio", "ana.ficticia@ejemplo.local"])
        self.assertEqual(lista, ["ana.ficticia", "luis.ficticio"])
        self.assertEqual(nuevas, ["luis.ficticio"])

    def test_nombre_invalido_no_cambia_nada(self):
        for malo in ("ana ficticia", "*", "a)(b", "", "x" * 80):
            with self.assertRaises(usuarios.ErrorUsuarios):
                usuarios.anadir(["ana.ficticia"], ["luis.ficticio", malo])

    def test_quitar(self):
        lista, fuera = usuarios.quitar(["ana.ficticia", "luis.ficticio"], ["ANA.FICTICIA", "nadie.ficticio"])
        self.assertEqual(lista, ["luis.ficticio"])
        self.assertEqual(fuera, ["ana.ficticia"])

    def test_esta_autorizada(self):
        cfg = {"usuarios_app": ["Ana.Ficticia"]}
        self.assertTrue(aut.esta_autorizada("ana.ficticia", cfg))
        self.assertFalse(aut.esta_autorizada("luis.ficticio", cfg))
        self.assertFalse(aut.esta_autorizada("ana.ficticia", {}))


class PruebasOrden(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config = self.dir / "config.json"
        self.config.write_text(json.dumps({"carpetas": ["X"], "usuarios_app": []}), encoding="utf-8")
        self.entorno = mock.patch.dict(os.environ, {"RAG_DIR_DATOS": str(self.dir), "SUDO_USER": "admin.ficticio"})
        self.entorno.start()

    def tearDown(self):
        self.entorno.stop()
        self.tmp.cleanup()

    def ejecutar(self, *args):
        salida, errores = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(salida), contextlib.redirect_stderr(errores):
            codigo = usuarios.main(list(args))
        return codigo, salida.getvalue(), errores.getvalue()

    def test_ciclo_completo(self):
        codigo, salida, _ = self.ejecutar("añadir", "ana.ficticia", "luis.ficticio")
        self.assertEqual(codigo, 0)
        datos = json.loads(self.config.read_text(encoding="utf-8"))
        self.assertEqual(datos["usuarios_app"], ["ana.ficticia", "luis.ficticio"])
        self.assertEqual(datos["carpetas"], ["X"])                 # el resto no se toca
        copias = list((self.dir / "copias" / "config").glob("config_*.json"))
        self.assertEqual(len(copias), 1)
        self.assertEqual(json.loads(copias[0].read_text(encoding="utf-8"))["usuarios_app"], [])

        codigo, salida, _ = self.ejecutar("anadir", "ana.ficticia")
        self.assertIn("No hay cambios", salida)

        self.ejecutar("quitar", "luis.ficticio")
        codigo, salida, _ = self.ejecutar("listar")
        self.assertEqual(salida.splitlines()[0], "ana.ficticia")
        self.assertIn("(1 usuario", salida)

        auditoria = (self.dir / "consultas.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([l.split("\t")[1:] for l in auditoria],
                         [["admin.ficticio", "usuario_anadido", "ana.ficticia"],
                          ["admin.ficticio", "usuario_anadido", "luis.ficticio"],
                          ["admin.ficticio", "usuario_quitado", "luis.ficticio"]])
        if os.name == "posix":
            self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)

    def test_error_no_escribe(self):
        antes = self.config.read_text(encoding="utf-8")
        codigo, _, errores = self.ejecutar("anadir", "bien.ficticio", "mal usuario")
        self.assertEqual(codigo, 2)
        self.assertIn("no válido", errores)
        self.assertEqual(self.config.read_text(encoding="utf-8"), antes)
        self.assertFalse((self.dir / "copias").exists())


if __name__ == "__main__":
    unittest.main()
