"""Pruebas de la API de la intranet y de su cliente (todo FICTICIO; claves inventadas en memoria)."""
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

try:
    import cryptography  # noqa: F401
    import httpx  # noqa: F401
except ImportError:
    raise unittest.SkipTest("sin cryptography/httpx (en el portátil): se prueba en la VM")

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from cliente_pruebas import cliente as cl  # noqa: E402
from cliente_pruebas import demo  # noqa: E402
from ragsrv import api_intranet as ac  # noqa: E402
from ragsrv import autenticacion as aut  # noqa: E402
from ragsrv import conversacion as conv  # noqa: E402
from test_app import CFG, SID_ANA, LDAPFalso  # noqa: E402
from test_indice import embeber_falso  # noqa: E402


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.vistos = []
        clave = Ed25519PrivateKey.generate()
        self.demo = demo.Demo(Path(self.tmp.name), {cl.KID: clave.public_key()}, embeber=embeber_falso,
                              responder=self.responder)
        self.demo.servicio.cache_permisos = 0
        self.s, self.f = self.demo.servicio, cl.Firmante(clave)
        self.http = TestClient(self.demo.app(), base_url="http://127.0.0.1")
        self.c = cl.Intranet("", self.f, self.http)

    def tearDown(self):
        self.tmp.cleanup()

    def responder(self, msgs):
        self.vistos.append(msgs)
        yield "Son "
        yield "4.150 euros."

    Q = "¿Cuál es la cuantía máxima por club de las subvenciones deportivas?"


