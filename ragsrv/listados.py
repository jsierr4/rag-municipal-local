"""Listados: «pásame un listado de licitaciones de 2025», «¿cuántos convenios hay?», «actas de 2023».

La búsqueda normal redacta a partir de 7 fragmentos, así que no puede enumerar. Aquí se buscan
TODOS los documentos que casan (por nombre, carpeta y contenido) y se devuelve:
  - para licitaciones, subvenciones y convenios: UNA FILA POR EXPEDIENTE (expedientes.py), con
    sus documentos dentro, y aparte los documentos que solo los mencionan;
  - para lo demás (actas, decretos, planos, o cualquier tema): los documentos.

Permisos: de cada documento se comprueba la acl de sus fragmentos, como en la búsqueda.
"""
from __future__ import annotations

import difflib
import re
import sqlite3
import time
from dataclasses import dataclass, field, replace

from . import expedientes as ex
from .expedientes import normal

MAXIMO = 500               # documentos que se devuelven como mucho
MAXIMO_ANALIZAR = 1500     # documentos que se leen para agrupar en expedientes
POR_PAGINA = 25


# -------------------------------------------------------------- qué se puede pedir
@dataclass(frozen=True)
class Entidad:
    nombre: str                        # como se dice en la respuesta, en plural
    terminos: tuple[str, ...]          # cómo aparece escrito en los documentos
    agrupa: bool = False               # una fila por expediente
    femenino: bool = True


LICITACION = Entidad("licitaciones", ("licitacion", "licitaciones", "mesa de contratacion", "adjudicacion",
                                      "pliego", "pliegos", "pcap"), True)
CONTRATO = Entidad("contratos", ("contrato", "contratos", "contratacion", "adjudicacion", "licitacion"), True, False)
SUBVENCION = Entidad("subvenciones", ("subvencion", "subvenciones", "ayudas economicas"), True)
CONVENIO = Entidad("convenios", ("convenio", "convenios"), True, False)
ENTIDADES = {
    "licitaciones": LICITACION, "licitacion": LICITACION, "concursos publicos": LICITACION,
    "contrataciones": CONTRATO, "adjudicaciones": CONTRATO, "contratos": CONTRATO,
    "subvenciones": SUBVENCION, "ayudas": SUBVENCION, "convenios": CONVENIO,
}
for _p, _s, _f in (("actas", "acta", True), ("decretos", "decreto", False), ("resoluciones", "resolucion", True),
                   ("facturas", "factura", True), ("licencias", "licencia", True), ("ordenanzas", "ordenanza", True),
                   ("reglamentos", "reglamento", False), ("informes", "informe", False), ("planos", "plano", False),
                   ("proyectos", "proyecto", False), ("memorias", "memoria", True), ("bandos", "bando", False),
                   ("presupuestos", "presupuesto", False), ("certificados", "certificado", False),
                   ("expedientes", "expediente", False), ("oposiciones", "oposicion", True),
                   ("obras", "obra", True), ("edictos", "edicto", False), ("anuncios", "anuncio", False),
                   ("notificaciones", "notificacion", True), ("solicitudes", "solicitud", True)):
    ENTIDADES[_p] = Entidad(_p, (_s, _p), False, _f)
_PLURALES = [e for e in ENTIDADES if e != "licitacion"]

_PIDE = (r"(?:(?:me\s+)?(?:puedes|podrias|podeis|podria)\s+)?(?:me\s+)?(?:pasar?(?:me)?|pasas|dar?(?:me)?|dame|das|haz(?:me)?|"
         r"hacer(?:me)?|sacar?(?:me)?|saca(?:me)?|quiero|quisiera|querria|necesito|muestra(?:me)?|mostrar(?:me)?|"
         r"ensena(?:me)?|ensenar(?:me)?|busca(?:me)?|buscar(?:me)?|encuentra(?:me)?|lista(?:me)?|listar(?:me)?|"
         r"enumera(?:me)?|dime|decir(?:me)?|saber|ver)\s+(?:(?:ver|saber|conocer|consultar|tener)\s+)?")
