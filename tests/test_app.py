"""Pruebas de autenticación (LDAP SIMULADO, sin contraseñas reales) y de conversación."""
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import autenticacion as aut  # noqa: E402
from ragsrv import conversacion as conv  # noqa: E402
from ragsrv.permisos import sid_texto_a_binario  # noqa: E402

D = "S-1-5-21-9-9-9"
SID_ANA, G_CULTURA, G_USUARIOS_DOM = f"{D}-1101", f"{D}-2001", f"{D}-513"
CFG = {"usuarios_app": ["ana.ficticia"], "ldap_base": "DC=ejemplo,DC=local",
       "dominio": "ejemplo.local", "ldap_servidor": "dc.ejemplo.local", "ca_certificado": "x"}


class EntradaFalsa:
    def __init__(self, dn, nombre=None, crudo=None):
        self.entry_dn = dn
        self.entry_attributes = ["displayName"] if nombre else []
        self.displayName = SimpleNamespace(value=nombre)
        self.entry_raw_attributes = crudo or {}


class LDAPFalso:
    def __init__(self, clave, clave_buena="clave-ficticia", grupos=(G_CULTURA, G_USUARIOS_DOM), existe=True):
        self.clave, self.clave_buena, self.grupos, self.existe = clave, clave_buena, grupos, existe
        self.entries, self.filtros = [], []

    def bind(self):
        return self.clave == self.clave_buena

    def search(self, base, filtro, search_scope=None, attributes=None, size_limit=0):
        self.filtros.append(filtro)
        if search_scope == "BASE":
            self.entries = [EntradaFalsa(base, crudo={
                "objectSid": [sid_texto_a_binario(SID_ANA)],
                "tokenGroups": [sid_texto_a_binario(g) for g in self.grupos]})]
        else:
            self.entries = [EntradaFalsa("CN=Ana,DC=ejemplo,DC=local", "Ana Ficticia")] if self.existe else []

    def unbind(self):
        pass


def fabrica(**kw):
    creadas = []

    def crear(cfg, cuenta, clave):
        c = LDAPFalso(clave, **kw)
        creadas.append(c)
        return c
    return crear, creadas


class PruebasAutenticacion(unittest.TestCase):
    def setUp(self):
        aut._fallos.clear()

    def test_sin_lista_vale_cualquier_cuenta_del_dominio_con_su_clave(self):
        abierta = {**CFG, "usuarios_app": [], "exigir_lista": False}
        crear, _ = fabrica()
        self.assertIn(G_CULTURA, aut.autenticar("ana.ficticia", "clave-ficticia", abierta, conexion=crear).sids)
        for usuario, clave in (("ana.ficticia", "mala"), ("ana.ficticia", ""), ("a)(b", "clave-ficticia")):
            with self.assertRaises(aut.ErrorAutenticacion):
                aut.autenticar(usuario, clave, abierta, conexion=crear)
        self.assertFalse(aut.esta_autorizada("", abierta))
        for cfg in ({**CFG, "usuarios_app": []}, {**CFG, "usuarios_app": [], "exigir_lista": None},
                    {**CFG, "usuarios_app": [], "exigir_lista": "no"}):      # solo un false claro la quita
            self.assertFalse(aut.esta_autorizada("ana.ficticia", cfg))

    def test_freno_por_cuenta(self):
        crear, creadas = fabrica()
        for _ in range(aut.MAX_FALLOS):
            with self.assertRaisesRegex(aut.ErrorAutenticacion, "incorrectos"):
                aut.autenticar("ana.ficticia", "mala", CFG, conexion=crear)
        n = len(creadas)
        with self.assertRaisesRegex(aut.ErrorAutenticacion, "Demasiados"):       # ni con la buena, y sin tocar el DC
            aut.autenticar("ana.ficticia", "clave-ficticia", CFG, conexion=crear)
        self.assertEqual(len(creadas), n)
        aut._fallos["ana.ficticia"] = [t - aut.VENTANA_FALLOS - 1 for t in aut._fallos["ana.ficticia"]]
        self.assertEqual(aut.autenticar("ana.ficticia", "clave-ficticia", CFG, conexion=crear).cuenta, "ana.ficticia")

    def test_acceso_correcto_devuelve_sids_de_usuario_y_grupos(self):
        crear, _ = fabrica()
        u = aut.autenticar("ana.ficticia", "clave-ficticia", CFG, conexion=crear)
        self.assertEqual(u.nombre, "Ana Ficticia")
        self.assertEqual(u.sids, {SID_ANA, G_CULTURA, G_USUARIOS_DOM})

    def test_formatos_de_usuario(self):
        crear, _ = fabrica()
        for forma in ("EJEMPLO\\ana.ficticia", "ana.ficticia@ejemplo.local", " Ana.Ficticia "):
            self.assertEqual(aut.autenticar(forma, "clave-ficticia", CFG, conexion=crear).cuenta, "ana.ficticia")

    def test_contrasena_vacia_no_llega_al_ldap(self):
        crear, creadas = fabrica()
        with self.assertRaises(aut.ErrorAutenticacion):
            aut.autenticar("ana.ficticia", "", CFG, conexion=crear)
        self.assertEqual(creadas, [])

    def test_inyeccion_en_usuario_rechazada(self):
        crear, creadas = fabrica()
        for malo in ("ana)(objectClass=*", "*", "ana ficticia", "a" * 80):
            with self.assertRaises(aut.ErrorAutenticacion):
                aut.autenticar(malo, "clave-ficticia", CFG, conexion=crear)
        self.assertEqual(creadas, [])

    def test_no_autorizado_y_clave_incorrecta(self):
        crear, creadas = fabrica()
        with self.assertRaisesRegex(aut.ErrorAutenticacion, "autorizado"):
            aut.autenticar("luis.ficticio", "clave-ficticia", CFG, conexion=crear)
        self.assertEqual(creadas, [])                     # ni se intenta
        with self.assertRaisesRegex(aut.ErrorAutenticacion, "incorrectos"):
            aut.autenticar("ana.ficticia", "otra", CFG, conexion=crear)

    def test_fallo_de_red_y_sin_grupos(self):
        def caida(cfg, cuenta, clave):
            raise OSError("sin red")
        with self.assertRaisesRegex(aut.ErrorAutenticacion, "controlador"):
            aut.autenticar("ana.ficticia", "clave-ficticia", CFG, conexion=caida)
        crear, _ = fabrica(grupos=())
        with self.assertRaisesRegex(aut.ErrorAutenticacion, "permisos"):
            aut.autenticar("ana.ficticia", "clave-ficticia", CFG, conexion=crear)


