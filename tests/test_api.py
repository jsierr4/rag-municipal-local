"""Pruebas de la API (directorio, índice, modelo y carpeta FICTICIOS; sin contraseñas reales)."""
import json
import sqlite3
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from starlette.testclient import TestClient  # noqa: E402

from ragsrv import api  # noqa: E402
from ragsrv import autenticacion as aut  # noqa: E402

D = "S-1-5-21-9-9-9"
SIDS = {"ana.ficticia": {f"{D}-1101", f"{D}-2001"}, "luis.ficticio": {f"{D}-1102", f"{D}-2002"}}


def autenticar_falso(cuenta, clave, cfg):
    if not aut.esta_autorizada(cuenta, cfg):
        raise aut.ErrorAutenticacion("Tu usuario no está autorizado a usar esta aplicación.")
    if clave != "clave-ficticia":
        raise aut.ErrorAutenticacion("Usuario o contraseña incorrectos.")
    return aut.Usuario(cuenta, cuenta.title(), SIDS[cuenta])


class IndiceFalso:
    vistos = []

    def __init__(self, *a, **k):
        pass

    def buscar(self, pregunta, sids, k=7):
        IndiceFalso.vistos.append(set(sids))
        if f"{D}-2001" not in sids:                  # solo Cultura tiene documentos
            return []
        return [SimpleNamespace(ruta="Cultura/festival ficticio.pdf", pagina=1, texto="Presupuesto: 1000 euros.")]


class PruebasApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.registro = d / "consultas.log"
        sqlite3.connect(d / "rag.sqlite").close()
        self.cfg = {"db": str(d / "rag.sqlite"), "chroma": "x", "usuarios_app": list(SIDS)}
        IndiceFalso.vistos = []
        api._sesiones.clear()
        api._fallos.clear()
        self.parches = [mock.patch.object(api, "cargar_config", lambda: self.cfg),
                        mock.patch.object(api, "REGISTRO", self.registro),
                        mock.patch.object(api, "Indice", IndiceFalso),
                        mock.patch.object(api.aut, "autenticar", autenticar_falso),
                        mock.patch.object(api.conv, "responder_en_directo", lambda m: iter(["Son ", "1000 euros."])),
                        mock.patch.object(api.dl, "leer", self.leer)]
        for p in self.parches:
            p.start()
        self.denegar = False
        self.c = TestClient(api.crear_app(), base_url="http://127.0.0.1")

    def tearDown(self):
        for p in self.parches:
            p.stop()
        self.tmp.cleanup()

    def leer(self, ruta, sids, cfg, conn):
        if self.denegar:
            raise api.dl.ErrorDescarga("No tienes permiso para descargar este documento.")
        return b"%PDF-ficticio"

    def entrar(self, usuario="ana.ficticia", clave="clave-ficticia"):
        return self.c.post("/api/v1/sesion", json={"usuario": usuario, "clave": clave})

    def cab(self, usuario="ana.ficticia"):
        return {"Authorization": "Bearer " + self.entrar(usuario).json()["pase"]}

    def preguntar(self, cab):
        return self.c.post("/api/v1/consultar", json={"pregunta": "¿presupuesto del festival?"}, headers=cab)

    def test_sin_pase_o_con_pase_falso_no_se_llega_a_nada(self):
        for cab in ({}, {"Authorization": "Bearer inventado"}, {"Authorization": "Basic abc"}):
            self.assertEqual(self.preguntar(cab).status_code, 401)
            self.assertEqual(self.c.get("/api/v1/carpetas", headers=cab).status_code, 401)
            self.assertEqual(self.c.get("/api/v1/documento/x", headers=cab).status_code, 401)
        self.assertEqual(IndiceFalso.vistos, [])
        self.assertEqual(self.c.get("/api/v1/salud").json(), {"estado": "ok"})

    def test_consulta_con_los_permisos_de_la_persona(self):
        j = self.preguntar(self.cab()).json()
        self.assertEqual((j["respuesta"], j["respaldada"]), ("Son 1000 euros.", True))
        self.assertEqual((j["fuentes"][0]["nombre"], j["fuentes"][0]["pagina"]), ("festival ficticio.pdf", 2))
        j = self.preguntar(self.cab("luis.ficticio")).json()
        self.assertEqual(j["fuentes"], [])
        self.assertEqual(IndiceFalso.vistos, [SIDS["ana.ficticia"], SIDS["luis.ficticio"]])

    def test_descarga_solo_con_el_identificador_de_su_sesion(self):
        ana, luis = self.cab(), self.cab("luis.ficticio")
        ident = self.preguntar(ana).json()["fuentes"][0]["documento"]
        r = self.c.get(f"/api/v1/documento/{ident}", headers=ana)
        self.assertEqual((r.status_code, r.content, r.headers["content-type"]), (200, b"%PDF-ficticio", "application/pdf"))
        self.assertEqual(self.c.get(f"/api/v1/documento/{ident}", headers=luis).status_code, 404)
        self.denegar = True                           # le quitan el permiso en Windows
        self.assertEqual(self.c.get(f"/api/v1/documento/{ident}", headers=ana).status_code, 403)

    def test_listado_sin_pasar_por_el_modelo(self):
        lista = api.listados.Listado(
            1, [("Otros", ["Contratacion/2025/uno ficticio.pdf", "Contratacion/2025/dos ficticio.pdf"])],
            [api.listados.ex.Expediente("Parque ficticio", "1/2025", rutas=["Contratacion/2025/tres ficticio.pdf"])])
        cab = self.cab()
        with mock.patch.object(api.pp, "leer_acls", lambda c: {}), mock.patch.object(api, "_poner_titulos"), \
                mock.patch.object(api.fichas, "completar"), \
                mock.patch.object(api.listados, "buscar", lambda *a, **k: lista), \
                mock.patch.object(api.conv, "responder_en_directo", side_effect=AssertionError("no debe usarse")):
            j = self.c.post("/api/v1/consultar", json={"pregunta": "pásame un listado de licitaciones de 2025"},
                            headers=cab).json()
        self.assertEqual((j["tipo"], j["total"], len(j["fuentes"])), ("listado", 1, 2))
        self.assertEqual((j["elementos"][0]["titulo"], j["elementos"][0]["expediente"]), ("Parque ficticio", "1/2025"))
        ident = j["elementos"][0]["documentos"][0]["documento"]
        self.assertEqual(self.c.get(f"/api/v1/documento/{ident}", headers=cab).status_code, 200)
        r =self.c.get(f"/api/v1/documento/{j['fuentes'][1]['documento']}", headers=cab)
        self.assertEqual(r.status_code, 200)

    def test_bloqueo_por_intentos_y_no_autorizado(self):
        self.assertEqual(self.entrar("nadie.ficticio").status_code, 401)
        self.assertEqual(api._fallos, {})             # los no autorizados no ocupan memoria
        for _ in range(api.MAX_FALLOS):
            self.assertEqual(self.entrar(clave="mala").status_code, 401)
        self.assertEqual(self.entrar().status_code, 429)              # ni con la buena
        self.assertEqual(self.entrar("luis.ficticio").status_code, 201)

    def test_la_sesion_caduca_se_cierra_y_se_corta_al_desautorizar(self):
        cab = self.cab()
        self.assertEqual(self.c.delete("/api/v1/sesion", headers=cab).status_code, 204)
        self.assertEqual(self.preguntar(cab).status_code, 401)
        cab = self.cab()
        for s in api._sesiones.values():
            s["ultimo"] = time.time() - api.INACTIVIDAD - 1
        self.assertEqual(self.preguntar(cab).status_code, 401)
        cab = self.cab()
        self.cfg["usuarios_app"] = ["luis.ficticio"]
        self.assertEqual(self.preguntar(cab).status_code, 401)

    def test_peticiones_incorrectas(self):
        cab = self.cab()
        for cuerpo in (b"no es json", b"[]", b"{}", json.dumps({"pregunta": 5}).encode(), b'{"pregunta": "  "}'):
            self.assertEqual(self.c.post("/api/v1/consultar", content=cuerpo, headers=cab).status_code, 400, cuerpo)
        self.assertEqual(self.c.post("/api/v1/consultar", content=b"x" * 20000, headers=cab).status_code, 413)
        self.assertEqual(self.c.get("/api/v1/salud", headers={"Host": "otro.ejemplo"}).status_code, 400)

    def test_auditoria_sin_pregunta_ni_contrasena_ni_pase(self):
        cab = self.cab()
        self.preguntar(cab)
        texto = self.registro.read_text(encoding="utf-8")
        self.assertIn("\tana.ficticia\tapi_consulta\t1 fragmentos", texto)
        for secreto in ("festival?", "clave-ficticia", cab["Authorization"].split()[1]):
            self.assertNotIn(secreto, texto)
        self.assertNotIn(cab["Authorization"].split()[1], json.dumps(list(api._sesiones)))

    def test_un_error_interno_no_ensena_detalles(self):
        with mock.patch.object(api.conv, "responder_en_directo", side_effect=OSError("ruta secreta")):
            r = self.preguntar(self.cab())
        self.assertEqual(r.status_code, 500)
        self.assertNotIn("secreta", r.text)
        self.assertEqual(self.preguntar(self.cab()).status_code, 200)   # el turno quedó libre


if __name__ == "__main__":
    unittest.main()