_ART = r"(?:(?:un|una|el|la|los|las|todos|todas|todo|toda)\s+)*"
_PATRONES = [re.compile(p) for p in (
    rf"^(?:{_PIDE})?(?:(?:un|el|los)\s+)?listados?\s+(?:complet\w+\s+)?(?:de|con|sobre)\s+(?P<r>.+)$",
    rf"^(?:{_PIDE})?(?:una\s+)?(?:lista|relacion)\s+(?:complet\w+\s+)?(?:de|con|sobre)\s+(?P<r>.+)$",
    rf"^{_PIDE}(?:todos|todas)\s+(?:los|las)\s+(?P<r>.+)$",
    r"^lista(?:me)?\s+(?:los|las)\s+(?P<r>.+)$",
    r"^(?:que|cuales)\s+(?:documentos|archivos)\s+(?:hay|tengo|tenemos|existen)\s+(?:de|del|con|sobre)\s+(?P<r>.+)$",
)]
# Estas solo valen si lo que se pide es una entidad conocida en plural.
_PATRONES_ENTIDAD = [re.compile(p) for p in (
    rf"^(?:y\s+)?(?:{_PIDE})?(?:cuant[oa]s)\s+(?P<r>.+)$",
    rf"^(?:{_PIDE})?(?:que|cuales)\s+(?:(?:son|fueron|han\s+sido)\s+)?(?:(?:los|las)\s+)?(?P<r>.+)$",
    rf"^{_PIDE}{_ART}(?P<r>.+)$",
    rf"^{_ART}(?P<r>.+)$",
)]
_CARPETA = re.compile(rf"^(?:{_PIDE})?(?:(?:que|cuales)\s+)?(?:(?:documentos|archivos)\s+)?(?:hay|contiene|tiene|el contenido|lo que hay)\s+"
                      r"(?:(?:en|de|dentro de)\s+)?(?:la\s+)?carpeta\s+(?:de\s+|llamada\s+)?(?P<r>.+)$")
_CORTESIA = re.compile(r"^(?:hola|buenas(?: tardes| noches)?|buenos dias|por favor|oye|perdona|vale|ok)[\s,]+|[\s,]+(?:por favor|gracias)$")
_RELLENO = {
    "los", "las", "del", "con", "por", "para", "que", "una", "uno", "unos", "unas", "sobre", "entre", "desde",
    "hasta", "todos", "todas", "todo", "toda", "ano", "anos", "durante", "este", "esta", "estos", "estas", "haya",
    "hay", "habido", "hubo", "hemos", "han", "tengas", "tenga", "tienes", "tenemos", "documento", "documentos",
    "archivo", "archivos", "fichero", "ficheros", "pdf", "pdfs", "word", "ayuntamiento", "existan", "existen",
    "existentes", "relativos", "relativas", "relacionados", "relacionadas", "encuentres", "encontradas",
    "encontrados", "disponibles", "sean", "son", "fueron", "sus", "publicadas", "publicados", "pasado", "pasada",
    "actual", "publicas", "publicos", "municipales", "municipal", "realizadas", "realizados", "hecho", "hicieron",
    "fue", "ese", "esa", "mas", "recientes", "cuales", "alguna", "alguno", "algunas", "algunos", "han", "sido",
    "correspondientes", "correspondiente", "empresa", "carpeta", "subcarpeta",
}


@dataclass
class Peticion:
    temas: list[str] = field(default_factory=list)
    anios: list[str] = field(default_factory=list)
    entidad: Entidad | None = None
    solo_carpeta: bool = False
    contar: bool = False
    corregida: str = ""                # «litaciones» -> «licitaciones»