class PruebasConversacion(unittest.TestCase):
    def test_seguimiento(self):
        self.assertTrue(conv.es_seguimiento("¿y dónde?"))
        self.assertTrue(conv.es_seguimiento("donde se hizo"))
        self.assertTrue(conv.es_seguimiento("¿cuánto cuesta?"))
        self.assertFalse(conv.es_seguimiento("¿Dónde se hizo el festival?"))
        self.assertFalse(conv.es_seguimiento("¿Cómo me inscribo en el curso?"))
        self.assertFalse(conv.es_seguimiento("¿Quién es el responsable del proyecto de obras municipal?"))

    def test_tipo_de_dato(self):
        self.assertEqual(conv.tipo_de_dato("¿Dónde se celebra?"), "un LUGAR")
        self.assertEqual(conv.tipo_de_dato("¿Cuándo empieza?"), "una FECHA")
        self.assertEqual(conv.tipo_de_dato("¿Cuál es el presupuesto?"), "una CIFRA o IMPORTE")
        self.assertIsNone(conv.tipo_de_dato("Resume el documento"))

    def test_contexto_incluye_las_ultimas_carpetas(self):
        r = [SimpleNamespace(ruta="Raiz/Informatica/Zorvex-informes/marzo.pdf", pagina=0, texto="Texto ficticio."),
             SimpleNamespace(ruta="suelto.pdf", pagina=None, texto="Otro texto ficticio.")]
        ctx = conv.contexto_para_modelo(r)
        self.assertIn("Fuente: marzo.pdf | página 1\nCarpeta: Informatica/Zorvex-informes\nContenido: Texto ficticio.", ctx)
        self.assertIn("Fuente: suelto.pdf\nContenido: Otro texto ficticio.", ctx)
        self.assertNotIn("Raiz", ctx)
        self.assertIn("nombre del archivo", conv.INSTRUCCIONES)     # el modelo puede usarlo como dato

    def test_fuente_es_el_archivo_que_nombra_la_respuesta(self):
        r = [SimpleNamespace(ruta="Obras/Memoria nave ficticia.pdf", pagina=0, texto="Memoria descriptiva ficticia."),
             SimpleNamespace(ruta="Obras/Planos/Planos nave ficticia.pdf", pagina=2, texto="Alzado y planta, escala 1:100."),
             SimpleNamespace(ruta="Obras/Planos/Planos nave ficticia.pdf", pagina=3, texto="Sección A-A.")]
        fuentes, ok = conv.fuentes_de_respuesta(
            "Los planos están en «Planos nave ficticia.pdf». Puedes descargarlo con el botón Descargar.",
            "quiero los planos de la nave", r)
        self.assertTrue(ok)
        self.assertEqual([f.ruta for f in fuentes], ["Obras/Planos/Planos nave ficticia.pdf"])

    def test_fuentes_solo_las_que_respaldan(self):
        r = [SimpleNamespace(ruta="Cultura/a.pdf", pagina=0, texto="Programa ficticio del festival."),
             SimpleNamespace(ruta="Cultura/a.pdf", pagina=1, texto="Presupuesto ficticio: 1000 euros."),
             SimpleNamespace(ruta="Obras/b.pdf", pagina=None, texto="Otra cosa inventada.")]
        fuentes, ok = conv.fuentes_de_respuesta("El presupuesto es de 1000 euros.", "¿presupuesto?", r)
        self.assertTrue(ok)
        self.assertEqual([conv.etiqueta(f) for f in fuentes], ["a.pdf | página 2"])
        fuentes, ok = conv.fuentes_de_respuesta("No consta.", "¿Cuándo?", r)
        self.assertFalse(ok)
        self.assertEqual(len(fuentes), 2)

    def test_mensajes_incluyen_tipo_y_no_respuestas_previas(self):
        m = conv.mensajes("Fuente: x\nContenido: y", "¿Dónde se celebra?", ["¿Cuándo es?"], "festival", True)
        self.assertIn("DATO QUE SE PIDE: un LUGAR", m[1]["content"])
        self.assertIn("- ¿Cuándo es?", m[1]["content"])


if __name__ == "__main__":
    unittest.main()