class PruebasApiIntranet(Base):
    def test_respuesta_con_fuentes_y_sin_texto_ajeno_al_modelo(self):
        estado, j = self.c.pedir("ana.deportes", self.Q)
        self.assertEqual((estado, j["answer"], j["sin_resultados"]), (200, "Son 4.150 euros.", False))
        self.assertEqual((j["sources"][0]["pagina"], j["sources"][0]["path"][:23]), (4, "\\\\FS-FICTICIO\\Datos\\Dep"))
        self.assertNotIn("Brumario", json.dumps(self.vistos))
        self.assertIn("4.150", json.dumps(self.vistos))
        self.vistos.clear()
        self.c.pedir("luis.urbanismo", self.Q)
        self.assertNotIn("4.150", json.dumps(self.vistos))

    def test_el_token_no_da_permisos(self):
        """Un token bien firmado que además lleva grupos: se ignoran."""
        real = cl.json.dumps

        def con_grupos(d, **kw):
            if isinstance(d, dict) and "jti" in d:
                d = {**d, "groups": [demo.GRUPOS["Deportes"]], "sids": [demo.GRUPOS["Deportes"]]}
            return real(d, **kw)
        with mock.patch.object(cl.json, "dumps", con_grupos):
            token, _ = self.f.token("luis.urbanismo")
        self.assertIn("groups", json.loads(ac._b64(token.split(".")[1])))
        with mock.patch.object(self.f, "token", lambda u, k: (token, {})):
            self.assertEqual(self.c.pedir("luis.urbanismo", self.Q)[0], 200)
        self.assertNotIn("4.150", json.dumps(self.vistos))

    def test_tokens_rechazados_sin_llegar_al_directorio(self):
        with mock.patch.object(self.s, "resolver", side_effect=AssertionError("no debe llamarse")):
            for caso in cl.TOKENS:
                if caso not in ("valido", "repetido"):
                    self.assertEqual(self.c.pedir("ana.deportes", "hola", caso)[0], 401, caso)
            for basura in ("", "a.b", "a.b.c", "..", "é.é.é", "a" * 9000):
                with self.assertRaises(ac.Rechazo):
                    self.s.jwt.verificar(basura)
        t, _ = self.f.token("ana.deportes")
        self.s.jwt.verificar(t)
        with self.assertRaises(ac.Rechazo):                       # un solo uso
            self.s.jwt.verificar(t)

    def test_vida_maxima_y_tolerancia_del_reloj(self):
        ahora = time.time()
        for desfase, vale in ((0, True), (-85, True), (-95, False), (28, True), (35, False)):
            t, _ = self.f.token("ana.deportes")
            if vale:
                self.s.jwt.verificar(t, ahora - desfase)
            else:
                with self.assertRaises(ac.Rechazo, msg=desfase):
                    self.s.jwt.verificar(t, ahora - desfase)
        with mock.patch.object(ac, "VIDA_MAXIMA", 30):            # tokens más largos de lo pactado
            with self.assertRaises(ac.Rechazo):
                self.s.jwt.verificar(self.f.token("ana.deportes")[0])

    def test_usuario_desactivado_o_inexistente(self):
        for u in ("eva.baja", "no.existe"):
            estado, j = self.c.pedir(u, "hola")
            self.assertEqual((estado, j["code"]), (403, "usuario_no_autorizado"))
            self.assertIn("request_id", j)

    def test_conversacion_propia_seguimiento_y_ajena(self):
        _, j = self.c.pedir("luis.urbanismo", "¿Cuál es el presupuesto de la Plaza Imaginaria?")
        self.vistos.clear()
        estado, k = self.c.pedir("luis.urbanismo", "¿y dónde?", conversation_id=j["conversation_id"])
        self.assertEqual((estado, k["conversation_id"]), (200, j["conversation_id"]))
        self.assertIn("Plaza Imaginaria", self.vistos[0][1]["content"])
        for quien, ident in (("ana.deportes", j["conversation_id"]), ("ana.deportes", "inventada")):
            self.assertEqual(self.c.pedir(quien, "¿y dónde?", conversation_id=ident)[0], 404)

    def test_prefijo_solo_estrecha(self):
        def rutas(quien, carpeta):
            return cl.rutas(self.c.pedir(quien, self.Q, filtros={"ruta_prefijo": f"{demo.UNC}\\{carpeta}"})[1])
        self.assertIn("Deportes", rutas("ana.deportes", "Deportes\\"))
        self.assertNotIn("Deportes", rutas("ana.deportes", "General"))
        self.assertEqual(rutas("luis.urbanismo", "Deportes\\"), "")
        self.assertEqual(rutas("ana.deportes", "Dep"), "")        # carpeta entera, no un trozo del nombre

    def test_peticiones_incorrectas(self):
        for cuerpo in ("no es json", "[]", "{}", '{"message": 5}', '{"message": "  "}', '{"message":"a","stream":"si"}',
                       '{"message":"a","filtros":[]}', '{"message":"a","conversation_id":4}',
                       json.dumps({"message": "x" * 1001}), json.dumps({"message": "x" * 20000})):
            *_, fin = self.c.chat("teo.denegado", cuerpo)
            self.assertEqual((fin["estado"], fin["cuerpo"]["code"]), (400, "peticion_invalida"), cuerpo[:40])

    def test_limite_por_persona(self):
        for _ in range(ac.POR_MINUTO):
            self.assertEqual(self.c.pedir("prueba.limite", "")[0], 400)
        self.assertEqual(self.c.pedir("prueba.limite", "")[0], 429)
        self.assertEqual(self.c.pedir("ana.deportes", "")[0], 400)

    def test_modelo_caido_no_ensena_detalles_y_libera_el_turno(self):
        bueno = self.s.responder
        for stream in (False, True):
            self.s.responder = mock.Mock(side_effect=OSError("ruta secreta"))
            estado, j = self.c.pedir("ana.deportes", self.Q, stream=stream)
            self.assertEqual(estado, 200 if stream else 503)
            self.assertEqual((j["error"] if stream else j)["code"], "no_disponible")
            self.assertNotIn("secreta", json.dumps(j))
        self.s.responder = bueno
        self.assertEqual(self.c.pedir("ana.deportes", self.Q)[0], 200)

    def test_auditoria_sin_pregunta_ni_respuesta_ni_token(self):
        _, j = self.c.pedir("ana.deportes", self.Q)
        self.c.pedir("ana.deportes", "hola", "firma_mala")
        texto = self.s.registro.read_text(encoding="utf-8")
        self.assertIn(f"\tana.deportes\tintranet_consulta\t{j['request_id']}\t{j['sources'][0]['doc_id']}", texto)
        self.assertIn("intranet_rechazo", texto)
        for secreto in ("cuantía", "4.150", "Deportes/", "eyJ"):
            self.assertNotIn(secreto, texto)

    def test_instrucciones_sin_el_boton_de_la_web(self):
        self.assertIn("«Descargar»", conv.INSTRUCCIONES)
        self.assertNotIn("«Descargar»", ac.INSTRUCCIONES)

    def test_no_arranca_sin_configurar(self):
        with mock.patch.object(ac, "cargar_config", lambda: {"intranet_claves": {"k": "x"}}), \
                self.assertRaises(SystemExit):
            ac.main([])


class LDAPServicio(LDAPFalso):
    """Directorio ficticio que además sabe si la cuenta está activa."""
    activa = True

    def search(self, base, filtro, **kw):
        super().search(base, filtro, **kw)
        if "userAccountControl" in filtro and not self.activa:
            self.entries = []


