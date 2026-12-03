"""Aplicación de consulta del RAG municipal (Streamlit).

    streamlit run /opt/rag/app/ragsrv/app.py

- Inicio de sesión con la cuenta del Ayuntamiento (LDAPS). Solo usuarios autorizados.
- Cada pregunta busca SOLO en fragmentos de documentos que ese usuario puede leer en
  Windows; el modelo (local) redacta la respuesta y se muestran las fuentes.
- Cada documento citado o consultado se puede descargar, y de los PDF citados se puede ver la
  página en pantalla; en ambos casos se comprueban los permisos NTFS actuales del archivo
  (descargas.py).
- Registro de auditoría: quién consulta y cuándo, NUNCA el texto de la pregunta; de las
  descargas sí se anota qué documento se bajó (para que TI pueda rendir cuentas).
- La base de datos se abre en solo lectura; el índice vectorial va por el servidor Chroma.
"""
from __future__ import annotations

import os
import sqlite3
import sys
import time
from pathlib import Path, PurePosixPath

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("ANONYMIZED_TELEMETRY", "False")

import streamlit as st  # noqa: E402

from ragsrv import autenticacion as aut  # noqa: E402
from ragsrv import carpetas  # noqa: E402
from ragsrv import conversacion as conv  # noqa: E402
from ragsrv import descargas as dl  # noqa: E402
from ragsrv import fichas  # noqa: E402
from ragsrv import listados  # noqa: E402
from ragsrv import pruebas_permisos as pp  # noqa: E402
from ragsrv.indexador import DIR_DATOS, cargar_config  # noqa: E402
from ragsrv.indice import Indice  # noqa: E402

INACTIVIDAD = 30 * 60
MAX_FALLOS = 5
ESPERA_TRAS_FALLOS = 5 * 60
REGISTRO = DIR_DATOS / "consultas.log"

st.set_page_config(page_title="Asistente documental", page_icon="🏛️", layout="centered")
CFG = cargar_config()
ss = st.session_state


def auditar(cuenta: str, evento: str, detalle: str = "") -> None:
    try:
        with open(REGISTRO, "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')}\t{cuenta}\t{evento}\t{detalle}\n")
    except OSError:
        pass


def abrir_indice() -> Indice:
    conn = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
    return Indice(conn, CFG["chroma"], crear_esquema=False)


@st.cache_data(ttl=300, show_spinner=False)
def _agregado_carpetas(db: str) -> list:
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=30)
    try:
        return carpetas.agregados(conn)
    finally:
        conn.close()


def mostrar_carpetas(sids: set[str]) -> None:
    """Menú lateral: en qué carpetas busca el asistente PARA ESTE USUARIO. El recuento general
    se guarda 5 minutos; el filtro de permisos se aplica en cada visita y nunca se comparte."""
    try:
        conn = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
        try:
            permitidas = pp.permitidas(pp.leer_acls(conn), sids)
        finally:
            conn.close()
        arbol = carpetas.visibles(_agregado_carpetas(CFG["db"]), permitidas)
    except sqlite3.Error:
        st.caption("Ahora mismo no se puede mostrar la lista de carpetas.")
        return
    n = lambda x: f"{x:,}".replace(",", ".")  # noqa: E731
    consultables = sum(carpetas.suma(r)[0] for r in arbol.values())
    total = sum(carpetas.suma(r)[1] for r in arbol.values())
    st.caption(f"Documentos a los que tienes acceso: {n(consultables)} de {n(total)} ya consultables.")
    st.markdown("**Carpetas en las que busco**")
    if not arbol:
        st.caption("No hay ninguna carpeta con documentos a los que tengas acceso.")
    for raiz, rama in arbol.items():
        c, t = carpetas.suma(rama)
        nombre = carpetas.escapar_markdown(raiz) or "(documentos sueltos)"
        with st.expander(f"{nombre} ({n(c)} de {n(t)})"):
            for sub, (cs, ts) in rama.items():
                st.caption(f"📁 {carpetas.escapar_markdown(sub) or '(documentos sueltos)'}: {n(cs)} de {n(ts)}")
    st.caption("Si tienes acceso en Windows a una carpeta que no aparece, aquí no busco en ella. "
               "Solo cuentan los PDF y los Word (.docx y .doc).")


