"""Pruebas del evaluador de permisos con descriptores de seguridad FICTICIOS."""
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from ragsrv import permisos as p  # noqa: E402

DOMINIO = "S-1-5-21-1111111111-2222222222-3333333333"
U_ANA = f"{DOMINIO}-1101"
U_LUIS = f"{DOMINIO}-1102"
G_CULTURA = f"{DOMINIO}-2001"
G_URBANISMO = f"{DOMINIO}-2002"
LECTURA = 0x001200A9      # "Leer y ejecutar" típico de NTFS
ESCRITURA = 0x00000002    # solo escribir datos


def ace(tipo, sid, mascara=LECTURA, flags=0):
    s = p.sid_texto_a_binario(sid)
    if tipo in (p.ACCESS_ALLOWED_CALLBACK, p.ACCESS_DENIED_CALLBACK):
        s += b"\x00" * 4                      # datos de condición ficticios
    cuerpo = struct.pack("<I", mascara) + s
    return struct.pack("<BBH", tipo, flags, 4 + len(cuerpo)) + cuerpo


def descriptor(*aces, con_dacl=True):
    dacl = b"".join(aces)
    cab_dacl = struct.pack("<BBHHH", 2, 0, 8 + len(dacl), len(aces), 0)
    control = 0x8000 | (p.SE_DACL_PRESENT if con_dacl else 0)
    off = 20 if con_dacl else 0
    return struct.pack("<BBHIIII", 1, 0, control, 0, 0, 0, off) + (cab_dacl + dacl if con_dacl else b"")


class PruebasPermisos(unittest.TestCase):
    def evaluar(self, sd, sids):
        return p.puede_leer(p.analizar_descriptor(sd), set(sids))

    def test_grupo_con_lectura(self):
        sd = descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA))
        self.assertTrue(self.evaluar(sd, {U_ANA, G_CULTURA}))
        self.assertFalse(self.evaluar(sd, {U_LUIS, G_URBANISMO}))

    def test_denegacion_explicita_manda(self):
        sd = descriptor(ace(p.ACCESS_DENIED, U_ANA), ace(p.ACCESS_ALLOWED, G_CULTURA))
        self.assertFalse(self.evaluar(sd, {U_ANA, G_CULTURA}))

    def test_denegacion_a_otro_no_afecta(self):
        sd = descriptor(ace(p.ACCESS_DENIED, U_LUIS), ace(p.ACCESS_ALLOWED, G_CULTURA))
        self.assertTrue(self.evaluar(sd, {U_ANA, G_CULTURA}))

    def test_todos_y_usuarios_autentificados(self):
        self.assertTrue(self.evaluar(descriptor(ace(p.ACCESS_ALLOWED, "S-1-1-0")), {U_LUIS}))
        self.assertTrue(self.evaluar(descriptor(ace(p.ACCESS_ALLOWED, "S-1-5-11")), {U_LUIS}))

    def test_heredada_cuenta_pero_solo_herencia_no(self):
        heredada = descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA, flags=p.INHERITED))
        solo_hijos = descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA, flags=p.INHERIT_ONLY))
        self.assertTrue(self.evaluar(heredada, {G_CULTURA}))
        self.assertFalse(self.evaluar(solo_hijos, {G_CULTURA}))

    def test_solo_escritura_no_es_lectura(self):
        self.assertFalse(self.evaluar(descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA, ESCRITURA)), {G_CULTURA}))

    def test_generic_read(self):
        sd = descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA, p.GENERIC_READ))
        self.assertTrue(self.evaluar(sd, {G_CULTURA}))

    def test_sin_dacl_o_corrupto_deniega(self):
        self.assertIsNone(p.analizar_descriptor(descriptor(con_dacl=False)))
        self.assertFalse(self.evaluar(descriptor(con_dacl=False), {U_ANA}))
        self.assertIsNone(p.analizar_descriptor(b"\x01\x00basura"))
        self.assertFalse(p.puede_leer(None, {U_ANA}))

    def test_dacl_vacia_deniega(self):
        self.assertFalse(self.evaluar(descriptor(), {U_ANA, G_CULTURA}))

    def test_condicionales_restrictivas(self):
        permitir_cond = descriptor(ace(p.ACCESS_ALLOWED_CALLBACK, G_CULTURA))
        denegar_cond = descriptor(ace(p.ACCESS_DENIED_CALLBACK, U_ANA), ace(p.ACCESS_ALLOWED, G_CULTURA))
        self.assertFalse(self.evaluar(permitir_cond, {G_CULTURA}))
        self.assertFalse(self.evaluar(denegar_cond, {U_ANA, G_CULTURA}))

    def test_orden_no_canonico_respeta_orden(self):
        sd = descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA), ace(p.ACCESS_DENIED, U_ANA))
        self.assertTrue(self.evaluar(sd, {U_ANA, G_CULTURA}))   # igual que Windows

    def test_huella_estable_e_ignora_marca_heredada(self):
        a = p.analizar_descriptor(descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA)))
        b = p.analizar_descriptor(descriptor(ace(p.ACCESS_ALLOWED, G_CULTURA, flags=p.INHERITED)))
        c = p.analizar_descriptor(descriptor(ace(p.ACCESS_ALLOWED, G_URBANISMO)))
        self.assertEqual(p.huella_acl(a), p.huella_acl(b))
        self.assertNotEqual(p.huella_acl(a), p.huella_acl(c))
        self.assertEqual(p.huella_acl(None), "sin_acl")

    def test_sid_y_json_ida_y_vuelta(self):
        self.assertEqual(p.sid_a_texto(p.sid_texto_a_binario(U_ANA))[0], U_ANA)
        dacl = p.analizar_descriptor(descriptor(ace(p.ACCESS_DENIED, U_ANA), ace(p.ACCESS_ALLOWED, G_CULTURA)))
        self.assertEqual(p.dacl_desde_json(p.dacl_a_json(dacl)), dacl)
        self.assertIsNone(p.dacl_desde_json(p.dacl_a_json(None)))


if __name__ == "__main__":
    unittest.main()
