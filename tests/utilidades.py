"""Generadores de documentos FICTICIOS para las pruebas."""
from pathlib import Path


def escribir_pdf(ruta: Path, paginas: list[list[str]]) -> Path:
    """PDF mínimo con texto extraíble (una lista de líneas por página; [] = página sin texto)."""
    def esc(s):
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    objetos = {1: b"<< /Type /Catalog /Pages 2 0 R >>",
               3: b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>"}
    kids = " ".join(f"{4 + 2 * i} 0 R" for i in range(len(paginas)))
    objetos[2] = f"<< /Type /Pages /Kids [{kids}] /Count {len(paginas)} >>".encode()
    for i, lineas in enumerate(paginas):
        flujo = ("BT /F1 10 Tf 13 TL 40 800 Td "
                 + " ".join(f"({esc(l)}) Tj T*" for l in lineas) + " ET").encode("cp1252")
        objetos[4 + 2 * i] = (f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] "
                              f"/Resources << /Font << /F1 3 0 R >> >> /Contents {5 + 2 * i} 0 R >>").encode()
        objetos[5 + 2 * i] = (b"<< /Length " + str(len(flujo)).encode() + b" >>\nstream\n"
                              + flujo + b"\nendstream")
    salida = bytearray(b"%PDF-1.4\n")
    pos = {}
    for num in sorted(objetos):
        pos[num] = len(salida)
        salida += f"{num} 0 obj\n".encode() + objetos[num] + b"\nendobj\n"
    xref, total = len(salida), max(objetos) + 1
    salida += f"xref\n0 {total}\n0000000000 65535 f \n".encode()
    for num in range(1, total):
        salida += f"{pos[num]:010d} 00000 n \n".encode()
    salida += f"trailer\n<< /Size {total} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    ruta.write_bytes(bytes(salida))
    return ruta


def escribir_docx(ruta: Path) -> Path:
    from docx import Document
    d = Document()
    d.sections[0].header.paragraphs[0].text = "Servicio ficticio de cultura. Tel. 000 111 222"
    d.add_paragraph("1. Objeto de la convocatoria ficticia")
    d.add_paragraph("Texto inventado sobre una ayuda imaginaria para actividades de prueba.")
    t = d.add_table(rows=2, cols=2)
    t.cell(0, 0).text, t.cell(0, 1).text = "Concepto", "Importe"
    t.cell(1, 0).text, t.cell(1, 1).text = "Coste total ficticio", "45.300,00 €"
    d.add_paragraph("2. Plazo de presentación")
    d.add_paragraph("El plazo inventado es de diez días hábiles.")
    d.save(ruta)
    return ruta