def ruta_windows(ruta: str) -> str:
    base = CFG.get("unc_base", "").rstrip("\\")
    rel = ruta.replace("/", "\\")
    return f"{base}\\{rel}" if base else rel


def cerrar_sesion(motivo: str = "") -> None:
    cuenta = ss.get("usuario", {}).get("cuenta", "-")
    for clave in ("usuario", "historial", "tema", "peticion"):
        ss.pop(clave, None)
    if motivo:
        auditar(cuenta, "fin_sesion", motivo)


# ------------------------------------------------------------------ sesión
if "usuario" in ss and time.time() - ss["usuario"]["ultimo"] > INACTIVIDAD:
    cerrar_sesion("inactividad")
    st.info("Tu sesión se ha cerrado por inactividad. Vuelve a entrar.")

# Quitar a alguien de la lista (rag-usuarios quitar) corta también su sesión abierta.
if "usuario" in ss and not aut.esta_autorizada(ss["usuario"]["cuenta"], CFG):
    cerrar_sesion("desautorizado")
    st.warning("Tu usuario ya no está autorizado a usar esta aplicación.")

if "usuario" not in ss:
    st.title("🏛️ Asistente documental")
    st.caption("Consulta la documentación interna del Ayuntamiento. "
               "Accede con tu usuario y contraseña de Windows.")
    bloqueado = ss.get("bloqueo_hasta", 0) > time.time()
    with st.form("acceso", clear_on_submit=True):
        usuario = st.text_input("Usuario", placeholder="nombre.apellido")
        clave = st.text_input("Contraseña", type="password")
        entrar = st.form_submit_button("Entrar", disabled=bloqueado, use_container_width=True)
    if bloqueado:
        st.warning("Demasiados intentos fallidos. Espera unos minutos.")
    if entrar and not bloqueado:
        try:
            u = aut.autenticar(usuario, clave, CFG)
            ss["usuario"] = {"cuenta": u.cuenta, "nombre": u.nombre, "sids": sorted(u.sids),
                             "ultimo": time.time()}
            ss["historial"], ss["tema"], ss["fallos"] = [], "", 0
            auditar(u.cuenta, "inicio_sesion", f"{len(u.sids)} grupos")
            st.rerun()
        except aut.ErrorAutenticacion as e:
            ss["fallos"] = ss.get("fallos", 0) + 1
            if ss["fallos"] >= MAX_FALLOS:
                ss["bloqueo_hasta"], ss["fallos"] = time.time() + ESPERA_TRAS_FALLOS, 0
            auditar(aut.normalizar_cuenta(usuario) or "-", "acceso_fallido")
            st.error(str(e))
        finally:
            clave = None
    st.stop()

# --------------------------------------------------------------- aplicación
usuario = ss["usuario"]
usuario["ultimo"] = time.time()

with st.sidebar:
    st.markdown(f"**{usuario['nombre']}**")
    if st.button("Nueva conversación", use_container_width=True):
        ss["historial"], ss["tema"], ss["peticion"] = [], "", None
        st.rerun()
    if st.button("Cerrar sesión", use_container_width=True):
        cerrar_sesion("usuario")
        st.rerun()
    st.divider()
    mostrar_carpetas(set(usuario["sids"]))
    st.caption("La indexación sigue en curso: algunos documentos aún no están disponibles.")
    st.divider()
    st.caption("Solo se consultan documentos a los que tienes acceso en Windows. "
               "Las respuestas se generan en un servidor del Ayuntamiento; nada sale a Internet. "
               "Comprueba los datos importantes en el documento original.")

