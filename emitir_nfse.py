#!/usr/bin/env python3
"""
Emissor de NFS-e pela API oficial do Sistema Nacional NFS-e (Sefin Nacional).

Uso típico (no Terminal, dentro desta pasta):

    ./emitir.sh configurar                      # 1x: seus dados (prestador)
    ./emitir.sh tomador                         # 1x por cliente: dados do tomador e do serviço
    ./emitir.sh                                 # emite em homologação (teste), mês anterior
    ./emitir.sh --tomador cliente-exemplo --mes 11/2026 --valor 2500.00
    ./emitir.sh --producao --tomador cliente-exemplo   # emissão REAL (pede confirmação)

Seus dados ficam na pasta dados/ (fora do Git):
    dados/prestador.json          quem emite (você / sua empresa) e o certificado
    dados/tomadores/<apelido>.json  um arquivo por cliente, com o serviço padrão dele
    dados/estado.json             último número de DPS usado (criado automaticamente)
    dados/saida/                  XML e PDF de cada nota emitida

O que a emissão faz, em ordem:
  1. Lê o prestador e o tomador escolhido e monta a descrição do mês.
  2. Mostra um resumo para você conferir e pede confirmação.
  3. Abre o certificado A1 (.pfx). A senha vem do cofre de senhas do sistema ou é digitada.
  4. Gera o XML da DPS, assina com o certificado e valida contra o XSD oficial.
  5. Envia para a Sefin Nacional (mTLS com o certificado).
  6. Salva a DPS assinada, a resposta, o XML da NFS-e e o PDF (DANFSe).

Nada é enviado sem a sua confirmação no Terminal.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import getpass
import gzip
import json
import os
import re
import shutil
import string
import sys
import tempfile
import time
import unicodedata
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path

import warnings

warnings.filterwarnings("ignore", message=".*OpenSSL.*")  # aviso do Python do macOS (LibreSSL), inofensivo

try:
    import requests
    from cryptography import x509
    from cryptography.hazmat.primitives.serialization import (
        Encoding,
        NoEncryption,
        PrivateFormat,
        pkcs12,
    )
    from lxml import etree
    from signxml import XMLSigner, methods
    from signxml import namespaces as signxml_namespaces
except ImportError as exc:  # pragma: no cover
    sys.exit(
        f"Dependência ausente ({exc.name}). Rode pelo ./emitir.sh, que cria o "
        "ambiente Python e instala as dependências, ou rode: pip install -r requirements.txt"
    )

try:
    import keyring  # cofre de senhas do sistema (Chaves no macOS, Credential Manager no Windows)
except ImportError:  # pragma: no cover
    keyring = None

PASTA = Path(__file__).resolve().parent
NS = "http://www.sped.fazenda.gov.br/nfse"
VERSAO_APLICATIVO = "emissor-nfse-2.0"
FUSO_BR = timezone(timedelta(hours=-3))
CONTA_KEYRING = "nfse"
PDF_TENTATIVAS = 6         # tentativas de baixar o PDF logo após a emissão
PDF_ESPERA_SEGUNDOS = 15   # intervalo entre as tentativas
USER_AGENT = "emissor-nfse (+https://www.nfse.gov.br)"

AMBIENTES = {
    "homologacao": {
        "tpAmb": "2",
        "sefin": "https://sefin.producaorestrita.nfse.gov.br/SefinNacional",
        "adn": "https://adn.producaorestrita.nfse.gov.br",
        "portal": "https://www.producaorestrita.nfse.gov.br/EmissorNacional",
        "nome": "HOMOLOGAÇÃO (produção restrita, sem validade jurídica)",
    },
    "producao": {
        "tpAmb": "1",
        "sefin": "https://sefin.nfse.gov.br/SefinNacional",
        "adn": "https://adn.nfse.gov.br",
        "portal": "https://www.nfse.gov.br/EmissorNacional",
        "nome": "PRODUÇÃO (nota fiscal REAL)",
    },
}

# Leiautes da DPS. A Sefin troca o pacote de esquemas sem aviso (NT 009, Reforma Tributária),
# e cada ambiente pode estar num pacote diferente. Uma recusa E1235 (falha de esquema) não registra
# nada, então o script monta a mesma DPS no próximo leiaute e reenvia. O leiaute aceito fica
# gravado em estado.json e é o primeiro a ser tentado na próxima vez.
#   anterior       : esquemas v1.01 de 09/02/2026
#   nt009_20261020 : NT 009 -> finNFSe obrigatório em infDPS; cNBS antes de xDescServ
#   nt009_20261124 : idem + indDest obrigatório em infDPS (logo depois do tomador)
#   v102_20261208  : pacote oficial 1.02 (SefinNacional 1.8.0): igual ao nt009_20261124,
#                    mas o atributo versao da DPS passa a ser 1.02
# Cada leiaute diz: versão da DPS, arquivo XSD (em schemas/<leiaute>/) e as regras de montagem.
LEIAUTES_INFO = {
    "anterior":       {"versao": "1.01", "xsd": "DPS_v1.01.xsd", "nt009": False, "indDest": False},
    "nt009_20261020": {"versao": "1.01", "xsd": "DPS_v1.01.xsd", "nt009": True, "indDest": False},
    "nt009_20261124": {"versao": "1.01", "xsd": "DPS_v1.01.xsd", "nt009": True, "indDest": True},
    "v102_20261208":  {"versao": "1.02", "xsd": "DPS_v1.02.xsd", "nt009": True, "indDest": True},
}
LEIAUTES = list(LEIAUTES_INFO)
LEIAUTES_POR_AMBIENTE = {
    "homologacao": ["v102_20261208", "nt009_20261124", "nt009_20261020"],
    "producao": ["nt009_20261020", "nt009_20261124", "anterior", "v102_20261208"],
}

MESES = [
    "JANEIRO", "FEVEREIRO", "MARÇO", "ABRIL", "MAIO", "JUNHO",
    "JULHO", "AGOSTO", "SETEMBRO", "OUTUBRO", "NOVEMBRO", "DEZEMBRO",
]

# Variáveis aceitas em "descricao_modelo" (tomador > servico)
VARIAVEIS_DESCRICAO = {
    "mes_referencia": "mês de referência por extenso, ex.: NOVEMBRO/2026",
    "valor_formatado": "valor do serviço, ex.: 2.500,00",
    "vencimento": "data de vencimento, ex.: 10/12/2026",
    "competencia": "data de competência (= data de emissão), ex.: 05/12/2026",
}

OPCOES_SIMPLES = {
    "1": "Não optante (Lucro Presumido / Lucro Real)",
    "2": "MEI (Microempreendedor Individual)",
    "3": "ME/EPP optante do Simples Nacional",
}
REGIMES_APURACAO_SN = {
    "1": "Tributos federais e municipal (ISSQN) pelo Simples Nacional",
    "2": "Federais pelo SN e ISSQN fora do SN (sublimite excedido)",
    "3": "Federais e ISSQN fora do SN (sublimite e limite excedidos)",
}
REGIMES_ESPECIAIS = {
    "0": "Nenhum",
    "1": "Ato cooperado (cooperativa)",
    "2": "Estimativa",
    "3": "Microempresa municipal",
    "4": "Notário ou registrador",
    "5": "Profissional autônomo",
    "6": "Sociedade de profissionais",
}


# --------------------------------------------------------------------------- #
# Utilidades de saída no Terminal
# --------------------------------------------------------------------------- #

class Cancelado(Exception):
    """O usuário desistiu (Ctrl+C ou resposta negativa)."""


def passo(numero: int, texto: str) -> None:
    print(f"\n[{numero}/6] {texto}")


def ok(texto: str) -> None:
    print(f"      ✓ {texto}")


def aviso(texto: str) -> None:
    print(f"      ! {texto}")


def falha(texto: str) -> None:
    print(f"\n✗ {texto}")
    sys.exit(1)


def formatar_reais(valor: Decimal) -> str:
    """17000.00 -> 17.000,00"""
    texto = f"{valor:,.2f}"
    return texto.replace(",", "X").replace(".", ",").replace("X", ".")


def formatar_doc(doc: str) -> str:
    """Formata CPF (000.000.000-00) ou CNPJ (00.000.000/0000-00) para exibição."""
    if len(doc) == 11:
        return f"{doc[:3]}.{doc[3:6]}.{doc[6:9]}-{doc[9:]}"
    if len(doc) == 14:
        return f"{doc[:2]}.{doc[2:5]}.{doc[5:8]}/{doc[8:12]}-{doc[12:]}"
    return doc


# --------------------------------------------------------------------------- #
# Validação de documentos e campos
# --------------------------------------------------------------------------- #

def so_digitos(texto) -> str:
    return re.sub(r"\D", "", str(texto or ""))


def normalizar_doc(texto) -> str:
    """Remove pontuação de CPF/CNPJ. Mantém letras (CNPJ alfanumérico, a partir de 07/2026)."""
    return re.sub(r"[^0-9A-Za-z]", "", str(texto or "")).upper()


def _digito_verificador(valores: list[int], pesos: list[int]) -> int:
    resto = sum(v * p for v, p in zip(valores, pesos)) % 11
    return 0 if resto < 2 else 11 - resto


def cnpj_valido(cnpj: str) -> bool:
    """Aceita o CNPJ numérico e o alfanumérico (IN RFB 2.229/2024)."""
    if not re.fullmatch(r"[0-9A-Z]{12}[0-9]{2}", cnpj) or len(set(cnpj)) == 1:
        return False
    valores = [ord(c) - 48 for c in cnpj]
    pesos1 = [5, 4, 3, 2, 9, 8, 7, 6, 5, 4, 3, 2]
    d1 = _digito_verificador(valores[:12], pesos1)
    d2 = _digito_verificador(valores[:12] + [d1], [6] + pesos1)
    return valores[12] == d1 and valores[13] == d2


def cpf_valido(cpf: str) -> bool:
    if not re.fullmatch(r"\d{11}", cpf) or len(set(cpf)) == 1:
        return False
    valores = [int(c) for c in cpf]
    d1 = _digito_verificador(valores[:9], list(range(10, 1, -1)))
    d2 = _digito_verificador(valores[:9] + [d1], list(range(11, 1, -1)))
    return valores[9] == d1 and valores[10] == d2


def doc_valido(doc: str) -> bool:
    return cpf_valido(doc) if len(doc) == 11 else cnpj_valido(doc)


def tipo_doc(doc: str) -> str:
    return "CPF" if len(doc) == 11 else "CNPJ"


def decimal_ou_none(texto) -> Decimal | None:
    try:
        return Decimal(str(texto).replace(",", "."))
    except (InvalidOperation, ValueError):
        return None


def variaveis_do_modelo(modelo: str) -> set[str]:
    return {campo for _, campo, _, _ in string.Formatter().parse(modelo) if campo is not None}


# --------------------------------------------------------------------------- #
# Cadastros: prestador, tomadores e estado
# --------------------------------------------------------------------------- #

def ler_json(caminho: Path) -> dict:
    try:
        with open(caminho, encoding="utf-8") as f:
            return json.load(f)
    except json.JSONDecodeError as exc:
        falha(f"{caminho} não é um JSON válido (linha {exc.lineno}, coluna {exc.colno}): {exc.msg}")
        raise


def gravar_json(caminho: Path, dados: dict) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    with open(caminho, "w", encoding="utf-8") as f:
        json.dump(dados, f, indent=2, ensure_ascii=False)
        f.write("\n")
    try:
        os.chmod(caminho, 0o600)
    except OSError:  # pragma: no cover (Windows)
        pass


def normalizar_prestador(p: dict) -> dict:
    p["cpf_cnpj"] = normalizar_doc(p.get("cpf_cnpj"))
    p["codigo_municipio_ibge"] = so_digitos(p.get("codigo_municipio_ibge"))
    if p.get("telefone"):
        p["telefone"] = so_digitos(p["telefone"])
    p.setdefault("tributacao", {})
    p.setdefault("certificado", {})
    p.setdefault("dps", {}).setdefault("serie", "1")
    p["dps"]["serie"] = str(p["dps"]["serie"])
    return p


def problemas_prestador(p: dict) -> list[str]:
    erros = []
    doc = p.get("cpf_cnpj", "")
    if not doc_valido(doc):
        erros.append(f"cpf_cnpj: '{doc}' não é um CPF ou CNPJ válido")
    if not re.fullmatch(r"\d{7}", p.get("codigo_municipio_ibge", "")):
        erros.append("codigo_municipio_ibge: precisa ter 7 dígitos (código IBGE do município)")
    if p.get("telefone") and not 6 <= len(p["telefone"]) <= 20:
        erros.append("telefone: informe DDD + número, só dígitos")
    if p.get("email") and "@" not in p["email"]:
        erros.append("email: endereço inválido")
    t = p.get("tributacao", {})
    op = str(t.get("opcao_simples_nacional", ""))
    if op not in OPCOES_SIMPLES:
        erros.append("tributacao.opcao_simples_nacional: use 1, 2 ou 3")
    if op == "3":
        if str(t.get("regime_apuracao_simples", "")) not in REGIMES_APURACAO_SN:
            erros.append("tributacao.regime_apuracao_simples: use 1, 2 ou 3")
        aliq = decimal_ou_none(t.get("aliquota_simples_nacional"))
        if aliq is None or not Decimal("0") <= aliq <= Decimal("100"):
            erros.append("tributacao.aliquota_simples_nacional: informe a alíquota em %, ex.: 6.00")
    if str(t.get("regime_especial_tributacao", "")) not in REGIMES_ESPECIAIS:
        erros.append("tributacao.regime_especial_tributacao: use um valor de 0 a 6 (0 = nenhum)")
    if not p.get("certificado", {}).get("arquivo"):
        erros.append("certificado.arquivo: informe o caminho do certificado A1 (.pfx ou .p12)")
    if not re.fullmatch(r"\d{1,5}", p.get("dps", {}).get("serie", "")):
        erros.append("dps.serie: de 1 a 5 dígitos (sistemas próprios usam 00001 a 49999)")
    return erros


def normalizar_tomador(t: dict) -> dict:
    t["cpf_cnpj"] = normalizar_doc(t.get("cpf_cnpj"))
    if t.get("telefone"):
        t["telefone"] = so_digitos(t["telefone"])
    if t.get("endereco"):
        e = t["endereco"]
        e["cep"] = so_digitos(e.get("cep"))
        e["codigo_municipio_ibge"] = so_digitos(e.get("codigo_municipio_ibge"))
        e["numero"] = str(e.get("numero", ""))
    s = t.setdefault("servico", {})
    for campo in ("codigo_tributacao_nacional", "codigo_tributacao_municipal", "codigo_nbs"):
        if s.get(campo):
            s[campo] = so_digitos(s[campo])
    s.setdefault("iss_retido", False)
    return t


def problemas_tomador(t: dict) -> list[str]:
    erros = []
    doc = t.get("cpf_cnpj", "")
    if not doc_valido(doc):
        erros.append(f"cpf_cnpj: '{doc}' não é um CPF ou CNPJ válido")
    if not str(t.get("nome", "")).strip():
        erros.append("nome: informe a razão social (empresa) ou o nome completo (pessoa)")
    if t.get("telefone") and not 6 <= len(t["telefone"]) <= 20:
        erros.append("telefone: informe DDD + número, só dígitos")
    if t.get("email") and "@" not in t["email"]:
        erros.append("email: endereço inválido")
    e = t.get("endereco")
    if e:
        if not re.fullmatch(r"\d{7}", e.get("codigo_municipio_ibge", "")):
            erros.append("endereco.codigo_municipio_ibge: precisa ter 7 dígitos")
        if not re.fullmatch(r"\d{8}", e.get("cep", "")):
            erros.append("endereco.cep: precisa ter 8 dígitos")
        for campo in ("logradouro", "numero", "bairro"):
            if not str(e.get(campo, "")).strip():
                erros.append(f"endereco.{campo}: obrigatório")
    elif tipo_doc(doc) == "CNPJ":
        erros.append("endereco: obrigatório para tomador com CNPJ")
    s = t.get("servico", {})
    if not re.fullmatch(r"\d{6}", s.get("codigo_tributacao_nacional", "")):
        erros.append("servico.codigo_tributacao_nacional: 6 dígitos, ex.: 010701 (item 1.07.01)")
    if s.get("codigo_tributacao_municipal") and not re.fullmatch(r"\d{3}", s["codigo_tributacao_municipal"]):
        erros.append("servico.codigo_tributacao_municipal: 3 dígitos, ou deixe vazio")
    if not re.fullmatch(r"\d{9}", s.get("codigo_nbs", "")):
        erros.append("servico.codigo_nbs: 9 dígitos, ex.: 115080000 (item 1.1508.00.00)")
    modelo = str(s.get("descricao_modelo", ""))
    if not modelo.strip():
        erros.append("servico.descricao_modelo: informe a descrição do serviço")
    else:
        try:
            desconhecidas = variaveis_do_modelo(modelo) - set(VARIAVEIS_DESCRICAO)
        except ValueError:
            desconhecidas = {"(chaves { } desbalanceadas)"}
        if desconhecidas:
            erros.append("servico.descricao_modelo: variável desconhecida "
                         + ", ".join(sorted(desconhecidas))
                         + ". Use: " + ", ".join("{" + v + "}" for v in VARIAVEIS_DESCRICAO))
    if s.get("valor_padrao") not in (None, ""):
        v = decimal_ou_none(s["valor_padrao"])
        if v is None or v <= 0:
            erros.append("servico.valor_padrao: valor positivo, ex.: 2500.00 (ou deixe vazio)")
    if s.get("dia_vencimento") not in (None, ""):
        if not str(s["dia_vencimento"]).isdigit() or not 1 <= int(s["dia_vencimento"]) <= 31:
            erros.append("servico.dia_vencimento: dia de 1 a 31 (ou deixe vazio)")
    if not isinstance(s.get("iss_retido"), bool):
        erros.append("servico.iss_retido: use true ou false")
    return erros


def exigir_sem_problemas(erros: list[str], caminho: Path) -> None:
    if erros:
        falha(f"Corrija {caminho}:\n" + "\n".join(f"   - {e}" for e in erros))


def carregar_prestador(dados: Path) -> dict:
    caminho = dados / "prestador.json"
    if not caminho.exists():
        falha(
            f"Prestador não configurado ({caminho} não existe).\n"
            "  Rode ./emitir.sh configurar  (ou copie exemplos/prestador.json para dados/ e edite)."
        )
    p = normalizar_prestador(ler_json(caminho))
    exigir_sem_problemas(problemas_prestador(p), caminho)
    return p


def listar_tomadores(dados: Path) -> list[tuple[str, Path]]:
    pasta = dados / "tomadores"
    if not pasta.is_dir():
        return []
    return [(arq.stem, arq) for arq in sorted(pasta.glob("*.json"))]


def carregar_tomador(caminho: Path) -> dict:
    t = normalizar_tomador(ler_json(caminho))
    exigir_sem_problemas(problemas_tomador(t), caminho)
    return t


def caminho_estado(dados: Path) -> Path:
    return dados / "estado.json"


def ler_estado(dados: Path) -> dict:
    estado = ler_json(caminho_estado(dados)) if caminho_estado(dados).exists() else {}
    for amb in AMBIENTES:
        estado.setdefault(amb, {}).setdefault("ultimo_numero_dps", 0)
    return estado


def gravar_estado(dados: Path, estado: dict) -> None:
    gravar_json(caminho_estado(dados), estado)


def caminho_certificado(dados: Path, prestador: dict) -> Path:
    arquivo = Path(prestador["certificado"]["arquivo"]).expanduser()
    return arquivo if arquivo.is_absolute() else dados / arquivo


def servico_keyring(prestador: dict) -> str:
    return prestador["certificado"].get("senha_keychain_servico") or f"nfse-{prestador['cpf_cnpj']}"


# --------------------------------------------------------------------------- #
# Datas e descrição
# --------------------------------------------------------------------------- #

def mes_anterior(hoje: date) -> tuple[int, int]:
    ultimo_mes = hoje.replace(day=1) - timedelta(days=1)
    return ultimo_mes.month, ultimo_mes.year


def interpretar_mes(texto: str | None, hoje: date) -> tuple[int, int]:
    if not texto:
        return mes_anterior(hoje)
    m = re.fullmatch(r"(\d{1,2})/(\d{4})", texto.strip())
    if not m or not 1 <= int(m.group(1)) <= 12:
        falha(f"Mês inválido: {texto!r}. Use MM/AAAA, por exemplo 11/2026.")
    return int(m.group(1)), int(m.group(2))


def vencimento_padrao(mes: int, ano: int, dia: int) -> date:
    """O dia informado no mês seguinte ao de referência (dia 31 vira o último dia do mês)."""
    ano_v, mes_v = (ano + 1, 1) if mes == 12 else (ano, mes + 1)
    return date(ano_v, mes_v, min(dia, calendar.monthrange(ano_v, mes_v)[1]))


def interpretar_data(texto: str) -> date:
    try:
        return datetime.strptime(texto.strip(), "%d/%m/%Y").date()
    except ValueError:
        falha(f"Data inválida: {texto!r}. Use DD/MM/AAAA, por exemplo 07/12/2026.")
        raise


def montar_descricao(modelo: str, mes: int, ano: int, valor: Decimal,
                     vencimento: date | None, competencia: date) -> str:
    variaveis = {
        "mes_referencia": f"{MESES[mes - 1]}/{ano}",
        "valor_formatado": formatar_reais(valor),
        "vencimento": vencimento.strftime("%d/%m/%Y") if vencimento else "",
        "competencia": competencia.strftime("%d/%m/%Y"),
    }
    return modelo.format_map(variaveis).strip()


# --------------------------------------------------------------------------- #
# Certificado
# --------------------------------------------------------------------------- #

def senha_do_cofre(servico: str) -> str | None:
    if keyring is None:
        return None
    try:
        return keyring.get_password(servico, CONTA_KEYRING)
    except Exception:  # cofre indisponível (ex.: Linux sem chaveiro): pede a senha
        return None


def obter_senha(prestador: dict) -> str:
    """Busca a senha no cofre de senhas do sistema; se não houver, pede no Terminal."""
    senha = senha_do_cofre(servico_keyring(prestador))
    if senha:
        ok("Senha do certificado lida do cofre de senhas do sistema")
        return senha
    return getpass.getpass("      Senha do certificado A1: ")


def abrir_pfx(arquivo: Path, senha: str):
    try:
        chave, cert, cadeia = pkcs12.load_key_and_certificates(arquivo.read_bytes(), senha.encode())
    except ValueError:
        return None
    if chave is None or cert is None:
        falha("O arquivo do certificado não contém a chave privada e o certificado.")
    return chave, cert, list(cadeia or [])


def carregar_certificado(dados: Path, prestador: dict):
    arquivo = caminho_certificado(dados, prestador)
    if not arquivo.exists():
        falha(
            f"Certificado não encontrado em {arquivo}.\n"
            "  Copie o arquivo .pfx/.p12 do seu certificado A1 para dados/certificado/\n"
            "  e ajuste certificado.arquivo em dados/prestador.json (ou rode ./emitir.sh configurar)."
        )
    aberto = abrir_pfx(arquivo, obter_senha(prestador))
    if aberto is None:
        falha("Não foi possível abrir o certificado: senha incorreta ou arquivo inválido.\n"
              "  Se a senha salva no cofre estiver errada, rode ./emitir.sh guardar-senha.")
    chave, cert, cadeia = aberto

    # Confere titular e validade
    titular = cert.subject.rfc4514_string()
    if prestador["cpf_cnpj"] not in normalizar_doc(titular):
        aviso(f"O certificado não parece ser do {tipo_doc(prestador['cpf_cnpj'])} "
              f"{formatar_doc(prestador['cpf_cnpj'])}: {titular}")
    validade = cert.not_valid_after_utc
    dias = (validade - datetime.now(timezone.utc)).days
    if dias < 0:
        falha(f"Certificado vencido em {validade:%d/%m/%Y}.")
    nome = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
    ok(f"Certificado de {nome[0].value if nome else titular}")
    ok(f"Válido até {validade:%d/%m/%Y} ({dias} dias)")
    if dias <= 30:
        aviso("O certificado vence em menos de 30 dias. Providencie a renovação.")
    return chave, cert, cadeia


# --------------------------------------------------------------------------- #
# Montagem do XML da DPS
# --------------------------------------------------------------------------- #

def sub(pai, nome: str, texto: str | None = None):
    el = etree.SubElement(pai, f"{{{NS}}}{nome}")
    if texto is not None:
        el.text = texto
    return el


def montar_dps(prestador: dict, tomador: dict, ambiente: str, numero: int, emissao: datetime,
               descricao: str, valor: Decimal, leiaute: str) -> tuple[etree._Element, str]:
    regras = LEIAUTES_INFO[leiaute]
    nt009 = regras["nt009"]
    doc_prest = prestador["cpf_cnpj"]
    trib = prestador["tributacao"]
    serv = tomador["servico"]
    serie = prestador["dps"]["serie"]
    municipio = prestador["codigo_municipio_ibge"]

    id_dps = (
        "DPS"
        + municipio                                   # município emissor (7)
        + ("1" if len(doc_prest) == 11 else "2")      # tipo de inscrição: 1 = CPF, 2 = CNPJ
        + doc_prest.zfill(14)                         # CPF/CNPJ (14, CPF com zeros à esquerda)
        + serie.zfill(5)                              # série (5)
        + str(numero).zfill(15)                       # número (15)
    )

    raiz = etree.Element(f"{{{NS}}}DPS", nsmap={None: NS}, versao=regras["versao"])
    inf = sub(raiz, "infDPS")
    inf.set("Id", id_dps)

    sub(inf, "tpAmb", AMBIENTES[ambiente]["tpAmb"])
    sub(inf, "dhEmi", emissao.strftime("%Y-%m-%dT%H:%M:%S-03:00"))
    sub(inf, "verAplic", VERSAO_APLICATIVO)
    sub(inf, "serie", serie)
    sub(inf, "nDPS", str(numero))
    sub(inf, "dCompet", emissao.strftime("%Y-%m-%d"))  # competência = data de emissão
    sub(inf, "tpEmit", "1")                            # 1 = prestador
    if nt009:
        sub(inf, "finNFSe", "0")                       # 0 = NFS-e regular
    sub(inf, "cLocEmi", municipio)

    # Prestador (nome e endereço vêm do cadastro nacional, não se informam aqui)
    p = sub(inf, "prest")
    sub(p, tipo_doc(doc_prest), doc_prest)
    if prestador.get("telefone"):
        sub(p, "fone", prestador["telefone"])
    if prestador.get("email"):
        sub(p, "email", prestador["email"])
    reg = sub(p, "regTrib")
    op_sn = str(trib["opcao_simples_nacional"])
    sub(reg, "opSimpNac", op_sn)                                    # 1 não optante, 2 MEI, 3 ME/EPP
    if op_sn == "3":
        sub(reg, "regApTribSN", str(trib["regime_apuracao_simples"]))
    sub(reg, "regEspTrib", str(trib["regime_especial_tributacao"]))  # 0 = nenhum

    # Tomador
    doc_toma = tomador["cpf_cnpj"]
    t = sub(inf, "toma")
    sub(t, tipo_doc(doc_toma), doc_toma)
    sub(t, "xNome", tomador["nome"])
    e = tomador.get("endereco")
    if e:
        end = sub(t, "end")
        nac = sub(end, "endNac")
        sub(nac, "cMun", e["codigo_municipio_ibge"])
        sub(nac, "CEP", e["cep"])
        sub(end, "xLgr", e["logradouro"])
        sub(end, "nro", e["numero"])
        if e.get("complemento"):
            sub(end, "xCpl", e["complemento"])
        sub(end, "xBairro", e["bairro"])
    if tomador.get("telefone"):
        sub(t, "fone", tomador["telefone"])
    if tomador.get("email"):
        sub(t, "email", tomador["email"])

    if regras["indDest"]:
        sub(inf, "indDest", "0")   # 0 = o destinatário é o próprio tomador

    # Serviço
    s = sub(inf, "serv")
    loc = sub(s, "locPrest")
    sub(loc, "cLocPrestacao", municipio)
    c = sub(s, "cServ")
    sub(c, "cTribNac", serv["codigo_tributacao_nacional"])
    if serv.get("codigo_tributacao_municipal"):
        sub(c, "cTribMun", serv["codigo_tributacao_municipal"])
    if nt009:                      # NT 009: a descrição passa a ser o último campo
        sub(c, "cNBS", serv["codigo_nbs"])
        sub(c, "xDescServ", descricao)
    else:
        sub(c, "xDescServ", descricao)
        sub(c, "cNBS", serv["codigo_nbs"])

    # Valores e tributação
    v = sub(inf, "valores")
    vsp = sub(v, "vServPrest")
    sub(vsp, "vServ", f"{valor:.2f}")
    tr = sub(v, "trib")
    tm = sub(tr, "tribMun")
    sub(tm, "tribISSQN", "1")                                   # operação tributável
    sub(tm, "tpRetISSQN", "2" if serv["iss_retido"] else "1")   # 1 = não retido, 2 = retido pelo tomador
    if trib.get("pis_cofins_cst"):
        fed = sub(tr, "tribFed")
        pc = sub(fed, "piscofins")
        sub(pc, "CST", str(trib["pis_cofins_cst"]))                         # 00 = nenhum
        sub(pc, "tpRetPisCofins", str(trib.get("pis_cofins_csll_retencao", "0")))
    tot = sub(tr, "totTrib")
    if op_sn == "3":
        sub(tot, "pTotTribSN", f"{Decimal(str(trib['aliquota_simples_nacional'])):.2f}")
    else:
        sub(tot, "indTotTrib", "0")   # 0 = não informar o valor aproximado dos tributos

    # Grupo IBS/CBS não informado (dispensado até 31/12/2026)
    return raiz, id_dps


def assinar(raiz, id_dps: str, chave, cert) -> etree._Element:
    signer = XMLSigner(
        method=methods.enveloped,
        signature_algorithm="rsa-sha256",
        digest_algorithm="sha256",
        c14n_algorithm="http://www.w3.org/2001/10/xml-exc-c14n#WithComments",
    )
    signer.namespaces = {None: signxml_namespaces.ds}  # a Sefin exige assinatura sem prefixo "ds:"
    return signer.sign(raiz, key=chave, cert=[cert], reference_uri=f"#{id_dps}")


def conferir_assinatura(xml_bytes: bytes, cert) -> None:
    """Confere localmente se a assinatura é válida antes de enviar."""
    from signxml import XMLVerifier
    try:
        XMLVerifier().verify(
            xml_bytes,
            x509_cert=cert.public_bytes(Encoding.PEM).decode(),
            expect_references=1,
        )
    except Exception as exc:
        falha(f"A assinatura gerada não confere: {exc}")


def validar_xsd(xml: etree._Element, leiaute: str) -> None:
    schema = etree.XMLSchema(etree.parse(str(PASTA / "schemas" / leiaute / LEIAUTES_INFO[leiaute]["xsd"])))
    if not schema.validate(xml):
        erros = "\n".join(f"   - linha {e.line}: {e.message}" for e in schema.error_log)
        falha(f"O XML não passou na validação do XSD oficial ({leiaute}):\n{erros}")


def gerar_dps_assinada(prestador, tomador, ambiente, numero, agora, descricao, valor, leiaute,
                       chave, cert) -> tuple[bytes, str]:
    raiz, id_dps = montar_dps(prestador, tomador, ambiente, numero, agora, descricao, valor, leiaute)
    assinado = assinar(raiz, id_dps, chave, cert)
    xml_bytes = etree.tostring(assinado, encoding="utf-8", xml_declaration=True)
    validar_xsd(etree.fromstring(xml_bytes), leiaute)  # valida exatamente os bytes enviados
    conferir_assinatura(xml_bytes, cert)
    return xml_bytes, id_dps


def erro_de_esquema(resp: requests.Response) -> bool:
    """E1235 = falha de esquema XML: a Sefin não registrou nada, pode reenviar em outro leiaute."""
    return resp.status_code == 400 and "E1235" in resp.text


# --------------------------------------------------------------------------- #
# Comunicação com a Sefin Nacional (mTLS)
# --------------------------------------------------------------------------- #

class SessaoMTLS:
    """Grava chave e certificado em PEM numa pasta temporária privada só durante o envio."""

    def __init__(self, chave, cert, cadeia):
        self.chave, self.cert, self.cadeia = chave, cert, cadeia
        self.dir = None

    def __enter__(self) -> requests.Session:
        self.dir = tempfile.mkdtemp(prefix="nfse-")
        os.chmod(self.dir, 0o700)
        cert_pem = self.cert.public_bytes(Encoding.PEM) + b"".join(
            c.public_bytes(Encoding.PEM) for c in self.cadeia
        )
        key_pem = self.chave.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption())
        cert_path, key_path = Path(self.dir, "cert.pem"), Path(self.dir, "key.pem")
        cert_path.write_bytes(cert_pem)
        key_path.write_bytes(key_pem)
        os.chmod(key_path, 0o600)
        s = requests.Session()
        s.cert = (str(cert_path), str(key_path))
        s.headers.update({"Accept": "application/json"})
        return s

    def __exit__(self, *exc):
        if self.dir:
            shutil.rmtree(self.dir, ignore_errors=True)


def baixar_pdf(sessao: requests.Session, url: str, destino: Path,
               tentativas: int = PDF_TENTATIVAS, espera: int = PDF_ESPERA_SEGUNDOS,
               dormir=time.sleep) -> bool:
    """Baixa o DANFSe. A nota chega ao ADN (que gera o PDF) alguns instantes depois de
    autorizada, então um 404 logo após a emissão é normal: espera e tenta de novo."""
    motivo = ""
    try:
        for tentativa in range(1, tentativas + 1):
            try:
                resp = sessao.get(url, timeout=90)
                if resp.status_code == 200 and resp.content[:4] == b"%PDF":
                    destino.write_bytes(resp.content)
                    ok(f"PDF salvo em {destino}")
                    return True
                motivo = f"HTTP {resp.status_code}"
                if resp.status_code in (400, 401, 403):  # não adianta repetir
                    break
            except requests.RequestException as exc:
                motivo = str(exc)
            if tentativa < tentativas:
                aviso(f"PDF ainda não disponível ({motivo}). "
                      f"Nova tentativa em {espera} s ({tentativa + 1}/{tentativas})...")
                dormir(espera)
    except KeyboardInterrupt:
        motivo = "download interrompido"
    aviso(f"Não consegui baixar o PDF ({motivo}). A nota foi emitida normalmente: "
          "baixe o PDF pelo portal (Notas emitidas > PDF) daqui a alguns minutos.")
    return False


def descompactar(b64: str) -> str:
    return gzip.decompress(base64.b64decode(b64)).decode("utf-8")


def mostrar_erros(resp: requests.Response) -> None:
    print(f"      HTTP {resp.status_code}")
    try:
        dados = resp.json()
    except ValueError:
        print("      " + resp.text[:2000])
        return
    erros = dados.get("erros") or dados.get("Erros") or []
    if isinstance(erros, dict):
        erros = [erros]
    if erros:
        for e in erros:
            cod = e.get("Codigo") or e.get("codigo") or ""
            desc = e.get("Descricao") or e.get("descricao") or ""
            comp = e.get("Complemento") or e.get("complemento") or ""
            print(f"      - {cod} {desc} {comp}".rstrip())
    else:
        print("      " + json.dumps(dados, ensure_ascii=False, indent=2)[:3000])


# --------------------------------------------------------------------------- #
# Perguntas interativas (usadas nos assistentes de cadastro)
# --------------------------------------------------------------------------- #

def perguntar(rotulo: str, padrao=None, obrigatorio: bool = True, validar=None) -> str:
    """Pergunta no Terminal. Enter aceita o valor entre colchetes. 'validar' devolve msg de erro."""
    padrao = "" if padrao is None else str(padrao)
    while True:
        sufixo = f" [{padrao}]" if padrao else (" (opcional)" if not obrigatorio else "")
        resp = input(f"      {rotulo}{sufixo}: ").strip()
        if resp == "-" and not obrigatorio:
            return ""
        if not resp:
            resp = padrao
        if not resp:
            if obrigatorio:
                aviso("Campo obrigatório.")
                continue
            return ""
        erro = validar(resp) if validar else None
        if erro:
            aviso(erro)
            continue
        return resp


def confirmar(rotulo: str, padrao: bool = True) -> bool:
    opcoes = "S/n" if padrao else "s/N"
    while True:
        resp = input(f"      {rotulo} [{opcoes}]: ").strip().lower()
        if not resp:
            return padrao
        if resp in ("s", "sim", "y", "yes"):
            return True
        if resp in ("n", "nao", "não", "no"):
            return False


def escolher(rotulo: str, opcoes: dict[str, str], padrao: str | None = None) -> str:
    print(f"      {rotulo}")
    for chave, texto in opcoes.items():
        print(f"        {chave} - {texto}")
    return perguntar("Opção", padrao=padrao,
                     validar=lambda r: None if r in opcoes else "Escolha uma das opções listadas.")


def validar_doc_digitado(texto: str) -> str | None:
    doc = normalizar_doc(texto)
    if len(doc) not in (11, 14):
        return "Informe um CPF (11 dígitos) ou CNPJ (14 caracteres)."
    return None if doc_valido(doc) else f"{tipo_doc(doc)} inválido (dígito verificador não confere)."


def validar_digitos(qtd: int, nome: str):
    def _v(texto: str) -> str | None:
        return None if len(so_digitos(texto)) == qtd else f"{nome} precisa ter {qtd} dígitos."
    return _v


def validar_valor(texto: str) -> str | None:
    v = decimal_ou_none(texto)
    return None if v is not None and v > 0 else "Informe um valor positivo, ex.: 2500.00"


def validar_dia(texto: str) -> str | None:
    return None if texto.isdigit() and 1 <= int(texto) <= 31 else "Informe um dia de 1 a 31."


def validar_email(texto: str) -> str | None:
    return None if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", texto) else "E-mail inválido."


def gerar_apelido(texto: str) -> str:
    sem_acento = unicodedata.normalize("NFKD", texto).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", sem_acento.lower()).strip("-")[:40]


# --------------------------------------------------------------------------- #
# Consultas públicas para preencher cadastros (BrasilAPI e ViaCEP)
# --------------------------------------------------------------------------- #

def consultar_cnpj(cnpj: str) -> dict | None:
    """Dados públicos do CNPJ (Receita Federal) via BrasilAPI. Só o CNPJ é enviado."""
    try:
        r = requests.get(f"https://brasilapi.com.br/api/cnpj/v1/{cnpj}", timeout=20,
                         headers={"User-Agent": USER_AGENT})
        if r.status_code != 200:
            return None
        d = r.json()
    except (requests.RequestException, ValueError):
        return None
    tipo = (d.get("descricao_tipo_de_logradouro") or "").strip()
    logradouro = (d.get("logradouro") or "").strip()
    if tipo and not logradouro.upper().startswith(tipo.upper()):
        logradouro = f"{tipo} {logradouro}"
    return {
        "nome": (d.get("razao_social") or "").strip(),
        "email": (d.get("email") or "").strip().lower(),
        "telefone": so_digitos(d.get("ddd_telefone_1")),
        "simples": bool(d.get("opcao_pelo_simples")),
        "mei": bool(d.get("opcao_pelo_mei")),
        "municipio": f"{d.get('municipio', '')}/{d.get('uf', '')}",
        "endereco": {
            "codigo_municipio_ibge": so_digitos(d.get("codigo_municipio_ibge")),
            "cep": so_digitos(d.get("cep")),
            "logradouro": logradouro,
            "numero": str(d.get("numero") or "").strip(),
            "complemento": re.sub(r"\s+", " ", d.get("complemento") or "").strip(),
            "bairro": (d.get("bairro") or "").strip(),
        },
    }


def consultar_cep(cep: str) -> dict | None:
    """Endereço e código IBGE do município via ViaCEP. Só o CEP é enviado."""
    try:
        r = requests.get(f"https://viacep.com.br/ws/{cep}/json/", timeout=15,
                         headers={"User-Agent": USER_AGENT})
        d = r.json() if r.status_code == 200 else {}
    except (requests.RequestException, ValueError):
        return None
    if not d or d.get("erro"):
        return None
    return {
        "logradouro": d.get("logradouro", ""),
        "bairro": d.get("bairro", ""),
        "codigo_municipio_ibge": d.get("ibge", ""),
        "municipio": f"{d.get('localidade', '')}/{d.get('uf', '')}",
    }


# --------------------------------------------------------------------------- #
# Assistente: prestador (./emitir.sh configurar)
# --------------------------------------------------------------------------- #

def cmd_configurar(args) -> None:
    dados = pasta_dados(args)
    caminho = dados / "prestador.json"
    atual = normalizar_prestador(ler_json(caminho)) if caminho.exists() else {}
    t_atual = atual.get("tributacao", {})

    print("=" * 72)
    print(" Configuração do PRESTADOR (quem emite a nota: você ou sua empresa)")
    print("=" * 72)
    if atual:
        print("  Editando o cadastro atual. Enter mantém o valor entre colchetes;")
        print("  em campos opcionais, digite - para apagar.")
    print("  Dúvidas sobre algum campo? Veja a seção 'Onde encontrar cada dado' no README.\n")

    doc = normalizar_doc(perguntar("CPF ou CNPJ do prestador", atual.get("cpf_cnpj"),
                                   validar=validar_doc_digitado))
    sugestao: dict = {}
    if len(doc) == 14 and doc != atual.get("cpf_cnpj") and confirmar(
            "Buscar os dados públicos do CNPJ na Receita (via BrasilAPI)?"):
        sugestao = consultar_cnpj(doc) or {}
        if sugestao:
            ok(f"Encontrado: {sugestao['nome']} ({sugestao['municipio']})")
        else:
            aviso("Não foi possível consultar agora. Preencha manualmente.")

    nome = perguntar("Razão social / nome (só para exibição)", sugestao.get("nome") or atual.get("razao_social"))
    email = perguntar("E-mail", sugestao.get("email") or atual.get("email"), obrigatorio=False,
                      validar=validar_email)
    telefone = perguntar("Telefone com DDD", sugestao.get("telefone") or atual.get("telefone"),
                         obrigatorio=False)

    municipio = (sugestao.get("endereco", {}).get("codigo_municipio_ibge")
                 or atual.get("codigo_municipio_ibge"))
    if not municipio:
        cep = perguntar("CEP da sede (para descobrir o código IBGE do município)", obrigatorio=False,
                        validar=validar_digitos(8, "O CEP"))
        info = consultar_cep(so_digitos(cep)) if cep else None
        if info:
            ok(f"Município: {info['municipio']} (IBGE {info['codigo_municipio_ibge']})")
            municipio = info["codigo_municipio_ibge"]
    municipio = so_digitos(perguntar("Código IBGE do município da sede (7 dígitos)", municipio,
                                     validar=validar_digitos(7, "O código IBGE")))

    print()
    padrao_sn = t_atual.get("opcao_simples_nacional")
    if not padrao_sn and sugestao:
        padrao_sn = "2" if sugestao.get("mei") else "3" if sugestao.get("simples") else "1"
    op_sn = escolher("Situação perante o Simples Nacional:", OPCOES_SIMPLES, padrao_sn or "3")
    tributacao = {"opcao_simples_nacional": op_sn}
    if op_sn == "3":
        tributacao["regime_apuracao_simples"] = escolher(
            "Regime de apuração dos tributos:", REGIMES_APURACAO_SN,
            t_atual.get("regime_apuracao_simples", "1"))
        print("      A alíquota efetiva do Simples muda conforme o faturamento dos últimos 12 meses.")
        print("      Peça à sua contabilidade ou veja no extrato do PGDAS-D.")
        tributacao["aliquota_simples_nacional"] = str(decimal_ou_none(perguntar(
            "Alíquota do Simples Nacional em % (ex.: 6.00)", t_atual.get("aliquota_simples_nacional"),
            validar=lambda r: None if decimal_ou_none(r) is not None else "Número inválido."
        )).quantize(Decimal("0.01")))
    tributacao["regime_especial_tributacao"] = escolher(
        "Regime especial de tributação municipal:", REGIMES_ESPECIAIS,
        t_atual.get("regime_especial_tributacao", "0"))
    tributacao["pis_cofins_cst"] = t_atual.get("pis_cofins_cst", "00")
    tributacao["pis_cofins_csll_retencao"] = t_atual.get("pis_cofins_csll_retencao", "0")

    print()
    cert_atual = atual.get("certificado", {}).get("arquivo")
    candidatos = sorted((dados / "certificado").glob("*.p*")) if (dados / "certificado").is_dir() else []
    padrao_cert = cert_atual or (str(candidatos[0].relative_to(dados)) if len(candidatos) == 1 else None)
    print("      Certificado digital A1 (arquivo .pfx ou .p12) do prestador.")
    cert_txt = perguntar("Caminho do arquivo", padrao_cert)
    cert_path = Path(cert_txt).expanduser()
    if not cert_path.is_absolute() and not (dados / cert_path).exists():
        cert_path = Path.cwd() / cert_path
    if cert_path.is_absolute() and dados in cert_path.parents and cert_path.exists():
        cert_txt = str(cert_path.relative_to(dados))
    elif cert_path.is_absolute():
        if not cert_path.exists():
            aviso(f"{cert_path} não existe. Você pode corrigir depois em {caminho}.")
            cert_txt = str(cert_path)
        elif dados / "certificado" not in cert_path.parents and confirmar(
                "Copiar o certificado para dados/certificado/ (recomendado)?"):
            destino = dados / "certificado" / cert_path.name
            destino.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(cert_path, destino)
            os.chmod(destino, 0o600)
            cert_txt = str(destino.relative_to(dados))
            ok(f"Copiado para {destino}")
        else:
            cert_txt = str(cert_path)

    serie = perguntar("Série da DPS (sistemas próprios: 1 a 49999)", atual.get("dps", {}).get("serie", "1"),
                      validar=lambda r: None if re.fullmatch(r"\d{1,5}", r) else "Use de 1 a 5 dígitos.")

    prestador = {
        "cpf_cnpj": doc,
        "razao_social": nome,
        "email": email,
        "telefone": so_digitos(telefone),
        "codigo_municipio_ibge": municipio,
        "tributacao": tributacao,
        "certificado": {
            "arquivo": cert_txt,
            "senha_keychain_servico": atual.get("certificado", {}).get("senha_keychain_servico")
            or f"nfse-{doc}",
        },
        "dps": {"serie": serie},
    }
    exigir_sem_problemas(problemas_prestador(normalizar_prestador(dict(prestador))), caminho)
    gravar_json(caminho, prestador)
    print()
    ok(f"Prestador salvo em {caminho}")

    if keyring is not None and confirmar("Guardar a senha do certificado no cofre de senhas do sistema "
                                         "(para não digitar a cada emissão)?"):
        guardar_senha(dados, prestador)
    if not listar_tomadores(dados) and confirmar("Cadastrar o primeiro cliente (tomador) agora?"):
        args.apelido = None
        cmd_tomador(args)


# --------------------------------------------------------------------------- #
# Assistente: tomador (./emitir.sh tomador [apelido])
# --------------------------------------------------------------------------- #

def montar_modelo_descricao(texto: str, com_vencimento: bool) -> str:
    modelo = texto.rstrip(" .") + ". MÊS DE REFERÊNCIA: {mes_referencia}. VALOR: R$ {valor_formatado}"
    if com_vencimento:
        modelo += ". VENCIMENTO: {vencimento}"
    return modelo


def cmd_tomador(args) -> None:
    dados = pasta_dados(args)
    print("=" * 72)
    print(" Cadastro de TOMADOR (o cliente para quem você presta o serviço)")
    print("=" * 72)
    existentes = listar_tomadores(dados)
    if existentes and not args.apelido:
        print("  Já cadastrados: " + ", ".join(a for a, _ in existentes))
        print("  Digite um desses apelidos para editar, ou um novo para cadastrar.\n")

    apelido = gerar_apelido(args.apelido or perguntar(
        "Apelido curto para o cliente (ex.: cliente-exemplo)",
        validar=lambda r: None if gerar_apelido(r) else "Use letras e números."))
    caminho = dados / "tomadores" / f"{apelido}.json"
    atual = normalizar_tomador(ler_json(caminho)) if caminho.exists() else {}
    if atual:
        print(f"  Editando '{apelido}'. Enter mantém o valor entre colchetes;")
        print("  em campos opcionais, digite - para apagar.")

    doc = normalizar_doc(perguntar("CPF ou CNPJ do cliente", atual.get("cpf_cnpj"),
                                   validar=validar_doc_digitado))
    sugestao: dict = {}
    if len(doc) == 14 and doc != atual.get("cpf_cnpj") and confirmar(
            "Buscar razão social e endereço na Receita (via BrasilAPI)?"):
        sugestao = consultar_cnpj(doc) or {}
        if sugestao:
            ok(f"Encontrado: {sugestao['nome']} ({sugestao['municipio']})")
        else:
            aviso("Não foi possível consultar agora. Preencha manualmente.")

    nome = perguntar("Razão social (empresa) ou nome completo (pessoa)",
                     sugestao.get("nome") or atual.get("nome"))

    endereco = None
    if tipo_doc(doc) == "CNPJ" or confirmar("Informar o endereço do cliente?", bool(atual.get("endereco"))):
        e_sug, e_atual = sugestao.get("endereco", {}), atual.get("endereco") or {}

        def padrao(campo):
            return e_sug.get(campo) or e_atual.get(campo)

        cep = so_digitos(perguntar("CEP", padrao("cep"), validar=validar_digitos(8, "O CEP")))
        if cep != padrao("cep") or not padrao("logradouro"):
            info = consultar_cep(cep)
            if info:
                ok(f"CEP de {info['municipio']}")
                e_sug = {**e_sug, **{k: v for k, v in info.items() if v}, "cep": cep}
            else:
                aviso("CEP não encontrado no ViaCEP. Preencha o endereço manualmente.")
        endereco = {
            "codigo_municipio_ibge": so_digitos(perguntar(
                "Código IBGE do município (7 dígitos)", padrao("codigo_municipio_ibge"),
                validar=validar_digitos(7, "O código IBGE"))),
            "cep": cep,
            "logradouro": perguntar("Logradouro (rua, avenida...)", padrao("logradouro")),
            "numero": perguntar("Número (use S/N se não houver)", padrao("numero")),
            "complemento": perguntar("Complemento", padrao("complemento"), obrigatorio=False),
            "bairro": perguntar("Bairro", padrao("bairro")),
        }

    email = perguntar("E-mail do cliente", atual.get("email"), obrigatorio=False, validar=validar_email)
    telefone = so_digitos(perguntar("Telefone do cliente com DDD", atual.get("telefone"), obrigatorio=False))

    s_atual = atual.get("servico", {})
    print("\n      SERVIÇO PADRÃO deste cliente (usado em toda emissão; dá para trocar o valor na hora)")
    print("      Os códigos precisam combinar entre si. Na dúvida, confirme com sua contabilidade.")
    c_nac = so_digitos(perguntar("Código de Tributação Nacional (ex.: 01.07.01)",
                                 s_atual.get("codigo_tributacao_nacional"),
                                 validar=validar_digitos(6, "O código de tributação nacional")))
    c_nbs = so_digitos(perguntar("Código NBS (ex.: 1.1508.00.00)", s_atual.get("codigo_nbs"),
                                 validar=validar_digitos(9, "O código NBS")))
    c_mun = so_digitos(perguntar("Código de Tributação Municipal (3 dígitos, se o município usar)",
                                 s_atual.get("codigo_tributacao_municipal"), obrigatorio=False,
                                 validar=validar_digitos(3, "O código municipal")))
    valor = perguntar("Valor padrão em R$ (vazio = perguntar a cada emissão)",
                      s_atual.get("valor_padrao"), obrigatorio=False, validar=validar_valor)
    dia = perguntar("Dia de vencimento no mês seguinte (vazio = sem vencimento)",
                    s_atual.get("dia_vencimento"), obrigatorio=False, validar=validar_dia)

    modelo = s_atual.get("descricao_modelo")
    if modelo:
        print(f"      Descrição atual: {modelo}")
    if not modelo or not confirmar("Manter essa descrição?"):
        texto = perguntar("Descrição do serviço (ex.: PRESTAÇÃO DE SERVIÇOS DE CONSULTORIA EM TI)")
        if confirmar("Acrescentar ao final o mês de referência, o valor"
                     + (" e o vencimento" if dia else "") + "?"):
            modelo = montar_modelo_descricao(texto, bool(dia))
        else:
            modelo = texto

    print("      Via de regra o ISS NÃO é retido. Há exceções municipais (ex.: prestador e")
    print("      tomador no mesmo município, em algumas cidades). Confirme com sua contabilidade.")
    iss_retido = confirmar("O ISS é retido pelo tomador?", bool(s_atual.get("iss_retido", False)))

    tomador = {"cpf_cnpj": doc, "nome": nome}
    if endereco:
        tomador["endereco"] = endereco
    if email:
        tomador["email"] = email
    if telefone:
        tomador["telefone"] = telefone
    servico = {
        "codigo_tributacao_nacional": c_nac,
        "codigo_tributacao_municipal": c_mun,
        "codigo_nbs": c_nbs,
        "descricao_modelo": modelo,
        "valor_padrao": f"{decimal_ou_none(valor):.2f}" if valor else "",
        "dia_vencimento": int(dia) if dia else None,
        "iss_retido": iss_retido,
    }
    tomador["servico"] = servico
    exigir_sem_problemas(problemas_tomador(normalizar_tomador(json.loads(json.dumps(tomador)))), caminho)
    gravar_json(caminho, tomador)
    print()
    ok(f"Tomador salvo em {caminho}")
    print(f"\n  Para emitir (teste):  ./emitir.sh --tomador {apelido}")
    print(f"  Para emitir (REAL):   ./emitir.sh --producao --tomador {apelido}")


# --------------------------------------------------------------------------- #
# Outros comandos
# --------------------------------------------------------------------------- #

def cmd_tomadores(args) -> None:
    dados = pasta_dados(args)
    lista = listar_tomadores(dados)
    if not lista:
        print("Nenhum tomador cadastrado. Rode ./emitir.sh tomador")
        return
    print(f"Tomadores em {dados / 'tomadores'}:\n")
    for apelido, caminho in lista:
        t = normalizar_tomador(ler_json(caminho))
        valor = t["servico"].get("valor_padrao")
        valor_txt = f"R$ {formatar_reais(Decimal(str(valor)))}" if valor else "valor a cada emissão"
        print(f"  {apelido:<24} {formatar_doc(t['cpf_cnpj']):<20} {t.get('nome', '')[:40]:<40} {valor_txt}")


def guardar_senha(dados: Path, prestador: dict) -> None:
    if keyring is None:
        falha("A biblioteca 'keyring' não está instalada. Rode: pip install -r requirements.txt")
    arquivo = caminho_certificado(dados, prestador)
    while True:
        senha = getpass.getpass("      Senha do certificado A1: ")
        if arquivo.exists() and abrir_pfx(arquivo, senha) is None:
            aviso("Essa senha não abre o certificado. Tente de novo (Ctrl+C cancela).")
            continue
        break
    servico = servico_keyring(prestador)
    try:
        keyring.set_password(servico, CONTA_KEYRING, senha)
    except Exception as exc:
        falha(f"Não foi possível usar o cofre de senhas do sistema: {exc}")
    ok(f"Senha guardada no cofre de senhas do sistema como '{servico}'.")


def cmd_guardar_senha(args) -> None:
    dados = pasta_dados(args)
    guardar_senha(dados, carregar_prestador(dados))


def cmd_verificar(args) -> None:
    dados = pasta_dados(args)
    print(f"Verificando os cadastros em {dados}\n")
    prestador = carregar_prestador(dados)
    ok(f"Prestador: {prestador.get('razao_social', '')} ({formatar_doc(prestador['cpf_cnpj'])})")
    lista = listar_tomadores(dados)
    if not lista:
        aviso("Nenhum tomador cadastrado. Rode ./emitir.sh tomador")
    for apelido, caminho in lista:
        t = carregar_tomador(caminho)
        ok(f"Tomador '{apelido}': {t['nome']} ({formatar_doc(t['cpf_cnpj'])})")
    carregar_certificado(dados, prestador)
    print("\nTudo certo. Próximo passo: ./emitir.sh (teste em homologação).")


def escolher_tomador(dados: Path, apelido: str | None) -> tuple[str, dict]:
    lista = listar_tomadores(dados)
    if not lista:
        falha("Nenhum tomador cadastrado. Rode ./emitir.sh tomador")
    if apelido:
        for a, caminho in lista:
            if a == apelido:
                return a, carregar_tomador(caminho)
        falha(f"Tomador '{apelido}' não encontrado. Cadastrados: " + ", ".join(a for a, _ in lista))
    if len(lista) == 1:
        return lista[0][0], carregar_tomador(lista[0][1])
    print("Para qual cliente é a nota?")
    for i, (a, caminho) in enumerate(lista, 1):
        print(f"  {i} - {a}  ({ler_json(caminho).get('nome', '')})")
    resp = perguntar("Número ou apelido", validar=lambda r: None if (
        r in {a for a, _ in lista} or (r.isdigit() and 1 <= int(r) <= len(lista))) else "Opção inválida.")
    a, caminho = lista[int(resp) - 1] if resp.isdigit() else next(x for x in lista if x[0] == resp)
    return a, carregar_tomador(caminho)


# --------------------------------------------------------------------------- #
# Emissão
# --------------------------------------------------------------------------- #

def cmd_emitir(args) -> None:
    dados = pasta_dados(args)
    if not (dados / "prestador.json").exists() and sys.stdin.isatty():
        print("Parece ser a primeira vez: ainda não há dados do prestador.")
        if confirmar("Configurar agora?"):
            cmd_configurar(args)
            print()
            if not listar_tomadores(dados):
                return
        else:
            return

    ambiente = "producao" if args.producao else "homologacao"
    amb = AMBIENTES[ambiente]
    prestador = carregar_prestador(dados)
    apelido, tomador = escolher_tomador(dados, args.tomador)
    serv = tomador["servico"]

    agora = datetime.now(FUSO_BR) - timedelta(minutes=1)  # margem para diferença de relógio
    mes, ano = interpretar_mes(args.mes, agora.date())

    valor_txt = args.valor or serv.get("valor_padrao")
    if not valor_txt:
        valor_txt = perguntar("Valor do serviço em R$ (ex.: 2500.00)", validar=validar_valor)
    valor = decimal_ou_none(valor_txt)
    if valor is None or valor <= 0:
        falha(f"Valor inválido: {valor_txt!r}. Use, por exemplo, 2500.00")
    valor = valor.quantize(Decimal("0.01"))

    if args.descricao:
        modelo = args.descricao
        if variaveis_do_modelo(modelo) - set(VARIAVEIS_DESCRICAO):
            falha("--descricao usa variável desconhecida. Use: "
                  + ", ".join("{" + v + "}" for v in VARIAVEIS_DESCRICAO))
    else:
        modelo = serv["descricao_modelo"]
    venc = None
    if args.vencimento:
        venc = interpretar_data(args.vencimento)
    elif serv.get("dia_vencimento"):
        venc = vencimento_padrao(mes, ano, int(serv["dia_vencimento"]))
    elif "vencimento" in variaveis_do_modelo(modelo):
        venc = interpretar_data(perguntar("Data de vencimento (DD/MM/AAAA)"))
    descricao = montar_descricao(modelo, mes, ano, valor, venc, agora.date())
    if len(descricao) > 2000:
        falha(f"A descrição tem {len(descricao)} caracteres; o limite da NFS-e é 2000.")

    estado = ler_estado(dados)
    numero = estado[ambiente]["ultimo_numero_dps"] + 1

    print("=" * 72)
    print(f" Emissor NFS-e  |  Ambiente: {amb['nome']}")
    print("=" * 72)

    passo(1, "Conferência dos dados")
    print(f"      Prestador .....: {prestador.get('razao_social', '')} "
          f"({formatar_doc(prestador['cpf_cnpj'])})")
    print(f"      Tomador .......: {tomador['nome']} ({formatar_doc(tomador['cpf_cnpj'])}) [{apelido}]")
    print(f"      Competência ...: {agora:%d/%m/%Y}")
    print(f"      Valor .........: R$ {formatar_reais(valor)}")
    print(f"      Código serviço : {serv['codigo_tributacao_nacional']}"
          + (f" / municipal {serv['codigo_tributacao_municipal']}"
             if serv.get("codigo_tributacao_municipal") else "")
          + f" / NBS {serv['codigo_nbs']}")
    if str(prestador["tributacao"]["opcao_simples_nacional"]) == "3":
        print(f"      Alíquota SN ...: {prestador['tributacao']['aliquota_simples_nacional']}%")
    print(f"      ISS retido ....: {'SIM' if serv['iss_retido'] else 'não'}")
    print(f"      DPS ...........: série {prestador['dps']['serie']}, número {numero}")
    print(f"      Descrição .....: {descricao}")

    if not args.so_gerar:
        alvo = "EMITIR A NOTA REAL" if ambiente == "producao" else "enviar para homologação"
        resp = input(f"\n      Confirma {alvo}? Digite 'sim' para continuar: ")
        if resp.strip().lower() != "sim":
            print("      Cancelado. Nada foi enviado.")
            return

    passo(2, "Abrindo o certificado digital A1")
    chave, cert, cadeia = carregar_certificado(dados, prestador)

    # Leiaute aceito da última vez vem primeiro
    leiautes = list(LEIAUTES_POR_AMBIENTE[ambiente])
    preferido = estado[ambiente].get("leiaute")
    if preferido in leiautes:
        leiautes.remove(preferido)
        leiautes.insert(0, preferido)

    saida = dados / "saida" / ambiente / f"{agora:%Y-%m-%d}_DPS{numero}_{apelido}"
    saida.mkdir(parents=True, exist_ok=True)

    passo(3, "Gerando, assinando e validando o XML da DPS")
    xml_bytes, id_dps = gerar_dps_assinada(prestador, tomador, ambiente, numero, agora, descricao, valor,
                                           leiautes[0], chave, cert)
    (saida / "dps_assinada.xml").write_bytes(xml_bytes)
    ok(f"DPS {id_dps}")
    ok(f"Assinatura digital conferida e XML válido no XSD oficial (leiaute {leiautes[0]})")
    ok(f"Salvo em {saida}/dps_assinada.xml")

    if args.so_gerar:
        print("\n--so-gerar: nada foi enviado.")
        return

    passo(4, f"Enviando para a Sefin Nacional ({amb['sefin']})")
    with SessaoMTLS(chave, cert, cadeia) as sessao:
        for i, leiaute in enumerate(leiautes):
            if i > 0:
                aviso(f"A Sefin recusou o leiaute {leiautes[i - 1]} por esquema (E1235; nada foi "
                      f"registrado). Tentando o leiaute {leiaute}...")
                xml_bytes, id_dps = gerar_dps_assinada(prestador, tomador, ambiente, numero, agora,
                                                       descricao, valor, leiaute, chave, cert)
                (saida / "dps_assinada.xml").write_bytes(xml_bytes)
            payload = {"dpsXmlGZipB64": base64.b64encode(gzip.compress(xml_bytes)).decode("ascii")}
            try:
                r = sessao.post(f"{amb['sefin']}/nfse", json=payload, timeout=90)
            except requests.RequestException as exc:
                falha(
                    f"Falha de comunicação: {exc}\n"
                    f"  A DPS número {numero} pode ou não ter sido processada. Antes de tentar de novo,\n"
                    f"  consulte no portal ({amb['portal']}) se a nota apareceu."
                )
            (saida / f"resposta_{leiaute}.json").write_text(r.text, encoding="utf-8")
            if not erro_de_esquema(r):
                break

        (saida / "resposta.json").write_text(r.text, encoding="utf-8")
        try:
            resposta = r.json()
        except ValueError:
            resposta = {}

        if not resposta.get("chaveAcesso"):
            print("\n✗ A Sefin recusou a DPS:")
            mostrar_erros(r)
            print(f"\n  Resposta completa em {saida}/resposta.json")
            print("  A numeração NÃO foi avançada; corrija e rode de novo.")
            sys.exit(1)

        chave_acesso = resposta["chaveAcesso"]
        estado[ambiente]["ultimo_numero_dps"] = numero
        estado[ambiente]["leiaute"] = leiaute
        gravar_estado(dados, estado)
        ok(f"NFS-e gerada (leiaute {leiaute})! Chave de acesso: {chave_acesso}")
        for alerta in resposta.get("alertas") or []:
            aviso(f"Alerta: {alerta}")

        passo(5, "Salvando o XML da NFS-e")
        if resposta.get("nfseXmlGZipB64"):
            nfse_xml = descompactar(resposta["nfseXmlGZipB64"])
            (saida / "nfse.xml").write_text(nfse_xml, encoding="utf-8")
            m = re.search(r"<nNFSe>(\d+)</nNFSe>", nfse_xml)
            ok(f"NFS-e número {m.group(1) if m else '?'} salva em nfse.xml")

        passo(6, "Baixando o PDF (DANFSe)")
        baixar_pdf(sessao, f"{amb['adn']}/danfse/{chave_acesso}", saida / f"NFSe_{chave_acesso}.pdf")

    print("\n" + "=" * 72)
    print(f" Concluído. Arquivos em: {saida}")
    print(f" Portal para conferir: {amb['portal']}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# Linha de comando
# --------------------------------------------------------------------------- #

def pasta_dados(args) -> Path:
    escolhida = getattr(args, "dados", None) or os.environ.get("NFSE_DADOS")
    return Path(escolhida).expanduser().resolve() if escolhida else PASTA / "dados"


COMANDOS = ("emitir", "configurar", "tomador", "tomadores", "guardar-senha", "verificar")


def criar_parser() -> argparse.ArgumentParser:
    comum = argparse.ArgumentParser(add_help=False)
    comum.add_argument("--dados", metavar="PASTA",
                       help="pasta com os cadastros (padrão: ./dados ou a variável NFSE_DADOS)")

    ap = argparse.ArgumentParser(
        prog="emitir.sh",
        description="Emite NFS-e pela API oficial do Sistema Nacional NFS-e.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "exemplos:\n"
            "  ./emitir.sh configurar            cadastra seus dados (prestador)\n"
            "  ./emitir.sh tomador               cadastra um cliente\n"
            "  ./emitir.sh                       emite em homologação (teste)\n"
            "  ./emitir.sh --producao --tomador cliente-exemplo --mes 11/2026\n"
            "\nAjuda de cada comando: ./emitir.sh <comando> --help"
        ),
    )
    subs = ap.add_subparsers(dest="comando", metavar="comando")

    e = subs.add_parser("emitir", parents=[comum], help="emite uma NFS-e (comando padrão)")
    e.add_argument("--tomador", metavar="APELIDO", help="cliente (padrão: pergunta, se houver mais de um)")
    e.add_argument("--producao", action="store_true", help="emite a nota REAL (sem isso, usa homologação)")
    e.add_argument("--mes", help="mês de referência MM/AAAA (padrão: mês anterior)")
    e.add_argument("--vencimento", help="DD/MM/AAAA (padrão: dia_vencimento do tomador)")
    e.add_argument("--valor", help="valor do serviço, ex.: 2500.00 (padrão: valor_padrao do tomador)")
    e.add_argument("--descricao", help="descrição só desta nota (aceita as mesmas {variáveis})")
    e.add_argument("--so-gerar", action="store_true", help="gera, assina e valida o XML, mas NÃO envia")
    e.set_defaults(func=cmd_emitir)

    subs.add_parser("configurar", parents=[comum],
                    help="cadastra ou edita os dados do prestador (você)").set_defaults(func=cmd_configurar)
    t = subs.add_parser("tomador", parents=[comum], help="cadastra ou edita um cliente (tomador)")
    t.add_argument("apelido", nargs="?", help="apelido do cliente (cria ou edita)")
    t.set_defaults(func=cmd_tomador)
    subs.add_parser("tomadores", parents=[comum],
                    help="lista os clientes cadastrados").set_defaults(func=cmd_tomadores)
    subs.add_parser("guardar-senha", parents=[comum],
                    help="guarda a senha do certificado no cofre do sistema").set_defaults(func=cmd_guardar_senha)
    subs.add_parser("verificar", parents=[comum],
                    help="confere cadastros e certificado sem enviar nada").set_defaults(func=cmd_verificar)
    return ap


def preparar_argv(argv: list[str]) -> list[str]:
    """Sem comando = emitir (ex.: ./emitir.sh --mes 11/2026)."""
    argv = list(argv)
    if not argv or (argv[0] not in COMANDOS and argv[0] not in ("-h", "--help")):
        argv.insert(0, "emitir")
    return argv


def main(argv: list[str] | None = None) -> None:
    args = criar_parser().parse_args(preparar_argv(sys.argv[1:] if argv is None else argv))
    try:
        args.func(args)
    except (KeyboardInterrupt, EOFError, Cancelado):
        print("\n      Cancelado. Nada foi enviado.")
        sys.exit(130)


if __name__ == "__main__":
    main()
