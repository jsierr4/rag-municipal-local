"""API del RAG para la intranet municipal (según el contrato de integración acordado con ella).

    POST /v1/chat      JWT firmado por la intranet -> respuesta con fuentes (JSON o SSE)
    GET  /v1/health    sin JWT: estado y recuentos

- La intranet firma QUIÉN pregunta (`sub`); qué puede leer esa persona lo averigua el RAG en el AD.
  Nada de lo que diga el token sobre grupos o carpetas se tiene en cuenta.
- El filtro de permisos se aplica en la búsqueda: al modelo solo llegan fragmentos permitidos.
- No sirve ficheros: devuelve ruta UNC, página y fragmento.
- La conversación (solo las PREGUNTAS, para entender «¿y dónde?») vive en memoria 30 minutos y es
  de quien la creó. No se guarda en disco ninguna pregunta ni respuesta.

De momento solo escucha en 127.0.0.1. Publicarla exige HTTPS, cortafuegos y la decisión de TI.

Configuración (config.json): `intranet_claves` = {"kid": "ruta al PEM público"} y
`ldap_cuenta_rag` = cuenta de solo lectura del AD; su contraseña, en la variable RAG_LDAP_CLAVE.
Sin las tres cosas la API no arranca.
"""
from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import os
import re
import sqlite3
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path, PurePosixPath

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import load_pem_public_key
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route

from . import autenticacion as aut
from . import conversacion as conv
from .indexador import DIR_DATOS, cargar_config
from .indice import Indice

EMISOR, DESTINO, AMBITO = "intranet", "rag", "chat"
TOLERANCIA, VIDA_MAXIMA = 30, 60                # segundos: reloj y vida del token
CACHE_PERMISOS = 5 * 60
VIDA_CONVERSACION, MAX_CONVERSACIONES = 30 * 60, 500
POR_MINUTO = 20
MAX_MENSAJE, MAX_CUERPO = 1000, 16 * 1024
ESPERA_TURNO = 120                              # el modelo atiende de una en una
SIN_RESULTADOS = "No encuentro información sobre esto en los documentos a los que tienes acceso."

# La API no tiene botón «Descargar»: esa frase de las instrucciones solo vale para la web.
_FRASE_WEB = ", y di que pueden descargarlo con el botón «Descargar» de las fuentes"
INSTRUCCIONES = conv.INSTRUCCIONES.replace(_FRASE_WEB, "")


class Rechazo(Exception):
    def __init__(self, http: int, code: str, mensaje: str):
        super().__init__(code)
        self.http, self.code, self.mensaje = http, code, mensaje


def _token_invalido() -> Rechazo:
    return Rechazo(401, "token_invalido", "La identificación de la petición no es válida.")


# ------------------------------------------------------------------------- JWT
_B64 = re.compile(r"^[A-Za-z0-9_-]+$")


def _b64(texto: str) -> bytes:
    if not _B64.match(texto):
        raise ValueError
    return base64.urlsafe_b64decode(texto + "=" * (-len(texto) % 4))