st.title("🏛️ Asistente documental")


def boton_descarga(ruta: str, clave: str) -> None:
    """Botón para bajar el original. Los permisos ACTUALES del archivo se comprueban al pulsarlo
    (descargas.leer); aquí solo se mira el tamaño guardado en el índice, sin tocar la red."""
    if not ruta or not CFG.get("descargas", True):
        return
    conn = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
    try:
        fila = conn.execute("SELECT tamano FROM archivos WHERE ruta=?", (ruta,)).fetchone()
    finally:
        conn.close()
    maximo = int(CFG.get("descarga_max_mb", dl.TAMANO_MAXIMO_MB)) * 1024 * 1024
    if fila and fila[0] and fila[0] > maximo:
        st.caption("Demasiado grande para descargarlo aquí: ábrelo desde la carpeta de red.")
        return
    sids, cuenta = set(usuario["sids"]), usuario["cuenta"]

    def contenido() -> bytes:                       # se ejecuta al pulsar, en otro hilo
        c = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
        try:
            datos = dl.leer(ruta, sids, CFG, c)
        except dl.ErrorDescarga as e:
            auditar(cuenta, "descarga_denegada", f"{ruta}\t{e}")
            raise
        finally:
            c.close()
        auditar(cuenta, "descarga", f"{ruta}\t{len(datos) / 1e6:.1f} MB")
        return datos

    st.download_button("Descargar", data=contenido, file_name=PurePosixPath(ruta).name,
                       mime=dl.tipo_mime(ruta), key=clave, on_click="ignore",
                       icon=":material/download:", type="tertiary")


@st.cache_data(max_entries=64, ttl=3600, show_spinner=False)
def _png_pagina(real: str, pagina: int, mtime: float) -> bytes:
    """Caché de imágenes de páginas. Solo se llega aquí DESPUÉS de comprobar los permisos del
    usuario; la clave incluye la fecha del archivo, así que si cambia se vuelve a generar."""
    return dl.renderizar_pagina(Path(real), pagina)


def mostrar_pagina(ruta: str, pagina: int) -> None:
    conn = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
    try:
        real = dl.comprobar(ruta, set(usuario["sids"]), CFG, conn)     # permisos ACTUALES
        with st.spinner("Preparando la página…"):
            png = _png_pagina(str(real), int(pagina), real.stat().st_mtime)
    except dl.ErrorDescarga as e:
        st.warning(str(e))
        return
    finally:
        conn.close()
    vistas = ss.setdefault("paginas_vistas", set())
    if (ruta, pagina) not in vistas:                # una línea de auditoría por página y sesión
        vistas.add((ruta, pagina))
        auditar(usuario["cuenta"], "ver_pagina", f"{ruta}\t{int(pagina) + 1}")
    st.image(png, caption=f"Página {int(pagina) + 1}", width="stretch")


def mostrar_fuentes(fuentes: list[dict], respaldadas: bool, fragmentos: list[dict],
                    otros: list[dict] | None = None, turno: int = 0) -> None:
    if fuentes:
        titulo = "Fuentes" if respaldadas else "Documentos consultados (el dato no aparece literalmente)"
        st.caption(titulo + ":")
        for i, f in enumerate(fuentes):
            ruta, pagina = f.get("ruta", ""), f.get("pagina")
            texto, ver, boton = st.columns([4, 1.3, 1.3], vertical_alignment="center")
            texto.caption(f"📄 **{f['etiqueta']}** — `{f['ruta_windows']}`")
            with ver:
                abierta = (ruta and dl.se_puede_ver(ruta, pagina)
                           and st.toggle("Ver página", key=f"ver_{turno}_f{i}"))
            with boton:
                boton_descarga(ruta, f"dl_{turno}_f{i}")
            if abierta:
                mostrar_pagina(ruta, pagina)
    if otros:
        with st.expander("Descargar otros documentos consultados"):
            for i, f in enumerate(otros):
                texto, boton = st.columns([5, 1], vertical_alignment="center")
                texto.caption(f"📄 **{f['etiqueta']}** — `{f['ruta_windows']}`")
                with boton:
                    boton_descarga(f.get("ruta", ""), f"dl_{turno}_o{i}")
    if fragmentos:
        with st.expander("Ver los fragmentos consultados"):
            for fr in fragmentos:
                st.markdown(f"**{fr['etiqueta']}**")
                st.text(fr["texto"][:600])


