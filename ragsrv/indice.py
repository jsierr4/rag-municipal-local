"""Índices de búsqueda con permisos: vectorial (Chroma) + palabras (SQLite FTS5).

Cada fragmento guarda el acl_id de su documento. Al buscar:
  1. se calculan los acl_id que el usuario puede leer (evaluando cada DACL distinta);
  2. cada búsqueda se queda solo con fragmentos de esos acl_id (la de palabras, dentro de
     SQLite; la semántica descarta los vecinos no permitidos y, si no reúne bastantes, filtra
     dentro de Chroma; la de nombres, por el acl_id de cada documento);
  3. antes de devolver nada se vuelve a comprobar cada fragmento (defensa en profundidad).
Hay tres búsquedas: semántica (vectores), por palabras del texto y por palabras poco comunes
del NOMBRE del documento (carpetas y archivo), que su texto a menudo no repite.
Si algo falla al calcular permisos, no se devuelve nada.

La tabla `fragmentos` de SQLite es la referencia; Chroma guarda los mismos ids.
Retirar o reindexar quita entradas del ÍNDICE, nunca archivos de origen.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import unicodedata
import urllib.request
from dataclasses import dataclass

from . import permisos

MODELO_EMBEDDINGS = "qwen3-embedding:0.6b"
URL_OLLAMA = "http://127.0.0.1:11434"
LOTE = 25
UMBRAL_DISTANCIA = 1.20
SEMANTICOS = 12            # vecinos semánticos que se usan como máximo
CANDIDATOS = 1000          # vecinos que se piden sin filtro antes de aplicar los permisos
INSTRUCCION = ("Instruct: Dada una pregunta de un empleado municipal, recupera los "
               "fragmentos de documentos que la responden\nQuery:")
COLECCION = "documentos_v1"

ESQUEMA = """
CREATE TABLE IF NOT EXISTS fragmentos (
    rowid INTEGER PRIMARY KEY,
    id TEXT UNIQUE NOT NULL,
    ruta TEXT NOT NULL,
    huella TEXT NOT NULL,
    acl_id TEXT NOT NULL,
    pagina INTEGER,
    seccion TEXT,
    texto TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_frag_ruta ON fragmentos(ruta);
CREATE INDEX IF NOT EXISTS idx_frag_acl ON fragmentos(acl_id);
CREATE VIRTUAL TABLE IF NOT EXISTS fragmentos_fts USING fts5(
    texto, content='fragmentos', content_rowid='rowid',
    tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS frag_ai AFTER INSERT ON fragmentos BEGIN
    INSERT INTO fragmentos_fts(rowid, texto) VALUES (new.rowid, new.texto);
END;
CREATE TRIGGER IF NOT EXISTS frag_ad AFTER DELETE ON fragmentos BEGIN
    INSERT INTO fragmentos_fts(fragmentos_fts, rowid, texto) VALUES ('delete', old.rowid, old.texto);
END;
-- Nombres (ruta con carpetas) de los documentos del índice, para buscar por nombre:
-- muchos documentos no repiten en su texto lo que dice su carpeta o su nombre de archivo.
CREATE TABLE IF NOT EXISTS documentos (
    id INTEGER PRIMARY KEY,
    ruta TEXT UNIQUE NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS documentos_fts USING fts5(
    ruta, content='documentos', content_rowid='id',
    tokenize='unicode61 remove_diacritics 2');
CREATE TRIGGER IF NOT EXISTS doc_ai AFTER INSERT ON documentos BEGIN
    INSERT INTO documentos_fts(rowid, ruta) VALUES (new.id, new.ruta);
END;
CREATE TRIGGER IF NOT EXISTS doc_ad AFTER DELETE ON documentos BEGIN
    INSERT INTO documentos_fts(documentos_fts, rowid, ruta) VALUES ('delete', old.id, old.ruta);
END;
"""

# Búsqueda por nombre: una palabra de la pregunta solo cuenta si aparece en POCOS nombres
# (p. ej. el nombre de un programa, un número de expediente); las corrientes («informe») no añaden nada.
NOMBRE_MAX_DOCS = 20       # palabra presente en más nombres que esto: no es selectiva
NOMBRE_MAX_TEXTO = 0.0005  # ni si aparece en más de esta fracción de fragmentos (mínimo 50):
                           # un nombre propio sale en pocos fragmentos; «solicitar», en miles
NOMBRE_DOCS = 2            # documentos que se añaden como mucho por coincidir el nombre
NOMBRE_FRAGMENTOS = 3      # fragmentos de cada uno (los más parecidos a la pregunta)

VACIAS = {
    "que", "cual", "cuales", "como", "cuando", "donde", "quien", "quienes", "para", "por",
    "con", "del", "las", "los", "una", "uno", "unos", "sobre", "desde", "hasta", "esta",
    "este", "estos", "estas", "fue", "son", "era", "ser", "hay", "puedo", "puede", "saber",
    "tiene", "mas", "tambien", "documento", "documentos", "dime", "cuanto", "cuanta",
}


def embeber_ollama(textos: list[str], intentos: int = 5) -> list[list[float]]:
    """Vectores de Ollama. Si Ollama falla un momento, reintenta con espera creciente;
    si sigue fallando, lanza el error (el ciclo se para y el siguiente lo retoma)."""
    import time
    datos = json.dumps({"model": MODELO_EMBEDDINGS, "input": textos, "keep_alive": "30m"}).encode()
    for intento in range(intentos):
        try:
            req = urllib.request.Request(f"{URL_OLLAMA}/api/embed", datos,
                                         {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=600) as r:
                vectores = json.load(r)["embeddings"]
            if len(vectores) != len(textos):
                raise RuntimeError("Ollama devolvió un número de vectores distinto al de textos")
            return vectores
        except (OSError, ValueError, KeyError, RuntimeError):
            if intento == intentos - 1:
                raise
            time.sleep(min(30 * (intento + 1), 120))


def id_fragmento(ruta: str, huella: str, ordinal: int, texto: str) -> str:
    clave = f"v1\0{MODELO_EMBEDDINGS}\0{ruta}\0{huella}\0{ordinal}\0" + hashlib.sha256(texto.encode()).hexdigest()
    return hashlib.sha256(clave.encode()).hexdigest()


@dataclass
class Resultado:
    id: str
    ruta: str
    pagina: int | None
    seccion: str
    texto: str
    origen: str            # "semantica", "palabras" o "nombre"
    puntuacion: float


class Indice:
    def __init__(self, conn: sqlite3.Connection, dir_chroma: str, embeber=embeber_ollama,
                 crear_esquema: bool = True):
        """dir_chroma: ruta local (pruebas) o URL del servidor Chroma, p. ej.
        'http://127.0.0.1:8000'. En producción SIEMPRE el servidor: así el indexador y la
        aplicación de consulta pueden usar el índice a la vez sin riesgo de corrupción."""
        import chromadb
        from chromadb.config import Settings
        from urllib.parse import urlparse

        self.conn = conn
        if crear_esquema:                       # la app de consulta abre la BD en solo lectura
            self.conn.executescript(ESQUEMA)
            self.completar_nombres()
        self.embeber = embeber
        ajustes = Settings(anonymized_telemetry=False)
        destino = str(dir_chroma)
        if destino.startswith(("http://", "https://")):
            url = urlparse(destino)
            cliente = chromadb.HttpClient(host=url.hostname, port=url.port or 8000, settings=ajustes)
        else:
            cliente = chromadb.PersistentClient(path=destino, settings=ajustes)
        self.col = cliente.get_or_create_collection(COLECCION, metadata={"hnsw:space": "l2"})

    # ------------------------------------------------------------------ escritura
    def indexar_documento(self, ruta: str, huella: str, acl_id: str, fragmentos: list[dict]) -> int:
        """Añade la versión nueva y DESPUÉS quita la anterior (nunca queda sin datos)."""
        nuevos = [(id_fragmento(ruta, huella, f["ordinal"], f["texto"]), f) for f in fragmentos]
        existentes = {r[0] for r in self.conn.execute(
            "SELECT id FROM fragmentos WHERE ruta=? AND huella=?", (ruta, huella))}
        pendientes = [(i, f) for i, f in nuevos if i not in existentes]
        for inicio in range(0, len(pendientes), LOTE):
            lote = pendientes[inicio:inicio + LOTE]
            vectores = self.embeber([f["texto"] for _, f in lote])
            self.col.upsert(
                ids=[i for i, _ in lote], embeddings=vectores, documents=[f["texto"] for _, f in lote],
                metadatas=[{"ruta": ruta, "huella": huella, "acl_id": acl_id,
                            "pagina": -1 if f["pagina"] is None else int(f["pagina"]),
                            "seccion": f.get("seccion") or ""} for _, f in lote])
            self.conn.executemany(
                "INSERT OR IGNORE INTO fragmentos(id, ruta, huella, acl_id, pagina, seccion, texto) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [(i, ruta, huella, acl_id, f["pagina"], f.get("seccion") or "", f["texto"]) for i, f in lote])
            self.conn.commit()
        # La versión nueva está completa: quitar la anterior (otra huella) de ambos índices.
        viejos = [r[0] for r in self.conn.execute(
            "SELECT id FROM fragmentos WHERE ruta=? AND huella!=?", (ruta, huella))]
        self._quitar_ids(viejos)
        self.actualizar_permisos(ruta, acl_id)
        if nuevos:
            self.conn.execute("INSERT OR IGNORE INTO documentos(ruta) VALUES (?)", (ruta,))
            self.conn.commit()
        return len(pendientes)

    def completar_nombres(self) -> int:
        """Añade al índice de nombres los documentos que tengan fragmentos y no estén
        (la primera vez, todos los ya indexados). Devuelve cuántos ha añadido."""
        cur = self.conn.execute("INSERT OR IGNORE INTO documentos(ruta) SELECT DISTINCT ruta FROM fragmentos "
                                "WHERE ruta NOT IN (SELECT ruta FROM documentos)")
        self.conn.commit()
        return cur.rowcount

    def actualizar_permisos(self, ruta: str, acl_id: str) -> int:
        ids = [r[0] for r in self.conn.execute(
            "SELECT id FROM fragmentos WHERE ruta=? AND acl_id!=?", (ruta, acl_id))]
        for inicio in range(0, len(ids), 500):
            lote = ids[inicio:inicio + 500]
            actuales = self.col.get(ids=lote, include=["metadatas"])
            nuevos = [{**(md or {}), "acl_id": acl_id} for md in actuales["metadatas"]]
            if actuales["ids"]:
                self.col.update(ids=actuales["ids"], metadatas=nuevos)
        self.conn.execute("UPDATE fragmentos SET acl_id=? WHERE ruta=?", (acl_id, ruta))
        self.conn.commit()
        return len(ids)

    def retirar_documento(self, ruta: str) -> int:
        ids = [r[0] for r in self.conn.execute("SELECT id FROM fragmentos WHERE ruta=?", (ruta,))]
        self._quitar_ids(ids)
        self.conn.execute("DELETE FROM documentos WHERE ruta=?", (ruta,))
        self.conn.commit()
        return len(ids)

    def _quitar_ids(self, ids: list[str]) -> None:
        for inicio in range(0, len(ids), 500):
            lote = ids[inicio:inicio + 500]
            self.col.delete(ids=lote)
            self.conn.executemany("DELETE FROM fragmentos WHERE id=?", [(i,) for i in lote])
        self.conn.commit()

    # ------------------------------------------------------------------- permisos
    def acls_permitidas(self, sids_usuario: set[str]) -> set[str]:
        permitidas = set()
        for acl_id, dacl_json in self.conn.execute("SELECT acl_id, dacl_json FROM acls"):
            if permisos.puede_leer(permisos.dacl_desde_json(dacl_json), sids_usuario):
                permitidas.add(acl_id)
        return permitidas

    # -------------------------------------------------------------------- búsqueda
    @staticmethod
    def _palabras_clave(pregunta: str) -> list[str]:
        t = unicodedata.normalize("NFKD", pregunta.lower())
        t = "".join(c for c in t if not unicodedata.combining(c))
        vistas = []
        for w in re.findall(r"[a-z0-9]+", t):
            if (len(w) >= 3 or w.isdigit()) and w not in VACIAS and w not in vistas:
                vistas.append(w)
        return vistas[:12]

    def _semanticos_permitidos(self, vector, permitidas: set[str], lista: list[str]):
        """Los SEMANTICOS vecinos más cercanos que el usuario puede leer: (id, metadatos, distancia).

        Filtrar dentro de Chroma (where acl_id $in ...) es correcto pero muy lento con millones
        de fragmentos (20-25 s medidos en la VM, frente a 0,2 s sin filtro). Por eso:
          1. se piden CANDIDATOS vecinos SIN filtro, solo con ids, metadatos y distancias
             (sin texto), y se quedan los de acl_id permitida, en orden de cercanía;
          2. si así no se reúnen SEMANTICOS, se repite la búsqueda filtrada dentro de Chroma.
        El resultado es el mismo que con el filtro, y la comprobación final de buscar() sigue.
        """
        r = self.col.query(query_embeddings=[vector], n_results=CANDIDATOS,
                           include=["metadatas", "distances"])
        elegidos = [(i, md, d) for i, md, d in zip(r["ids"][0], r["metadatas"][0], r["distances"][0])
                    if (md or {}).get("acl_id") in permitidas][:SEMANTICOS]
        if len(elegidos) >= SEMANTICOS or len(r["ids"][0]) < CANDIDATOS:
            return elegidos                     # suficientes, o ya se ha visto toda la colección
        r = self.col.query(query_embeddings=[vector], n_results=SEMANTICOS,
                           where={"acl_id": {"$in": lista}}, include=["metadatas", "distances"])
        return list(zip(r["ids"][0], r["metadatas"][0], r["distances"][0]))

    def _por_nombre(self, claves: list[str], permitidas: set[str], vector) -> list[Resultado]:
        """Fragmentos de documentos cuyo NOMBRE (carpetas + archivo) contiene una palabra poco
        común de la pregunta. Solo documentos permitidos; de cada uno, los fragmentos más
        parecidos a la pregunta. Si no existe aún el índice de nombres, no hace nada."""
        def cuenta(tabla, w):
            return self.conn.execute(f"SELECT COUNT(*) FROM {tabla} WHERE {tabla} MATCH ?",
                                     (f'"{w}"',)).fetchone()[0]
        try:
            en_nombres = [w for w in claves if 1 <= cuenta("documentos_fts", w) <= NOMBRE_MAX_DOCS]
            if not en_nombres:
                return []
            total = self.conn.execute("SELECT MAX(rowid) FROM fragmentos").fetchone()[0] or 0
            tope = max(50, int(total * NOMBRE_MAX_TEXTO))
            selectivas = [w for w in en_nombres if cuenta("fragmentos_fts", w) <= tope]
            if not selectivas:
                return []
            rutas = [r[0] for r in self.conn.execute(
                "SELECT d.ruta FROM documentos_fts JOIN documentos d ON d.id = documentos_fts.rowid "
                "WHERE documentos_fts MATCH ? ORDER BY bm25(documentos_fts) LIMIT ?",
                (" OR ".join(f'"{w}"' for w in selectivas), NOMBRE_MAX_DOCS * len(selectivas)))]
        except sqlite3.OperationalError:
            return []
        resultados = []
        for ruta in rutas:
            filas = self.conn.execute(
                "SELECT id, acl_id, pagina, seccion, texto FROM fragmentos WHERE ruta=?", (ruta,)).fetchall()
            if not filas or filas[0][1] not in permitidas:
                continue
            filas = [f for f in filas if f[1] in permitidas]
            distancias = {}
            if vector is not None:
                import numpy as np
                emb = self.col.get(ids=[f[0] for f in filas], include=["embeddings"])
                if emb["ids"]:
                    m = np.asarray(emb["embeddings"], dtype=np.float32)
                    d = ((m - np.asarray(vector, dtype=np.float32)) ** 2).sum(axis=1)
                    distancias = dict(zip(emb["ids"], d.tolist()))
            filas.sort(key=lambda f: distancias.get(f[0], float("inf")))
            resultados += [Resultado(i, ruta, pag, sec or "", txt, "nombre", distancias.get(i, 0.0))
                           for i, _, pag, sec, txt in filas[:NOMBRE_FRAGMENTOS]]
            if len({r.ruta for r in resultados}) >= NOMBRE_DOCS:
                break
        return resultados

    def buscar(self, pregunta: str, sids_usuario: set[str], k: int = 7,
               permitidas: set[str] | None = None) -> list[Resultado]:
        if permitidas is None:
            permitidas = self.acls_permitidas(sids_usuario)
        if not permitidas:
            return []
        lista = sorted(permitidas)

        semanticos, vector = [], None
        if self.col.count():
            vector = self.embeber([INSTRUCCION + pregunta])[0]
            for i, md, dist in self._semanticos_permitidos(vector, permitidas, lista):
                if dist <= UMBRAL_DISTANCIA:
                    semanticos.append(Resultado(i, md["ruta"], None if md["pagina"] < 0 else md["pagina"],
                                                md.get("seccion", ""), "", "semantica", dist))
            # El texto solo se lee de los fragmentos ya permitidos (nunca de los descartados).
            textos = dict(self.conn.execute(
                f"SELECT id, texto FROM fragmentos WHERE id IN ({','.join('?' * len(semanticos))})",
                [s.id for s in semanticos]).fetchall()) if semanticos else {}
            semanticos = [Resultado(s.id, s.ruta, s.pagina, s.seccion, textos[s.id], s.origen, s.puntuacion)
                          for s in semanticos if s.id in textos]

        lexicos = []
        claves = self._palabras_clave(pregunta)
        if claves:
            consulta = " OR ".join(f'"{w}"' for w in claves)
            marcas = ",".join("?" * len(lista))
            filas = self.conn.execute(
                f"SELECT f.id, f.ruta, f.pagina, f.seccion, f.texto, bm25(fragmentos_fts) AS p "
                f"FROM fragmentos_fts JOIN fragmentos f ON f.rowid = fragmentos_fts.rowid "
                f"WHERE fragmentos_fts MATCH ? AND f.acl_id IN ({marcas}) ORDER BY p LIMIT 8",
                [consulta, *lista]).fetchall()
            lexicos = [Resultado(i, ruta, pag, sec or "", txt, "palabras", p)
                       for i, ruta, pag, sec, txt, p in filas]

        nombres = self._por_nombre(claves, permitidas, vector)
        if nombres:          # el nombre señala el documento: los del primero van delante
            grupos = (nombres[:NOMBRE_FRAGMENTOS], semanticos[:2], lexicos[:2],
                      nombres[NOMBRE_FRAGMENTOS:], semanticos[2:], lexicos[2:])
        else:
            grupos = (semanticos[:3], lexicos[:4], semanticos[3:], lexicos[4:])
        combinados, vistos = [], set()
        for grupo in grupos:
            for res in grupo:
                if res.id not in vistos:
                    vistos.add(res.id)
                    combinados.append(res)

        # Defensa en profundidad: comprobar de nuevo el permiso de cada fragmento.
        seguros = []
        for res in combinados:
            fila = self.conn.execute("SELECT acl_id FROM fragmentos WHERE id=?", (res.id,)).fetchone()
            if fila and fila[0] in permitidas:
                seguros.append(res)
            if len(seguros) >= k:
                break
        return seguros

    def recuento(self) -> dict:
        return {"fragmentos": self.conn.execute("SELECT COUNT(*) FROM fragmentos").fetchone()[0],
                "documentos": self.conn.execute("SELECT COUNT(DISTINCT ruta) FROM fragmentos").fetchone()[0],
                "vectores": self.col.count()}