@dataclass
class Listado:
    total: int
    grupos: list[tuple[str, list[str]]] = field(default_factory=list)     # (título, rutas)
    expedientes: list[ex.Expediente] = field(default_factory=list)        # del año pedido y con datos
    posibles: list[ex.Expediente] = field(default_factory=list)           # sin número ni importe ni adjudicatario
    otros_anios: list[ex.Expediente] = field(default_factory=list)        # su número es de otro año

    @property
    def rutas(self) -> list[str]:
        return [r for _, rutas in self.grupos for r in rutas]


# ----------------------------------------------------------------- interpretar
def _preparar(pregunta: str) -> str:
    t = " ".join(re.sub(r"[¿?¡!.:;\"«»()]", " ", normal(pregunta)).split())
    anterior = None
    while t != anterior:
        anterior, t = t, _CORTESIA.sub("", t).strip(" ,")
    return t


def _anios(texto: str, hoy: int) -> tuple[list[str], str]:
    """Años pedidos y el texto sin ellos: «2024», «entre 2022 y 2024», «este año», «el año pasado»."""
    m = re.search(r"\b(?:entre|de|desde)\s+(?:el\s+)?(?:ano\s+)?((?:19|20)\d\d)\s+(?:y|a|al|hasta)\s+(?:el\s+)?(?:ano\s+)?((?:19|20)\d\d)\b", texto)
    if m and 0 <= int(m.group(2)) - int(m.group(1)) <= 30:
        return [str(a) for a in range(int(m.group(1)), int(m.group(2)) + 1)], texto.replace(m.group(0), " ")
    anios = list(dict.fromkeys(re.findall(r"\b((?:19|20)\d\d)\b", texto)))
    texto = re.sub(r"\b(?:19|20)\d\d\b", " ", texto)
    for patron, valor in ((r"\b(?:este ano|ano actual|ano en curso)\b", hoy), (r"\b(?:ano pasado|ano anterior)\b", hoy - 1)):
        if re.search(patron, texto):
            anios.append(str(valor))
            texto = re.sub(patron, " ", texto)
    return list(dict.fromkeys(anios)), texto


def _entidad_de(palabra: str) -> tuple[Entidad | None, str]:
    """Entidad en plural, tolerando erratas («litaciones»). Devuelve (entidad, palabra corregida)."""
    if palabra in ENTIDADES and palabra != "licitacion":
        return ENTIDADES[palabra], ""
    if len(palabra) >= 7 and palabra.endswith("s"):
        cerca = difflib.get_close_matches(palabra, [p for p in _PLURALES if len(p) >= 7], n=1, cutoff=0.84)
        if cerca:
            return ENTIDADES[cerca[0]], cerca[0]
    return None, ""


def _peticion(resto: str, hoy: int, exige_entidad: bool) -> Peticion | None:
    anios, resto = _anios(resto, hoy)
    palabras = re.findall(r"[a-z0-9]+", resto)
    primera = next((w for w in palabras if w not in _RELLENO and len(w) >= 3), None)
    entidad, corregida = _entidad_de(primera) if primera else (None, "")
    if exige_entidad and not entidad:
        return None
    temas = []
    for w in palabras:
        if len(w) >= 3 and w not in _RELLENO and w not in temas and not (entidad and w == primera):
            temas.append(w)
    if not (entidad or temas or anios):
        return None
    return Peticion(temas[:6], anios, entidad, corregida=corregida)