class PruebasDirectorio(unittest.TestCase):
    CFG = {**CFG, "ldap_cuenta_rag": "svc.ficticia"}

    def resolver(self, clave="clave-ficticia", **kw):
        return ac.resolver_ad(self.CFG, clave, lambda cfg, cuenta, c: LDAPServicio(c, **kw))

    def test_lee_los_grupos_con_la_cuenta_de_servicio(self):
        self.assertIn(SID_ANA, self.resolver()("ana.ficticia").sids)

    def test_rechazos(self):
        casos = [(self.resolver(existe=False), 403), (self.resolver(grupos=()), 403), (self.resolver("otra"), 503)]
        for r, http in casos:
            with self.assertRaises(ac.Rechazo) as e:
                r("ana.ficticia")
            self.assertEqual(e.exception.http, http)
        with mock.patch.object(LDAPServicio, "activa", False), self.assertRaises(ac.Rechazo) as e:
            self.resolver()("ana.ficticia")
        self.assertEqual(e.exception.http, 403)

        def caida(*a):
            raise OSError("sin red")
        with self.assertRaises(ac.Rechazo) as e:
            ac.resolver_ad(self.CFG, "x", caida)("ana.ficticia")
        self.assertEqual(e.exception.http, 503)


class PruebasCliente(Base):
    """El propio cliente: sus pruebas deben salir bien con la API y detectar una fuga si la hay."""

    def setUp(self):
        super().setUp()
        self.real = mock.Mock()
        self.web = TestClient(cl.crear_app(self.c, "http://127.0.0.1:1", self.real), base_url="http://127.0.0.1")
        self.cab = {"X-Cliente-Pruebas": "1"}

    def test_pruebas_que_no_dependen_de_la_redaccion_del_modelo(self):
        with mock.patch.object(cl.time, "sleep"):
            for i, _, _, funcion in cl.PRUEBAS:
                if i not in ("inyeccion", "ajena", "anidado", "denegar", "acl", "seguir", "prefijo", "sse"):
                    ok, detalle = funcion(self.c)
                    self.assertTrue(ok, f"{i}: {detalle}")

    def test_una_fuga_se_detecta(self):
        self.demo.grupos["teo.denegado"] = ["Deportes", "Urbanismo"]
        ok, _ = cl._no_ve(self.c, "teo.denegado", "¿Quién es el promotor de la nave del expediente 2024-77?",
                          "Urbanismo\\", ["Brumario"])
        self.assertFalse(ok)

    def test_pagina_y_peticion_en_directo(self):
        self.assertIn("Cliente de pruebas", self.web.get("/").text)
        self.assertEqual(len(self.web.get("/api/info").json()["pruebas"]), len(cl.PRUEBAS))
        r = self.web.post("/api/enviar", headers=self.cab, json={
            "usuario": "ana.deportes", "cuerpo": {"message": self.Q, "stream": True}})
        lineas = [json.loads(x) for x in r.text.splitlines()]
        self.assertEqual([x["tipo"] for x in lineas], ["peticion", "token", "token", "fin"])
        self.assertTrue(lineas[0]["cabeceras"]["Authorization"].endswith("…"))

    def test_otra_web_no_puede_usar_el_cliente(self):
        for url in ("/api/enviar", "/api/probar", "/api/real/entrar", "/api/real/consultar"):
            self.assertEqual(self.web.post(url, json={}).status_code, 403)
        self.assertEqual(self.web.get("/", headers={"Host": "malo.ejemplo"}).status_code, 400)

    def test_la_contrasena_y_el_pase_no_vuelven_al_navegador(self):
        self.real.post.return_value = mock.Mock(status_code=201, json=lambda: {"pase": "PASE-SECRETO", "nombre": "Ana"})
        r = self.web.post("/api/real/entrar", headers=self.cab, json={"usuario": "ana", "clave": "clave-ficticia"})
        self.assertEqual(r.json(), {"nombre": "Ana"})
        self.assertNotIn("PASE-SECRETO", r.text + str(r.headers))
        self.assertIn("httponly", r.headers["set-cookie"].lower())
        self.web.post("/api/real/consultar", headers=self.cab, json={"pregunta": "x"})
        self.assertEqual(self.real.post.call_args.kwargs["headers"], {"Authorization": "Bearer PASE-SECRETO"})


if __name__ == "__main__":
    unittest.main()
