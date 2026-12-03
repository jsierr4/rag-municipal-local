# RAG municipal local

Asistente de consulta sobre la documentación interna de un ayuntamiento, **100 % local**: los documentos, el índice y los modelos de lenguaje están en un servidor propio y nada sale a Internet. Cada persona solo ve lo que puede abrir en Windows: el buscador respeta los **permisos NTFS** de cada archivo, documento a documento.

> Este repositorio contiene solo el código. Las direcciones, nombres de dominio y valores de configuración que aparecen son **ejemplos**. Las pruebas usan personas, grupos y documentos **inventados**.

## Qué hace

- **Indexa una carpeta de red** (SMB, de solo lectura): PDF, `.docx` y `.doc`. Los PDF escaneados pasan por OCR en español. Detecta archivos nuevos, cambiados, con permisos distintos o desaparecidos, y nunca modifica el origen.
- **Fichas por nombre:** un escaneado que todavía espera el OCR ya se puede encontrar por su nombre y su carpeta. Cuando el OCR lo lee, la ficha se sustituye por el texto.
- **Búsqueda híbrida:** vectores (Chroma) + texto completo (SQLite FTS5) + nombres de archivo y carpeta, con el **filtro de permisos** aplicado antes de que el modelo vea nada.
- **Respuestas con fuentes** de un modelo local (Ollama), con conversación de seguimiento.
- **Listados** («pásame un listado de licitaciones de 2025»): agrupa por expediente sin pasar por el modelo.
- **Web (Streamlit, HTTPS):** inicio de sesión contra el Directorio Activo por LDAPS, descarga del original y «Ver página», con los permisos comprobados en el momento.
- **API para una intranet:** `POST /v1/chat` (JSON o SSE) con token JWT Ed25519 firmado por la intranet; los permisos los resuelve el RAG en el AD.
- **Cliente de pruebas** con aspecto de chatbot que enseña cada petición, como Postman, más 17 pruebas de contrato con datos ficticios.

## Estructura

| Carpeta | Contenido |
|---|---|
| `ragsrv/` | El paquete: `inventario`, `extraccion`, `ocr`, `indice`, `indexador`, `permisos`, `autenticacion`, `conversacion`, `listados`, `expedientes`, `descargas`, `app` (web), `api` y `api_intranet` |
| `tests/` | Pruebas automáticas (`unittest`), todas con datos inventados |
| `cliente_pruebas/` | Cliente tipo chatbot y API de demostración con datos ficticios |
| `herramientas/` | `progreso.py`: barra de progreso de la indexación (solo recuentos) |
| `despliegue/` | Scripts de instalación en Ubuntu: preparar el servidor, servicios systemd, web HTTPS y cierre de la salida a Internet |

## Arquitectura

```
Carpeta de red (SMB, solo lectura)
        │  inventario + permisos (DACL)
        ▼
  indexador ──► extracción / OCR ──► fragmentos ──► Ollama (embeddings)
        │                                              │
        ▼                                              ▼
  SQLite (inventario, FTS5, ACL)                 Chroma (vectores)
        └──────────────┬───────────────────────────────┘
                       ▼
     búsqueda con filtro de permisos ──► Ollama (modelo de chat)
                       │
            web (Streamlit, LDAPS)  ·  API para la intranet (JWT)
```

## Requisitos

- Ubuntu Server (probado en 26.04) con Python 3.12.
- [Ollama](https://ollama.com) con `qwen3-embedding:0.6b` y `qwen2.5:7b-instruct`.
- `ocrmypdf`, `tesseract-ocr-spa`, `ghostscript`, `libreoffice` y `cifs-utils`.
- Paquetes de Python: `requirements.txt`.

## Instalación (resumen)

1. `despliegue/preparar_servidor.sh`: paquetes, usuario de servicio sin sudo, Ollama, montaje SMB de solo lectura e IP fija. Antes, pon tu clave pública SSH en `CLAVE_SSH`.
2. Copia `ragsrv/` a `/opt/rag/app` y crea el entorno de Python con `requirements.txt`.
3. Crea `/var/lib/rag/config.json` a partir de `config.example.json`, con permisos 600.
4. Elige las carpetas que se van a indexar: `python -m ragsrv.indexador configurar --carpeta-numero N`.
5. `despliegue/instalar_servicios.sh`: servicios y temporizadores del indexador, el OCR y Chroma.
6. `despliegue/salida_internet.sh cerrar`: corta la salida a Internet. El indexador se niega a procesar documentos si la hay.
7. `despliegue/instalar_app.sh`: web HTTPS en el puerto 443 y certificado de la CA interna.

## Pruebas

```bash
python -m unittest discover -s tests
```

Algunas pruebas, como la del OCR real, solo se ejecutan si están instaladas las herramientas del sistema.

## Decisiones de seguridad

- **Permisos:** se aplica el algoritmo de acceso de Windows a la DACL de cada archivo y, ante la duda, se deniega. El filtro se aplica en el índice y otra vez al final.
- **Sin Internet:** los modelos son locales y el indexador comprueba que no hay salida antes de leer documentos.
- **Registros sin contenido:** el registro del indexador solo guarda recuentos y tiempos. La auditoría de consultas no guarda el texto de las preguntas.
- **Servicio sin privilegios:** todo corre con un usuario sin sudo, y la carpeta de red se monta en solo lectura.
- **Nunca se borra el origen.** Lo que desaparece de la carpeta sale del índice después de varios escaneos seguidos.
