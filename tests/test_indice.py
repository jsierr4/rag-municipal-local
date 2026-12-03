"""Pruebas del índice con permisos (Chroma + FTS5) con textos y permisos FICTICIOS.

Usa un generador de vectores falso (bolsa de palabras) para no depender de Ollama.
"""
import hashlib
import math
import re
import sys
import tempfile
import unicodedata
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import indice as ix        # noqa: E402
from ragsrv import inventario as inv   # noqa: E402
from ragsrv import permisos as p       # noqa: E402

D = "S-1-5-21-9-9-9"
ANA, LUIS, SIN_GRUPOS = f"{D}-1101", f"{D}-1102", f"{D}-1103"
CULTURA, URBANISMO = f"{D}-2001", f"{D}-2002"


def embeber_falso(textos):
    vectores = []
    for t in textos:
        t = t.split("Query:")[-1]
        t = unicodedata.normalize("NFKD", t.lower())
        t = "".join(c for c in t if not unicodedata.combining(c))
        v = [0.0] * 128
        for w in re.findall(r"[a-z0-9]{3,}", t):
            v[int(hashlib.md5(w.encode()).hexdigest(), 16) % 128] += 1
        n = math.sqrt(sum(x * x for x in v)) or 1
        vectores.append([x / n for x in v])
    return vectores


def frag(texto, ordinal=0, pagina=0):
    return {"texto": texto, "ordinal": ordinal, "pagina": pagina, "seccion": ""}


