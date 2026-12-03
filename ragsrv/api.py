"""API mínima del RAG para la intranet (versión de prueba: SOLO responde dentro de la VM).

    python -m ragsrv.api [--puerto 8600]

    POST   /api/v1/sesion            {"usuario", "clave"}  -> {"pase", "nombre", "caduca_en"}
    DELETE /api/v1/sesion            cierra la sesión
    GET    /api/v1/carpetas          en qué carpetas se busca para esa persona
    POST   /api/v1/consultar         {"pregunta"} -> respuesta y fuentes
    GET    /api/v1/documento/{id}    descarga un documento citado en ESA sesión
    GET    /api/v1/salud

- Cada llamada va a nombre de una PERSONA del Directorio Activo que esté en `usuarios_app`:
  mismo inicio de sesión, permisos, búsqueda, descarga y auditoría que la web. No hay claves
  generales. El pase viaja en la cabecera «Authorization: Bearer ...» y caduca a los 30 minutos
  sin uso; aquí solo se guarda su huella, en memoria.
- Los documentos se piden con un identificador que solo vale en la sesión que lo recibió: ni
  las rutas viajan en la URL ni se pueden probar documentos a ciegas.
- Solo escucha en 127.0.0.1. Publicarla en la red es decisión de TI: exige HTTPS y cortafuegos.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import secrets
import sqlite3
import sys
import threading
import time
from pathlib import PurePosixPath
from urllib.parse import quote

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from . import autenticacion as aut
from . import carpetas as carp
from . import conversacion as conv
from . import descargas as dl
from . import fichas
from . import listados
from . import pruebas_permisos as pp
from .indexador import DIR_DATOS, cargar_config
from .indice import Indice

REGISTRO = DIR_DATOS / "consultas.log"
INACTIVIDAD = 30 * 60
MAX_FALLOS, ESPERA_TRAS_FALLOS = 5, 5 * 60
MAX_SESIONES, MAX_CUERPO, MAX_PREGUNTA = 200, 16 * 1024, 1000
ESPERA_TURNO = 120                     # el modelo atiende las consultas de una en una

_cerrojo = threading.Lock()
_sesiones: dict[str, dict] = {}        # huella del pase -> sesión
_fallos: dict[str, list] = {}          # cuenta -> [fallos seguidos, bloqueada hasta]
_turno = threading.BoundedSemaphore(1)


class Json(JSONResponse):
    media_type = "application/json; charset=utf-8"      # para clientes que no suponen UTF-8


class ErrorApi(Exception):
    def __init__(self, codigo: int, mensaje: str):
        self.codigo, self.mensaje = codigo, mensaje


def auditar(cuenta: str, evento: str, detalle: str = "") -> None:
    try:
        with open(REGISTRO, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{cuenta}\t{evento}\t{detalle}\n")
    except OSError:
        pass


def _bd(cfg: dict) -> sqlite3.Connection:
    return sqlite3.connect(f"file:{cfg['db']}?mode=ro", uri=True, timeout=30)


# --------------------------------------------------------------------- sesión
def _huella(pase: str) -> str:
    return hashlib.sha256(pase.encode()).hexdigest()


def _purgar(ahora: float) -> None:
    for h in [h for h, s in _sesiones.items() if ahora - s["ultimo"] > INACTIVIDAD]:
        del _sesiones[h]
    for c in [c for c, (_, hasta) in _fallos.items() if hasta and hasta < ahora]:
        del _fallos[c]


def abrir_sesion(texto_usuario: str, clave: str, cfg: dict) -> dict:
    cuenta = aut.normalizar_cuenta(texto_usuario)
    if not aut.PATRON_USUARIO.match(cuenta):
        raise ErrorApi(401, "Usuario no válido.")
    ahora = time.time()
    with _cerrojo:
        _purgar(ahora)
        if _fallos.get(cuenta, [0, 0])[1] > ahora:
            raise ErrorApi(429, "Demasiados intentos fallidos. Espera unos minutos.")
        if len(_sesiones) >= MAX_SESIONES:
            raise ErrorApi(503, "Hay demasiadas sesiones abiertas.")
    try:
        u = aut.autenticar(cuenta, clave, cfg)
    except aut.ErrorAutenticacion as e:
        with _cerrojo:
            # Solo se llevan cuentas de personas autorizadas: no crece con nombres inventados.
            if aut.esta_autorizada(cuenta, cfg):
                f = _fallos.setdefault(cuenta, [0, 0])
                f[0] += 1
                if f[0] >= MAX_FALLOS:
                    f[0], f[1] = 0, ahora + ESPERA_TRAS_FALLOS
        auditar(cuenta, "api_acceso_fallido")
        raise ErrorApi(401, str(e)) from None
    pase = secrets.token_urlsafe(32)
    with _cerrojo:
        _fallos.pop(cuenta, None)
        _sesiones[_huella(pase)] = {"cuenta": u.cuenta, "sids": set(u.sids), "ultimo": time.time(),
                                    "documentos": {}}
    auditar(u.cuenta, "api_inicio_sesion", f"{len(u.sids)} grupos")
    return {"pase": pase, "nombre": u.nombre, "caduca_en": INACTIVIDAD}


def _pase(request) -> str:
    tipo, _, pase = request.headers.get("authorization", "").partition(" ")
    if tipo.lower() != "bearer" or not pase:
        raise ErrorApi(401, "Falta el pase de sesión.")
    return pase.strip()


def sesion_de(request, cfg: dict) -> dict:
    """Sesión válida, vigente y de alguien que SIGUE autorizado; si no, ErrorApi 401."""
    h, ahora = _huella(_pase(request)), time.time()
    with _cerrojo:
        _purgar(ahora)
        s = _sesiones.get(h)
        if s and not aut.esta_autorizada(s["cuenta"], cfg):
            del _sesiones[h]
            s = None
        if not s:
            raise ErrorApi(401, "La sesión no existe o ha caducado.")
        s["ultimo"] = ahora
        return s


# ------------------------------------------------------------------- consultas
def _identificar(s: dict, ruta: str, cfg: dict) -> dict:
    """Datos de un documento para el cliente, con un identificador propio de la sesión."""
    base, rel = cfg.get("unc_base", "").rstrip("\\"), ruta.replace("/", "\\")
    with _cerrojo:
        ident = next((i for i, r in s["documentos"].items() if r == ruta), None)
        if ident is None:
            ident = secrets.token_urlsafe(12)
            s["documentos"][ident] = ruta
    return {"documento": ident, "nombre": PurePosixPath(ruta).name,
            "ruta_windows": "\\".join(x for x in (base, rel) if x)}


def listar(s: dict, pregunta: str, cfg: dict) -> dict | None:
    """Saludos y listados («licitaciones de 2025»), o None si es una pregunta normal."""
    texto = listados.charla(pregunta)
    if texto is not None:
        return {"tipo": "respuesta", "respuesta": texto, "respaldada": True, "fuentes": [], "segundos": 0.0}
    with _cerrojo:
        previa, s["peticion"] = s.get("peticion"), None
    peticion = listados.interpretar(pregunta, previa)
    if not peticion:
        return None
    inicio, conn = time.time(), _bd(cfg)
    try:
        lista = listados.buscar(conn, peticion, pp.permitidas(pp.leer_acls(conn), set(s["sids"])),
                                municipio=cfg.get("municipio", ""))
        if not lista.total:
            return None
        if lista.expedientes:
            fichas.completar(conn, lista, peticion.entidad.nombre, DIR_DATOS / "fichas.sqlite")
            _poner_titulos(conn, lista.expedientes[:listados.POR_PAGINA], peticion.entidad.nombre)
    finally:
        conn.close()
    with _cerrojo:
        s["peticion"] = peticion
    fuentes = [{**_identificar(s, ruta, cfg), "pagina": None, "motivo": titulo}
               for titulo, rutas in lista.grupos for ruta in rutas]
    def datos(expedientes):
        return [{"titulo": e.titulo, "expediente": e.numero, "presupuesto": e.importe,
                 "adjudicatario": e.adjudicatario, "documentos": [_identificar(s, r, cfg) for r in e.rutas]}
                for e in expedientes]

    elementos = datos(lista.expedientes)
    segundos = round(time.time() - inicio, 1)
    que = "expedientes" if elementos else "documentos"
    auditar(s["cuenta"], "api_consulta", f"listado de {lista.total} {que}, {segundos} s")
    return {"tipo": "listado", "respuesta": listados.resumen(peticion, lista), "respaldada": True,
            "total": lista.total, "elementos": elementos, "posibles": datos(lista.posibles),
            "otros_anios": datos(lista.otros_anios), "fuentes": fuentes, "segundos": segundos}


def _poner_titulos(conn, expedientes: list, entidad: str) -> None:
    """Títulos legibles con el modelo, de uno en uno. Si está ocupado o falla, los provisionales."""
    guardadas = fichas.Fichas(DIR_DATOS / "fichas.sqlite")
    try:
        for e in expedientes:
            if not guardadas.poner_titulo(conn, e, entidad, calcular=False):
                if not _turno.acquire(timeout=ESPERA_TURNO):
                    return
                try:
                    guardadas.poner_titulo(conn, e, entidad)
                finally:
                    _turno.release()
    except (OSError, sqlite3.Error):
        return
    finally:
        guardadas.cerrar()


def consultar(s: dict, pregunta: str, cfg: dict) -> dict:
    if (lista := listar(s, pregunta, cfg)) is not None:
        return lista
    if not _turno.acquire(timeout=ESPERA_TURNO):
        raise ErrorApi(503, "El asistente está ocupado. Inténtalo de nuevo en unos minutos.")
    inicio = time.time()
    try:
        conn = _bd(cfg)
        try:
            resultados = Indice(conn, cfg["chroma"], crear_esquema=False).buscar(pregunta, set(s["sids"]), k=7)
        finally:
            conn.close()
        if resultados:
            msgs = conv.mensajes(conv.contexto_para_modelo(resultados), pregunta, [], "", False)
            texto = "".join(conv.responder_en_directo(msgs))
            fuentes, respaldadas = conv.fuentes_de_respuesta(texto, pregunta, resultados)
        else:
            texto = "No encuentro información sobre esto en los documentos a los que tienes acceso."
            fuentes, respaldadas = [], False
    finally:
        _turno.release()
    salida = [{**_identificar(s, r.ruta, cfg), "pagina": None if r.pagina is None else r.pagina + 1}
              for r in fuentes]
    segundos = round(time.time() - inicio, 1)
    auditar(s["cuenta"], "api_consulta", f"{len(resultados)} fragmentos, {segundos} s")
    return {"tipo": "respuesta", "respuesta": texto, "respaldada": respaldadas,
            "fuentes": salida, "segundos": segundos}


def carpetas_de(s: dict, cfg: dict) -> dict:
    conn = _bd(cfg)
    try:
        arbol = carp.visibles(carp.agregados(conn), pp.permitidas(pp.leer_acls(conn), set(s["sids"])))
    finally:
        conn.close()
    return {"carpetas": [{"nombre": raiz, "consultables": carp.suma(rama)[0], "total": carp.suma(rama)[1],
                          "subcarpetas": [{"nombre": sub or None, "consultables": c, "total": t}
                                          for sub, (c, t) in rama.items()]}
                         for raiz, rama in arbol.items()]}


def documento_de(s: dict, ident: str, cfg: dict) -> tuple[str, bytes]:
    ruta = s["documentos"].get(ident)
    if ruta is None:
        raise ErrorApi(404, "Documento no encontrado en esta sesión.")
    conn = _bd(cfg)
    try:
        datos = dl.leer(ruta, set(s["sids"]), cfg, conn)
    except dl.ErrorDescarga as e:
        auditar(s["cuenta"], "api_descarga_denegada", f"{ruta}\t{e}")
        raise ErrorApi(403, str(e)) from None
    finally:
        conn.close()
    auditar(s["cuenta"], "api_descarga", f"{ruta}\t{len(datos) / 1e6:.1f} MB")
    return ruta, datos


# ------------------------------------------------------------------------ HTTP
async def _json(request, *campos: str) -> list[str]:
    cuerpo = b""
    async for trozo in request.stream():
        cuerpo += trozo
        if len(cuerpo) > MAX_CUERPO:
            raise ErrorApi(413, "La petición es demasiado grande.")
    try:
        datos = json.loads(cuerpo)
    except ValueError:
        raise ErrorApi(400, "El cuerpo debe ser JSON.") from None
    if not isinstance(datos, dict) or not all(isinstance(datos.get(c), str) and datos[c].strip() for c in campos):
        raise ErrorApi(400, f"Faltan datos: {', '.join(campos)}.")
    return [datos[c] for c in campos]


def _ruta(funcion):
    async def envoltura(request):
        try:
            return await funcion(request, cargar_config())
        except ErrorApi as e:
            return Json({"error": e.mensaje}, e.codigo)
        except Exception as e:                       # nunca se muestran detalles internos
            auditar("-", "api_error", type(e).__name__)
            return Json({"error": "No se ha podido completar la petición."}, 500)
    return envoltura


@_ruta
async def r_salud(request, cfg):
    return Json({"estado": "ok"})


@_ruta
async def r_abrir(request, cfg):
    usuario, clave = await _json(request, "usuario", "clave")
    return Json(await run_in_threadpool(abrir_sesion, usuario, clave, cfg), 201)


@_ruta
async def r_cerrar(request, cfg):
    s = sesion_de(request, cfg)
    with _cerrojo:
        _sesiones.pop(_huella(_pase(request)), None)
    auditar(s["cuenta"], "api_fin_sesion")
    return Response(status_code=204)


@_ruta
async def r_carpetas(request, cfg):
    s = sesion_de(request, cfg)
    return Json(await run_in_threadpool(carpetas_de, s, cfg))


@_ruta
async def r_consultar(request, cfg):
    s = sesion_de(request, cfg)
    (pregunta,) = await _json(request, "pregunta")
    if len(pregunta.strip()) > MAX_PREGUNTA:
        raise ErrorApi(400, f"La pregunta no puede pasar de {MAX_PREGUNTA} caracteres.")
    return Json(await run_in_threadpool(consultar, s, pregunta.strip(), cfg))


@_ruta
async def r_documento(request, cfg):
    s = sesion_de(request, cfg)
    ruta, datos = await run_in_threadpool(documento_de, s, request.path_params["ident"], cfg)
    nombre = quote(PurePosixPath(ruta).name)
    return Response(datos, media_type=dl.tipo_mime(ruta), headers={
        "Content-Disposition": f"attachment; filename*=UTF-8''{nombre}",
        "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"})


def crear_app(hosts=("127.0.0.1", "localhost")) -> Starlette:
    p = "/api/v1"
    return Starlette(routes=[
        Route(f"{p}/salud", r_salud), Route(f"{p}/sesion", r_abrir, methods=["POST"]),
        Route(f"{p}/sesion", r_cerrar, methods=["DELETE"]), Route(f"{p}/carpetas", r_carpetas),
        Route(f"{p}/consultar", r_consultar, methods=["POST"]),
        Route(f"{p}/documento/{{ident}}", r_documento),
    ], middleware=[Middleware(TrustedHostMiddleware, allowed_hosts=list(hosts))])


def main(argv=None) -> int:
    import uvicorn
    p = argparse.ArgumentParser(prog="ragsrv.api")
    p.add_argument("--puerto", type=int, default=8600)
    args = p.parse_args(argv)
    uvicorn.run(crear_app(), host="127.0.0.1", port=args.puerto, access_log=False,
                log_level="warning", server_header=False)
    return 0


if __name__ == "__main__":
    sys.exit(main())