def _numero(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


class VerificadorJwt:
    """Solo EdDSA (Ed25519): el algoritmo lo fija el RAG, no la cabecera del token."""

    def __init__(self, claves: dict[str, Ed25519PublicKey]):
        self.claves, self._usados, self._cerrojo = claves, {}, threading.Lock()

    def verificar(self, token: str, ahora: float | None = None) -> str:
        """Devuelve la cuenta (`sub`) o lanza Rechazo 401, siempre con el mismo mensaje."""
        ahora = time.time() if ahora is None else ahora
        try:
            cabecera, cuerpo, firma = token.split(".")
            c = json.loads(_b64(cabecera))
            clave = self.claves[c["kid"]]
            if c.get("alg") != "EdDSA" or c.get("crit"):
                raise ValueError
            clave.verify(_b64(firma), f"{cabecera}.{cuerpo}".encode())
            d = json.loads(_b64(cuerpo))
            iat, exp, jti, sub = d["iat"], d["exp"], d["jti"], d["sub"]
            if (d["iss"] != EMISOR or d["aud"] != DESTINO
                    or AMBITO not in str(d["scope"]).split()
                    or not _numero(iat) or not _numero(exp)
                    or not (isinstance(jti, str) and 0 < len(jti) <= 64)
                    or not (isinstance(sub, str) and aut.PATRON_USUARIO.match(sub))
                    or not 0 < exp - iat <= VIDA_MAXIMA
                    or iat > ahora + TOLERANCIA or exp < ahora - TOLERANCIA):
                raise ValueError
        except (ValueError, KeyError, TypeError, AttributeError, InvalidSignature, binascii.Error):
            raise _token_invalido() from None
        with self._cerrojo:                      # un token solo vale una vez
            for j in [j for j, hasta in self._usados.items() if hasta < ahora]:
                del self._usados[j]
            if jti in self._usados:
                raise _token_invalido()
            self._usados[jti] = exp + TOLERANCIA + 1
        return sub.lower()


# ---------------------------------------------------------------- permisos (AD)
def no_autorizado() -> Rechazo:
    return Rechazo(403, "usuario_no_autorizado", "Tu usuario no puede usar el asistente.")


def resolver_ad(cfg: dict, clave: str, conexion=aut._conexion_ldaps):
    """Función cuenta -> Usuario, leyendo el AD con la cuenta de servicio de solo lectura."""
    def resolver(cuenta: str) -> aut.Usuario:
        no_disponible = Rechazo(503, "no_disponible", "Ahora mismo no se pueden comprobar los permisos.")
        try:
            c = conexion(cfg, cfg["ldap_cuenta_rag"], clave)
            if not c.bind():
                raise no_disponible
            try:
                # Existe y NO está desactivada (userAccountControl sin el bit 0x2).
                c.search(cfg["ldap_base"], "(&(objectClass=user)(sAMAccountName="
                         f"{aut.escapar_filtro(cuenta)})(!(userAccountControl:1.2.840.113556.1.4.803:=2)))",
                         attributes=["distinguishedName"], size_limit=2)
                if len(c.entries) != 1:
                    raise no_autorizado()
                return aut.leer_cuenta(c, cfg, cuenta)
            finally:
                c.unbind()
        except Rechazo:
            raise
        except aut.ErrorAutenticacion:
            raise no_autorizado() from None
        except Exception:                        # red, TLS, certificado...
            raise no_disponible from None
    return resolver


# --------------------------------------------------------------------- servicio
class Servicio:
    def __init__(self, cfg: dict, claves: dict, resolver, abrir_indice=None,
                 responder=conv.responder_en_directo, registro: Path | None = None,
                 cache_permisos: float = CACHE_PERMISOS):
        self.cfg, self.resolver, self.responder = cfg, resolver, responder
        self.jwt = VerificadorJwt(claves)
        self.abrir_indice = abrir_indice or (lambda conn: Indice(conn, cfg["chroma"], crear_esquema=False))
        self.registro = registro or DIR_DATOS / "consultas.log"
        self.cache_permisos = cache_permisos
        self._permisos: dict[str, tuple[float, aut.Usuario]] = {}
        self._ritmo: dict[str, deque] = {}
        self._conversaciones: dict[str, dict] = {}
        self._cerrojo, self._turno = threading.Lock(), threading.BoundedSemaphore(1)

    def bd(self) -> sqlite3.Connection:
        # Con SSE, cada trozo puede salir de un hilo distinto (nunca dos a la vez).
        return sqlite3.connect(f"file:{self.cfg['db']}?mode=ro", uri=True, timeout=30, check_same_thread=False)

    def auditar(self, cuenta: str, evento: str, detalle: str = "") -> None:
        try:
            with open(self.registro, "a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{cuenta}\t{evento}\t{detalle}\n")
        except OSError:
            pass

    # ------------------------------------------------------------- comprobaciones
    def identificar(self, cabecera: str) -> str:
        tipo, _, token = (cabecera or "").partition(" ")
        if tipo.lower() != "bearer" or not token:
            raise _token_invalido()
        return self.jwt.verificar(token.strip())

    def permisos(self, cuenta: str) -> aut.Usuario:
        ahora = time.time()
        with self._cerrojo:
            hasta, usuario = self._permisos.get(cuenta, (0, None))
        if usuario and hasta > ahora:
            return usuario
        usuario = self.resolver(cuenta)
        with self._cerrojo:
            self._permisos = {c: v for c, v in self._permisos.items() if v[0] > ahora}
            self._permisos[cuenta] = (ahora + self.cache_permisos, usuario)
        return usuario

    def contar(self, cuenta: str) -> None:
        ahora = time.time()
        with self._cerrojo:
            self._ritmo = {c: q for c, q in self._ritmo.items() if q and ahora - q[-1] < 60}
            q = self._ritmo.setdefault(cuenta, deque())
            while q and ahora - q[0] >= 60:
                q.popleft()
            if len(q) >= POR_MINUTO:
                raise Rechazo(429, "demasiadas_peticiones", "Has hecho muchas preguntas seguidas. Espera un minuto.")
            q.append(ahora)

    def conversacion(self, ident, cuenta: str) -> tuple[str, dict]:
        ahora = time.time()
        with self._cerrojo:
            for i in [i for i, c in self._conversaciones.items() if ahora - c["ultimo"] > VIDA_CONVERSACION]:
                del self._conversaciones[i]
            if ident is not None:
                c = self._conversaciones.get(ident)
                if not c or c["cuenta"] != cuenta:          # ajena e inexistente: misma respuesta
                    raise Rechazo(404, "conversacion_no_encontrada", "No se encuentra esa conversación.")
            else:
                if len(self._conversaciones) >= MAX_CONVERSACIONES:
                    del self._conversaciones[min(self._conversaciones, key=lambda i: self._conversaciones[i]["ultimo"])]
                ident, c = str(uuid.uuid4()), {"cuenta": cuenta, "preguntas": [], "tema": ""}
                self._conversaciones[ident] = c
            c["ultimo"] = ahora
            return ident, c

    @staticmethod
    def peticion(cuerpo: bytes) -> dict:
        mal = Rechazo(400, "peticion_invalida", f"Falta la pregunta o pasa de {MAX_MENSAJE} caracteres.")
        try:
            d = json.loads(cuerpo)
        except ValueError:
            raise mal from None
        if not isinstance(d, dict):
            raise mal
        mensaje, conv_id = d.get("message"), d.get("conversation_id")
        filtros = d.get("filtros") if d.get("filtros") is not None else {}
        prefijo = filtros.get("ruta_prefijo") if isinstance(filtros, dict) else 0
        if (not isinstance(mensaje, str) or not mensaje.strip() or len(mensaje.strip()) > MAX_MENSAJE
                or not isinstance(d.get("stream", False), bool)
                or not (conv_id is None or isinstance(conv_id, str))
                or not (prefijo is None or isinstance(prefijo, str))):
            raise mal
        return {"mensaje": mensaje.strip(), "conversacion": conv_id, "stream": d.get("stream", False),
                "prefijo": (prefijo or "").strip()}

    # ------------------------------------------------------------------ respuesta
    def unc(self, ruta: str) -> str:
        base, rel = self.cfg.get("unc_base", "").rstrip("\\"), ruta.replace("/", "\\")
        return f"{base}\\{rel}" if base else rel

    def _fuente(self, n: int, r, conn) -> dict:
        fila = conn.execute("SELECT mtime FROM archivos WHERE ruta=?", (r.ruta,)).fetchone()
        return {"ref": n, "doc_id": hashlib.sha1(r.ruta.encode()).hexdigest(),
                "titulo": PurePosixPath(r.ruta).name, "path": self.unc(r.ruta),
                "pagina": None if r.pagina is None else r.pagina + 1, "fragmento": r.texto[:300],
                "modificado": (time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(fila[0])) if fila and fila[0] else None),
                # La distancia l2 entre vectores unitarios se convierte en parecido; la búsqueda
                # por palabras no tiene una escala comparable.
                "score": (round(1 - r.puntuacion / 2, 2) if r.origen in ("semantica", "nombre") else None)}

    def eventos(self, rid: str, cuenta: str, usuario: aut.Usuario, p: dict, conv_id: str, c: dict):
        """Genera ('token', ...), ('sources', ...) y ('done', ...); los fallos salen como Rechazo."""
        inicio, pregunta = time.time(), p["mensaje"]
        seguimiento = bool(c["tema"]) and conv.es_seguimiento(pregunta)
        busqueda = f"{pregunta}\nTema al que se refiere la pregunta: {c['tema']}" if seguimiento else pregunta
        previas = c["preguntas"][-2:] if seguimiento else []
        if not self._turno.acquire(timeout=ESPERA_TURNO):
            raise Rechazo(503, "no_disponible", "El asistente está ocupado. Inténtalo de nuevo en unos minutos.")
        try:
            conn = self.bd()
            try:
                resultados = self.abrir_indice(conn).buscar(busqueda, set(usuario.sids), k=30 if p["prefijo"] else 7)
                if p["prefijo"]:                     # solo estrecha lo ya permitido
                    pre = p["prefijo"].rstrip("\\").lower() + "\\"
                    resultados = [r for r in resultados if self.unc(r.ruta).lower().startswith(pre)][:7]
                texto, fuentes, respaldada = "", [], False
                if resultados:
                    msgs = conv.mensajes(conv.contexto_para_modelo(resultados), pregunta, previas,
                                         c["tema"], seguimiento)
                    msgs[0] = {"role": "system", "content": INSTRUCCIONES}
                    for trozo in self.responder(msgs):
                        texto += trozo
                        yield "token", {"t": trozo}
                    elegidas, respaldada = conv.fuentes_de_respuesta(texto, pregunta, resultados)
                    fuentes = [self._fuente(n, r, conn) for n, r in enumerate(elegidas, 1)]
                else:
                    yield "token", {"t": SIN_RESULTADOS}
            finally:
                conn.close()
        except Rechazo:
            raise
        except Exception as e:                       # modelo o índice caídos; sin detalles
            self.auditar(cuenta, "intranet_error", f"{rid}\t{type(e).__name__}")
            raise Rechazo(503, "no_disponible", "No se ha podido completar la consulta.") from None
        finally:
            self._turno.release()
        c["preguntas"] = (c["preguntas"] + [pregunta])[-4:]
        if not seguimiento:
            c["tema"] = pregunta
        self.auditar(cuenta, "intranet_consulta",
                     f"{rid}\t{','.join(f['doc_id'] for f in fuentes)}\t{time.time() - inicio:.1f} s")
        yield "sources", {"sources": fuentes}
        yield "done", {"sin_resultados": not resultados, "respaldada": respaldada}

    def salud(self) -> dict:
        conn = self.bd()
        try:
            n = conn.execute("SELECT COUNT(*) FROM documentos").fetchone()[0]
            ultima = conn.execute("SELECT MAX(fin) FROM escaneos").fetchone()[0]
        finally:
            conn.close()
        return {"status": "ok", "indice": {
            "documentos": n, "ultima_pasada_acl":
            time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ultima)) if ultima else None}}


