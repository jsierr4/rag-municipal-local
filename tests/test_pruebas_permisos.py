"""Pruebas de la herramienta de prueba de permisos (índice y directorio FICTICIOS)."""
import contextlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import pruebas_permisos as pp  # noqa: E402
from ragsrv.permisos import (ACCESS_ALLOWED, ACCESS_DENIED, ACE, FILE_READ_DATA,  # noqa: E402
                             dacl_a_json, sid_texto_a_binario)

D = "S-1-5-21-9-9-9"
SID_ANA, SID_LUIS = f"{D}-1101", f"{D}-1102"
G_CULTURA, G_URBANISMO, G_DOMINIO = f"{D}-2001", f"{D}-2002", f"{D}-513"
GRUPOS = {"ana.ficticia": (SID_ANA, [G_CULTURA, G_DOMINIO]),
          "luis.ficticio": (SID_LUIS, [G_URBANISMO, G_DOMINIO]),
          "sin.grupos": (f"{D}-1103", [])}          # simula no poder leer tokenGroups

ACLS = {
    "acl_cultura": [ACE(ACCESS_ALLOWED, 0, FILE_READ_DATA, G_CULTURA)],
    "acl_urbanismo": [ACE(ACCESS_ALLOWED, 0, FILE_READ_DATA, G_URBANISMO)],
    "acl_todos": [ACE(ACCESS_ALLOWED, 0, FILE_READ_DATA, G_DOMINIO)],
    "acl_ana_no": [ACE(ACCESS_DENIED, 0, FILE_READ_DATA, SID_ANA),
                   ACE(ACCESS_ALLOWED, 0, FILE_READ_DATA, G_DOMINIO)],
    "sin_acl": None,
}
# (ruta, acl, fragmentos). Las rutas llevan una marca para comprobar que nunca se imprimen.
DOCS = [("Cultura/MARCA_a.pdf", "acl_cultura", 3), ("Cultura/MARCA_b.pdf", "acl_cultura", 2),
        ("Cultura/MARCA_c.pdf", "acl_todos", 1), ("Urbanismo/sub/MARCA_d.pdf", "acl_urbanismo", 4),
        ("Urbanismo/MARCA_e.pdf", "acl_ana_no", 5), ("Urbanismo/MARCA_f.pdf", "sin_acl", 6)]


def crear_bd(ruta):
    conn = sqlite3.connect(ruta)
    conn.executescript("CREATE TABLE fragmentos (id TEXT, ruta TEXT, acl_id TEXT);"
                       "CREATE TABLE acls (acl_id TEXT PRIMARY KEY, dacl_json TEXT);")
    conn.executemany("INSERT INTO acls VALUES (?, ?)", [(a, dacl_a_json(d)) for a, d in ACLS.items()])
    conn.executemany("INSERT INTO fragmentos VALUES (?, ?, ?)",
                     [(f"{r}#{i}", r, a) for r, a, n in DOCS for i in range(n)])
    conn.commit()
    return conn


class Entrada:
    def __init__(self, dn, crudo=None):
        self.entry_dn, self.entry_attributes = dn, []
        self.entry_raw_attributes = crudo or {}


class LDAPFalso:
    def __init__(self, cfg, cuenta, clave):
        self.ok, self.entries, self.actual = clave == "clave-ficticia", [], None

    def bind(self):
        return self.ok

    def search(self, base, filtro, search_scope=None, attributes=None, size_limit=0):
        if search_scope == "BASE":
            sid, grupos = GRUPOS[self.actual]
            self.entries = [Entrada(base, {"objectSid": [sid_texto_a_binario(sid)],
                                           "tokenGroups": [sid_texto_a_binario(g) for g in grupos]})]
            return
        self.actual = next((c for c in GRUPOS if f"={c})" in filtro), None)
        self.entries = [Entrada(f"CN={self.actual}")] if self.actual else []

    def unbind(self):
        pass


