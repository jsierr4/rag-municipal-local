"""Prueba de permisos: cuántos documentos del índice vería cada usuario, por carpeta.

Uso en la VM (como administrador; el envoltorio lo ejecuta como 'ragsvc'):
    sudo rag-permisos usuario1 [usuario2 ...]

- Pide una cuenta del dominio y su contraseña (no se guarda ni aparece en pantalla) para
  leer del Directorio Activo los grupos de cada usuario piloto. NO hace falta la contraseña
  de los usuarios piloto.
- Aplica EXACTAMENTE el mismo filtro que la aplicación (permisos NTFS de cada documento).
- Solo muestra RECUENTOS por número de carpeta: ni nombres de archivo, ni rutas, ni texto.
  Los números de carpeta son los mismos que usa 'indexador configurar --carpeta-numero'.
- Muestra también una REFERENCIA: lo que vería cualquier usuario del dominio solo por los
  grupos comunes (Todos, Usuarios autentificados, Usuarios del dominio).
- Cada consulta queda en la auditoría (consultas.log) con quién la hizo.

Para compartir el resultado sin datos personales: los usuarios salen como «Usuario 1, 2...»
y la correspondencia con su cuenta solo se imprime una vez, al principio.
"""
from __future__ import annotations

import argparse
import json
import getpass
import os
import sqlite3
import sys
from pathlib import Path

from . import autenticacion as aut
from . import permisos
from .usuarios import auditar

CARPETA_SQL = ("CASE WHEN instr(ruta, '/') > 0 THEN substr(ruta, 1, instr(ruta, '/') - 1) "
               "ELSE ruta END")


# --------------------------------------------------------------------- cálculo
def agregados(conn: sqlite3.Connection) -> list[tuple[str, str, int, int]]:
    """(acl_id, carpeta, documentos, fragmentos) de todo el índice, en una sola pasada."""
    return conn.execute(
        f"SELECT acl_id, {CARPETA_SQL} AS carpeta, COUNT(DISTINCT ruta), COUNT(*) "
        "FROM fragmentos GROUP BY acl_id, carpeta").fetchall()


def leer_acls(conn: sqlite3.Connection) -> dict[str, list | None]:
    return {a: permisos.dacl_desde_json(j) for a, j in conn.execute("SELECT acl_id, dacl_json FROM acls")}


def sumar(agreg, acls_permitidas: set[str] | None = None) -> dict[str, list[int]]:
    """Documentos y fragmentos por carpeta (de las acl permitidas, o de todo si es None)."""
    total: dict[str, list[int]] = {}
    for acl_id, carpeta, docs, frags in agreg:
        if acls_permitidas is None or acl_id in acls_permitidas:
            t = total.setdefault(carpeta, [0, 0])
            t[0] += docs
            t[1] += frags
    return total


def permitidas(acls: dict, sids: set[str]) -> set[str]:
    """Mismo criterio que Indice.acls_permitidas (la aplicación)."""
    return {a for a, dacl in acls.items() if permisos.puede_leer(dacl, sids)}


def numerar_carpetas(base: str | None, configuradas: list[str]) -> tuple[dict[str, int], str]:
    """Número de cada carpeta igual que en 'indexador configurar' (orden alfabético del recurso)."""
    try:
        todas = sorted(e.name for e in os.scandir(base) if e.is_dir(follow_symlinks=False))
        return {n: i for i, n in enumerate(todas, 1)}, "recurso"
    except (OSError, TypeError):
        return {n: i for i, n in enumerate(sorted(configuradas), 1)}, "configuradas"


def sid_dominio(sids: set[str]) -> str | None:
    """Prefijo del dominio (S-1-5-21-a-b-c) a partir de los SID de un usuario del dominio."""
    for s in sorted(sids):
        partes = s.split("-")
        if s.startswith("S-1-5-21-") and len(partes) == 8:
            return "-".join(partes[:7])
    return None


def _n(x: int) -> str:
    return f"{x:,}".replace(",", ".")


def tabla(titulo: str, visibles: dict, totales: dict, numeros: dict[str, int]) -> list[str]:
    lineas = [titulo, f"  {'carpeta':>7}  {'documentos que ve':>24}  {'fragmentos que ve':>26}"]
    suma_v, suma_t = [0, 0], [0, 0]
    for carpeta in sorted(totales, key=lambda c: (numeros.get(c, 10**6), c)):
        v, t = visibles.get(carpeta, [0, 0]), totales[carpeta]
        etiqueta = str(numeros[carpeta]) if carpeta in numeros else "otra"
        pct = f"{100 * v[0] / t[0]:.0f} %" if t[0] else "-"
        lineas.append(f"  {etiqueta:>7}  {_n(v[0]):>9} de {_n(t[0]):>9} ({pct:>5})"
                      f"  {_n(v[1]):>11} de {_n(t[1]):>11}")
        for i in (0, 1):
            suma_v[i] += v[i]
            suma_t[i] += t[i]
    pct = f"{100 * suma_v[0] / suma_t[0]:.0f} %" if suma_t[0] else "-"
    lineas.append(f"  {'TOTAL':>7}  {_n(suma_v[0]):>9} de {_n(suma_t[0]):>9} ({pct:>5})"
                  f"  {_n(suma_v[1]):>11} de {_n(suma_t[1]):>11}")
    return lineas


