"""
Testes do emissor (não acessam a internet nem a Sefin).

Rode com:  .venv/bin/python -m unittest discover -s tests -v
"""

import copy
import json
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(RAIZ))

import emitir_nfse as m  # noqa: E402
from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402
from lxml import etree  # noqa: E402

EXEMPLOS = RAIZ / "exemplos"


def certificado_de_teste(documento: str):
    """Certificado autoassinado, só para assinar e validar o XML nos testes."""
    chave = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    nome = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, f"EMPRESA TESTE:{documento}")])
    agora = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(nome).issuer_name(nome)
        .public_key(chave.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(agora - timedelta(days=1))
        .not_valid_after(agora + timedelta(days=365))
        .sign(chave, hashes.SHA256())
    )
    return chave, cert


def ler(caminho: Path) -> dict:
    return json.loads(caminho.read_text(encoding="utf-8"))


class TestDocumentos(unittest.TestCase):
    def test_cnpj(self):
        self.assertTrue(m.cnpj_valido("11222333000181"))
        self.assertTrue(m.cnpj_valido("12ABC34501DE35"))  # CNPJ alfanumérico
        self.assertFalse(m.cnpj_valido("11222333000182"))
        self.assertFalse(m.cnpj_valido("00000000000000"))

    def test_cpf(self):
        self.assertTrue(m.cpf_valido("12345678909"))
        self.assertFalse(m.cpf_valido("12345678900"))
        self.assertFalse(m.cpf_valido("11111111111"))

    def test_normalizacao_e_formatacao(self):
        self.assertEqual(m.normalizar_doc("11.222.333/0001-81"), "11222333000181")
        self.assertEqual(m.formatar_doc("11222333000181"), "11.222.333/0001-81")
        self.assertEqual(m.formatar_doc("12345678909"), "123.456.789-09")


class TestDatasEDescricao(unittest.TestCase):
    def test_vencimento_no_mes_seguinte(self):
        self.assertEqual(m.vencimento_padrao(11, 2026, 10), date(2026, 12, 10))
        self.assertEqual(m.vencimento_padrao(12, 2026, 7), date(2027, 1, 7))

    def test_vencimento_dia_31_vira_ultimo_dia(self):
        self.assertEqual(m.vencimento_padrao(1, 2027, 31), date(2027, 2, 28))

    def test_mes_anterior(self):
        self.assertEqual(m.mes_anterior(date(2027, 1, 5)), (12, 2026))

    def test_descricao(self):
        texto = m.montar_descricao(
            "SERVIÇO. REF: {mes_referencia}. VALOR: R$ {valor_formatado}. VENC: {vencimento}",
            11, 2026, Decimal("17000.00"), date(2026, 12, 7), date(2026, 12, 5))
        self.assertEqual(texto, "SERVIÇO. REF: NOVEMBRO/2026. VALOR: R$ 17.000,00. VENC: 07/12/2026")


class TestCadastros(unittest.TestCase):
    def test_exemplos_sao_validos(self):
        self.assertEqual(m.problemas_prestador(m.normalizar_prestador(ler(EXEMPLOS / "prestador.json"))), [])
        for arq in sorted((EXEMPLOS / "tomadores").glob("*.json")):
            with self.subTest(arq.name):
                self.assertEqual(m.problemas_tomador(m.normalizar_tomador(ler(arq))), [])

    def test_codigos_com_pontuacao_sao_aceitos(self):
        t = ler(EXEMPLOS / "tomadores" / "cliente-exemplo.json")
        t["servico"]["codigo_tributacao_nacional"] = "01.07.01"
        t["servico"]["codigo_nbs"] = "1.1508.00.00"
        t["endereco"]["cep"] = "01310-100"
        t = m.normalizar_tomador(t)
        self.assertEqual(m.problemas_tomador(t), [])
        self.assertEqual(t["servico"]["codigo_tributacao_nacional"], "010701")

    def test_erros_sao_apontados(self):
        t = ler(EXEMPLOS / "tomadores" / "cliente-exemplo.json")
        t["cpf_cnpj"] = "11222333000100"
        t["servico"]["codigo_nbs"] = "123"
        t["servico"]["descricao_modelo"] = "SERVIÇO {mes}"
        erros = " | ".join(m.problemas_tomador(m.normalizar_tomador(t)))
        self.assertIn("cpf_cnpj", erros)
        self.assertIn("codigo_nbs", erros)
        self.assertIn("variável desconhecida", erros)

    def test_apelido(self):
        self.assertEqual(m.gerar_apelido("Padaria São João Ltda."), "padaria-sao-joao-ltda")