def filas_documentos(rutas: list[str], clave: str) -> None:
    for i, ruta in enumerate(rutas):
        texto, boton = st.columns([5, 1], vertical_alignment="center")
        texto.caption(f"📄 **{carpetas.escapar_markdown(PurePosixPath(ruta).name)}** — `{ruta_windows(ruta)}`")
        with boton:
            boton_descarga(ruta, f"{clave}_{i}")


def mostrar_expedientes(lista: list, entidad: str, turno: int) -> None:
    """Una fila por expediente. El título lo saca el modelo local la primera vez (unos 10 s cada
    uno) y queda guardado; las filas van apareciendo según se leen."""
    clave = f"exp_{turno}"
    mostrar, con_modelo = ss.get(clave, listados.POR_PAGINA), True
    conn = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
    guardadas = fichas.Fichas(DIR_DATOS / "fichas.sqlite")
    try:
        for i, e in enumerate(lista[:mostrar]):
            if con_modelo:
                try:
                    if not guardadas.poner_titulo(conn, e, entidad, calcular=False):
                        with st.spinner(f"Leyendo {i + 1} de {min(mostrar, len(lista))}…"):
                            guardadas.poner_titulo(conn, e, entidad)
                except (OSError, sqlite3.Error):    # modelo o disco: se sigue con el título provisional
                    con_modelo = False
            st.markdown(f"**{i + 1}. {carpetas.escapar_markdown(e.titulo)}**")
            datos = [f"Expediente {e.numero}" if e.numero else "", f"Presupuesto {e.importe}" if e.importe else "",
                     f"Adjudicatario: {e.adjudicatario}" if e.adjudicatario else ""]
            if any(datos):
                st.caption(" · ".join(carpetas.escapar_markdown(d) for d in datos if d))
            with st.expander(f"Documentos ({len(e.rutas)})"):
                filas_documentos(e.rutas, f"dl_{turno}_e{i}")
    finally:
        guardadas.cerrar()
        conn.close()
    if len(lista) > mostrar and st.button(f"Ver más ({mostrar} de {len(lista)})", key=f"mas_{clave}"):
        ss[clave] = mostrar + listados.POR_PAGINA
        st.rerun()


def mostrar_dudosos(titulo: str, lista: list, turno: int, clave: str) -> None:
    """Expedientes con menos seguridad: plegados y con su título provisional o ya guardado."""
    if not lista:
        return
    with st.expander(f"{titulo} ({len(lista)})"):
        for i, e in enumerate(lista[:50]):
            numero = f" · Expediente {carpetas.escapar_markdown(e.numero)}" if e.numero else ""
            st.markdown(f"{i + 1}. **{carpetas.escapar_markdown(e.titulo)}**{numero}")
            filas_documentos(e.rutas[:3], f"dl_{turno}_{clave}{i}")