def interpretar(pregunta: str, previa: Peticion | None = None, hoy: int | None = None) -> Peticion | None:
    """La petición de listado, o None si es una pregunta normal. `previa` es el último listado de
    la conversación, para entender «¿y de 2024?» o «¿y los convenios?»."""
    hoy = hoy or time.localtime().tm_year
    t = _preparar(pregunta)
    if previa and len(t.split()) <= 7 and (m := re.match(r"^(?:y\s+)?(?:(?:los|las)\s+)?(?:(?:de|del|en|para)\s+)?(?:(?:el|los|la)\s+)?(.+)$", t)):
        anios, resto = _anios(m.group(1), hoy)
        utiles = [w for w in re.findall(r"[a-z0-9]+", resto) if len(w) >= 3 and w not in _RELLENO]
        if anios and not utiles:
            return replace(previa, anios=anios, contar=False, corregida="")
        if t.startswith("y ") and utiles and (e := _entidad_de(utiles[0])[0]):
            return Peticion(utiles[1:], anios or previa.anios, e)
    if m := _CARPETA.match(t):
        p = _peticion(m.group("r"), hoy, False)
        if p:
            temas = [w for w in re.findall(r"[a-z0-9]+", m.group("r")) if len(w) >= 3 and w not in ("los", "las", "del")]
            return Peticion(temas[:6], [], None, solo_carpeta=True)
    for p in _PATRONES:
        if m := p.match(t):
            return _peticion(m.group("r"), hoy, False)
    for i, p in enumerate(_PATRONES_ENTIDAD):
        if m := p.match(t):
            # La entidad tiene que ser lo primero que se nombra: «dame los datos de la licitación» no.
            primera = re.findall(r"[a-z0-9]+", m.group("r"))[:1]
            if primera and _entidad_de(primera[0])[0]:
                r = _peticion(m.group("r"), hoy, True)
                # Una entidad suelta, sin año ni tema ni verbo, es demasiado vaga: pregunta normal.
                if r and (i < 3 or r.anios or r.temas):
                    r.contar = i == 0
                    return r
    return None


# --------------------------------------------------------------------- buscar
def formas(palabra: str) -> list[str]:
    """Singular y plural, sin prefijos: «plan» no debe traer «plano» ni «plantilla»."""
    f = [palabra, palabra + "s", palabra + "es"]
    if palabra.endswith("s") and len(palabra) > 4:
        f.append(palabra[:-1])
    if palabra.endswith("es") and len(palabra) > 5:
        f.append(palabra[:-2])
    return list(dict.fromkeys(f))


def _o(terminos) -> str:
    return "(" + " OR ".join(f'"{t}"' for t in terminos) + ")"


def _fts(*partes) -> str:
    return " AND ".join(p for p in partes if p)


_EN_NOMBRE = "SELECT d.ruta FROM documentos_fts x JOIN documentos d ON d.id = x.rowid WHERE documentos_fts MATCH ?"
_EN_TEXTO = ("SELECT DISTINCT f.ruta FROM fragmentos_fts y JOIN fragmentos f ON f.rowid = y.rowid "
             "WHERE fragmentos_fts MATCH ?")


