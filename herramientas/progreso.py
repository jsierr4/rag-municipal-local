"""Barra de progreso del indexador (solo lee recuentos; no molesta a la indexacion).

    python progreso.py            # una vez
    python progreso.py --seguir   # se actualiza cada 15 s (Ctrl+C para salir)

Texto sin tildes a proposito: se ve bien en cualquier consola de Windows por SSH.
"""
import sqlite3
import sys
import time
from pathlib import Path

DB = "/var/lib/rag/rag.sqlite"
REGISTRO = Path("/var/lib/rag/registro.log")
TOTAL_PRIMER_ESCANEO = 136_585          # documentos indexables contados el 27/11
ANCHO = 40


def barra(hecho, total):
    total = max(total, 1)
    p = min(hecho / total, 1)
    llenos = int(p * ANCHO)
    return f"[{'#' * llenos}{'-' * (ANCHO - llenos)}] {p * 100:5.1f}%  {hecho:,}/{total:,}".replace(",", ".")


def tiempo(segundos):
    if segundos is None:
        return "se calcula al empezar a indexar"
    h, m = divmod(int(segundos // 60), 60)
    d, h = divmod(h, 24)
    return (f"{d} d " if d else "") + f"{h} h {m:02d} min"


def leer():
    conn = sqlite3.connect(f"file:{DB}?mode=ro", uri=True, timeout=30)
    estados = dict(conn.execute("SELECT estado, COUNT(*) FROM archivos GROUP BY estado"))
    fragmentos = conn.execute("SELECT COUNT(*) FROM fragmentos").fetchone()[0]
    escaneos = conn.execute("SELECT vistos, resultado FROM escaneos WHERE resultado != 'en curso' "
                            "ORDER BY id DESC LIMIT 1").fetchone()
    # Ritmo sobre el tiempo REAL transcurrido dentro de los últimos 15 min
    # (si acaba de empezar, no se reparte entre 15 min).
    ahora = time.time()
    n, primero = conn.execute(
        "SELECT COUNT(*), MIN(actualizado) FROM archivos "
        "WHERE estado IN ('indexado','pendiente_ocr','error') AND actualizado > ?", (ahora - 900,)).fetchone()
    minutos = max((ahora - primero) / 60, 1) if primero else 1
    ritmo_idx = n / minutos
    conn.close()
    return estados, fragmentos, escaneos, ritmo_idx


def fase():
    try:
        ultima = REGISTRO.read_text(encoding="utf-8").strip().splitlines()[-1]
    except (OSError, IndexError):
        return "desconocida", ""
    if "escaneo de" in ultima:
        return "1/3 Escaneando carpetas (huellas y permisos)", ultima[:19]
    if "OCR:" in ultima or "indexación:" in ultima or "indexacion:" in ultima:
        return "3/3 OCR de escaneados (texto terminado)", ultima[:19]
    return "2/3 Indexando texto", ultima[:19]


_anterior = {}


def mostrar():
    e, fragmentos, escaneo, ritmo = leer()
    ahora = time.time()
    frag_min = None
    if _anterior and ahora - _anterior["t"] > 5:
        frag_min = (fragmentos - _anterior["f"]) / ((ahora - _anterior["t"]) / 60)
    if not _anterior or ahora - _anterior["t"] > 120:      # ventana de ~2 min para medirlo
        _anterior.update(t=ahora, f=fragmentos)
    nombre_fase, hora = fase()
    inventariados = sum(e.values())
    if escaneo and escaneo[0] and escaneo[0] >= 0.9 * inventariados:
        total = max(escaneo[0], inventariados)            # escaneo completo terminado: total real
    else:
        total = max(TOTAL_PRIMER_ESCANEO, inventariados)  # primer escaneo en curso: total previsto
    indexados = e.get("indexado", 0)
    a_ocr = e.get("pendiente_ocr", 0)
    errores = e.get("error", 0)
    pendientes = e.get("nuevo", 0) + e.get("cambiado", 0)
    texto_hecho = indexados + a_ocr + errores
    eta = pendientes / ritmo * 60 if ritmo > 0 and nombre_fase.startswith("2/3") else None

    print(f"RAG Ayuntamiento - progreso   ({time.strftime('%d/%m %H:%M')})")
    print(f"Fase actual: {nombre_fase}   (ultimo registro {hora} UTC)\n")
    print(f"Inventario    {barra(inventariados, total)}")
    print(f"Texto         {barra(texto_hecho, max(texto_hecho + pendientes, total))}")
    print(f"OCR           pendientes de OCR: {a_ocr:,}".replace(",", "."))
    print()
    print(f"Indexados: {indexados:,}   Fragmentos: {fragmentos:,}   Errores: {errores:,}".replace(",", "."))
    print(f"Ritmo: {ritmo:.0f} documentos/min" +
          (f"   {frag_min:.0f} fragmentos/min" if frag_min is not None else "   (fragmentos/min: espera ~15 s)"))
    print(f"Tiempo restante (texto): {tiempo(eta)}")
    if eta is not None:
        print("  (orientativo: empieza por los documentos pequenos, asi que esta cifra ira subiendo)")


if __name__ == "__main__":
    if "--seguir" in sys.argv:
        try:
            while True:
                print("\033[2J\033[H", end="")
                mostrar()
                print("\n(se actualiza cada 15 s; Ctrl+C para salir)")
                time.sleep(15)
        except KeyboardInterrupt:
            print()
    else:
        mostrar()
