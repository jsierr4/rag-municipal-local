"""Gestión de los usuarios autorizados a usar la aplicación (lista `usuarios_app` de config.json).

Uso en la VM (como administrador; el envoltorio lo ejecuta como 'ragsvc'):
    rag-usuarios listar
    rag-usuarios anadir nombre.apellido [otro.usuario ...]     (también vale «añadir»)
    rag-usuarios quitar nombre.apellido [...]

- Estar en la lista solo permite ENTRAR. Qué documentos ve cada persona lo deciden sus
  permisos de Windows (NTFS) en la carpeta de red, no esta lista.
- Acepta 'usuario', 'DOMINIO\\usuario' o 'usuario@dominio' y guarda 'usuario' en minúsculas.
- Antes de cada cambio guarda una copia de config.json en /var/lib/rag/copias/config/.
- Los cambios se aplican al momento, sin reiniciar: la aplicación relee la lista en cada
  interacción, y quien deja de estar autorizado pierde la sesión que tuviera abierta.
- Cada cambio queda en la auditoría (consultas.log) con quién lo hizo.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from .autenticacion import PATRON_USUARIO, normalizar_cuenta


class ErrorUsuarios(Exception):
    pass


def validar(texto: str) -> str:
    cuenta = normalizar_cuenta(texto)
    if not PATRON_USUARIO.match(cuenta):
        raise ErrorUsuarios(f"Nombre de usuario no válido: {texto!r} "
                            "(solo letras, números, punto, guion y guion bajo).")
    return cuenta


def anadir(actuales: list[str], nuevos: list[str]) -> tuple[list[str], list[str]]:
    """Devuelve (lista resultante ordenada, cuentas realmente añadidas)."""
    lista = {u.lower() for u in actuales}
    cuentas = [validar(n) for n in nuevos]          # si una no vale, no se cambia nada
    anadidas = sorted({c for c in cuentas if c not in lista})
    return sorted(lista | set(anadidas)), anadidas


def quitar(actuales: list[str], fuera: list[str]) -> tuple[list[str], list[str]]:
    lista = {u.lower() for u in actuales}
    cuentas = {validar(n) for n in fuera}
    quitadas = sorted(lista & cuentas)
    return sorted(lista - cuentas), quitadas


# ------------------------------------------------------------------ archivo
@contextmanager
def _bloqueo(ruta: Path):
    try:
        import fcntl
    except ImportError:                              # Windows (solo pruebas)
        yield
        return
    with open(ruta.with_suffix(".lock"), "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def leer(ruta: Path) -> dict:
    if not ruta.exists():
        raise ErrorUsuarios(f"No existe {ruta}.")
    return json.loads(ruta.read_text(encoding="utf-8"))


def escribir(ruta: Path, datos: dict, dir_copias: Path) -> Path:
    """Copia de seguridad + escritura atómica con permisos 600. Devuelve la ruta de la copia."""
    dir_copias.mkdir(parents=True, exist_ok=True)
    copia = dir_copias / f"config_{time.strftime('%Y%m%d_%H%M%S')}_{os.getpid()}.json"
    shutil.copy2(ruta, copia)
    os.chmod(copia, 0o600)
    tmp = ruta.with_suffix(".tmp")
    tmp.write_text(json.dumps(datos, ensure_ascii=False, indent=2), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ruta)
    return copia


def auditar(registro: Path, evento: str, cuentas: list[str]) -> None:
    # RAG_OPERADOR lo pone el envoltorio rag-usuarios con el administrador que hizo sudo.
    operador = (os.environ.get("RAG_OPERADOR") or os.environ.get("SUDO_USER")
                or os.environ.get("USER") or "-")
    try:
        with open(registro, "a", encoding="utf-8") as f:
            for c in cuentas:
                f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{operador}\t{evento}\t{c}\n")
    except OSError:
        pass


def main(argv=None) -> int:
    dir_datos = Path(os.environ.get("RAG_DIR_DATOS", "/var/lib/rag"))
    config, registro = dir_datos / "config.json", dir_datos / "consultas.log"
    dir_copias = dir_datos / "copias" / "config"

    p = argparse.ArgumentParser(prog="rag-usuarios",
                                description="Usuarios autorizados a entrar en la aplicación del RAG.")
    sub = p.add_subparsers(dest="orden", required=True)
    sub.add_parser("listar", help="muestra los usuarios autorizados")
    for nombre, alias in (("anadir", ["añadir"]), ("quitar", [])):
        s = sub.add_parser(nombre, aliases=alias, help=f"{nombre} uno o varios usuarios")
        s.add_argument("cuentas", nargs="+", metavar="usuario")
    args = p.parse_args(argv)
    orden = "anadir" if args.orden == "añadir" else args.orden

    try:
        with _bloqueo(config):
            datos = leer(config)
            actuales = list(datos.get("usuarios_app", []))
            if orden == "listar":
                for u in sorted(actuales):
                    print(u)
                print(f"({len(actuales)} usuario(s) autorizado(s))")
                return 0
            funcion = anadir if orden == "anadir" else quitar
            nueva, cambiadas = funcion(actuales, args.cuentas)
            if not cambiadas:
                print("No hay cambios (ya estaba así).")
                return 0
            datos["usuarios_app"] = nueva
            copia = escribir(config, datos, dir_copias)
            auditar(registro, f"usuario_{'anadido' if orden == 'anadir' else 'quitado'}", cambiadas)
    except ErrorUsuarios as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    except PermissionError:
        print("ERROR: sin permiso para leer/escribir la configuración. "
              "Usa 'rag-usuarios' (lo ejecuta como ragsvc).", file=sys.stderr)
        return 2

    verbo = "Añadido(s)" if orden == "anadir" else "Quitado(s)"
    print(f"{verbo}: {', '.join(cambiadas)}. Ahora hay {len(nueva)} usuario(s) autorizado(s).")
    print(f"Copia de la configuración anterior: {copia}")
    print("El cambio ya está activo (no hace falta reiniciar la aplicación).")
    return 0


if __name__ == "__main__":
    sys.exit(main())