def _candidatos(conn, p: Peticion) -> list[tuple[str, list[str]]]:
    """Documentos que casan, por vías, de más a menos seguro (sin repetir)."""
    def rutas(sql, *args):
        return [r for (r,) in conn.execute(sql, args)]

    temas = [_o(formas(t)) for t in p.temas]
    ent = _o(p.entidad.terminos) if p.entidad else ""
    anios = _o(p.anios) if p.anios else ""
    que = " ".join(([p.entidad.nombre] if p.entidad else []) + p.temas)
    cuando = " o ".join(p.anios) if len(p.anios) < 4 else f"{p.anios[0]}-{p.anios[-1]}"

    if p.solo_carpeta:
        f = [set(formas(t)) for t in p.temas]
        dentro = [r for r in rutas(_EN_NOMBRE, _fts(*temas))
                  if all(s & set(re.findall(r"[a-z0-9]+", normal(r.rsplit("/", 1)[0] if "/" in r else ""))) for s in f)]
        return [(f"Están en una carpeta «{que}»", dentro)]

    vias = []
    if not (ent or temas):
        return [(f"El nombre o la carpeta indican {cuando}", rutas(_EN_NOMBRE, anios))]
    if anios:
        vias.append((f"El nombre o la carpeta indican «{que}» y {cuando}", rutas(_EN_NOMBRE, _fts(ent, *temas, anios))))
        del_anio = f"{_EN_NOMBRE} AND d.ruta IN ({_EN_TEXTO})"
        vias.append((f"Están en una carpeta o archivo de {cuando} y hablan de «{que}»", rutas(del_anio, anios, _fts(ent, *temas))))
        vias.append((f"Mencionan «{que}» y {cuando} en el mismo párrafo", rutas(_EN_TEXTO, _fts(ent, *temas, anios))))
    else:
        vias.append((f"El nombre o la carpeta indican «{que}»", rutas(_EN_NOMBRE, _fts(ent, *temas))))
        vias.append((f"Hablan de «{que}» en el texto", rutas(_EN_TEXTO, _fts(ent, *temas))))
    # «licitaciones de alumbrado»: basta con que el tema esté en cualquier parte del documento.
    if ent and temas:
        extra = set(rutas(_EN_TEXTO, _fts(*temas))) | set(rutas(_EN_NOMBRE, _fts(*temas)))
        base = rutas(_EN_NOMBRE, _fts(ent, anios)) if anios else rutas(_EN_NOMBRE, ent)
        if anios:
            base += rutas(f"{_EN_NOMBRE} AND d.ruta IN ({_EN_TEXTO})", anios, ent)
        vias.append((f"Tratan de «{que}»", [r for r in base if r in extra]))
    vistos, salida = set(), []
    for titulo, lista in vias:
        nuevas = [r for r in dict.fromkeys(lista) if r not in vistos]
        vistos.update(nuevas)
        salida.append((titulo, nuevas))
    return salida


def texto_de(conn, ruta: str) -> str:
    return "\n".join(t for (t,) in conn.execute(
        "SELECT texto FROM fragmentos WHERE ruta=? ORDER BY rowid LIMIT 150", (ruta,)))


def buscar(conn: sqlite3.Connection, p: Peticion, permitidas: set[str], maximo: int = MAXIMO,
           municipio: str = "") -> Listado:
    """`municipio`: nombre del nuestro (config), para apartar documentos de otros ayuntamientos."""
    vias = []
    for titulo, rutas in _candidatos(conn, p):
        buenas = []
        for ruta in rutas:
            fila = conn.execute("SELECT acl_id FROM fragmentos WHERE ruta=? LIMIT 1", (ruta,)).fetchone()
            if fila and fila[0] in permitidas:
                buenas.append(ruta)
        if buenas:
            vias.append((titulo, sorted(buenas, key=str.lower)))
    total = sum(len(r) for _, r in vias)

    if p.entidad and p.entidad.agrupa and total:
        rutas = [r for _, lista in vias for r in lista][:MAXIMO_ANALIZAR]
        exps, sueltas = ex.agrupar([ex.analizar(r, texto_de(conn, r), p.entidad.nombre, municipio) for r in rutas])
        ajenos = sorted((r for e in exps if e.ajeno for r in e.rutas), key=str.lower)
        exps = [e for e in exps if not e.ajeno]
        otros = [e for e in exps if p.anios and e.anios and not e.anios & set(p.anios)]
        resto = [e for e in exps if e not in otros]
        seguros = [e for e in resto if e.numero or e.importe or e.adjudicatario]
        posibles = [e for e in resto if not (e.numero or e.importe or e.adjudicatario)]
        if not seguros:                             # sin ninguno claro, los dudosos son la lista
            seguros, posibles = posibles, []
        if seguros:
            grupos = [(f"Otros documentos que mencionan «{p.entidad.nombre}»", sueltas[:maximo])] if sueltas else []
            if ajenos:
                grupos.append(("Documentos que parecen de otros municipios", ajenos[:maximo]))
            return Listado(len(seguros) + len(posibles), grupos, seguros, posibles, otros)
    return Listado(total, _recortar(vias, maximo))