def responder_formato(pregunta: str) -> bool:
    """«Pásamelo en una tabla», «ordénalas por importe»: el listado anterior, presentado de otra forma."""
    f = listados.formato(pregunta)
    anterior = next((t for t in reversed(ss["historial"]) if t.get("expedientes")), None)
    ultimo = ss["historial"][-1] if ss["historial"] else {}
    if not f or not anterior or not (ultimo.get("expedientes") or ultimo.get("filas")):
        return False
    filas = listados.filas(anterior["expedientes"], f.orden)
    if f.tabla:
        texto = f"Aquí tienes la tabla con {len(filas)} filas. Puedes ordenarla por columnas y descargarla con el icono de arriba a la derecha."
    else:
        esc = carpetas.escapar_markdown
        texto = "\n".join(f"{x['Nº']}. **{esc(x['Título'])}**" + "".join(
            f" · {esc(v)}" for v in (x["Expediente"] and f"Exp. {x['Expediente']}", x["Presupuesto"], x["Adjudicatario"]) if v)
            for x in filas)
    guardar_turno(pregunta, texto, filas=filas, tabla=f.tabla)
    return True


def mostrar_listado(grupos: list, turno: int, aparte: bool = False) -> None:
    """Documentos de un listado, por grupos y de 25 en 25 (`aparte`: plegados)."""
    clave = f"listado_{turno}"
    mostrar, n, total = ss.get(clave, listados.POR_PAGINA), 0, sum(len(r) for _, r in grupos)
    for g, (titulo, rutas) in enumerate(grupos):
        if n >= mostrar:
            break
        if not aparte:
            st.markdown(f"**{titulo}** ({len(rutas)})")
        with st.expander(f"{titulo} ({len(rutas)})") if aparte else st.container():
            filas_documentos(rutas[:mostrar - n], f"dl_{turno}_l{g}")
        n += len(rutas[:mostrar - n])
    if total > n and st.button(f"Ver más documentos ({n} de {total})", key=f"mas_{turno}"):
        ss[clave] = mostrar + listados.POR_PAGINA
        st.rerun()


def guardar_turno(pregunta: str, respuesta: str, **extra) -> None:
    ss["contador_turnos"] = ss.get("contador_turnos", 0) + 1
    ss["historial"] = (ss["historial"] + [{
        "pregunta": pregunta, "respuesta": respuesta, "fuentes": [], "respaldadas": True, "fragmentos": [],
        "id": ss["contador_turnos"], **extra}])[-6:]


def responder_sin_modelo(pregunta: str, inicio: float) -> bool:
    """Saludos y listados: se contestan sin la búsqueda normal. False si no es nada de eso."""
    texto = listados.charla(pregunta)
    if texto is not None:
        guardar_turno(pregunta, texto)
        return True
    if responder_formato(pregunta):
        return True
    peticion =listados.interpretar(pregunta, ss.get("peticion"))
    ss["peticion"] = None
    if not peticion:
        return False
    conn = sqlite3.connect(f"file:{CFG['db']}?mode=ro", uri=True, timeout=30)
    try:
        lista = listados.buscar(conn, peticion, pp.permitidas(pp.leer_acls(conn), set(usuario["sids"])),
                                municipio=CFG.get("municipio", ""))
        if lista.expedientes:
            fichas.completar(conn, lista, peticion.entidad.nombre, DIR_DATOS / "fichas.sqlite")
    finally:
        conn.close()
    if not lista.total:
        return False                                # se intenta como pregunta normal
    guardar_turno(pregunta, listados.resumen(peticion, lista), listado=lista.grupos, expedientes=lista.expedientes,
                  posibles=lista.posibles, otros_anios=lista.otros_anios, entidad=peticion.entidad.nombre if peticion.entidad else "")
    ss["peticion"], ss["tema"] = peticion, pregunta
    que = "expedientes" if lista.expedientes else "documentos"
    auditar(usuario["cuenta"], "consulta", f"listado de {lista.total} {que}, {time.time() - inicio:.1f} s")
    return True