# ------------------------------------------------------------------------- HTTP
def _sse(evento: str, datos: dict) -> str:
    return f"event: {evento}\ndata: {json.dumps(datos, ensure_ascii=False)}\n\n"


def crear_app(s: Servicio, hosts=("127.0.0.1", "localhost"), rutas_extra=()) -> Starlette:
    def error(rid: str, e: Rechazo) -> JSONResponse:
        return JSONResponse({"request_id": rid, "code": e.code, "message": e.mensaje}, e.http)

    async def cuerpo_de(request) -> bytes:
        datos = b""
        async for trozo in request.stream():
            datos += trozo
            if len(datos) > MAX_CUERPO:
                raise Rechazo(400, "peticion_invalida", "La petición es demasiado grande.")
        return datos

    async def chat(request):
        rid, cuenta = str(uuid.uuid4()), "-"
        try:
            cuenta = s.identificar(request.headers.get("authorization", ""))
            usuario = await run_in_threadpool(s.permisos, cuenta)
            s.contar(cuenta)
            p = s.peticion(await cuerpo_de(request))
            conv_id, c = s.conversacion(p["conversacion"], cuenta)
            eventos = s.eventos(rid, cuenta, usuario, p, conv_id, c)
            if p["stream"]:
                def flujo():
                    yield _sse("meta", {"request_id": rid, "conversation_id": conv_id})
                    try:
                        for nombre, datos in eventos:
                            yield _sse(nombre, datos)
                    except Rechazo as e:
                        yield _sse("error", {"code": e.code, "message": e.mensaje})
                return StreamingResponse(flujo(), media_type="text/event-stream",
                                         headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})
            todo = await run_in_threadpool(list, eventos)
            final = {n: d for n, d in todo if n != "token"}
            return JSONResponse({"request_id": rid, "conversation_id": conv_id,
                                 "answer": "".join(d["t"] for n, d in todo if n == "token"),
                                 **final["sources"], **final["done"]}, headers={"Cache-Control": "no-store"})
        except Rechazo as e:
            if e.http in (401, 403, 429):
                s.auditar(cuenta, "intranet_rechazo", f"{rid}\t{e.code}")
            return error(rid, e)
        except Exception as e:                       # nunca se muestran detalles internos
            s.auditar(cuenta, "intranet_error", f"{rid}\t{type(e).__name__}")
            return error(rid, Rechazo(503, "no_disponible", "No se ha podido completar la petición."))

    async def salud(request):
        rid = str(uuid.uuid4())
        try:
            return JSONResponse({"request_id": rid, **await run_in_threadpool(s.salud)})
        except Exception:
            return error(rid, Rechazo(503, "no_disponible", "El índice no está disponible."))

    return Starlette(routes=[Route("/v1/chat", chat, methods=["POST"]), Route("/v1/health", salud), *rutas_extra],
                     middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=list(hosts))])


def cargar_claves(rutas: dict[str, str]) -> dict[str, Ed25519PublicKey]:
    claves = {}
    for kid, ruta in rutas.items():
        clave = load_pem_public_key(Path(ruta).read_bytes())
        if not isinstance(clave, Ed25519PublicKey):
            raise SystemExit(f"La clave «{kid}» no es Ed25519.")
        claves[kid] = clave
    return claves


def main(argv=None) -> int:
    import uvicorn
    ap = argparse.ArgumentParser(prog="ragsrv.api_intranet")
    ap.add_argument("--puerto", type=int, default=8610)
    args = ap.parse_args(argv)
    cfg, clave = cargar_config(), os.environ.get("RAG_LDAP_CLAVE", "")
    if not (cfg.get("intranet_claves") and cfg.get("ldap_cuenta_rag") and clave):
        raise SystemExit("Faltan intranet_claves, ldap_cuenta_rag o RAG_LDAP_CLAVE: la API no arranca sin ellas.")
    s = Servicio(cfg, cargar_claves(cfg["intranet_claves"]), resolver_ad(cfg, clave))
    uvicorn.run(crear_app(s), host="127.0.0.1", port=args.puerto, access_log=False,
                log_level="warning", server_header=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