def _recortar(vias, maximo):
    grupos, quedan = [], maximo
    for titulo, rutas in vias:
        if quedan > 0 and rutas:
            grupos.append((titulo, rutas[:quedan]))
            quedan -= len(rutas[:quedan])
    return grupos


# ---------------------------------------------------------------------- textos
def resumen(p: Peticion, lista: Listado) -> str:
    n = f"{lista.total:,}".replace(",", ".")
    cuando = ""
    if p.anios:
        cuando = f" de {p.anios[0]}" if len(p.anios) == 1 else f" de {', '.join(p.anios[:-1])} y {p.anios[-1]}" \
            if len(p.anios) < 4 else f" de {p.anios[0]} a {p.anios[-1]}"
    tema = f" sobre «{' '.join(p.temas)}»" if p.temas else ""
    aviso = f"He entendido «{p.corregida}». " if p.corregida else ""
    if lista.expedientes:
        k = len(lista.expedientes)
        que = p.entidad.nombre
        if k == 1:
            que = {"licitaciones": "licitación", "contratos": "contrato", "subvenciones": "subvención",
                   "convenios": "convenio"}.get(que, que)
        una, otra = ("una", "alguna") if p.entidad.femenino else ("uno", "alguno")
        texto = f"{aviso}He encontrado {k} {que}{tema}{cuando} en los documentos que puedes leer"
        if lista.posibles:
            texto += f", y {len(lista.posibles)} más dudos{'as' if p.entidad.femenino else 'os'} (al final)"
        texto += (". Los datos están copiados de los documentos; lo que no he podido leer con claridad sale en blanco. "
                  f"Puede faltar o sobrar {otra}.")
        if lista.otros_anios:
            texto += f" Aparte, {len(lista.otros_anios)} que aparecen en esos documentos pero cuyo expediente es de otro año."
        return texto + " Puedes pedirme «pásamelo en una tabla», «todas en una lista» u «ordénalas por importe»."
    if p.solo_carpeta:
        return f"He encontrado {n} documento{'' if lista.total == 1 else 's'} en carpetas «{' '.join(p.temas)}» que puedes leer."
    que = f"{p.entidad.nombre}: {n} documento" if p.entidad else f"{n} documento"
    que += "" if lista.total == 1 else "s"
    texto = f"{aviso}He encontrado {que}{tema}{cuando} entre los que puedes leer. Puede faltar alguno o sobrar alguno."
    if lista.total > len(lista.rutas):
        texto += f" Solo muestro los {len(lista.rutas)} primeros; concreta más la petición para acotar."
    return texto


# ------------------------------------------- «pásamelo en una lista», «ordénalas por importe»
@dataclass(frozen=True)
class Formato:
    tabla: bool = False
    orden: str = ""                    # "", "importe" o "titulo"


_VERBO_F = (r"(?:(?:me\s+)?(?:puedes|podrias)\s+)?(?:(?:pasa|pon|da|haz|muestra|ensena|saca|dame|quiero|necesito|lista|listar|enumera|"
            r"pasar|poner|dar|hacer|mostrar|sacar|quisiera|prepara|convierte|presenta)(?:me)?(?:lo|la|los|las)?\s+)?"
            r"(?:(?:esto|eso|todo|todos|todas|lo|la|los|las|el resultado|la respuesta|lo anterior)\s+)*")
_FORMATO = re.compile(rf"^(?:y\s+)?{_VERBO_F}(?:en|como|con)\s+(?:(?:forma|formato)\s+(?:de\s+)?)?(?:un|una|el|la)?\s*"
                      r"(?P<f>lista|listado|tabla|cuadro|excel|csv|hoja de calculo)(?:\s+(?:completa|completo|entera|entero))?$"
                      rf"|^{_VERBO_F}(?P<f2>(?:la lista|el listado)(?:\s+(?:completa|completo|entera|entero))|todas|todos)$"
                      r"|^(?:y\s+)?(?:en|como)\s+(?P<f3>tabla|lista|excel|csv)$"
                      r"|^(?:haz(?:me)?|dame|pasame|quiero)\s+(?:una|la)\s+(?P<f4>tabla|lista)$")
