"""Agrupa documentos en EXPEDIENTES (una licitación, un contrato...) y saca sus datos.

Un expediente suele repartirse en muchos archivos (pliego, memoria, actas de la mesa,
adjudicación). Para dar «la lista de licitaciones» hay que juntarlos y enseñar una fila por cada
una. Los datos se COPIAN del texto con reglas fijas, sin el modelo: lo que no está escrito de
forma reconocible se deja en blanco, nunca se deduce.

Solo se le pasan documentos que el usuario ya puede leer.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field

MAX_CARACTERES = 60_000    # texto que se mira de cada documento


def normal(texto: str) -> str:
    t = unicodedata.normalize("NFKD", texto.lower())
    return "".join(c for c in t if not unicodedata.combining(c))


# ------------------------------------------------------------------ patrones
_NUM = re.compile(
    r"\bexp(?:edientes?|edte|te)?\b\.?\s*(?:(?:de\s+contrataci[oó]n|administrativo|electr[oó]nico)\s*)?"
    r"(?:n[ºo°]\.?|n[uú]m(?:ero)?\.?|:|-|\s)*\s*([A-Z]{0,8}[\-/ ]?\d{1,6}\s?[/\-]\s?\d{1,6}(?:[/\-]\d{1,4})?)", re.I)
_OBJETO = [re.compile(p, re.I | re.S) for p in (
    r"objeto\s+del\s+(?:presente\s+)?contrato(?:\s*(?::|es|ser[aá]|consiste\s+en|lo\s+constituye|-))+\s*(.{12,260}?)(?:\.\s|;|\n\n|$)",
    r"(?:denominad[oa]|titulad[oa])\s*:?\s*[«\"“](.{12,220}?)[»\"”]",
    r"(?:licitaci[oó]n|contrataci[oó]n|adjudicaci[oó]n)\s+(?:del\s+contrato\s+(?:de|administrativo\s+de)|de\s+(?:las?\s+obras?|los?\s+servicios?|el\s+suministro|del\s+suministro))\s+(.{12,200}?)(?:\.\s|;|,\s+(?:por|mediante|con|en|cuyo)|\n\n|$)",
)]
_EUROS = r"(\d{1,3}(?:\.\d{3})*(?:,\d{1,2})?|\d+(?:,\d{1,2})?)\s*(?:€|euros?|eur\b)"
_IMPORTE = [re.compile(p + r"[^\d€]{0,90}?" + _EUROS, re.I | re.S) for p in (
    r"presupuesto\s+base\s+(?:de\s+)?(?:la\s+)?licitaci[oó]n", r"tipo\s+de\s+licitaci[oó]n", r"valor\s+estimado")]
_EMPRESA = r"([A-ZÁÉÍÓÚÑÜ][\w&.,'\- ÁÉÍÓÚÑÜáéíóúñü]{2,70}?,?\s*S\.?\s?(?:L|A|C|COOP)\.?(?:\s?[LU]\.?)?(?:\s?U\.?)?)(?=[\s,.;)]|$)"
_ADJUDICA = [re.compile(p, re.S) for p in (
    r"(?:[Aa]djudicar|ADJUDICAR)\b.{0,220}?\b(?:a|A)\s+(?:la\s+(?:empresa|mercantil|entidad|sociedad)\s+|LA\s+(?:EMPRESA|MERCANTIL)\s+)?" + _EMPRESA,
    r"(?:[Aa]djudicatari[oa]|ADJUDICATARI[OA])\s*(?::|es|a|,|la\s+empresa|la\s+mercantil|\s)+\s*" + _EMPRESA)]
_FUERTES = {k: [re.compile(p, re.I) for p in v] for k, v in {
    "licitaciones": (
        r"objeto\s+del\s+contrato", r"presupuesto\s+base\s+(?:de\s+)?(?:la\s+)?licitaci[oó]n",
        r"procedimiento\s+(?:abierto|negociado|restringido)", r"mesa\s+de\s+contrataci[oó]n",
        r"adjudicar\s+(?:el|a|la)|adjudicatari[oa]", r"cl[aá]usulas\s+administrativas\s+particulares",
        r"prescripciones\s+t[eé]cnicas"),
    "subvenciones": (
        r"bases\s+reguladoras", r"convocatoria\s+de\s+(?:las?\s+)?(?:ayudas?|subvenci)",
        r"concesi[oó]n\s+de\s+(?:la\s+|una\s+)?subvenci", r"(?:solicitud|justificaci[oó]n)\s+de\s+(?:la\s+)?subvenci",
        r"cuenta\s+justificativa", r"beneficiari[oa]", r"importe\s+(?:subvencionad|concedid)"),
    "convenios": (
        r"convenio\s+(?:de\s+colaboraci[oó]n|marco|entre|interadministrativo|espec[ií]fico|singular)", r"reunidos",
        r"(?:las\s+)?partes\s+(?:intervinientes|firmantes|acuerdan)", r"cl[aá]usulas", r"adenda"),
}.items()}
_FUERTES["contratos"] = _FUERTES["licitaciones"]
_NOMBRE_FUERTE = {"licitaciones": re.compile(r"pliego|pcap|\bppt\b|licitac|adjudic|mesa|anuncio|oferta"),
                  "contratos": re.compile(r"pliego|pcap|\bppt\b|licitac|adjudic|mesa|anuncio|oferta|contrato"),
                  "subvenciones": re.compile(r"subvenc|ayuda|bases|convocatoria|justificacion"),
                  "convenios": re.compile(r"convenio|adenda")}
_ORGANO = re.compile(r"junta de gobierno|\bpleno\b|comision informativa|sesion (?:ordinaria|extraordinaria)")
_GENERICA = re.compile(
    r"^(?:\d{1,2}[.\-_ ]*)?(?:ano )?(?:(?:19|20)\d\d|documentos?|documentacion|docs?|pdfs?|words?|pliegos?|actas?|mesas?(?: de contratacion)?|"
    r"adjudicacion(?:es)?|ofertas?|informes?|anuncios?|contratos?|contratacion(?:es)?|licitacion(?:es)?|expedientes?|"
    r"administrativo|tecnico|varios|otros|firmados?|definitivos?|borradores?|anexos?|sobres?|sobre [abc123]|"
    r"memorias?|proyectos?|decretos?|resolucion(?:es)?|publicacion(?:es)?|notificacion(?:es)?|areas?)$")


# ---------------------------------------------------------------------- ficha
@dataclass
class Ficha:
    ruta: str
    numeros: list[str] = field(default_factory=list)
    objeto: str = ""
    importe: str = ""
    adjudicatario: str = ""
    senales: int = 0
    es_acta: bool = False              # sesión de un órgano: menciona muchos, no es de ninguno
    ajeno: bool = False                # de otro municipio (modelos y ejemplos guardados)


@dataclass
class Expediente:
    titulo: str
    numero: str = ""
    importe: str = ""
    adjudicatario: str = ""
    rutas: list[str] = field(default_factory=list)
    senales: int = 0
    titulo_del_texto: bool = False
    ajeno: bool = False

    @property
    def anios(self) -> set[str]:
        """Años que lleva escritos el número de expediente («12/2025»)."""
        return set(re.findall(r"(?<!\d)((?:19|20)\d\d)(?!\d)", self.numero))

    @property
    def euros(self) -> float:
        try:
            return float(self.importe.replace("€", "").strip().replace(".", "").replace(",", "."))
        except ValueError:
            return 0.0


IMPORTE_MINIMO = 1000.0    # menos no es el presupuesto de una licitación: es un precio unitario o una errata
_OTRO_MUNICIPIO = re.compile(
    r"(?:ayuntamiento|t[eé]rmino\s+municipal|municipio)\s+de\s+(?:la\s+|los\s+|las\s+|el\s+)?([A-ZÁÉÍÓÚÑ][\wáéíóúñÁÉÍÓÚÑ]{2,})", re.I)


def es_ajeno(texto: str, municipio: str) -> bool:
    """El documento nombra a otro municipio y en ningún sitio al nuestro."""
    if not municipio or normal(municipio) in normal(texto):
        return False
    # Con «re.I» el nombre puede salir en mayúsculas; se descartan palabras corrientes en minúscula.
    return any(m.group(1)[0].isupper() for m in _OTRO_MUNICIPIO.finditer(texto))


def _limpio(t: str, maximo: int = 160) -> str:
    t = re.sub(r"-\s*\n\s*", "", t)
    t = re.sub(r"\s+", " ", t).strip(" \t\n:;,.-–«»\"“”")
    if len(t) > maximo:
        t = t[:maximo].rsplit(" ", 1)[0] + "…"
    return t[:1].upper() + t[1:]


def numero_canonico(texto: str) -> str:
    return re.sub(r"\s+", "", texto.upper()).strip("-/").replace("--", "-")


def analizar(ruta: str, texto: str, entidad: str = "licitaciones", municipio: str = "") -> Ficha:
    texto = texto[:MAX_CARACTERES]
    f = Ficha(ruta, ajeno=es_ajeno(texto, municipio))
    nombre = normal(ruta.replace("\\", "/").rsplit("/", 1)[-1])
    for m in _NUM.finditer(texto):
        n = numero_canonico(m.group(1))
        if n not in f.numeros:
            f.numeros.append(n)
    for p in _OBJETO:
        m = p.search(texto)
        if m and len(re.findall(r"[a-záéíóúñ]{3,}", m.group(1).lower())) >= 2:
            f.objeto = _limpio(m.group(1))
            break
    for p in _IMPORTE:
        validos = [i for i in (m.group(1) + " €" for m in p.finditer(texto))
                   if Expediente("", importe=i).euros >= IMPORTE_MINIMO]
        if validos:
            f.importe = validos[0]
            break
    for p in _ADJUDICA:
        m = p.search(texto)
        if m:
            f.adjudicatario = _limpio(m.group(1), 80)
            break
    f.senales = (sum(bool(p.search(texto)) for p in _FUERTES[entidad])
                 + 2 * bool(_NOMBRE_FUERTE[entidad].search(nombre)))
    cabecera = normal(nombre + " " + texto[:1500])
    f.es_acta = ((bool(_ORGANO.search(cabecera)) and "mesa de contratacion" not in cabecera
                  and "acta" in cabecera) or len(f.numeros) > 6)
    return f


def carpeta_titulo(ruta: str) -> tuple[str, str]:
    """(carpeta que da nombre al expediente, nombre limpio). La primera no genérica después del
    último año (…/2025/Alumbrado/Fase 1 -> Alumbrado); si no hay, la más profunda no genérica."""
    partes = ruta.replace("\\", "/").split("/")[:-1]
    limpias = [" ".join(re.sub(r"[_\-.]+", " ", normal(p)).split()) for p in partes]
    buenas = [i for i in range(2, len(partes)) if limpias[i] and not _GENERICA.match(limpias[i])]   # ni la raíz ni el área
    if not buenas:
        return "/".join(partes), ""
    anios = [i for i, n in enumerate(limpias) if re.fullmatch(r"(?:ano )?(?:19|20)\d\d", n)]
    i = next((i for i in buenas if anios and i > anios[-1]), buenas[-1])
    return "/".join(partes[:i + 1]), _limpio(partes[i].replace("_", " "))


def agrupar(fichas: list[Ficha], minimo_senales: int = 2) -> tuple[list[Expediente], list[str]]:
    """(expedientes, rutas que solo los mencionan)."""
    sueltas = [f.ruta for f in fichas if f.es_acta]
    utiles = [f for f in fichas if not f.es_acta]
    # Cada documento va con el número de expediente que nombra primero; los que no nombran
    # ninguno, con el de su carpeta si en ella solo hay uno.
    por_carpeta: dict[str, set[str]] = {}
    for f in utiles:
        if f.numeros:
            por_carpeta.setdefault(carpeta_titulo(f.ruta)[0], set()).add(f.numeros[0])
    grupos: dict[str, list[Ficha]] = {}
    for f in utiles:
        carpeta, titulo = carpeta_titulo(f.ruta)
        unicos = por_carpeta.get(carpeta, set())
        if f.numeros:
            clave = "n:" + f.numeros[0]
        elif len(unicos) == 1:
            clave = "n:" + next(iter(unicos))
        elif titulo:
            clave = "c:" + carpeta
        else:
            clave = "d:" + f.ruta
        grupos.setdefault(clave, []).append(f)

    expedientes = []
    for clave, fs in grupos.items():
        senales = max(f.senales for f in fs)
        if senales < minimo_senales:
            sueltas += [f.ruta for f in fs]
            continue
        fs.sort(key=lambda f: (-f.senales, f.ruta.lower()))
        numero = clave[2:] if clave.startswith("n:") else ""
        # Los datos se toman de los documentos que llevan ESE número, no de sus vecinos de carpeta.
        propios = [f for f in fs if numero in f.numeros] or fs
        objeto = next((f.objeto for f in propios if f.objeto), "")
        carpeta = next((t for _, t in (carpeta_titulo(f.ruta) for f in fs) if t), "")
        archivo = _limpio(fs[0].ruta.rsplit("/", 1)[-1].rsplit(".", 1)[0].replace("_", " "))
        expedientes.append(Expediente(
            titulo=objeto or carpeta or archivo, numero=numero,
            importe=next((f.importe for f in propios if f.importe), ""),
            adjudicatario=next((f.adjudicatario for f in propios if f.adjudicatario), ""),
            rutas=[f.ruta for f in fs], senales=senales, titulo_del_texto=bool(objeto),
            ajeno=all(f.ajeno for f in propios)))
    return ordenar(expedientes), sorted(sueltas, key=str.lower)


def ordenar(expedientes: list[Expediente]) -> list[Expediente]:
    """Primero los más completos (número, importe, adjudicatario, señales)."""
    return sorted(expedientes, key=lambda e: (-(bool(e.numero) + bool(e.importe) + bool(e.adjudicatario)),
                                              -e.senales, normal(e.titulo)))


_VACIAS = {"para", "del", "los", "las", "con", "por", "contrato", "contratacion", "servicio", "servicios", "suministro",
           "obra", "obras", "licitacion", "municipal", "ayuntamiento", "objeto", "una", "que"}


def fusionar(expedientes: list[Expediente]) -> list[Expediente]:
    """Une las filas con título casi idéntico, salvo que tengan números de expediente distintos."""
    salida: list[tuple[set[str], Expediente]] = []
    for e in expedientes:
        w = set(re.findall(r"[a-z0-9]{3,}", normal(e.titulo))) - _VACIAS
        for w2, otro in salida:
            if (len(w) >= 3 and len(w2) >= 3 and len(w & w2) / len(w | w2) >= 0.75
                    and not (e.numero and otro.numero and e.numero != otro.numero)):
                otro.rutas += [r for r in e.rutas if r not in otro.rutas]
                otro.numero, otro.importe = otro.numero or e.numero, otro.importe or e.importe
                otro.adjudicatario = otro.adjudicatario or e.adjudicatario
                otro.senales = max(otro.senales, e.senales)
                break
        else:
            salida.append((w, e))
    return ordenar([e for _, e in salida])