class PruebasCalculo(unittest.TestCase):
    def setUp(self):
        self.conn = crear_bd(":memory:")
        self.agreg, self.acls = pp.agregados(self.conn), pp.leer_acls(self.conn)

    def test_totales_por_carpeta(self):
        self.assertEqual(pp.sumar(self.agreg), {"Cultura": [3, 6], "Urbanismo": [3, 15]})

    def test_mismo_filtro_que_la_aplicacion(self):
        ana = pp.sumar(self.agreg, pp.permitidas(self.acls, {SID_ANA, G_CULTURA, G_DOMINIO}))
        self.assertEqual(ana, {"Cultura": [3, 6]})               # la denegación explícita manda
        luis = pp.sumar(self.agreg, pp.permitidas(self.acls, {SID_LUIS, G_URBANISMO, G_DOMINIO}))
        self.assertEqual(luis, {"Cultura": [1, 1], "Urbanismo": [2, 9]})
        comun = pp.sumar(self.agreg, pp.permitidas(self.acls, {G_DOMINIO}))
        self.assertEqual(comun, {"Cultura": [1, 1], "Urbanismo": [1, 5]})
        self.assertNotIn("sin_acl", pp.permitidas(self.acls, {G_DOMINIO, "S-1-1-0"}))  # sin DACL: nunca

    def test_sid_dominio(self):
        self.assertEqual(pp.sid_dominio({"S-1-1-0", SID_ANA}), D)
        self.assertIsNone(pp.sid_dominio({"S-1-1-0", "S-1-5-32-545"}))

    def test_numeracion_igual_que_el_indexador(self):
        with tempfile.TemporaryDirectory() as base:
            for n in ("Urbanismo", "Cultura", "Archivo"):
                os.mkdir(os.path.join(base, n))
            Path(base, "suelto.txt").write_text("x")
            self.assertEqual(pp.numerar_carpetas(base, [])[0], {"Archivo": 1, "Cultura": 2, "Urbanismo": 3})
        self.assertEqual(pp.numerar_carpetas("/no/existe", ["Urbanismo", "Cultura"]),
                         ({"Cultura": 1, "Urbanismo": 2}, "configuradas"))


class PruebasOrden(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        crear_bd(str(self.dir / "rag.sqlite")).close()
        (self.dir / "config.json").write_text(json.dumps({
            "base": str(self.dir / "no_montado"), "carpetas": ["Urbanismo", "Cultura"],
            "ldap_base": "DC=ejemplo,DC=local"}), encoding="utf-8")
        self.entorno = mock.patch.dict(os.environ, {"RAG_DIR_DATOS": str(self.dir), "RAG_OPERADOR": "admin.ficticio"})
        self.entorno.start()

    def tearDown(self):
        self.entorno.stop()
        self.tmp.cleanup()

    def ejecutar(self, *args, clave="clave-ficticia"):
        salida, errores = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(salida), contextlib.redirect_stderr(errores):
            codigo = pp.main(list(args), conexion=LDAPFalso, pedir=lambda _: "admin.ficticio",
                             pedir_clave=lambda _: clave)
        return codigo, salida.getvalue(), errores.getvalue()

    def test_solo_recuentos_y_auditoria(self):
        codigo, salida, _ = self.ejecutar("ana.ficticia", "EJEMPLO\\Luis.Ficticio", "sin.grupos")
        self.assertEqual(codigo, 0)
        self.assertNotIn("MARCA", salida)                         # nunca nombres de archivo
        self.assertNotIn("Cultura", salida)                       # ni nombres de carpeta
        compartible = salida.split("-" * 78, 1)[1]
        self.assertNotIn("ficti", compartible)                    # ni cuentas bajo la línea
        self.assertIn("Usuario 2 = luis.ficticio", salida)
        bloques = compartible.split("\n\n")
        ana = next(b for b in bloques if b.startswith("Usuario 1 ("))
        self.assertIn("      1          3 de         3 (100 %)            6 de           6", ana)
        self.assertIn("      2          0 de         3 (  0 %)            0 de          15", ana)
        self.assertIn("NO se pudieron leer sus grupos", compartible)
        auditoria = (self.dir / "consultas.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual([l.split("\t")[1:] for l in auditoria],
                         [["admin.ficticio", "prueba_permisos", c]
                          for c in ("ana.ficticia", "luis.ficticio", "sin.grupos")])

    def test_clave_incorrecta_no_calcula_ni_audita(self):
        codigo, salida, errores = self.ejecutar("ana.ficticia", clave="otra")
        self.assertEqual(codigo, 2)
        self.assertIn("incorrectos", errores)
        self.assertFalse((self.dir / "consultas.log").exists())

    def test_nombre_invalido(self):
        codigo, _, errores = self.ejecutar("ana ficticia")
        self.assertEqual(codigo, 2)
        self.assertIn("no válido", errores)


if __name__ == "__main__":
    unittest.main()
