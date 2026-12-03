"""Pruebas de los listados y de la batería de preguntas (documentos y permisos FICTICIOS)."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import expedientes as ex  # noqa: E402
from ragsrv import fichas as fi  # noqa: E402
from ragsrv import indice as ix  # noqa: E402
from ragsrv import listados as li  # noqa: E402

HOY = 2026
PLIEGO = ("PLIEGO DE CLÁUSULAS ADMINISTRATIVAS PARTICULARES. Expediente nº 12/2025. El objeto del contrato es la renovación "
          "del alumbrado público ficticio del barrio Inventado. Presupuesto base de licitación: 45.000,00 euros. "
          "Procedimiento abierto simplificado.")
ADJUDICA = ("Mesa de contratación. Expediente 12/2025. Se acuerda adjudicar el contrato a la empresa Luces Ficticias, S.L. "
            "por ser la mejor oferta de la licitación.")
DOCS = [  # ruta, acl, textos
    ("Areas/Contratacion/2025/Alumbrado ficticio/Pliegos/pliego.pdf", "a", [PLIEGO]),
    ("Areas/Contratacion/2025/Alumbrado ficticio/Mesa/adjudicacion.pdf", "a", [ADJUDICA]),
    ("Areas/Contratacion/2025/Alumbrado ficticio/memoria.docx", "a", ["Memoria para la licitación."]),
    ("Areas/Contratacion/2025/Limpieza ficticia/anuncio.pdf", "a", ["Anuncio de licitación del servicio. Expte. 30/2025. Procedimiento abierto."]),
    ("Areas/Secretaria/2025/acta pleno ficticio.pdf", "a", ["Acta de la sesión ordinaria del Pleno. Se da cuenta de la licitación."]),
    ("Areas/Secreta/2025/pliego reservado.pdf", "b", ["Expediente 99/2025. Objeto del contrato: escoltas ficticias del Ayuntamiento. Licitación."]),
    ("Areas/Contratacion/2024/Parque ficticio/pliego.pdf", "a", ["Expediente 5/2024. Licitación. Objeto del contrato: obras del parque ficticio municipal. Mesa de contratación."]),
    ("Areas/Obras/Planos/plano ficticio.pdf", "a", ["Planta."]),
    ("Areas/Obras/plantilla ficticia.pdf", "a", ["Modelo."]),
    ("Areas/Secretaria/2023/acta ficticia.pdf", "a", ["Acta de 2023."]),
]


class PruebasInterpretar(unittest.TestCase):
    def pet(self, q, previa=None):
        return li.interpretar(q, previa, hoy=HOY)

    def test_listado_de_licitaciones_dicho_de_muchas_formas(self):
        for q in ("pasame un listado de licitaciones de 2025", "Pásame el listado de licitaciones de 2025, por favor",
                  "listado de licitaciones de 2025", "¿Me puedes dar una lista de las licitaciones del año 2025?",
                  "dame todas las licitaciones de 2025", "quiero ver todas las licitaciones de 2025", "dame las licitaciones de 2025",
                  "lista las licitaciones de 2025", "Hola, por favor, sácame un listado con licitaciones de 2025",
                  "licitaciones de 2025", "licitaciones 2025", "¿Qué licitaciones hubo en 2025?", "¿cuáles son las licitaciones de 2025?",
                  "dime las licitaciones del año pasado", "necesito saber qué licitaciones hay de 2025",
                  "pásame un listado de litaciones de 2025", "busca licitaciones de 2025", "¿podrías pasarme las licitaciones de 2025?"):
            p = self.pet(q)
            self.assertIsNotNone(p, q)
            self.assertEqual((p.entidad, p.temas, p.anios, p.contar), (li.LICITACION, [], ["2025"], False), q)

    def test_cuantas_anios_y_temas(self):
        p = self.pet("¿Cuántas licitaciones hubo en 2025?")
        self.assertEqual((p.entidad, p.anios, p.contar), (li.LICITACION, ["2025"], True))
        self.assertEqual(self.pet("subvenciones entre 2022 y 2024").anios, ["2022", "2023", "2024"])
        self.assertEqual(self.pet("convenios de este año").anios, ["2026"])
        self.assertEqual(self.pet("contratos de 2024 y 2025").anios, ["2024", "2025"])
        self.assertEqual(self.pet("dame las licitaciones de alumbrado de 2025").temas, ["alumbrado"])
        self.assertEqual(self.pet("convenios con Cruz Roja").temas, ["cruz", "roja"])
        self.assertEqual(self.pet("pásame un listado de litaciones de 2025").corregida, "licitaciones")
        self.assertEqual(self.pet("listado de documentos de 2023"), li.Peticion([], ["2023"]))
        self.assertEqual(self.pet("actas de 2023").entidad.nombre, "actas")
        self.assertEqual(self.pet("listado de proveedores de agua").temas, ["proveedores", "agua"])

    def test_seguimiento(self):
        previa = self.pet("licitaciones de 2025")
        self.assertEqual((self.pet("¿y de 2024?", previa).anios, self.pet("¿y de 2024?", previa).entidad), (["2024"], li.LICITACION))
        self.assertEqual(self.pet("y en el año 2023", previa).anios, ["2023"])
        p = self.pet("¿y los convenios?", previa)
        self.assertEqual((p.entidad, p.anios), (li.CONVENIO, ["2025"]))
        self.assertIsNone(self.pet("¿y de 2024?"))                           # sin listado anterior
        self.assertIsNone(self.pet("¿y quién la adjudicó?", previa))

    def test_carpeta(self):
        for q in ("¿qué hay en la carpeta Planos?", "qué documentos hay en la carpeta planos", "dime qué contiene la carpeta Planos"):
            p = self.pet(q)
            self.assertTrue(p and p.solo_carpeta and p.temas == ["planos"], q)

    def test_las_preguntas_normales_no_cambian(self):
        for q in ("¿Qué requisitos hay para una licencia de obra?", "¿Quién aparece en la lista de admitidos?",
                  "pásame la relación de puestos de trabajo", "quiero el plano de la nave",
                  "pásame el pdf del último informe", "dame la lista de admitidos", "listado", "¿de cuándo es el último informe?",
                  "dame los datos de la licitación del alumbrado", "¿cuánto costó la licitación del alumbrado?",
                  "¿cuántos habitantes tiene el municipio?", "resume el convenio con Cruz Roja", "¿quién ganó la licitación?",
                  "¿dónde se celebra el festival?", "licitaciones", "ultimo informe del zorvex?", "¿qué es una subvención?",
                  "¿Qué plazo hay para presentar alegaciones?", "dame el contrato de limpieza"):
            self.assertIsNone(self.pet(q), q)

    def test_charla(self):
        for q in ("hola", "Buenos días", "¿qué puedes hacer?", "gracias", "ayuda"):
            self.assertIsNotNone(li.charla(q), q)
        for q in ("hola, quiero las licitaciones de 2025", "¿qué plazo hay?", "gracias por la subvención de 2024"):
            self.assertIsNone(li.charla(q), q)


class ConIndice(unittest.TestCase):
    def setUp(self):
        self.conn = sqlite3.connect(":memory:")
        self.conn.executescript(ix.ESQUEMA)
        for n, (ruta, acl, textos) in enumerate(DOCS):
            self.conn.execute("INSERT INTO documentos(ruta) VALUES (?)", (ruta,))
            for i, t in enumerate(textos):
                self.conn.execute("INSERT INTO fragmentos(id, ruta, huella, acl_id, texto) VALUES (?,?,?,?,?)",
                                  (f"{n}-{i}", ruta, "h1", acl, t))

    def tearDown(self):
        self.conn.close()

    def listar(self, q, acls=("a",), **k):
        return li.buscar(self.conn, li.interpretar(q, hoy=HOY), set(acls), **k)


class PruebasBuscar(ConIndice):
    def test_una_fila_por_licitacion_con_sus_datos(self):
        r = self.listar("pásame un listado de licitaciones de 2025")
        self.assertEqual([e.numero for e in r.expedientes], ["30/2025", "12/2025"] if r.expedientes[0].numero == "30/2025" else ["12/2025", "30/2025"])
        alumbrado = next(e for e in r.expedientes if e.numero == "12/2025")
        self.assertEqual(len(alumbrado.rutas), 3)                            # pliego + adjudicación + memoria de su carpeta
        self.assertIn("alumbrado público ficticio", alumbrado.titulo)
        self.assertEqual((alumbrado.importe, alumbrado.adjudicatario), ("45.000,00 €", "Luces Ficticias, S.L"))
        self.assertEqual(next(e for e in r.expedientes if e.numero == "30/2025").importe, "")      # no se inventa
        self.assertEqual(r.total, 2)
        self.assertEqual(r.rutas, ["Areas/Secretaria/2025/acta pleno ficticio.pdf"])               # solo las menciona

    def test_permisos(self):
        numeros = lambda *a: {e.numero for e in self.listar("licitaciones de 2025", a).expedientes}  # noqa: E731
        self.assertNotIn("99/2025", numeros("a"))
        self.assertIn("99/2025", numeros("a", "b"))
        self.assertEqual(self.listar("licitaciones de 2025", ()).total, 0)

    def test_otro_anio_tema_y_documentos(self):
        self.assertEqual([e.numero for e in self.listar("licitaciones de 2024").expedientes], ["5/2024"])
        self.assertEqual([e.numero for e in self.listar("licitaciones de alumbrado de 2025").expedientes], ["12/2025"])
        self.assertEqual(self.listar("actas de 2023").rutas, ["Areas/Secretaria/2023/acta ficticia.pdf"])
        self.assertEqual(self.listar("listado de planos").rutas[0], "Areas/Obras/Planos/plano ficticio.pdf")
        self.assertEqual(self.listar("listado de plan").rutas, [])
        self.assertEqual(self.listar("¿qué hay en la carpeta Planos?").rutas, ["Areas/Obras/Planos/plano ficticio.pdf"])

    def test_resumen_y_maximo(self):
        p = li.interpretar("pásame un listado de litaciones de 2025", hoy=HOY)
        t = li.resumen(p, li.buscar(self.conn, p, {"a"}))
        self.assertIn("He entendido «licitaciones»", t)
        self.assertIn("2 licitaciones de 2025", t)
        r =self.listar("listado de documentos de 2025", maximo=2)
        self.assertTrue(r.total > 2 and len(r.rutas) == 2)

    def meter(self, ruta, texto, acl="a"):
        self.conn.execute("INSERT INTO documentos(ruta) VALUES (?)", (ruta,))
        self.conn.execute("INSERT INTO fragmentos(id, ruta, huella, acl_id, texto) VALUES (?,?,?,?,?)", (ruta, ruta, "h1", acl, texto))

    def test_expediente_de_otro_anio_va_aparte(self):
        self.meter("Areas/Contratacion/2025/Piscina ficticia/pliego.pdf", "Expediente 7/2026. Licitación. Objeto del contrato: piscina ficticia de verano.")
        self.meter("Areas/Contratacion/2025/Bar ficticio/pliego.pdf", "Expte. 2019/12. Licitación. Objeto del contrato: bar ficticio del parque.")
        r = self.listar("licitaciones de 2025")
        self.assertEqual({e.numero for e in r.expedientes}, {"12/2025", "30/2025"})
        self.assertEqual({e.numero for e in r.otros_anios}, {"7/2026", "2019/12"})
        self.assertIn("de otro año", li.resumen(li.interpretar("licitaciones de 2025"), r))

    def test_dudosas_y_otros_municipios_aparte(self):
        self.meter("Areas/Contratacion/2025/Cosa ficticia/anuncio licitacion.pdf", "Anuncio de licitación sin más datos.")
        self.meter("Areas/Contratacion/2025/Modelos/pliego ejemplo.pdf", "Ayuntamiento de Villaotra. Expediente 88/2025. Licitación. Objeto del contrato: desbroce ficticio.")
        r = self.listar("licitaciones de 2025", municipio="Villaficticia")
        self.assertEqual({e.numero for e in r.expedientes}, {"12/2025", "30/2025"})
        self.assertEqual([e.titulo for e in r.posibles], ["Cosa ficticia"])
        self.assertEqual(dict(r.grupos)["Documentos que parecen de otros municipios"], ["Areas/Contratacion/2025/Modelos/pliego ejemplo.pdf"])
        self.assertIn("88/2025", {e.numero for e in self.listar("licitaciones de 2025").expedientes})      # sin configurar, no se aparta
        self.assertFalse(ex.es_ajeno("Ayuntamiento de Villaotra y Ayuntamiento de VILLAFICTICIA", "Villaficticia"))
        self.assertFalse(ex.es_ajeno("el municipio de referencia", "Villaficticia"))

    def test_importes_absurdos_o_de_otro_expediente(self):
        self.assertEqual(ex.analizar("a.pdf", "Presupuesto base de licitación: 72,60 euros").importe, "")
        self.meter("Areas/Contratacion/2025/Limpieza ficticia/otro.pdf", "Licitación. Presupuesto base de licitación: 9.999,00 euros.")
        uno = next(e for e in self.listar("licitaciones de 2025").expedientes if e.numero == "30/2025")
        self.assertEqual((len(uno.rutas), uno.importe), (2, ""))              # el vecino no le presta el importe

    def test_cambio_de_formato(self):
        for q in ("pasamelo en una lista", "pásamelo en una lista por favor", "ponlo en una lista", "en una lista", "todas en una lista",
                  "dame la lista completa", "muéstramelas en forma de lista", "haz una lista"):
            self.assertEqual(li.formato(q), li.Formato(False), q)
        for q in ("pásamelo en una tabla", "en excel", "quiero todo en una tabla", "ponlo en formato tabla", "hazme una tabla"):
            self.assertEqual(li.formato(q), li.Formato(True), q)
        for q in ("ordénalas por importe", "ordena por presupuesto", "ordénalos de mayor a menor"):
            self.assertEqual(li.formato(q), li.Formato(False, "importe"), q)
        for q in ("pásame una lista de licitaciones de 2025", "¿quién está en la lista?", "dame el excel de personal", "licitaciones de 2025",
                  "¿qué hay en la tabla de retribuciones?"):
            self.assertIsNone(li.formato(q), q)
        f = li.filas([ex.Expediente("Barato", importe="1.500,00 €", rutas=["a"]), ex.Expediente("Caro", "9/2025", "20.000,50 €", rutas=["b", "c"])], "importe")
        self.assertEqual([(x["Nº"], x["Título"], x["Documentos"]) for x in f], [(1, "Caro", 2), (2, "Barato", 1)])

    def test_caracteres_raros_no_rompen(self):
        for q in ('listado de "AND" OR NOT (', "listado de NEAR(a b) 2025", "listado de ***", "licitaciones de 'x' OR 2025", "¿y de 2024?", ""):
            p = li.interpretar(q, hoy=HOY)
            if p:
                li.buscar(self.conn, p, {"a"})


class PruebasFichas(ConIndice):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.llamadas = []
        self.respuesta = "Renovación del alumbrado público ficticio del barrio Inventado"
        self.f = fi.Fichas(Path(self.tmp.name) / "fichas.sqlite", self.preguntar)

    def tearDown(self):
        self.f.cerrar()
        self.tmp.cleanup()
        super().tearDown()

    def preguntar(self, entidad, ruta, texto):
        self.llamadas.append(ruta)
        return self.respuesta

    def test_titulo_se_calcula_una_vez_y_se_guarda(self):
        e = ex.Expediente("x", rutas=[DOCS[0][0]])
        self.assertFalse(self.f.poner_titulo(self.conn, e, "licitaciones", calcular=False))
        self.assertTrue(self.f.poner_titulo(self.conn, e, "licitaciones"))
        self.assertEqual(e.titulo, self.respuesta)
        e2 = ex.Expediente("x", rutas=[DOCS[0][0]])
        self.assertTrue(self.f.poner_titulo(self.conn, e2, "licitaciones", calcular=False))
        self.assertEqual((e2.titulo, len(self.llamadas)), (self.respuesta, 1))
        self.conn.execute("UPDATE fragmentos SET huella='h2' WHERE ruta=?", (DOCS[0][0],))      # cambia el documento
        self.assertFalse(self.f.poner_titulo(self.conn, e2, "licitaciones", calcular=False))

    def test_lo_que_no_esta_en_el_documento_se_descarta(self):
        self.respuesta = "Construcción de un aeropuerto internacional en Marte"
        e = ex.Expediente("título de reserva", rutas=[DOCS[0][0]])
        self.assertTrue(self.f.poner_titulo(self.conn, e, "licitaciones"))
        self.assertEqual(e.titulo, "título de reserva")


class PruebasExpedientes(unittest.TestCase):
    def test_numeros_de_expediente(self):
        for t, n in (("Expediente nº 12/2025", "12/2025"), ("EXPTE. 2025/0034", "2025/0034"), ("Exp: CON-12/25", "CON-12/25"),
                     ("expediente de contratación número 7/2024", "7/2024")):
            self.assertEqual(ex.analizar("a.pdf", t).numeros, [n], t)
        self.assertEqual(ex.analizar("a.pdf", "experiencia 12/2025").numeros, [])

    def test_carpeta_que_da_nombre(self):
        self.assertEqual(ex.carpeta_titulo("Areas/Contratacion/2025/Parque ficticio/Pliegos/p.pdf")[1], "Parque ficticio")
        self.assertEqual(ex.carpeta_titulo("Areas/Contratacion/2025/p.pdf")[1], "")
        self.assertEqual(ex.carpeta_titulo("Areas/Contratacion/2025/Parque ficticio/Fase 1/p.pdf")[1], "Parque ficticio")

    def test_fusionar_filas_repetidas(self):
        e = lambda t, n="", r="a": ex.Expediente(t, n, rutas=[r])  # noqa: E731
        u = ex.fusionar([e("Renovación del alumbrado del barrio Inventado", "1/2025", "a"), e("Renovación alumbrado barrio Inventado", "", "b"),
                         e("Renovación del alumbrado del barrio Inventado", "2/2025", "c"), e("Limpieza de colegios ficticios del centro", "", "d")])
        self.assertEqual(sorted((x.numero, x.rutas) for x in u), [("", ["d"]), ("1/2025", ["a", "b"]), ("2/2025", ["c"])])


if __name__ == "__main__":
    unittest.main()