for n, turno in enumerate(ss["historial"]):
    with st.chat_message("user"):
        st.write(turno["pregunta"])
    with st.chat_message("assistant"):
        st.write(turno["respuesta"])
        if turno.get("expedientes"):
            mostrar_expedientes(turno["expedientes"], turno["entidad"], turno["id"])
            mostrar_dudosos("Otras posibles, con menos datos", turno.get("posibles"), turno["id"], "p")
            mostrar_dudosos("Expedientes de otros años", turno.get("otros_anios"), turno["id"], "o")
        if turno.get("tabla"):
            st.dataframe(turno["filas"], hide_index=True, width="stretch")
        if turno.get("listado"):
            mostrar_listado(turno["listado"], turno["id"], aparte=bool(turno.get("expedientes")))
        mostrar_fuentes(turno["fuentes"], turno["respaldadas"], turno["fragmentos"],
                        turno.get("otros"), turno=turno.get("id", n))

pregunta = st.chat_input("Escribe tu pregunta sobre la documentación…")
if pregunta:
    pregunta = pregunta.strip()[:1000]
    historial, tema = ss["historial"], ss.get("tema", "")
    # «Pásamelo en una lista» tras una respuesta normal: se vuelve a buscar el tema, no esas palabras.
    otra_forma = bool(historial) and bool(tema) and listados.formato(pregunta) is not None
    seguimiento = otra_forma or (bool(historial) and bool(tema) and conv.es_seguimiento(pregunta))
    busqueda = tema if otra_forma else f"{pregunta}\nTema al que se refiere la pregunta: {tema}" if seguimiento else pregunta
    previas = [t["pregunta"] for t in historial[-2:]] if seguimiento else []

    with st.chat_message("user"):
        st.write(pregunta)
    with st.chat_message("assistant"):
        inicio = time.time()
        try:
            with st.spinner("Buscando en los documentos a los que tienes acceso…"):
                if responder_sin_modelo(pregunta, inicio):
                    st.rerun()                      # se dibuja desde la conversación
                resultados = abrir_indice().buscar(busqueda, set(usuario["sids"]), k=7)
            if not resultados:
                texto = "No encuentro información sobre esto en los documentos a los que tienes acceso."
                st.write(texto)
                fuentes, respaldadas = [], False
            else:
                msgs = conv.mensajes(conv.contexto_para_modelo(resultados), pregunta, previas, tema, seguimiento)
                texto = st.write_stream(conv.responder_en_directo(msgs))
                fuentes, respaldadas = conv.fuentes_de_respuesta(texto, pregunta, resultados)
            info_fuentes = [{"etiqueta": conv.etiqueta(r), "ruta_windows": ruta_windows(r.ruta),
                             "ruta": r.ruta, "pagina": r.pagina} for r in fuentes]
            info_fragmentos = [{"etiqueta": conv.etiqueta(r), "texto": r.texto} for r in resultados]
            ya = {f["ruta"] for f in info_fuentes}
            info_otros = []
            for r in resultados:                    # cada documento consultado, una vez
                if r.ruta not in ya:
                    ya.add(r.ruta)
                    info_otros.append({"etiqueta": PurePosixPath(r.ruta).name,
                                       "ruta_windows": ruta_windows(r.ruta), "ruta": r.ruta})
            id_turno = ss.get("contador_turnos", 0) + 1
            ss["contador_turnos"] = id_turno
            mostrar_fuentes(info_fuentes, respaldadas, info_fragmentos, info_otros, turno=id_turno)
            historial.append({"pregunta": pregunta, "respuesta": texto, "fuentes": info_fuentes,
                              "respaldadas": respaldadas, "fragmentos": info_fragmentos,
                              "otros": info_otros, "id": id_turno})
            ss["historial"] = historial[-6:]
            if not seguimiento:
                ss["tema"] = pregunta
            auditar(usuario["cuenta"], "consulta",
                    f"{len(resultados)} fragmentos, {time.time() - inicio:.1f} s")
        except Exception as e:
            auditar(usuario["cuenta"], "consulta_error", type(e).__name__)
            st.error("No se ha podido completar la consulta. Inténtalo de nuevo en unos minutos.")