_ORDEN = re.compile(r"^(?:y\s+)?(?:(?:puedes|podrias)\s+)?orden(?:a|ar|alas?|alos?|arlas?|arlos?|ame(?:las?|los?)?)\s*(?:(?:todas?|todos?|las|los|la|lo)\s+)*"
                    r"(?:(?:por|segun|de|por el)\s+)(?:el\s+|la\s+)?(?P<o>importe|presupuesto|precio|coste|cuantia|mayor a menor|nombre|titulo|orden alfabetico)$")


def formato(pregunta: str) -> Formato | None:
    """Cambio de presentación del listado ANTERIOR, o None."""
    t = _preparar(pregunta)
    if m := _ORDEN.match(t):
        return Formato(False, "titulo" if m.group("o") in ("nombre", "titulo", "orden alfabetico") else "importe")
    if m := _FORMATO.match(t):
        f = next((g for g in m.groups() if g), "")
        return Formato(f in ("tabla", "cuadro", "excel", "csv", "hoja de calculo"))
    return None


def filas(expedientes: list[ex.Expediente], orden: str = "") -> list[dict]:
    """Las filas del listado como datos sencillos, para la lista y la tabla."""
    if orden == "importe":
        expedientes = sorted(expedientes, key=lambda e: -e.euros)
    elif orden == "titulo":
        expedientes = sorted(expedientes, key=lambda e: normal(e.titulo))
    return [{"Nº": i, "Título": e.titulo, "Expediente": e.numero, "Presupuesto": e.importe,
             "Adjudicatario": e.adjudicatario, "Documentos": len(e.rutas)} for i, e in enumerate(expedientes, 1)]


_SALUDO = re.compile(r"^(?:hola|buenas(?: tardes| noches)?|buenos dias|que tal|hola que tal)$")
_GRACIAS = re.compile(r"^(?:muchas )?gracias(?: por todo)?$|^(?:vale|ok|perfecto|genial|de acuerdo)(?: gracias)?$|^adios$|^hasta luego$")
_AYUDA = re.compile(r"^(?:ayuda|que puedes hacer|que sabes hacer|como funcionas?|para que sirves|que te puedo preguntar|"
                    r"que puedo preguntar(?:te)?|quien eres|que eres)$")
TEXTO_AYUDA = (
    "Busco en los documentos del Ayuntamiento a los que tienes acceso. Puedes pedirme:\n\n"
    "- **Un dato:** «¿qué plazo hay para presentar alegaciones a…?»\n"
    "- **Un documento:** «pásame el pdf de…», «quiero los planos de…»\n"
    "- **Un listado:** «listado de licitaciones de 2025», «convenios con Cruz Roja», «actas de 2023»\n"
    "- **Cuántos hay:** «¿cuántas subvenciones hubo en 2024?»\n"
    "- **Una carpeta:** «¿qué hay en la carpeta Planos?»\n\n"
    "Después de un listado puedes seguir con «¿y de 2024?». Solo leo PDF y Word, y los escaneados cuando ya han pasado por el OCR.")


def charla(pregunta: str) -> str | None:
    """Respuesta fija a saludos, agradecimientos y «¿qué puedes hacer?» (sin buscar nada)."""
    t = " ".join(re.sub(r"[¿?¡!.,;:]", " ", normal(pregunta)).split())
    if _AYUDA.match(t):
        return TEXTO_AYUDA
    if _SALUDO.match(t):
        return "Hola. " + TEXTO_AYUDA
    if _GRACIAS.match(t):
        return "De nada. Si necesitas algo más, pregúntame."
    return None