# ------------------------------------------------------------------------ orden
def main(argv=None, conexion=aut._conexion_ldaps, pedir=input, pedir_clave=getpass.getpass) -> int:
    dir_datos = Path(os.environ.get("RAG_DIR_DATOS", "/var/lib/rag"))
    p = argparse.ArgumentParser(prog="rag-permisos",
                                description="Cuántos documentos vería cada usuario, por carpeta (solo recuentos).")
    p.add_argument("usuarios", nargs="+", metavar="usuario")
    p.add_argument("--cuenta", help="cuenta del dominio con la que leer el directorio (si no, se pregunta)")
    args = p.parse_args(argv)

    try:
        cuentas = list(dict.fromkeys(aut.normalizar_cuenta(u) for u in args.usuarios))
        malas = [u for u in cuentas if not aut.PATRON_USUARIO.match(u)]
        if malas:
            print(f"ERROR: nombre(s) de usuario no válido(s): {', '.join(malas)}", file=sys.stderr)
            return 2
        cfg = json.loads((dir_datos / "config.json").read_text(encoding="utf-8"))
    except PermissionError:
        print("ERROR: sin permiso para leer la configuración. Usa 'sudo rag-permisos'.", file=sys.stderr)
        return 2

    operador = aut.normalizar_cuenta(args.cuenta or pedir("Cuenta del dominio para consultar el directorio: "))
    if not aut.PATRON_USUARIO.match(operador):
        print("ERROR: cuenta no válida.", file=sys.stderr)
        return 2
    clave = pedir_clave(f"Contraseña de {operador} (no se guarda): ")
    if not clave:
        print("ERROR: hace falta la contraseña.", file=sys.stderr)
        return 2

    # 1. Grupos de cada usuario piloto, leídos del directorio.
    grupos: dict[str, set[str]] = {}
    try:
        c = conexion(cfg, operador, clave)
        if not c.bind():
            print("ERROR: usuario o contraseña incorrectos.", file=sys.stderr)
            return 2
        for cuenta in cuentas:
            try:
                grupos[cuenta] = aut.leer_cuenta(c, cfg, cuenta).sids
            except aut.ErrorAutenticacion:
                grupos[cuenta] = set()
        c.unbind()
    except Exception:
        print("ERROR: no se puede contactar con el controlador de dominio (red o certificado).",
              file=sys.stderr)
        return 2
    finally:
        clave = None
    auditar(dir_datos / "consultas.log", "prueba_permisos", cuentas)

    # 2. Recuentos con el mismo filtro que la aplicación.
    conn = sqlite3.connect(f"file:{dir_datos / 'rag.sqlite'}?mode=ro", uri=True, timeout=60)
    print("Calculando (puede tardar un minuto)...", flush=True)
    agreg, acls = agregados(conn), leer_acls(conn)
    conn.close()
    totales = sumar(agreg)
    numeros, origen = numerar_carpetas(cfg.get("base"), cfg.get("carpetas", []))

    print()
    for i, cuenta in enumerate(cuentas, 1):
        print(f"Usuario {i} = {cuenta}")
    print("(Para compartir el resultado, copia solo lo que hay debajo de esta línea.)")
    print("-" * 78)
    if origen != "recurso":
        print("Aviso: el recurso no responde; las carpetas se numeran entre las configuradas.")
    print("Índice actual: documentos ya indexados (la indexación sigue en curso).")

    dominio = next(filter(None, (sid_dominio(s) for s in grupos.values())), None)
    comunes = {f"{dominio}-513"} if dominio else set()
    print()
    print("\n".join(tabla("Referencia: solo grupos comunes (Todos, Usuarios autentificados"
                          + (", Usuarios del dominio)" if dominio else ")"),
                          sumar(agreg, permitidas(acls, comunes)), totales, numeros)))
    for i, cuenta in enumerate(cuentas, 1):
        print()
        sids = grupos[cuenta]
        if not sids:
            print(f"Usuario {i}: NO se pudieron leer sus grupos (no existe, o la cuenta de consulta "
                  "no tiene permiso para leer 'tokenGroups'; prueba con una cuenta de TI).")
            continue
        print("\n".join(tabla(f"Usuario {i} ({len(sids)} SID entre usuario y grupos)",
                              sumar(agreg, permitidas(acls, sids)), totales, numeros)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