class PruebasIndice(unittest.TestCase):
    def setUp(self):
        # En Windows Chroma mantiene abiertos sus archivos: se ignora el fallo al limpiar.
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.conn = inv.conectar(Path(self.tmp.name) / "rag.sqlite")
        self.ix = ix.Indice(self.conn, Path(self.tmp.name) / "chroma", embeber=embeber_falso)
        self.acl_cultura = self.registrar_acl([p.ACE(p.ACCESS_ALLOWED, 0, 0x1200A9, CULTURA)])
        self.acl_urbanismo = self.registrar_acl([p.ACE(p.ACCESS_ALLOWED, 0, 0x1200A9, URBANISMO)])
        self.acl_cultura_sin_luis = self.registrar_acl([
            p.ACE(p.ACCESS_DENIED, 0, 0x1200A9, LUIS), p.ACE(p.ACCESS_ALLOWED, 0, 0x1200A9, CULTURA)])
        self.ix.indexar_documento("Cultura/festival.pdf", "h1", self.acl_cultura, [
            frag("El festival ficticio se celebra en la Plaza Mayor Imaginaria."),
            frag("El presupuesto del festival ficticio es de 1000 euros.", 1, 1)])
        self.ix.indexar_documento("Urbanismo/obras.pdf", "h2", self.acl_urbanismo, [
            frag("La licencia de obras ficticia del expediente 2024-77 tiene un plazo de seis meses.")])

    def tearDown(self):
        del self.ix
        self.conn.close()
        self.tmp.cleanup()

    def registrar_acl(self, dacl):
        acl_id = p.huella_acl(dacl)
        self.conn.execute("INSERT OR IGNORE INTO acls VALUES (?, ?)", (acl_id, p.dacl_a_json(dacl)))
        return acl_id

    def rutas(self, pregunta, sids):
        return {r.ruta for r in self.ix.buscar(pregunta, set(sids))}

    def test_cada_usuario_solo_ve_lo_suyo(self):
        self.assertEqual(self.rutas("¿Dónde se celebra el festival?", {ANA, CULTURA}), {"Cultura/festival.pdf"})
        self.assertEqual(self.rutas("expediente 2024-77 licencia de obras", {ANA, CULTURA}), set())
        self.assertEqual(self.rutas("expediente 2024-77 licencia de obras", {LUIS, URBANISMO}),
                         {"Urbanismo/obras.pdf"})

    def test_usuario_sin_grupos_no_ve_nada(self):
        self.assertEqual(self.rutas("festival presupuesto obras", {SIN_GRUPOS}), set())

    def test_usuario_con_ambos_grupos(self):
        self.assertEqual(self.rutas("festival licencia obras presupuesto",
                                    {ANA, CULTURA, URBANISMO}),
                         {"Cultura/festival.pdf", "Urbanismo/obras.pdf"})

    def test_cambio_de_permisos_y_denegacion(self):
        self.ix.actualizar_permisos("Cultura/festival.pdf", self.acl_cultura_sin_luis)
        self.assertEqual(self.rutas("festival presupuesto", {LUIS, CULTURA}), set())
        self.assertEqual(self.rutas("festival presupuesto", {ANA, CULTURA}), {"Cultura/festival.pdf"})
        # Chroma también tiene el permiso nuevo
        md = self.ix.col.get(where={"ruta": "Cultura/festival.pdf"}, include=["metadatas"])["metadatas"]
        self.assertTrue(md and all(m["acl_id"] == self.acl_cultura_sin_luis for m in md))

    def test_reindexar_sustituye_version_anterior(self):
        self.ix.indexar_documento("Cultura/festival.pdf", "h1-v2", self.acl_cultura, [
            frag("El festival ficticio se traslada al Auditorio Inventado.")])
        textos = [r.texto for r in self.ix.buscar("festival auditorio plaza", {ANA, CULTURA})]
        self.assertTrue(any("Auditorio" in t for t in textos))
        self.assertFalse(any("Plaza Mayor" in t for t in textos))
        self.assertEqual(self.ix.recuento()["fragmentos"], self.ix.recuento()["vectores"])

    def test_retirar_documento_del_indice(self):
        self.ix.retirar_documento("Cultura/festival.pdf")
        self.assertEqual(self.rutas("festival", {ANA, CULTURA}), set())
        self.assertEqual(self.ix.recuento(), {"fragmentos": 1, "documentos": 1, "vectores": 1})

    def test_reindexar_misma_version_no_duplica(self):
        n = self.ix.indexar_documento("Urbanismo/obras.pdf", "h2", self.acl_urbanismo, [
            frag("La licencia de obras ficticia del expediente 2024-77 tiene un plazo de seis meses.")])
        self.assertEqual(n, 0)
        self.assertEqual(self.ix.recuento()["fragmentos"], 3)

    def test_busqueda_por_cifra_y_caracteres_raros(self):
        self.assertEqual(self.rutas("1000", {ANA, CULTURA}), {"Cultura/festival.pdf"})
        for rara in ('"AND" OR NOT (', "¿?¡!", "*", ""):
            self.ix.buscar(rara, {ANA, CULTURA})     # no debe lanzar error

    def test_candidatos_sin_permiso_cercanos_no_se_cuelan(self):
        # Muchos fragmentos de Urbanismo más parecidos a la pregunta que el de Cultura: con pocos
        # candidatos sin filtro no hay ninguno permitido y debe usarse la búsqueda filtrada.
        self.ix.indexar_documento("Urbanismo/plaza.pdf", "h4", self.acl_urbanismo, [
            frag(f"Plaza Mayor Imaginaria ficticia, obras de la plaza número {i}.", i) for i in range(6)])
        pregunta = "¿Dónde está la Plaza Mayor Imaginaria?"
        from unittest import mock
        for candidatos in (2, 1000):
            with mock.patch.object(ix, "CANDIDATOS", candidatos), mock.patch.object(ix, "SEMANTICOS", 3):
                res = self.ix.buscar(pregunta, {ANA, CULTURA})
                self.assertEqual({r.ruta for r in res}, {"Cultura/festival.pdf"}, candidatos)
                self.assertTrue(all(r.texto for r in res))
                semanticos = [r for r in res if r.origen == "semantica"]
                self.assertTrue(semanticos, candidatos)
                self.assertTrue(all(r.texto for r in semanticos))
        # Y quien sí puede, recibe los de Urbanismo con su texto.
        res = self.ix.buscar(pregunta, {LUIS, URBANISMO})
        self.assertIn("Urbanismo/plaza.pdf", {r.ruta for r in res})
        self.assertTrue(any("Plaza Mayor" in r.texto for r in res if r.origen == "semantica"))

    def test_busqueda_por_nombre_de_carpeta(self):
        # El texto NO menciona «Zorvex»; solo la carpeta. Con un nombre corriente no se activa.
        self.ix.indexar_documento("Informatica/Zorvex-informes/marzo.pdf", "h5", self.acl_urbanismo, [
            frag("Informe mensual: 12 amenazas bloqueadas en marzo de 2026.", 0, 0),
            frag("Resumen de equipos: 40 equipos protegidos.", 1, 1)])
        res = self.ix.buscar("¿De cuándo es el último informe de Zorvex?", {LUIS, URBANISMO})
        self.assertEqual(res[0].ruta, "Informatica/Zorvex-informes/marzo.pdf")
        self.assertEqual(res[0].origen, "nombre")
        self.assertTrue(all(r.texto for r in res))
        # Sin permiso sobre ese documento, el nombre no lo cuela.
        self.assertNotIn("Informatica/Zorvex-informes/marzo.pdf",
                         self.rutas("¿De cuándo es el último informe de Zorvex?", {ANA, CULTURA}))
        # Una palabra presente en muchos nombres no es selectiva: no añade nada por nombre.
        from unittest import mock
        with mock.patch.object(ix, "NOMBRE_MAX_DOCS", 0):
            self.assertFalse(any(r.origen == "nombre" for r in
                                 self.ix.buscar("informe de Zorvex", {LUIS, URBANISMO})))
        # Retirar el documento lo quita también del índice de nombres.
        self.ix.retirar_documento("Informatica/Zorvex-informes/marzo.pdf")
        self.assertEqual(self.conn.execute("SELECT COUNT(*) FROM documentos_fts WHERE documentos_fts MATCH 'zorvex'").fetchone()[0], 0)

    def test_completar_nombres_de_un_indice_antiguo(self):
        self.conn.execute("DELETE FROM documentos")
        self.assertEqual(self.ix.completar_nombres(), 2)
        self.assertEqual(self.ix.completar_nombres(), 0)
        self.assertEqual(self.conn.execute(
            "SELECT COUNT(*) FROM documentos_fts WHERE documentos_fts MATCH 'festival'").fetchone()[0], 1)

    def test_sin_indice_de_nombres_sigue_funcionando(self):
        self.conn.executescript("DROP TABLE documentos_fts; DROP TABLE documentos;")
        self.assertEqual(self.rutas("¿Dónde se celebra el festival?", {ANA, CULTURA}), {"Cultura/festival.pdf"})

    def test_permisos_ilegibles_no_dan_acceso(self):
        sin_acl = self.registrar_acl(None)
        self.ix.indexar_documento("Cultura/raro.pdf", "h3", sin_acl, [frag("Documento ficticio raro.")])
        self.assertNotIn("Cultura/raro.pdf", self.rutas("documento ficticio raro", {ANA, CULTURA, URBANISMO}))
        self.assertNotIn("Cultura/raro.pdf", self.rutas("raro", {ANA, CULTURA, URBANISMO, "S-1-1-0"}))


if __name__ == "__main__":
    unittest.main()