class TestXmlDps(unittest.TestCase):
    """Monta, assina e valida a DPS contra o XSD oficial de cada leiaute."""

    def emitir_em_todos_os_leiautes(self, prestador: dict, tomador: dict):
        prestador = m.normalizar_prestador(copy.deepcopy(prestador))
        tomador = m.normalizar_tomador(copy.deepcopy(tomador))
        chave, cert = certificado_de_teste(prestador["cpf_cnpj"])
        agora = datetime(2026, 12, 5, 10, 0, tzinfo=m.FUSO_BR)
        for leiaute in m.LEIAUTES:
            with self.subTest(leiaute=leiaute):
                xml, id_dps = m.gerar_dps_assinada(prestador, tomador, "homologacao", 1, agora,
                                                   "SERVIÇO DE TESTE", Decimal("1500.00"),
                                                   leiaute, chave, cert)
                self.assertEqual(len(id_dps), 45)
                self.assertIn(b"<Signature", xml)
        return etree.fromstring(xml)

    def test_exemplos(self):
        prestador = ler(EXEMPLOS / "prestador.json")
        for arq in sorted((EXEMPLOS / "tomadores").glob("*.json")):
            with self.subTest(tomador=arq.name):
                self.emitir_em_todos_os_leiautes(prestador, ler(arq))

    def test_tomador_cpf_sem_endereco(self):
        tomador = ler(EXEMPLOS / "tomadores" / "pessoa-fisica-exemplo.json")
        del tomador["endereco"]
        xml = self.emitir_em_todos_os_leiautes(ler(EXEMPLOS / "prestador.json"), tomador)
        self.assertEqual(xml.findtext(f".//{{{m.NS}}}toma/{{{m.NS}}}CPF"), "12345678909")

    def test_prestador_cpf_nao_optante(self):
        prestador = ler(EXEMPLOS / "prestador.json")
        prestador["cpf_cnpj"] = "12345678909"
        prestador["tributacao"]["opcao_simples_nacional"] = "1"
        xml = self.emitir_em_todos_os_leiautes(prestador, ler(EXEMPLOS / "tomadores" / "cliente-exemplo.json"))
        inf = xml.find(f"{{{m.NS}}}infDPS")
        self.assertIn("1" + "12345678909".zfill(14), inf.get("Id"))
        self.assertEqual(xml.findtext(f".//{{{m.NS}}}indTotTrib"), "0")
        self.assertIsNone(xml.find(f".//{{{m.NS}}}regApTribSN"))

    def test_leiaute_1_02(self):
        """Pacote de 08/12/2026 (SefinNacional 1.8.0): mesma DPS do nt009_20261124, versão 1.02."""
        self.assertIn("v102_20261208", m.LEIAUTES)
        self.assertEqual(m.LEIAUTES_POR_AMBIENTE["homologacao"][0], "v102_20261208")
        prestador = m.normalizar_prestador(ler(EXEMPLOS / "prestador.json"))
        tomador = m.normalizar_tomador(ler(EXEMPLOS / "tomadores" / "cliente-exemplo.json"))
        chave, cert = certificado_de_teste(prestador["cpf_cnpj"])
        agora = datetime(2026, 12, 10, 10, 0, tzinfo=m.FUSO_BR)
        xml, _ = m.gerar_dps_assinada(prestador, tomador, "homologacao", 5, agora, "SERVIÇO",
                                      Decimal("10.00"), "v102_20261208", chave, cert)
        self.assertEqual(etree.fromstring(xml).get("versao"), "1.02")

        def sem_versao(leiaute):
            raiz, _ = m.montar_dps(prestador, tomador, "homologacao", 5, agora, "SERVIÇO",
                                   Decimal("10.00"), leiaute)
            del raiz.attrib["versao"]
            return etree.tostring(raiz)
        self.assertEqual(sem_versao("v102_20261208"), sem_versao("nt009_20261124"))

    def test_iss_retido(self):
        tomador = ler(EXEMPLOS / "tomadores" / "cliente-exemplo.json")
        tomador["servico"]["iss_retido"] = True
        xml = self.emitir_em_todos_os_leiautes(ler(EXEMPLOS / "prestador.json"), tomador)
        self.assertEqual(xml.findtext(f".//{{{m.NS}}}tpRetISSQN"), "2")


