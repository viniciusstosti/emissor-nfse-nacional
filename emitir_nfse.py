#!/usr/bin/env python3
"""
Emissor de NFS-e pela API oficial do Sistema Nacional NFS-e (Sefin Nacional).

Uso típico (no Terminal, dentro desta pasta):

    ./emitir.sh configurar                      # 1x: seus dados (prestador)
    ./emitir.sh tomador                         # 1x por cliente: dados do tomador e do serviço
    ./emitir.sh                                 # emite em homologação (teste), mês anterior
    ./emitir.sh --tomador cliente-exemplo --mes 11/2026 --valor 2500.00
    ./emitir.sh --producao --tomador cliente-exemplo   # emissão REAL (pede confirmação)
    ./emitir.sh danfse dados/saida/homologacao/<pasta> # PDF (DANFSe) de uma nota já emitida

Seus dados ficam na pasta dados/ (fora do Git):
    dados/prestador.json          quem emite (você / sua empresa) e o certificado
    dados/tomadores/<apelido>.json  um arquivo por cliente, com o serviço padrão dele
    dados/estado.json             último número de DPS usado (criado automaticamente)
    dados/saida/                  XML e PDF (DANFSe) de cada nota emitida

O que a emissão faz, em ordem:
  1. Lê o prestador e o tomador escolhido e monta a descrição do mês.
  2. Mostra um resumo para você conferir e pede confirmação.
  3. Abre o certificado A1 (.pfx). A senha vem do cofre de senhas do sistema ou é digitada.
  4. Gera o XML da DPS, assina com o certificado e valida contra o XSD oficial.
  5. Envia para a Sefin Nacional (mTLS com o certificado).
  6. Salva a DPS assinada, a resposta e o XML da NFS-e, e gera o PDF (DANFSe) a partir dele.

O PDF de notas já emitidas sai com: ./emitir.sh danfse <pasta da nota>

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
# DANFSe: o PDF da NFS-e, gerado aqui a partir do nfse.xml
# --------------------------------------------------------------------------- #
# A API de geração do DANFSe ({adn}/danfse/{chave}) foi suspensa em 03/08/2026 e a geração
# passou para os softwares emissores (NT 008 SE/CGNFS-e v1.02, de 14/07/2026). O leiaute
# segue o Anexo I da NT: A4 retrato, página única, medidas em cm a partir do canto superior
# esquerdo, Helvetica (métricas da Arial) e só informações que estão no XML da NFS-e.

URL_CONSULTA_PUBLICA = "https://www.nfse.gov.br/ConsultaPublica/?tpc=1&chave="
# Logomarca oficial (opcional). Sem o arquivo, o cabeçalho escreve "NFS-e" em texto.
LOGO_NFSE = PASTA / "recursos" / "logo-nfse.png"
MARCAS_DANFSE = {"cancelada": "CANCELADA", "substituida": "SUBSTITUÍDA"}

UF_POR_CODIGO_IBGE = {
    "11": "RO", "12": "AC", "13": "AM", "14": "RR", "15": "PA", "16": "AP", "17": "TO",
    "21": "MA", "22": "PI", "23": "CE", "24": "RN", "25": "PB", "26": "PE", "27": "AL",
    "28": "SE", "29": "BA", "31": "MG", "32": "ES", "33": "RJ", "35": "SP", "41": "PR",
    "42": "SC", "43": "RS", "50": "MS", "51": "MT", "52": "GO", "53": "DF",
}

# Descrições dos códigos, conforme os esquemas oficiais (tiposSimples)
DESCRICOES_NFSE = {
    "cStat": {"100": "NFS-e Gerada", "101": "NFS-e de Substituição Gerada",
              "102": "NFS-e de Decisão Judicial", "103": "NFS-e Avulsa", "107": "NFS-e MEI"},
    "tpEmit": {"1": "Prestador", "2": "Tomador", "3": "Intermediário"},
    "finNFSe": {"0": "NFS-e regular"},
    "tpAmb": {"1": "Produção", "2": "Homologação"},
    "ambGer": {"1": "Prefeitura", "2": "Sistema Nacional da NFS-e"},
    "opSimpNac": {"1": "Não Optante", "2": "Optante - Microempreendedor Individual (MEI)",
                  "3": "Optante - Microempresa ou Empresa de Pequeno Porte (ME/EPP)"},
    "regApTribSN": {
        "1": "Regime de apuração dos tributos federais e municipal pelo Simples Nacional",
        "2": "Regime de apuração dos tributos federais pelo SN e ISSQN por fora do SN "
             "conforme respectiva legislação municipal do tributo",
        "3": "Regime de apuração dos tributos federais e municipal por fora do SN conforme "
             "respectivas legislações federal e municipal de cada tributo",
    },
    "regEspTrib": {"0": "Nenhum", "1": "Ato Cooperado (Cooperativa)", "2": "Estimativa",
                   "3": "Microempresa Municipal", "4": "Notário ou Registrador",
                   "5": "Profissional Autônomo", "6": "Sociedade de Profissionais", "9": "Outros"},
    "tribISSQN": {"1": "Operação Tributável", "2": "Imunidade", "3": "Exportação de Serviço",
                  "4": "Não Incidência"},
    "tpImunidade": {
        "0": "Imunidade (tipo não informado na nota de origem)",
        "1": "Patrimônio, renda ou serviços, uns dos outros",
        "2": "Templos de qualquer culto",
        "3": "Patrimônio, renda ou serviços dos partidos políticos, entidades sindicais, "
             "instituições de educação e de assistência social",
        "4": "Livros, jornais, periódicos e o papel destinado a sua impressão",
        "5": "Fonogramas e videofonogramas musicais produzidos no Brasil",
    },
    "tpSusp": {"1": "Exigibilidade Suspensa por Decisão Judicial",
               "2": "Exigibilidade Suspensa por Processo Administrativo"},
    "tpBM": {"1": "Isenção", "2": "Redução da BC em %", "3": "Redução da BC em R$",
             "4": "Alíquota Diferenciada"},
    "tpRetISSQN": {"1": "Não Retido", "2": "Retido pelo Tomador", "3": "Retido pelo Intermediário"},
    "tpRetPisCofins": {
        "0": "PIS/COFINS/CSLL Não Retidos", "1": "PIS/COFINS Retidos",
        "2": "PIS/COFINS Não Retidos", "3": "PIS/COFINS/CSLL Retidos",
        "4": "PIS/COFINS Retidos, CSLL Não Retido", "5": "PIS Retido, COFINS/CSLL Não Retido",
        "6": "COFINS Retido, PIS/CSLL Não Retido", "7": "PIS Não Retido, COFINS/CSLL Retidos",
        "8": "PIS/COFINS Não Retidos, CSLL Retido", "9": "COFINS Não Retido, PIS/CSLL Retidos",
    },
}
# Quais de PIS e COFINS cada tpRetPisCofins retém (o valor retido não é débito próprio)
PIS_COFINS_RETIDOS = {"1": "PC", "3": "PC", "4": "PC", "5": "P", "6": "C", "7": "C", "9": "P"}

_municipios_consultados: dict[str, str | None] = {}


def consultar_municipio_ibge(codigo: str) -> str | None:
    """Nome do município pelo código IBGE (API pública do IBGE). Só o código é enviado."""
    if codigo not in _municipios_consultados:
        nome = None
        try:
            r = requests.get(
                f"https://servicodados.ibge.gov.br/api/v1/localidades/municipios/{codigo}",
                timeout=10, headers={"User-Agent": USER_AGENT})
            if r.status_code == 200:
                dados = r.json()
                nome = dados.get("nome") if isinstance(dados, dict) else None
        except (requests.RequestException, ValueError):
            nome = None
        _municipios_consultados[codigo] = nome
    return _municipios_consultados[codigo]


def _no(pai, caminho: str):
    """Elemento no caminho relativo (tags separadas por /), ou None."""
    if pai is None:
        return None
    return pai.find("/".join(f"{{{NS}}}{p}" for p in caminho.split("/")))


def _tx(pai, caminho: str) -> str:
    no = _no(pai, caminho)
    return (no.text or "").strip() if no is not None else ""


def _busca(pai, tag: str):
    """Primeiro descendente com a tag (o lugar de alguns campos mudou entre leiautes)."""
    return None if pai is None else pai.find(f".//{{{NS}}}{tag}")


def _btx(pai, tag: str) -> str:
    no = _busca(pai, tag)
    return (no.text or "").strip() if no is not None else ""


def _traco(texto) -> str:
    texto = str(texto or "").strip()
    return texto if texto else "-"


def _data_br(texto: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})", texto or "")
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)}" if m else _traco(texto)


def _data_hora_br(texto: str) -> str:
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}:\d{2}:\d{2})", texto or "")
    return f"{m.group(3)}/{m.group(2)}/{m.group(1)} {m.group(4)}" if m else _traco(texto)


def _reais(texto) -> str:
    valor = decimal_ou_none(texto) if not isinstance(texto, Decimal) else texto
    return "-" if valor is None else f"R$ {formatar_reais(valor.quantize(Decimal('0.01')))}"


def _soma(*textos) -> Decimal | None:
    valores = [decimal_ou_none(t) for t in textos if t]
    valores = [v for v in valores if v is not None]
    return sum(valores, Decimal("0")) if valores else None


def _pct(texto: str) -> str:
    valor = decimal_ou_none(texto)
    return "-" if valor is None else f"{formatar_reais(valor.quantize(Decimal('0.01')))}%"


def _cep_br(cep: str) -> str:
    if cep.isdigit() and len(cep) in (7, 8):  # a Sefin às vezes devolve o CEP sem o zero inicial
        cep = cep.zfill(8)
        return f"{cep[:2]}.{cep[2:5]}-{cep[5:]}"
    return _traco(cep)


def _fone_br(fone: str) -> str:
    d = so_digitos(fone)
    if len(d) in (10, 11) and d == fone:
        return f"({d[:2]}) {d[2:-4]}-{d[-4:]}"
    return _traco(fone)


def _cod_trib_nac(codigo: str) -> str:
    return f"{codigo[:2]}.{codigo[2:4]}.{codigo[4:]}" if len(codigo) == 6 else codigo


def _nbs(codigo: str) -> str:
    return f"{codigo[0]}.{codigo[1:5]}.{codigo[5:7]}.{codigo[7:]}" if len(codigo) == 9 else codigo


def _juntar(*partes, sep: str = " / ") -> str:
    partes = [p for p in partes if p and p != "-"]
    return sep.join(partes) if partes else "-"


def _descricao(campo: str, codigo: str) -> str:
    if not codigo:
        return "-"
    return DESCRICOES_NFSE.get(campo, {}).get(codigo, codigo)


def _doc_pessoa(no) -> str:
    for tag in ("CNPJ", "CPF"):
        valor = _tx(no, tag)
        if valor:
            return formatar_doc(valor)
    return _traco(_tx(no, "NIF") or ("NIF não informado" if _tx(no, "cNaoNIF") else ""))


def _pessoa(no, municipio, emitente=None) -> dict:
    """Campos de um bloco de pessoa (prestador, tomador, destinatário, intermediário).
    'emitente' (infNFSe/emit) completa o prestador quando ele mesmo emitiu a DPS, porque
    nesse caso a DPS não repete nome e endereço."""
    end = _no(no, "end")
    nac, ext = _no(end, "endNac"), _no(end, "endExt")
    em_end = _no(emitente, "enderNac")
    if end is None and em_end is not None:
        end, nac = em_end, em_end

    def campo(tag):
        return _tx(no, tag) or _tx(emitente, tag)

    if ext is not None:
        mun_uf = _juntar(_tx(ext, "xCidade"), _tx(ext, "xEstProvReg"), _tx(ext, "cPais"))
        ibge_cep = _juntar("-", _tx(ext, "cEndPost"))
    elif nac is not None:
        cmun = _tx(nac, "cMun")
        uf = _tx(nac, "UF") or UF_POR_CODIGO_IBGE.get(cmun[:2], "")
        mun_uf = _juntar(municipio(cmun), uf)
        ibge_cep = _juntar(cmun, _cep_br(_tx(nac, "CEP")))
    else:
        mun_uf = ibge_cep = "-"
    doc = _doc_pessoa(no) if no is not None else "-"
    if doc == "-" and emitente is not None:
        doc = _doc_pessoa(emitente)
    return {
        "doc": doc,
        "im": _traco(campo("IM")),
        "fone": _fone_br(campo("fone")),
        "nome": _traco(campo("xNome")),
        "municipio": mun_uf,
        "ibge_cep": ibge_cep,
        "endereco": _juntar(*(_tx(end, t) for t in ("xLgr", "nro", "xCpl", "xBairro")), sep=", "),
        "email": _traco(campo("email")),
    }


def dados_danfse(xml: bytes, consultar_municipio=None) -> dict:
    """Lê o XML da NFS-e e devolve, já formatado, tudo o que o DANFSe mostra.
    consultar_municipio(código IBGE) -> nome; o padrão consulta o IBGE só para os códigos
    cujo nome não está no próprio XML."""
    consultar_municipio = consultar_municipio or consultar_municipio_ibge
    parser = etree.XMLParser(resolve_entities=False, no_network=True, remove_blank_text=True)
    raiz = etree.fromstring(xml, parser)
    inf = raiz if etree.QName(raiz).localname == "infNFSe" else _no(raiz, "infNFSe")
    if inf is None:
        raise ValueError("o arquivo não é o XML de uma NFS-e (falta o grupo infNFSe)")
    dps = _no(inf, "DPS/infDPS")
    if dps is None:
        raise ValueError("o XML da NFS-e não traz a DPS (infDPS)")
    emit = _no(inf, "emit")
    prest, toma, interm = _no(dps, "prest"), _no(dps, "toma"), _no(dps, "interm")
    serv, valores = _no(dps, "serv"), _no(dps, "valores")
    trib_mun, trib_fed = _no(valores, "trib/tribMun"), _no(valores, "trib/tribFed")
    piscofins = _no(trib_fed, "piscofins")
    ibscbs_dps = _busca(dps, "IBSCBS")
    ibscbs = _no(inf, "IBSCBS")
    v_ibs = _no(ibscbs, "valores")
    tot = _no(ibscbs, "totCIBS")
    vnf = _no(inf, "valores")

    # Nomes de município que o próprio XML já traz; os demais vêm da consulta ao IBGE
    conhecidos = {}
    for cod, nome in ((_tx(dps, "cLocEmi"), _tx(inf, "xLocEmi")),
                      (_tx(serv, "locPrest/cLocPrestacao"), _tx(inf, "xLocPrestacao")),
                      (_tx(inf, "cLocIncid"), _tx(inf, "xLocIncid")),
                      (_tx(ibscbs, "cLocalidadeIncid"), _tx(ibscbs, "xLocalidadeIncid"))):
        if cod and nome:
            conhecidos[cod] = nome

    def municipio(codigo: str) -> str:
        if not codigo:
            return "-"
        if codigo not in conhecidos:
            conhecidos[codigo] = consultar_municipio(codigo) or ""
        return conhecidos.get(codigo) or codigo

    def uf(codigo: str) -> str:
        return UF_POR_CODIGO_IBGE.get(codigo[:2], "") if codigo else ""

    id_nfse = inf.get("Id") or ""
    chave = id_nfse[3:] if id_nfse.startswith("NFS") else id_nfse
    tp_amb = _tx(dps, "tpAmb")
    c_trib_nac = _tx(serv, "cServ/cTribNac")
    dest = _busca(dps, "dest")
    ind_dest = _btx(dps, "indDest")

    def com_pais(local: str, codigo: str, pais: str) -> str:
        """Município / UF / País; o país só aparece se estiver no XML (senão, traço)."""
        return f"{_juntar(local, uf(codigo))} / {pais or '-'}"

    # Destinatário: bloco próprio, "é o próprio tomador" (só com indDest = 0 no XML) ou
    # "não identificado" (notas 2 e 3 do item 2.4.5)
    if dest is not None:
        destinatario = _pessoa(dest, municipio)
    elif toma is not None and ind_dest == "0":
        destinatario = "O DESTINATÁRIO É O PRÓPRIO TOMADOR/ADQUIRENTE DA OPERAÇÃO"
    else:
        destinatario = "DESTINATÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e"

    # Tributação federal (PIS/COFINS: o que é retido entra em "Contribuições Sociais - Retidas")
    tp_ret = _tx(piscofins, "tpRetPisCofins")
    retidos = PIS_COFINS_RETIDOS.get(tp_ret, "")
    v_pis, v_cofins = _tx(piscofins, "vPis"), _tx(piscofins, "vCofins")
    contrib_retidas = _soma(_tx(trib_fed, "vRetCSLL"),
                            v_pis if "P" in retidos else "", v_cofins if "C" in retidos else "")

    def debito_proprio(valor: str, letra: str) -> str:
        if letra in retidos:
            return _reais("0")
        return _reais(valor)

    # Totais aproximados dos tributos (Lei 12.741/2012), sempre presentes (nota 10)
    tot_trib = _no(valores, "trib/totTrib")
    if _no(tot_trib, "vTotTrib") is not None:
        t = _no(tot_trib, "vTotTrib")
        totais = (f"Federais: {_reais(_tx(t, 'vTotTribFed'))}; Estaduais: {_reais(_tx(t, 'vTotTribEst'))}; "
                  f"Municipais: {_reais(_tx(t, 'vTotTribMun'))}")
    elif _no(tot_trib, "pTotTrib") is not None:
        t = _no(tot_trib, "pTotTrib")
        totais = (f"Federais: {_pct(_tx(t, 'pTotTribFed'))}; Estaduais: {_pct(_tx(t, 'pTotTribEst'))}; "
                  f"Municipais: {_pct(_tx(t, 'pTotTribMun'))}")
    elif _tx(tot_trib, "pTotTribSN"):
        totais = f"Simples Nacional: {_pct(_tx(tot_trib, 'pTotTribSN'))}"
    else:
        totais = "Federais: -; Estaduais: -; Municipais: -"
    totais = "Totais Aproximados dos Tributos cfe. Lei nº 12.741/2012: " + totais

    info_compl = _no(serv, "infoCompl")
    obra, evento = _no(serv, "obra"), _no(serv, "atvEvento")
    itens_ped = [(i.text or "").strip() for i in info_compl.iter(f"{{{NS}}}xItemPed")] \
        if info_compl is not None else []
    complementares = [
        ("Inf. Cont.", _tx(info_compl, "xInfComp")),
        ("NFS-e Subst.", _tx(dps, "subst/chSubstda")),
        ("Doc. Ref.", _tx(info_compl, "docRef")),
        ("Cod. Obra", _tx(obra, "cObra")),
        ("Insc. Imob.", _btx(dps, "inscImobFisc")),
        ("Cod. Evt.", _tx(evento, "idAtvEvt")),
        ("Doc. Tec.", _tx(info_compl, "idDocTec")),
        ("Núm. Ped.", _tx(info_compl, "xPed")),
        ("Item Ped.", ", ".join(i for i in itens_ped if i)),
        ("Inf. A. T. Mun.", _tx(inf, "xOutInf")),
    ]
    complementares = " | ".join(f"{rotulo}: {texto}" for rotulo, texto in complementares if texto)

    c_loc_prest = _tx(serv, "locPrest/cLocPrestacao")
    c_loc_incid = _tx(inf, "cLocIncid")
    c_loc_ibscbs = _tx(ibscbs, "cLocalidadeIncid")
    v_ded_red = _tx(valores, "vDedRed/vDR") or (
        str(_soma(_tx(vnf, "vCalcDR"), _btx(ibscbs, "vCalcReeRepRes")) or ""))
    exclusoes = _soma(_tx(valores, "vDescCondIncond/vDescIncond"), _btx(ibscbs, "vCalcReeRepRes"),
                      _tx(vnf, "vISSQN"), v_pis, v_cofins) if ibscbs is not None else None
    total_ibscbs = _soma(_tx(tot, "gIBS/vIBSTot"), _tx(tot, "gCBS/vCBS"))
    competencia = _tx(dps, "dCompet")

    return {
        "chave": chave,
        "homologacao": tp_amb == "2",
        "municipio_emissor": (None if c_trib_nac[:2] == "99" else
                              _juntar(_tx(inf, "xLocEmi"),
                                      _tx(emit, "enderNac/UF") or uf(_tx(dps, "cLocEmi")))),
        "ambiente_gerador": _descricao("ambGer", _tx(inf, "ambGer")),
        "tipo_ambiente": _descricao("tpAmb", tp_amb),
        "numero": _traco(_tx(inf, "nNFSe")),
        "competencia": _data_br(competencia),
        "emissao_nfse": _data_hora_br(_tx(inf, "dhProc")),
        "numero_dps": _traco(_tx(dps, "nDPS")),
        "serie_dps": _traco(_tx(dps, "serie")),
        "emissao_dps": _data_hora_br(_tx(dps, "dhEmi")),
        "emitente": _descricao("tpEmit", _tx(dps, "tpEmit")),
        "situacao": _descricao("cStat", _tx(inf, "cStat")),
        "finalidade": _descricao("finNFSe", _btx(dps, "finNFSe")),
        "prestador": dict(
            _pessoa(prest, municipio, emit if _tx(dps, "tpEmit") in ("", "1") else None),
            simples=_descricao("opSimpNac", _tx(prest, "regTrib/opSimpNac")),
            regime_sn=_descricao("regApTribSN", _tx(prest, "regTrib/regApTribSN")),
        ),
        "tomador": (_pessoa(toma, municipio) if toma is not None
                    else "TOMADOR/ADQUIRENTE DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e"),
        "destinatario": destinatario,
        "intermediario": (_pessoa(interm, municipio) if interm is not None
                          else "INTERMEDIÁRIO DA OPERAÇÃO NÃO IDENTIFICADO NA NFS-e"),
        "servico": {
            "codigo": _juntar(_cod_trib_nac(c_trib_nac), _tx(serv, "cServ/cTribMun")),
            "nbs": _traco(_nbs(_tx(serv, "cServ/cNBS"))),
            "local": com_pais(_tx(inf, "xLocPrestacao"), c_loc_prest,
                              _tx(serv, "locPrest/cPaisPrestacao")),
            "descricao_codigo": _tx(inf, "xTribMun") or _tx(inf, "xTribNac") or "-",
            "descricao": _traco(_tx(serv, "cServ/xDescServ")),
        },
        "issqn": None if trib_mun is None else {
            "tributacao": _descricao("tribISSQN", _tx(trib_mun, "tribISSQN")),
            "incidencia": com_pais(_tx(inf, "xLocIncid"), c_loc_incid, _tx(trib_mun, "cPaisResult")),
            "regime_especial": _descricao("regEspTrib", _tx(prest, "regTrib/regEspTrib")),
            "imunidade": _descricao("tpImunidade", _tx(trib_mun, "tpImunidade")),
            "suspensao": _descricao("tpSusp", _tx(trib_mun, "exigSusp/tpSusp")),
            "processo": _traco(_tx(trib_mun, "exigSusp/nProcesso")),
            "beneficio": _descricao("tpBM", _tx(vnf, "tpBM")),
            "calculo_bm": _reais(_tx(vnf, "vCalcBM") or _tx(trib_mun, "BM/vRedBCBM")),
            "deducoes": _reais(v_ded_red),
            "desconto_incond": _reais(_tx(valores, "vDescCondIncond/vDescIncond")),
            "bc": _reais(_tx(vnf, "vBC")),
            "aliquota": _pct(_tx(vnf, "pAliqAplic")),
            "retencao": _descricao("tpRetISSQN", _tx(trib_mun, "tpRetISSQN")),
            "issqn": _reais(_tx(vnf, "vISSQN")),
        },
        "federal": {
            "irrf": _reais(_tx(trib_fed, "vRetIRRF")),
            "cp": _reais(_tx(trib_fed, "vRetCP")),
            "contrib_retidas": _reais(contrib_retidas),
            # nota 6: PIS/COFINS de apuração própria só até a competência de 2026
            "pis_cofins": (competencia[:4] or "0000") <= "2026",
            "pis": debito_proprio(v_pis, "P"),
            "cofins": debito_proprio(v_cofins, "C"),
            "descricao_contrib": _descricao("tpRetPisCofins", tp_ret),
        },
        "ibscbs": {
            "cst": _juntar(_btx(ibscbs_dps, "CST"), _btx(ibscbs_dps, "cClassTrib")),
            "operacao": _juntar(_tx(ibscbs_dps, "cIndOp"), c_loc_ibscbs,
                                _tx(ibscbs, "xLocalidadeIncid"), uf(c_loc_ibscbs)),
            "exclusoes": _reais(exclusoes),
            "bc": _reais(_tx(v_ibs, "vBC")),
            "red_aliquota": _juntar(_pct(_tx(v_ibs, "uf/pRedAliqUF")), _pct(_tx(v_ibs, "mun/pRedAliqMun")),
                                    _pct(_tx(v_ibs, "fed/pRedAliqCBS"))),
            "aliquota_ibs": _juntar(_pct(_tx(v_ibs, "uf/pIBSUF")), _pct(_tx(v_ibs, "mun/pIBSMun"))),
            "efetiva_mun": _pct(_tx(v_ibs, "mun/pAliqEfetMun")),
            "valor_mun": _reais(_tx(tot, "gIBS/gIBSMunTot/vIBSMun")),
            "efetiva_uf": _pct(_tx(v_ibs, "uf/pAliqEfetUF")),
            "valor_uf": _reais(_tx(tot, "gIBS/gIBSUFTot/vIBSUF")),
            "valor_ibs": _reais(_tx(tot, "gIBS/vIBSTot")),
            "aliquota_cbs": _pct(_tx(v_ibs, "fed/pCBS")),
            "efetiva_cbs": _pct(_tx(v_ibs, "fed/pAliqEfetCBS")),
            "valor_cbs": _reais(_tx(tot, "gCBS/vCBS")),
        },
        "totais": {
            "servico": _reais(_tx(valores, "vServPrest/vServ")),
            "desconto_incond": _reais(_tx(valores, "vDescCondIncond/vDescIncond")),
            "desconto_cond": _reais(_tx(valores, "vDescCondIncond/vDescCond")),
            "retencoes": _reais(_tx(vnf, "vTotalRet")),
            "liquido": _reais(_tx(vnf, "vLiq")),
            "ibscbs": _reais(total_ibscbs),
            "liquido_ibscbs": _reais(_tx(tot, "vTotNF")),
        },
        "complementares": complementares,
        "totais_tributos": totais,
    }


class _FolhaDanfse:
    """Desenha no canvas do reportlab com medidas em cm a partir do topo da página."""

    BORDA_X, LARGURA = 0.30, 20.40
    COLUNAS = (0.30, 5.41, 10.51, 15.62)
    LINHA = 0.645        # altura de uma linha dos blocos (0,63 cm + espaço entre linhas)
    LINHA_ID = 0.69      # linhas dos dados da NFS-e e do valor total (0,67 cm)
    CINZA = 0.95         # sombreamento de 5%
    ENTRELINHA = 0.30    # texto de 7 pt

    def __init__(self, canvas, altura_pagina_cm: float):
        from reportlab.lib.units import cm
        from reportlab.pdfbase.pdfmetrics import stringWidth
        self.c, self.cm, self.largura_texto = canvas, cm, stringWidth
        self.h = altura_pagina_cm

    def y(self, topo: float) -> float:
        return (self.h - topo) * self.cm

    def texto(self, x, topo, texto, fonte="Helvetica", tam=7.0, cor=(0, 0, 0), centro=None,
              direita=None):
        self.c.setFont(fonte, tam)
        self.c.setFillColorRGB(*cor)
        if centro is not None:
            self.c.drawCentredString(centro * self.cm, self.y(topo), texto)
        elif direita is not None:
            self.c.drawRightString(direita * self.cm, self.y(topo), texto)
        else:
            self.c.drawString(x * self.cm, self.y(topo), texto)

    def cabe(self, texto: str, largura_cm: float, fonte="Helvetica", tam=7.0) -> str:
        """Corta o texto com reticências para caber na largura (item 2.1 da NT)."""
        texto = " ".join(str(texto).split())
        limite = largura_cm * self.cm - 2
        if self.largura_texto(texto, fonte, tam) <= limite:
            return texto
        while texto and self.largura_texto(texto + "...", fonte, tam) > limite:
            texto = texto[:-1]
        return texto.rstrip() + "..."

    def quebrar(self, texto: str, largura_cm: float, tam=7.0) -> list[str]:
        from reportlab.lib.utils import simpleSplit
        linhas = []
        for paragrafo in str(texto).splitlines() or [""]:
            linhas += simpleSplit(paragrafo, "Helvetica", tam, largura_cm * self.cm - 2) or [""]
        return linhas

    def caixa(self, x, topo, largura, altura, cinza=False, borda=0.0):
        self.c.setFillGray(self.CINZA if cinza else 1)
        self.c.setLineWidth(borda or 0.5)
        self.c.rect(x * self.cm, self.y(topo + altura), largura * self.cm, altura * self.cm,
                    stroke=1 if borda else 0, fill=1 if cinza else 0)

    def linha_h(self, topo):
        self.c.setLineWidth(0.5)
        self.c.setStrokeGray(0)
        self.c.line(self.BORDA_X * self.cm, self.y(topo),
                    (self.BORDA_X + self.LARGURA) * self.cm, self.y(topo))

    def largura_celula(self, coluna: int, colunas: int) -> float:
        fim = coluna + colunas
        direita = self.COLUNAS[fim] if fim < len(self.COLUNAS) else self.BORDA_X + self.LARGURA
        return direita - self.COLUNAS[coluna] - 0.10

    def celula(self, topo, coluna, rotulo, valor, colunas=1, altura=None, rotulo_id=False,
               cinza=False):
        altura = altura or self.LINHA
        x = self.COLUNAS[coluna]
        largura = self.largura_celula(coluna, colunas)
        if cinza:
            self.caixa(x, topo, largura + 0.10, altura, cinza=True)
        fonte_rotulo, tam_rotulo = ("Helvetica-Bold", 7.0) if rotulo_id else ("Helvetica-Bold", 6.0)
        self.texto(x + 0.08, topo + 0.24, self.cabe(rotulo, largura, fonte_rotulo, tam_rotulo),
                   fonte_rotulo, tam_rotulo)
        if valor is not None:
            self.texto(x + 0.08, topo + 0.53, self.cabe(valor, largura))

    def titulo_bloco(self, topo, titulo, altura=None):
        altura = altura or self.LINHA
        self.caixa(self.COLUNAS[0], topo, self.COLUNAS[1] - self.COLUNAS[0], altura, cinza=True)
        self.texto(self.COLUNAS[0] + 0.08, topo + 0.38, titulo.upper(), "Helvetica-Bold", 7.0)

    def bloco_suprimido(self, topo, mensagem) -> float:
        """Bloco sem dados: uma faixa de 0,32 cm com a mensagem centralizada."""
        self.linha_h(topo)
        self.texto(0, topo + 0.24, mensagem, "Helvetica", 6.0,
                   centro=self.BORDA_X + self.LARGURA / 2)
        return topo + 0.32


def _bloco_pessoa(f: _FolhaDanfse, topo: float, titulo: str, p, com_im=True,
                  extra_linha=None) -> float:
    if isinstance(p, str):
        return f.bloco_suprimido(topo, p)
    f.linha_h(topo)
    f.titulo_bloco(topo, titulo)
    f.celula(topo, 1, "CNPJ / CPF / NIF", p["doc"])
    if com_im:
        f.celula(topo, 2, "Indicador Municipal (Inscrição)", p["im"])
    f.celula(topo, 3, "Telefone", p["fone"])
    topo += f.LINHA
    f.celula(topo, 0, "Nome / Nome Empresarial", p["nome"], colunas=2)
    f.celula(topo, 2, "Município / Sigla UF", p["municipio"])
    f.celula(topo, 3, "Código IBGE / CEP", p["ibge_cep"])
    topo += f.LINHA
    f.celula(topo, 0, "Endereço", p["endereco"], colunas=2)
    f.celula(topo, 2, "E-mail", p["email"], colunas=2)
    topo += f.LINHA
    if extra_linha:
        extra_linha(topo)
        topo += f.LINHA
    return topo


def desenhar_danfse(d: dict, destino: Path, marca: str | None = None) -> None:
    """Gera o PDF do DANFSe (uma página A4 retrato) com os dados de dados_danfse()."""
    try:
        from reportlab.graphics import renderPDF
        from reportlab.graphics.barcode.qr import QrCodeWidget
        from reportlab.graphics.shapes import Drawing
        from reportlab.lib.pagesizes import A4
        from reportlab.pdfgen import canvas as rl_canvas
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("biblioteca reportlab ausente; rode pelo ./emitir.sh ou "
                           "pip install -r requirements.txt") from exc

    c = rl_canvas.Canvas(str(destino), pagesize=A4, pageCompression=0, invariant=1)
    c.setTitle(f"DANFSe {d['chave']}")
    c.setSubject("Documento Auxiliar da NFS-e (NT 008 SE/CGNFS-e)")
    c.setCreator(VERSAO_APLICATIVO)
    f = _FolhaDanfse(c, 29.7)
    cm = f.cm
    x0, larg = f.BORDA_X, f.LARGURA
    base = 29.7 - 0.30

    # Cabeçalho (2.4.3): logomarca, título ao centro, município e ambiente à direita
    topo = 0.30
    f.caixa(x0, topo, larg, 1.16, cinza=True)
    if LOGO_NFSE.exists():
        c.drawImage(str(LOGO_NFSE), 0.49 * cm, f.y(0.44 + 0.85), 4.00 * cm, 0.85 * cm,
                    preserveAspectRatio=True, anchor="w", mask="auto")
    else:
        f.texto(0.55, 0.95, "NFS-e", "Helvetica-Bold", 18, cor=(0.0, 0.45, 0.25))
        f.texto(2.45, 0.78, "Nota Fiscal de", "Helvetica", 6.5, cor=(0.35, 0.35, 0.35))
        f.texto(2.45, 1.03, "Serviço Eletrônica", "Helvetica", 6.5, cor=(0.35, 0.35, 0.35))
    meio = 5.41 + 10.19 / 2
    f.texto(0, 0.66, "DANFSe v2.0", "Helvetica-Bold", 9, centro=meio)
    f.texto(0, 1.00, "Documento Auxiliar da NFS-e", "Helvetica-Bold", 9, centro=meio)
    if d["homologacao"]:
        f.texto(0, 1.36, "NFS-e SEM VALIDADE JURÍDICA", "Helvetica-Bold", 9, cor=(1, 0, 0), centro=meio)
    if d["municipio_emissor"]:
        f.texto(15.70, 0.62, f.cabe(f"Município: {d['municipio_emissor']}", 4.95, tam=8), tam=8)
    f.texto(15.70, 0.97 + 0.12, f.cabe(f"Ambiente Gerador: {d['ambiente_gerador']}", 4.95, tam=6), tam=6)
    f.texto(15.70, 1.22 + 0.12, f"Tipo de Ambiente: {d['tipo_ambiente']}", tam=6)

    # Dados da NFS-e (2.1.2) com o QR Code à direita
    topo = 1.48
    f.linha_h(topo)
    f.celula(topo, 0, "CHAVE DE ACESSO DA NFS-E", d["chave"], colunas=3, rotulo_id=True)
    topo += 0.79
    linhas_id = (
        (("NÚMERO DA NFS-E", d["numero"]), ("COMPETÊNCIA DA NFS-E", d["competencia"]),
         ("DATA E HORA DA EMISSÃO DA NFS-E", d["emissao_nfse"])),
        (("NÚMERO DA DPS", d["numero_dps"]), ("SÉRIE DA DPS", d["serie_dps"]),
         ("DATA E HORA DA EMISSÃO DA DPS", d["emissao_dps"])),
        (("EMITENTE DA NFS-E", d["emitente"]), ("SITUAÇÃO DA NFS-E", d["situacao"]),
         ("FINALIDADE", d["finalidade"])),
    )
    for i, linha in enumerate(linhas_id):
        for col, (rotulo, valor) in enumerate(linha):
            f.celula(topo, col, rotulo, valor, altura=f.LINHA_ID, rotulo_id=True,
                     cinza=(i == 2 and col == 0))
        topo += f.LINHA_ID
    qr = QrCodeWidget(URL_CONSULTA_PUBLICA + d["chave"], barLevel="M")
    x1, y1, x2, y2 = qr.getBounds()
    lado = 1.60 * cm
    desenho = Drawing(lado, lado, transform=[lado / (x2 - x1), 0, 0, lado / (y2 - y1), 0, 0])
    desenho.add(qr)
    renderPDF.draw(desenho, c, 17.44 * cm, f.y(1.63 + 1.60))
    for i, frase in enumerate(("A autenticidade desta NFS-e pode ser verificada",
                               "pela leitura deste código QR ou pela consulta da",
                               "chave de acesso no portal nacional da NFS-e")):
        f.texto(0, 3.50 + i * 0.25, frase, tam=6, centro=15.80 + 4.72 / 2)
    topo = 4.34

    # Prestador, tomador, destinatário e intermediário (2.1.3 a 2.1.6)
    p = d["prestador"]

    def linha_simples(t):
        f.celula(t, 0, "Simples Nacional na Data de Competência", p["simples"])
        f.celula(t, 1, "Regime de Apuração Tributária pelo SN", p["regime_sn"], colunas=3)

    topo = _bloco_pessoa(f, topo, "Prestador / Fornecedor", p, extra_linha=linha_simples)
    topo = _bloco_pessoa(f, topo, "Tomador / Adquirente", d["tomador"])
    topo = _bloco_pessoa(f, topo, "Destinatário da Operação", d["destinatario"], com_im=False)
    topo = _bloco_pessoa(f, topo, "Intermediário da Operação", d["intermediario"])

    # Serviço prestado (2.1.7): a altura da descrição depende do espaço que sobra
    s = d["servico"]
    f.linha_h(topo)
    f.titulo_bloco(topo, "Serviço Prestado")
    f.celula(topo, 1, "Código de Tributação Nacional / Municipal", s["codigo"])
    f.celula(topo, 2, "Código da NBS", s["nbs"])
    f.celula(topo, 3, "Local da Prestação / Sigla UF / País", s["local"])
    topo += f.LINHA
    f.texto(x0 + 0.08, topo + 0.26, f.cabe(s["descricao_codigo"], larg - 0.2))
    topo += 0.38
    topo_descricao = topo

    # Altura fixa dos blocos que vêm depois da descrição
    issqn, fed = d["issqn"], d["federal"]
    altura_issqn = 0.32 if issqn is None else f.LINHA * (
        2 + (any(v != "-" for v in (issqn["regime_especial"], issqn["imunidade"],
                                    issqn["suspensao"], issqn["processo"])))
        + (any(v != "-" for v in (issqn["beneficio"], issqn["calculo_bm"],
                                  issqn["deducoes"], issqn["desconto_incond"]))))
    altura_fixa = (altura_issqn + f.LINHA * (2 if fed["pis_cofins"] else 1) + f.LINHA * 4
                   + f.LINHA_ID * 2 + 0.39)
    largura_texto = larg - 0.20
    descricao = s["descricao"]
    if len(descricao) > 1300:
        descricao = descricao[:1297] + "..."
    linhas_desc = f.quebrar(descricao, largura_texto)
    compl = d["complementares"]
    if len(compl) > 2000:
        compl = compl[:1997] + "..."
    linhas_compl = (f.quebrar(compl, largura_texto) if compl else []) + \
        f.quebrar(d["totais_tributos"], largura_texto)
    livre = base - topo_descricao - altura_fixa
    altura_compl = max(1.20, len(linhas_compl) * f.ENTRELINHA + 0.20)
    cabem = max(1, int((livre - altura_compl - 0.45) / f.ENTRELINHA))
    if len(linhas_desc) > cabem:
        linhas_desc = linhas_desc[:cabem]
        linhas_desc[-1] = f.cabe(linhas_desc[-1] + " ...", largura_texto)
    altura_desc = max(2.0, 0.45 + len(linhas_desc) * f.ENTRELINHA + 0.15)
    f.texto(x0 + 0.08, topo + 0.24, "Descrição do Serviço", "Helvetica-Bold", 6)
    for i, linha in enumerate(linhas_desc):
        f.texto(x0 + 0.08, topo + 0.55 + i * f.ENTRELINHA, linha)
    topo += altura_desc

    # Tributação municipal (2.1.8)
    if issqn is None:
        topo = f.bloco_suprimido(topo, "TRIBUTAÇÃO MUNICIPAL (ISSQN) - OPERAÇÃO NÃO SUJEITA AO ISSQN")
    else:
        f.linha_h(topo)
        f.titulo_bloco(topo, "Tributação Municipal (ISSQN)")
        f.celula(topo, 1, "Tipo de Tributação do ISSQN", issqn["tributacao"])
        f.celula(topo, 2, "Município / Sigla UF / País da Incidência do ISSQN", issqn["incidencia"],
                 colunas=2)
        topo += f.LINHA
        opcionais = (
            (("Regime Especial de Tributação do ISSQN", "regime_especial"),
             ("Tipo de Imunidade do ISSQN", "imunidade"),
             ("Suspensão da Exigibilidade do ISSQN", "suspensao"),
             ("Número Processo Suspensão", "processo")),
            (("Benefício Municipal", "beneficio"), ("Cálculo do BM", "calculo_bm"),
             ("Total Deduções/Reduções", "deducoes"),
             ("Desconto Incondicionado", "desconto_incond")),
        )
        for linha in opcionais:  # nota 5: a linha some quando não há nenhum dado nela
            if any(issqn[chave] != "-" for _, chave in linha):
                for col, (rotulo, chave) in enumerate(linha):
                    f.celula(topo, col, rotulo, issqn[chave])
                topo += f.LINHA
        for col, (rotulo, chave) in enumerate((("BC ISSQN", "bc"), ("Alíquota Aplicada", "aliquota"),
                                               ("Retenção do ISSQN", "retencao"),
                                               ("ISSQN Apurado", "issqn"))):
            f.celula(topo, col, rotulo, issqn[chave])
        topo += f.LINHA

    # Tributação federal (2.1.9)
    f.linha_h(topo)
    f.titulo_bloco(topo, "Tributação Federal (Exceto CBS)")
    f.celula(topo, 1, "IRRF", fed["irrf"])
    f.celula(topo, 2, "Contribuição Previdenciária - Retida", fed["cp"])
    f.celula(topo, 3, "Contribuições Sociais - Retidas", fed["contrib_retidas"])
    topo += f.LINHA
    if fed["pis_cofins"]:
        f.celula(topo, 0, "PIS - Débito Apuração Própria", fed["pis"])
        f.celula(topo, 1, "COFINS - Débito Apuração Própria", fed["cofins"])
        f.celula(topo, 2, "Descrição Contrib. Sociais - Retidas", fed["descricao_contrib"], colunas=2)
        topo += f.LINHA

    # Tributação IBS/CBS (2.1.10)
    b = d["ibscbs"]
    f.linha_h(topo)
    f.titulo_bloco(topo, "Tributação IBS / CBS")
    f.celula(topo, 1, "CST / cClassTrib", b["cst"])
    f.celula(topo, 2, "Indicador de Operação / Código IBGE Incidência / Município Incidência / "
                      "Sigla UF", b["operacao"], colunas=2)
    topo += f.LINHA
    for linha in (
        (("Exclusões e Reduções da Base de Cálculo", "exclusoes"),
         ("Base de Cálculo Após Exclusões e Reduções", "bc"),
         ("Red. Alíquota IBS UF / IBS Mun / CBS", "red_aliquota"),
         ("Alíquota - IBS UF / IBS Mun", "aliquota_ibs")),
        (("Alíq. Efetiva Municipal - IBS", "efetiva_mun"), ("Valor Apurado Municipal - IBS", "valor_mun"),
         ("Alíq. Efetiva Estadual - IBS", "efetiva_uf"), ("Valor Apurado Estadual - IBS", "valor_uf")),
        (("Valor Total Apurado - IBS", "valor_ibs"), ("Alíquota - CBS", "aliquota_cbs"),
         ("Alíquota Efetiva - CBS", "efetiva_cbs"), ("Valor Total Apurado - CBS", "valor_cbs")),
    ):
        for col, (rotulo, chave) in enumerate(linha):
            f.celula(topo, col, rotulo, b[chave])
        topo += f.LINHA

    # Valor total da NFS-e (2.1.11)
    t = d["totais"]
    f.linha_h(topo)
    f.titulo_bloco(topo, "Valor Total da NFS-e", altura=f.LINHA_ID)
    f.celula(topo, 1, "VALOR DA OPERAÇÃO / SERVIÇO", t["servico"], altura=f.LINHA_ID, rotulo_id=True)
    f.celula(topo, 2, "Desconto Incondicionado", t["desconto_incond"], altura=f.LINHA_ID)
    f.celula(topo, 3, "Desconto Condicionado", t["desconto_cond"], altura=f.LINHA_ID)
    topo += f.LINHA_ID
    f.celula(topo, 0, "Total das Retenções (ISSQN / Federais)", t["retencoes"], altura=f.LINHA_ID)
    f.celula(topo, 1, "VALOR LÍQUIDO DA NFS-E", t["liquido"], altura=f.LINHA_ID, rotulo_id=True)
    f.celula(topo, 2, "Total do IBS/CBS", t["ibscbs"], altura=f.LINHA_ID)
    f.celula(topo, 3, "VALOR LÍQUIDO DA NFS-E + IBS/CBS", t["liquido_ibscbs"], altura=f.LINHA_ID,
             rotulo_id=True, cinza=True)
    topo += f.LINHA_ID

    # Informações complementares (2.1.12) até o fim da página (sem o canhoto opcional)
    f.linha_h(topo)
    f.caixa(x0, topo, larg, 0.39, cinza=True)
    f.texto(x0 + 0.08, topo + 0.29, "INFORMAÇÕES COMPLEMENTARES", "Helvetica-Bold", 7)
    topo += 0.39
    f.linha_h(topo)
    for i, linha in enumerate(linhas_compl):
        f.texto(x0 + 0.08, topo + 0.32 + i * f.ENTRELINHA, linha)

    # Borda da página (1 pt)
    c.setLineWidth(1)
    c.setStrokeGray(0)
    c.rect(x0 * cm, f.y(base), larg * cm, (base - 0.30) * cm, stroke=1, fill=0)

    # Marca d'água de cancelada/substituída (2.5.1 e 2.5.2): diagonal, 50 pt ou mais, cinza K35
    if marca:
        c.saveState()
        c.setFillGray(0.65)
        c.setFillAlpha(0.45)  # transparente, para não esconder os dados por baixo
        c.setFont("Helvetica", 90)
        c.translate(10.5 * cm, 14.85 * cm)
        c.rotate(55)
        c.drawCentredString(0, -30, MARCAS_DANFSE.get(marca, marca.upper()))
        c.restoreState()

    c.showPage()
    c.save()


def gerar_danfse(caminho_xml: Path, destino: Path | None = None, marca: str | None = None,
                 consultar_municipio=None) -> Path:
    """Gera NFSe_<chave>.pdf ao lado do nfse.xml (ou em 'destino') e devolve o caminho."""
    d = dados_danfse(Path(caminho_xml).read_bytes(), consultar_municipio)
    if destino is None:
        destino = Path(caminho_xml).parent / f"NFSe_{d['chave']}.pdf"
    temporario = destino.with_name(destino.name + ".tmp")
    try:
        desenhar_danfse(d, temporario, marca)
        os.replace(temporario, destino)
    finally:
        temporario.unlink(missing_ok=True)
    return destino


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

    passo(6, "Gerando o PDF (DANFSe)")
    # A API de geração do DANFSe foi suspensa em 03/08/2026 (NT 008 SE/CGNFS-e v1.02):
    # o PDF é montado aqui, a partir do XML da NFS-e.
    if (saida / "nfse.xml").exists():
        try:
            ok(f"PDF salvo em {gerar_danfse(saida / 'nfse.xml')}")
        except Exception as exc:  # a nota já foi emitida: falha no PDF não pode derrubar nada
            aviso(f"Não consegui gerar o PDF ({exc}). A nota foi emitida normalmente; "
                  f"tente de novo com: ./emitir.sh danfse \"{saida}\"")
    else:
        aviso("A Sefin não devolveu o XML da NFS-e, então o PDF não foi gerado. "
              f"Baixe o XML ou o PDF pelo portal: {amb['portal']}")

    print("\n" + "=" * 72)
    print(f" Concluído. Arquivos em: {saida}")
    print(f" Portal para conferir: {amb['portal']}")
    print("=" * 72)


# --------------------------------------------------------------------------- #
# PDF de notas já emitidas (./emitir.sh danfse)
# --------------------------------------------------------------------------- #

def localizar_nfse_xml(alvo: str, dados: Path) -> Path:
    """Aceita o nfse.xml, a pasta da nota ou só o nome da pasta (procurado em dados/saida)."""
    caminho = Path(alvo).expanduser()
    if caminho.is_dir():
        caminho = caminho / "nfse.xml"
    if caminho.is_file():
        return caminho.resolve()
    if not caminho.exists() and len(Path(alvo).parts) == 1:
        achados = sorted((dados / "saida").glob(f"*/{alvo}/nfse.xml"))
        if len(achados) == 1:
            return achados[0]
        if len(achados) > 1:
            falha(f"Há mais de uma nota com a pasta {alvo!r}: "
                  + ", ".join(str(a.parent) for a in achados) + ". Informe o caminho completo.")
    falha(f"Não encontrei o XML da NFS-e em {alvo!r}. Informe a pasta da nota "
          "(ex.: dados/saida/homologacao/2026-12-10_DPS5_cliente) ou o arquivo nfse.xml.")
    raise AssertionError  # falha() encerra


def cmd_danfse(args) -> None:
    dados = pasta_dados(args)
    if args.todas:
        xmls = sorted((dados / "saida").glob("*/*/nfse.xml"))
        if not xmls:
            falha(f"Nenhuma nota emitida encontrada em {dados / 'saida'}.")
    elif args.notas:
        xmls = [localizar_nfse_xml(alvo, dados) for alvo in args.notas]
    else:
        falha("Informe a pasta da nota (ou o nfse.xml), por exemplo:\n"
              "  ./emitir.sh danfse dados/saida/homologacao/2026-12-10_DPS5_cliente\n"
              "  ou ./emitir.sh danfse --todas")
    marca = "cancelada" if args.cancelada else "substituida" if args.substituida else None
    erros = 0
    for xml in xmls:
        try:
            ok(f"PDF salvo em {gerar_danfse(xml, marca=marca)}")
        except (OSError, ValueError, RuntimeError, etree.XMLSyntaxError) as exc:
            erros += 1
            aviso(f"{xml}: não consegui gerar o PDF ({exc})")
    if erros:
        sys.exit(1)


# --------------------------------------------------------------------------- #
# Linha de comando
# --------------------------------------------------------------------------- #

def pasta_dados(args) -> Path:
    escolhida = getattr(args, "dados", None) or os.environ.get("NFSE_DADOS")
    return Path(escolhida).expanduser().resolve() if escolhida else PASTA / "dados"


COMANDOS = ("emitir", "configurar", "tomador", "tomadores", "guardar-senha", "verificar", "danfse")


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
            "  ./emitir.sh danfse dados/saida/homologacao/<pasta>   gera o PDF de uma nota\n"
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
    d = subs.add_parser("danfse", parents=[comum], help="gera o PDF (DANFSe) de notas já emitidas")
    d.add_argument("notas", nargs="*", metavar="NOTA",
                   help="pasta da nota em dados/saida (ou o nome dela) ou o arquivo nfse.xml")
    d.add_argument("--todas", action="store_true", help="gera o PDF de todas as notas em dados/saida")
    marca = d.add_mutually_exclusive_group()
    marca.add_argument("--cancelada", action="store_true", help="marca d'água CANCELADA")
    marca.add_argument("--substituida", action="store_true", help="marca d'água SUBSTITUÍDA")
    d.set_defaults(func=cmd_danfse)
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
