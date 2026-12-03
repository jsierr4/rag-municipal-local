"""Carpetas en las que el asistente busca para un usuario (menú lateral de la aplicación).

Una carpeta sale solo si contiene AL MENOS UN documento que el usuario puede leer, con el mismo
criterio de permisos que la búsqueda. Así nunca se muestra el nombre de una carpeta ajena, y si
alguien tiene acceso en Windows a una que no sale, sabe que ahí el asistente no busca.

Se muestran dos niveles: carpeta raíz y subcarpeta.
"""
from __future__ import annotations

import re
import sqlite3
from collections import defaultdict

SUELTOS = ""               # documentos que están directamente en la carpeta raíz


def agregados(conn: sqlite3.Connection) -> list[tuple[str, str | None, str, str, int]]:
    """(acl del archivo, acl con la que se busca, raíz, subcarpeta, documentos).

    La acl con la que se busca es la de los fragmentos: None si aún no se puede buscar en el
    documento, y la ANTERIOR si sus permisos o su contenido han cambiado y el indexador todavía
    no lo ha actualizado (mientras tanto sigue siendo consultable para quien ya podía)."""
    cuentas: dict[tuple, int] = defaultdict(int)
    for ruta, acl_id, acl_busqueda in conn.execute(
            "SELECT ruta, acl_id, CASE "
            "  WHEN estado = 'indexado' THEN acl_id "
            "  WHEN estado IN ('permisos_cambiados', 'cambiado') THEN "
            "    (SELECT f.acl_id FROM fragmentos f WHERE f.ruta = archivos.ruta LIMIT 1) END "
            "FROM archivos "
            "WHERE escaneos_ausente = 0 AND estado != 'retirado' AND acl_id IS NOT NULL"):
        partes = ruta.replace("\\", "/").split("/")[:-1]
        raiz = partes[0] if partes else SUELTOS
        sub = partes[1] if len(partes) > 1 else SUELTOS
        cuentas[(acl_id, acl_busqueda, raiz, sub)] += 1
    return [(*clave, n) for clave, n in cuentas.items()]


def visibles(agreg, permitidas: set[str]) -> dict[str, dict[str, tuple[int, int]]]:
    """{raíz: {subcarpeta: (consultables, total)}} solo con documentos que el usuario puede leer
    HOY; de ellos, son consultables los que la búsqueda ya le permite."""
    arbol: dict[str, dict[str, tuple[int, int]]] = {}
    for acl_id, acl_busqueda, raiz, sub, n in agreg:
        if acl_id in permitidas:
            rama = arbol.setdefault(raiz, {})
            c, t = rama.get(sub, (0, 0))
            rama[sub] = (c + (n if acl_busqueda in permitidas else 0), t + n)
    return {r: dict(sorted(arbol[r].items(), key=lambda x: x[0].lower()))
            for r in sorted(arbol, key=str.lower)}


def suma(rama: dict[str, tuple[int, int]]) -> tuple[int, int]:
    return sum(c for c, _ in rama.values()), sum(t for _, t in rama.values())


def escapar_markdown(texto: str) -> str:
    """Un nombre de carpeta se muestra tal cual, aunque lleve _, *, [ ], : o $."""
    return re.sub(r"([\\`*_{}\[\]()<>#+\-.!|$:~])", r"\\\1", texto)