class TestLinhaDeComando(unittest.TestCase):
    def test_sem_comando_vira_emitir(self):
        args = m.criar_parser().parse_args(m.preparar_argv(["--mes", "11/2026", "--valor", "10.00"]))
        self.assertIs(args.func, m.cmd_emitir)
        self.assertEqual((args.mes, args.valor, args.producao), ("11/2026", "10.00", False))

    def test_comando_explicito(self):
        args = m.criar_parser().parse_args(m.preparar_argv(["tomador", "cliente-x"]))
        self.assertIs(args.func, m.cmd_tomador)
        self.assertEqual(args.apelido, "cliente-x")

    def test_comando_danfse(self):
        args = m.criar_parser().parse_args(m.preparar_argv(["danfse", "pasta-da-nota", "--cancelada"]))
        self.assertIs(args.func, m.cmd_danfse)
        self.assertEqual((args.notas, args.cancelada, args.todas), (["pasta-da-nota"], True, False))


NFSE_FICTICIA = RAIZ / "tests" / "nfse_ficticia.xml"
CHAVE_FICTICIA = "35503082211222333000181000000000004226111234567890"


def sem_internet(codigo):
    """Substitui a consulta ao IBGE nos testes."""
    return {"3304557": "Rio de Janeiro"}.get(codigo)


def textos_do_pdf(pdf: bytes) -> list:
    """Textos desenhados no PDF (o reportlab grava sem compressão, em WinAnsi)."""
    import re

    def decodificar(bruto: bytes) -> str:
        bruto = re.sub(rb"\\([0-7]{3})", lambda g: bytes([int(g.group(1), 8)]), bruto)
        bruto = re.sub(rb"\\(.)", rb"\1", bruto)
        return bruto.decode("cp1252")

    return [decodificar(t) for t in re.findall(rb"\(((?:[^()\\]|\\.)*)\) Tj", pdf)]


