"""Orquestador: escanear -> extraer -> indexar (y cola de OCR aparte).

Uso (como usuario de servicio, desde /opt/rag/app):
    python -m ragsrv.indexador configurar --carpeta-numero N   # elige carpeta de la raíz (no la imprime)
    python -m ragsrv.indexador escanear [--max-minutos M]      # inventario + indexación
    python -m ragsrv.indexador ocr [--max-minutos M]           # cola de escaneados
    python -m ragsrv.indexador estado                          # recuentos (sin nombres)

Garantías:
  - Solo LEE la carpeta de red; nunca borra ni modifica archivos de origen.
  - Se niega a procesar documentos si la VM tiene salida a Internet (exigir_sin_internet).
  - Un solo proceso a la vez (bloqueo), y se puede parar en cualquier momento: el
    progreso queda guardado y el siguiente ciclo continúa donde se quedó.
  - El registro solo contiene recuentos y tiempos, nunca nombres ni contenido.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sys
import time
from pathlib import Path

from . import extraccion, inventario, ocr
from .indice import Indice

DIR_DATOS = Path(os.environ.get("RAG_DIR_DATOS", "/var/lib/rag"))
CONFIG = DIR_DATOS / "config.json"
POR_DEFECTO = {
    "base": "/mnt/ayto",
    "carpetas": [],
    "db": str(DIR_DATOS / "rag.sqlite"),
    "chroma": str(DIR_DATOS / "chroma"),
    "ocr_cache": str(DIR_DATOS / "ocr"),
    "hilos_ocr": 2,
    "exigir_sin_internet": True,
}

_parar = False


def _senal(*_):
    global _parar
    _parar = True                    # terminar el documento en curso y salir limpio


def registrar(mensaje: str) -> None:
    linea = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {mensaje}"
    print(linea, flush=True)
    try:
        with open(DIR_DATOS / "registro.log", "a", encoding="utf-8") as f:
            f.write(linea + "\n")
    except OSError:
        pass


def cargar_config() -> dict:
    datos = dict(POR_DEFECTO)
    if CONFIG.exists():
        datos.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    return datos


def guardar_config(datos: dict) -> None:
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, CONFIG)


def hay_internet(timeout: float = 3.0) -> bool:
    for destino in (("1.1.1.1", 443), ("8.8.8.8", 443), ("ollama.com", 443)):
        try:
            with socket.create_connection(destino, timeout=timeout):
                return True
        except OSError:
            continue
    return False


def comprobar_sin_internet(cfg: dict) -> None:
    if cfg.get("exigir_sin_internet", True) and hay_internet():
        raise SystemExit("La VM tiene salida a Internet: no se procesan documentos reales. "
                         "Ciérrala con: sudo bash salida_internet.sh cerrar")


class Bloqueo:
    def __init__(self, ruta: Path):
        self.ruta = ruta

    def __enter__(self):
        import fcntl                       # solo existe en Linux (la VM)
        self._fcntl = fcntl
        self.f = open(self.ruta, "w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # Lo normal cuando el temporizador coincide con un ciclo en curso: salir sin error.
            print("Ya hay otro proceso del indexador (escaneo u OCR) en marcha; no se hace nada.")
            raise SystemExit(0)
        return self

    def __exit__(self, *_):
        self._fcntl.flock(self.f, self._fcntl.LOCK_UN)
        self.f.close()


# ------------------------------------------------------------------ procesamiento
def procesar_pendientes(conn, indice: Indice, base: str, limite_tiempo: float | None = None) -> dict:
    """Indexa lo nuevo/cambiado, actualiza permisos y retira del índice lo desaparecido."""
    indexar, actualizar, retirar = inventario.pendientes(conn)
    c = {"indexados": 0, "a_ocr": 0, "errores": 0, "permisos": 0, "retirados": 0, "fragmentos": 0}

    for ruta, acl_id in actualizar:
        indice.actualizar_permisos(ruta, acl_id)
        inventario.marcar(conn, ruta, "indexado")
        c["permisos"] += 1
    for ruta in retirar:
        indice.retirar_documento(ruta)                 # solo del índice
        inventario.marcar(conn, ruta, "retirado")
        c["retirados"] += 1
    conn.commit()

    inicio = time.time()
    for n, (ruta, formato, huella, acl_id) in enumerate(indexar, 1):
        if _parar or (limite_tiempo and time.time() > limite_tiempo):
            registrar(f"parada ordenada: quedan {len(indexar) - n + 1} documentos para el siguiente ciclo")
            break
        try:
            resultado = extraccion.extraer(os.path.join(base, ruta), formato)
        except extraccion.ErrorExtraccion as e:
            inventario.marcar(conn, ruta, "error", str(e)[:200])
            c["errores"] += 1
            conn.commit()
            continue
        except Exception as e:             # archivo raro: se anota y se sigue con el resto
            inventario.marcar(conn, ruta, "error", f"inesperado: {type(e).__name__}")
            c["errores"] += 1
            conn.commit()
            continue
        if resultado.necesita_ocr:
            inventario.marcar(conn, ruta, "pendiente_ocr")
            c["a_ocr"] += 1
        else:
            try:
                fragmentos = extraccion.fragmentar(resultado)
                c["fragmentos"] += indice.indexar_documento(ruta, huella, acl_id, fragmentos)
            except OSError:
                raise                      # Ollama/disco no responden: parar; el siguiente ciclo sigue
            except Exception as e:         # problema de ESTE documento: anotar y seguir
                inventario.marcar(conn, ruta, "error", f"indexar: {type(e).__name__}")
                c["errores"] += 1
                conn.commit()
                continue
            inventario.marcar(conn, ruta, "indexado")
            c["indexados"] += 1
        conn.commit()
        if n % 50 == 0:
            ritmo = n / max(time.time() - inicio, 1)
            registrar(f"  {n}/{len(indexar)} documentos ({ritmo * 60:.0f}/min), {c['fragmentos']} fragmentos")
    return c


# Fichas por nombre (3/12/2026): un escaneado que espera OCR entra en el índice solo con su
# nombre y su carpeta, con sus permisos, para poder pedirlo y descargarlo ya («pásame los planos
# de…»). No se lee el contenido. La ficha lleva otra huella ("ficha:" + huella), así que cuando
# el OCR indexa el texto real la sustituye sola (indexar_documento quita las otras huellas).
FICHA = "ficha:"


def texto_ficha(ruta: str, sin_texto: bool = False) -> str:
    carpeta, nombre = os.path.split(ruta.replace("\\", "/"))
    carpeta = " / ".join(p for p in carpeta.split("/") if p) or "(raíz)"
    estado = ("sin texto legible (puede ser un plano o una imagen)" if sin_texto
              else "todavía sin el texto leído; de momento solo se conocen su nombre y su carpeta")
    return f"Documento escaneado, {estado}. Archivo: {os.path.splitext(nombre)[0]}. Carpeta: {carpeta}."


def _fragmento_ficha(ruta: str, sin_texto: bool = False) -> dict:
    return {"texto": texto_ficha(ruta, sin_texto), "ordinal": 0, "pagina": None, "seccion": ""}


def crear_fichas(conn, indice: Indice, limite_tiempo: float | None = None) -> dict:
    """Crea o pone al día la ficha de cada escaneado pendiente de OCR: si no la tiene, si el
    archivo cambió (otra huella) o si le cambiaron los permisos. Lo ya hecho no se repite."""
    filas = conn.execute(
        "SELECT a.ruta, a.huella, a.acl_id, "
        "(SELECT f.huella FROM fragmentos f WHERE f.ruta = a.ruta LIMIT 1), "
        "(SELECT f.acl_id FROM fragmentos f WHERE f.ruta = a.ruta LIMIT 1) "
        "FROM archivos a WHERE a.escaneos_ausente = 0 AND a.estado = 'pendiente_ocr' "
        "ORDER BY a.tamano").fetchall()
    c = {"fichas": 0, "permisos": 0}
    for n, (ruta, huella, acl_id, huella_indice, acl_indice) in enumerate(filas, 1):
        if _parar or (limite_tiempo and time.time() > limite_tiempo):
            registrar(f"fichas: parada ordenada, quedan {len(filas) - n + 1} por revisar")
            break
        if huella_indice != FICHA + huella:
            indice.indexar_documento(ruta, FICHA + huella, acl_id, [_fragmento_ficha(ruta)])
            c["fichas"] += 1
        elif acl_indice != acl_id:
            indice.actualizar_permisos(ruta, acl_id)
            c["permisos"] += 1
        if n % 1000 == 0:
            registrar(f"  fichas: {n}/{len(filas)} revisadas, {c['fichas']} creadas")
    return c


def procesar_ocr(conn, indice: Indice, base: str, dir_cache: str, hilos: int,
                 limite_tiempo: float | None = None) -> dict:
    c = {"indexados": 0, "errores": 0, "fragmentos": 0}
    while not _parar and not (limite_tiempo and time.time() > limite_tiempo):
        lote = inventario.pendientes_ocr(conn, limite=20)
        if not lote:
            break
        for ruta, huella, acl_id in lote:
            if _parar or (limite_tiempo and time.time() > limite_tiempo):
                break
            try:
                resultado, _ = ocr.ocr_pdf(os.path.join(base, ruta), huella, dir_cache, hilos)
            except Exception as e:         # incluye ErrorExtraccion y fallos inesperados
                inventario.marcar(conn, ruta, "error", f"OCR: {type(e).__name__}: {str(e)[:150]}")
                c["errores"] += 1
                conn.commit()
                continue
            fragmentos = extraccion.fragmentar(resultado)
            if not fragmentos:             # plano o imagen sin texto: que se pueda seguir pidiendo
                fragmentos = [_fragmento_ficha(ruta, sin_texto=True)]
            c["fragmentos"] += indice.indexar_documento(ruta, huella, acl_id, fragmentos)
            inventario.marcar(conn, ruta, "indexado")
            c["indexados"] += 1
            conn.commit()
    return c


# ---------------------------------------------------------------------- órdenes
def orden_configurar(args, cfg):
    carpetas = sorted(e.name for e in os.scandir(cfg["base"]) if e.is_dir(follow_symlinks=False))
    if not 1 <= args.carpeta_numero <= len(carpetas):
        raise SystemExit(f"Número fuera de rango (hay {len(carpetas)} carpetas).")
    elegida = carpetas[args.carpeta_numero - 1]
    if elegida not in cfg["carpetas"]:
        cfg["carpetas"].append(elegida)
    guardar_config(cfg)
    print(f"Configurada la carpeta {args.carpeta_numero} (en total {len(cfg['carpetas'])} carpeta(s) a indexar).")


def orden_escanear(args, cfg):
    if not cfg["carpetas"]:
        raise SystemExit("No hay carpetas configuradas: usa 'configurar --carpeta-numero N'.")
    comprobar_sin_internet(cfg)
    limite = time.time() + args.max_minutos * 60 if args.max_minutos else None
    conn = inventario.conectar(cfg["db"])
    registrar(f"escaneo de {len(cfg['carpetas'])} carpeta(s)")
    r = inventario.escanear(conn, cfg["base"], cfg["carpetas"])
    registrar(f"inventario: vistos {r.vistos}, nuevos {r.nuevos}, cambiados {r.cambiados}, "
              f"permisos {r.permisos}, ausentes {r.ausentes}, a retirar {r.a_retirar}, "
              f"errores {r.errores}, ignorados {r.ignorados}")
    for aviso in r.avisos:
        registrar(f"AVISO: {aviso}")
    indice = Indice(conn, cfg["chroma"])
    c = procesar_pendientes(conn, indice, cfg["base"], limite)
    registrar(f"indexación: {c}")
    if not _parar:
        registrar(f"fichas por nombre: {crear_fichas(conn, indice, limite)}")


def orden_ocr(args, cfg):
    comprobar_sin_internet(cfg)
    limite = time.time() + args.max_minutos * 60 if args.max_minutos else None
    conn = inventario.conectar(cfg["db"])
    indice = Indice(conn, cfg["chroma"])
    registrar(f"fichas por nombre: {crear_fichas(conn, indice, limite)}")
    c = procesar_ocr(conn, indice, cfg["base"], cfg["ocr_cache"], cfg["hilos_ocr"], limite)
    registrar(f"OCR: {c}")


def orden_estado(args, cfg):
    print(f"carpetas configuradas: {len(cfg['carpetas'])}")
    if not Path(cfg["db"]).exists():
        print("todavía no hay inventario")
        return
    conn = inventario.conectar(cfg["db"])
    print("archivos:", inventario.recuento_por_estado(conn))
    print("índice:", Indice(conn, cfg["chroma"]).recuento())
    print("Internet:", "SÍ llega (no se indexará)" if hay_internet() else "cerrada")


def main(argv=None):
    p = argparse.ArgumentParser(prog="ragsrv.indexador")
    sub = p.add_subparsers(dest="orden", required=True)
    s = sub.add_parser("configurar")
    s.add_argument("--carpeta-numero", type=int, required=True)
    for nombre in ("escanear", "ocr"):
        s = sub.add_parser(nombre)
        s.add_argument("--max-minutos", type=int, default=0)
    sub.add_parser("estado")
    args = p.parse_args(argv)

    os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")
    signal.signal(signal.SIGTERM, _senal)
    signal.signal(signal.SIGINT, _senal)
    DIR_DATOS.mkdir(parents=True, exist_ok=True)
    cfg = cargar_config()
    if args.orden == "estado":
        return orden_estado(args, cfg)
    if args.orden == "configurar":
        return orden_configurar(args, cfg)
    # Un único bloqueo para escaneo y OCR: Chroma no admite dos procesos escribiendo a la vez.
    with Bloqueo(DIR_DATOS / "indexador.lock"):
        {"escanear": orden_escanear, "ocr": orden_ocr}[args.orden](args, cfg)


if __name__ == "__main__":
    sys.exit(main())