class TestDanfse(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.pasta = Path(tempfile.mkdtemp())
        self.xml = self.pasta / "nfse.xml"
        self.xml.write_bytes(NFSE_FICTICIA.read_bytes())

    def tearDown(self):
        import shutil
        shutil.rmtree(self.pasta, ignore_errors=True)

    def gerar(self, xml=None, **kwargs):
        pdf = m.gerar_danfse(xml or self.xml, consultar_municipio=sem_internet, **kwargs)
        return pdf, pdf.read_bytes()

    def test_pdf_de_uma_pagina_com_os_campos_principais(self):
        pdf, conteudo = self.gerar()
        self.assertEqual(pdf, self.pasta / f"NFSe_{CHAVE_FICTICIA}.pdf")
        self.assertTrue(conteudo.startswith(b"%PDF"))
        import re
        self.assertEqual(len(re.findall(rb"/Type /Page\b(?!s)", conteudo)), 1)
        textos = textos_do_pdf(conteudo)
        for esperado in (
            "DANFSe v2.0", "Documento Auxiliar da NFS-e", "NFS-e SEM VALIDADE JURÍDICA",
            CHAVE_FICTICIA, "42", "05/11/2026", "05/11/2026 10:20:30", "NFS-e Gerada", "Prestador",
            "NFS-e regular", "11.222.333/0001-81", "EMPRESA FICTICIA DE TESTES LTDA",
            "São Paulo / SP", "3550308 / 01.001-000", "123.456.789-09", "FULANO DE TAL FICTICIO",
            "Rio de Janeiro / RJ", "3304557 / 20.040-002",
            "O DESTINATÁRIO É O PRÓPRIO TOMADOR/ADQUIRENTE DA OPERAÇÃO",
            "INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e",
            "01.07.01 / 003", "1.1508.00.00", "São Paulo / SP / -",
            "Suporte técnico em informática", "Retido pelo Tomador", "R$ 2.500,00", "R$ 2.450,00",
            "R$ 50,00", "2,00%", "R$ 16,25", "R$ 75,00", "PIS/COFINS Não Retidos",
        ):
            self.assertIn(esperado, textos, esperado)
        juntos = "\n".join(textos)
        self.assertIn("PRESTAÇÃO DE SERVIÇOS DE SUPORTE TÉCNICO", juntos)
        self.assertIn("Inf. Cont.: Contrato 2026/07", juntos)
        self.assertIn("Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: Federais: 6,15%; "
                      "Estaduais: 0,00%; Municipais: 2,00%", juntos)
        self.assertNotIn("CANCELADA", textos)

    def test_producao_nao_tem_aviso_de_homologacao(self):
        xml = self.xml.read_text(encoding="utf-8").replace("<tpAmb>2</tpAmb>", "<tpAmb>1</tpAmb>")
        self.xml.write_text(xml, encoding="utf-8")
        _, conteudo = self.gerar()
        textos = textos_do_pdf(conteudo)
        self.assertNotIn("NFS-e SEM VALIDADE JURÍDICA", textos)
        self.assertIn("Tipo de Ambiente: Produção", textos)

    def test_marca_dagua_de_cancelada_e_substituida(self):
        _, conteudo = self.gerar(marca="cancelada")
        self.assertIn("CANCELADA", textos_do_pdf(conteudo))
        _, conteudo = self.gerar(marca="substituida")
        self.assertIn("SUBSTITUÍDA", textos_do_pdf(conteudo))

    def test_blocos_sem_tomador(self):
        raiz = etree.fromstring(self.xml.read_bytes())
        toma = raiz.find(f".//{{{m.NS}}}toma")
        toma.getparent().remove(toma)
        d = m.dados_danfse(etree.tostring(raiz), sem_internet)
        self.assertEqual(d["tomador"], "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e")
        self.assertEqual(d["destinatario"], "DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e")

    def test_sem_inddest_o_destinatario_nao_e_presumido(self):
        xml = self.xml.read_text(encoding="utf-8").replace("<indDest>0</indDest>", "")
        d = m.dados_danfse(xml.encode("utf-8"), sem_internet)
        self.assertEqual(d["destinatario"], "DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e")

    def test_pis_cofins_retidos_vao_para_contribuicoes_retidas(self):
        xml = self.xml.read_text(encoding="utf-8").replace(
            "<tpRetPisCofins>2</tpRetPisCofins>", "<tpRetPisCofins>1</tpRetPisCofins>")
        d = m.dados_danfse(xml.encode("utf-8"), sem_internet)
        self.assertEqual(d["federal"]["contrib_retidas"], "R$ 91,25")
        self.assertEqual((d["federal"]["pis"], d["federal"]["cofins"]), ("R$ 0,00", "R$ 0,00"))

    def test_pis_cofins_proprios_somem_a_partir_de_2027(self):
        xml = self.xml.read_text(encoding="utf-8").replace("<dCompet>2026-11-05</dCompet>",
                                                           "<dCompet>2027-01-05</dCompet>")
        self.assertFalse(m.dados_danfse(xml.encode("utf-8"), sem_internet)["federal"]["pis_cofins"])

    def test_descricao_longa_continua_em_uma_pagina(self):
        xml = self.xml.read_text(encoding="utf-8").replace(
            "MÊS DE REFERÊNCIA: OUTUBRO/2026.", "TEXTO LONGO " * 160)
        self.xml.write_text(xml, encoding="utf-8")
        import re
        _, conteudo = self.gerar()
        self.assertEqual(len(re.findall(rb"/Type /Page\b(?!s)", conteudo)), 1)

    def test_comando_danfse_aceita_a_pasta_da_nota(self):
        import contextlib
        import io
        from unittest import mock
        with mock.patch.object(m, "consultar_municipio_ibge", sem_internet), \
                contextlib.redirect_stdout(io.StringIO()):
            m.main(["danfse", str(self.pasta), "--dados", str(self.pasta)])
        self.assertTrue((self.pasta / f"NFSe_{CHAVE_FICTICIA}.pdf").exists())

    def test_xml_que_nao_e_nfse(self):
        with self.assertRaises(ValueError):
            m.dados_danfse(b"<DPS xmlns='http://www.sped.fazenda.gov.br/nfse'/>", sem_internet)


if __name__ == "__main__":
    unittest.main()
