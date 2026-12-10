# Emissor NFS-e Nacional

Emita **Notas Fiscais de Serviço eletrônicas (NFS-e)** direto pela API oficial do
[Sistema Nacional NFS-e](https://www.gov.br/nfse/pt-br), pelo terminal, usando o seu
certificado digital A1.

Você cadastra os seus dados (prestador) e os dos seus clientes (tomadores) **uma única vez**.
A cada mês, basta um comando:

```bash
./emitir.sh --producao --tomador meu-cliente
```

![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-blue)
![Licença MIT](https://img.shields.io/badge/licen%C3%A7a-MIT-green)
![NFS-e Padrão Nacional](https://img.shields.io/badge/NFS--e-Padr%C3%A3o%20Nacional-2e8b57)

> [!WARNING]
> Este é um projeto **independente e não oficial**, sem vínculo com a Receita Federal, a SE/CGNFS-e
> ou qualquer prefeitura. Ele é fornecido "como está", sem garantias. A responsabilidade pelas
> notas emitidas é de quem emite. **Sempre teste em homologação** e confirme os códigos e
> alíquotas com a sua contabilidade antes de emitir em produção.

---

## Sumário

- [Funcionalidades](#funcionalidades)
- [Como funciona](#como-funciona)
- [Pré-requisitos](#pré-requisitos)
- [Instalação](#instalação)
- [Configuração](#configuração)
- [Emitindo notas](#emitindo-notas)
- [Onde encontrar cada dado](#onde-encontrar-cada-dado)
- [Conferindo as notas no portal](#conferindo-as-notas-no-portal)
- [Estrutura do projeto](#estrutura-do-projeto)
- [Segurança e privacidade](#segurança-e-privacidade)
- [Solução de problemas](#solução-de-problemas)
- [Limitações conhecidas](#limitações-conhecidas)
- [Contribuindo](#contribuindo)
- [Licença e créditos](#licença-e-créditos)

---

## Funcionalidades

- **Cadastro único**: prestador em `dados/prestador.json` e um arquivo por cliente em
  `dados/tomadores/`. Cada cliente guarda o serviço padrão dele (códigos, descrição, valor e dia de
  vencimento).
- **Assistentes interativos** (`configurar` e `tomador`) que **preenchem sozinhos** a razão social e
  o endereço a partir do CNPJ ([BrasilAPI](https://brasilapi.com.br)) e o endereço e o código IBGE a
  partir do CEP ([ViaCEP](https://viacep.com.br)).
- **Tomador pessoa física ou jurídica** (CPF ou CNPJ, inclusive o CNPJ alfanumérico).
- **Descrição com variáveis**: mês de referência, valor e vencimento são preenchidos
  automaticamente.
- **Validação antes do envio**: CPF/CNPJ, códigos, XML assinado e conferido contra o XSD oficial.
- **Homologação por padrão**: a nota real só sai com `--producao` e depois de você digitar `sim`.
- **Troca automática de leiaute**: se a Sefin recusar o XML por esquema (erro E1235, nada é
  registrado), o emissor reenvia a mesma DPS no próximo leiaute (NT 009 / Reforma Tributária).
- **Arquivos salvos**: DPS assinada, resposta da Sefin, XML da NFS-e e o **PDF (DANFSe)**.
- **PDF (DANFSe) gerado pelo próprio emissor**, a partir do XML da NFS-e, no modelo da
  [NT 008](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/rtc/nt-008-se-cgnfse-danfse-20260714-v1-02.pdf)
  (a Receita suspendeu a API que gerava o PDF em 03/08/2026). O comando `danfse` gera o PDF de
  notas já emitidas.
- **Senha do certificado no cofre do sistema** (Chaves no macOS, Gerenciador de Credenciais no
  Windows, Secret Service no Linux). Ela nunca fica gravada em arquivo.

## Como funciona

```
dados/prestador.json ─┐
                      ├─► monta a DPS (XML) ─► assina com o A1 ─► valida no XSD ─► envia (mTLS)
dados/tomadores/x.json┘                                                              │
                                                                                     ▼
              dados/saida/<ambiente>/<data>_DPS<n>_<cliente>/  ◄── XML da NFS-e ─► PDF (DANFSe)
```

1. Lê o prestador e o tomador escolhido e monta a descrição do mês.
2. Mostra um resumo e pede confirmação.
3. Abre o certificado A1 (`.pfx`/`.p12`).
4. Gera o XML da DPS (Declaração de Prestação de Serviço), assina e valida contra o XSD oficial.
5. Envia para a Sefin Nacional autenticando com o certificado (mTLS).
6. Salva tudo e gera o PDF (DANFSe) a partir do XML da NFS-e devolvido pela Sefin, conforme a
   [NT 008](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/rtc/nt-008-se-cgnfse-danfse-20260714-v1-02.pdf):
   a Receita suspendeu em 03/08/2026 a API que gerava o PDF e passou essa tarefa para os emissores.

## Pré-requisitos

| Item | Detalhes |
|---|---|
| **Python 3.9+** | Já vem no macOS e na maioria das distribuições Linux. No Windows: [python.org](https://www.python.org/downloads/). |
| **Certificado digital A1** | e-CNPJ (empresa) ou e-CPF (autônomo), em arquivo `.pfx` ou `.p12`, com a senha. Veja [como obter](https://www.gov.br/pt-br/servicos/obter-certificacao-digital). Certificados A3 (token/cartão) **não** são suportados. |
| **Cadastro no Emissor Nacional** | O município do prestador precisa ter aderido à NFS-e Nacional e o prestador precisa estar habilitado no [Emissor Nacional](https://www.nfse.gov.br/EmissorNacional). |
| **Git** | Para clonar o projeto ([download](https://git-scm.com/downloads)). |

## Instalação

```bash
git clone https://github.com/viniciusstosti/emissor-nfse-nacional.git
```

```bash
cd emissor-nfse-nacional
```

```bash
./emitir.sh --help
```

Na primeira execução, o `emitir.sh` cria um ambiente Python isolado (`.venv/`) e instala as
dependências do `requirements.txt`. Nada é instalado no sistema.

<details>
<summary><strong>Windows</strong> (sem o <code>emitir.sh</code>)</summary>

No PowerShell, dentro da pasta do projeto:

```powershell
py -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python emitir_nfse.py --help
```

Nos exemplos deste README, troque `./emitir.sh` por `.venv\Scripts\python emitir_nfse.py`.
</details>

## Configuração

Todos os seus dados ficam na pasta **`dados/`**, que está no `.gitignore` e **nunca vai para o
repositório**. A pasta [`exemplos/`](exemplos/) tem arquivos fictícios mostrando o formato.

### 1. Certificado digital

Coloque o arquivo do seu certificado A1 em `dados/certificado/` (o assistente do próximo passo
pode copiá-lo para lá).

> **macOS**: se o certificado está instalado no app **Chaves** (Keychain Access), selecione-o,
> vá em **Arquivo > Exportar Itens**, escolha o formato **.p12** e defina uma senha.

### 2. Prestador (você ou sua empresa)

```bash
./emitir.sh configurar
```

O assistente pergunta o CPF/CNPJ, consulta os dados públicos do CNPJ (se você permitir), e pede a
situação no Simples Nacional, a alíquota, o caminho do certificado e a série da DPS. No final, ele
oferece guardar a senha do certificado no cofre de senhas do sistema.

<details>
<summary>Prefere editar o JSON? Veja os campos de <code>dados/prestador.json</code></summary>

Copie o exemplo e edite:

```bash
mkdir -p dados && cp exemplos/prestador.json dados/prestador.json
```

| Campo | Exemplo | Descrição |
|---|---|---|
| `cpf_cnpj` | `11222333000181` | CPF ou CNPJ do prestador. Pode ter pontuação. |
| `razao_social` | `EMPRESA EXEMPLO LTDA` | Só para exibição. Na nota, o nome vem do cadastro nacional. |
| `email`, `telefone` | `contato@...`, `11999990000` | Opcionais. |
| `codigo_municipio_ibge` | `3550308` | Município da sede, 7 dígitos ([consulta](#onde-encontrar-cada-dado)). |
| `tributacao.opcao_simples_nacional` | `3` | `1` não optante · `2` MEI · `3` ME/EPP do Simples Nacional. |
| `tributacao.regime_apuracao_simples` | `1` | Só para ME/EPP. `1` = tributos federais e ISS pelo Simples. |
| `tributacao.aliquota_simples_nacional` | `6.00` | Alíquota efetiva do Simples em %, usada no "valor aproximado dos tributos". |
| `tributacao.regime_especial_tributacao` | `0` | `0` nenhum · `1` cooperativa · `2` estimativa · `3` ME municipal · `4` notário · `5` autônomo · `6` sociedade de profissionais. |
| `tributacao.pis_cofins_cst` | `00` | CST de PIS/COFINS. `00` = nenhum. Vazio = não informar. |
| `tributacao.pis_cofins_csll_retencao` | `0` | `0` = PIS/COFINS/CSLL não retidos. |
| `certificado.arquivo` | `certificado/meu.pfx` | Caminho relativo à pasta `dados/`, ou absoluto. |
| `certificado.senha_keychain_servico` | `nfse-11222333000181` | Nome usado para guardar a senha no cofre do sistema. |
| `dps.serie` | `1` | Série da DPS. Sistemas próprios usam **00001 a 49999**, então não há conflito com as notas emitidas pelo site. |

</details>

### 3. Tomadores (seus clientes)

Rode uma vez para cada cliente:

```bash
./emitir.sh tomador
```

O assistente pede um **apelido** (ex.: `cliente-exemplo`), o CPF/CNPJ, o endereço (preenchido
pelo CNPJ ou pelo CEP) e o **serviço padrão** desse cliente. Para editar depois, rode
`./emitir.sh tomador cliente-exemplo`. Para listar, rode `./emitir.sh tomadores`.

<details>
<summary>Prefere editar o JSON? Veja os campos de <code>dados/tomadores/&lt;apelido&gt;.json</code></summary>

O nome do arquivo é o apelido usado em `--tomador`.

```bash
mkdir -p dados/tomadores && cp exemplos/tomadores/cliente-exemplo.json dados/tomadores/
```

| Campo | Exemplo | Descrição |
|---|---|---|
| `cpf_cnpj` | `12345678000195` | CPF ou CNPJ do cliente. |
| `nome` | `CLIENTE EXEMPLO LTDA` | Razão social ou nome completo. |
| `email`, `telefone` | | Opcionais. |
| `endereco.*` | | `codigo_municipio_ibge`, `cep`, `logradouro`, `numero`, `complemento`, `bairro`. Obrigatório para CNPJ; opcional para CPF. |
| `servico.codigo_tributacao_nacional` | `010701` | Item da lista nacional de serviços (`01.07.01`). Aceita pontuação. |
| `servico.codigo_nbs` | `115080000` | Código NBS (`1.1508.00.00`). Aceita pontuação. |
| `servico.codigo_tributacao_municipal` | `""` | Complemento municipal de 3 dígitos, só se o seu município exigir. |
| `servico.descricao_modelo` | ver abaixo | Texto da nota, com variáveis entre chaves. |
| `servico.valor_padrao` | `2500.00` | Vazio = o valor é perguntado a cada emissão. |
| `servico.dia_vencimento` | `10` | Dia do vencimento no mês seguinte ao de referência. `null` = sem vencimento. |
| `servico.iss_retido` | `false` | `true` se o tomador retém o ISS. |

**Variáveis da descrição:**

| Variável | Vira |
|---|---|
| `{mes_referencia}` | `NOVEMBRO/2026` |
| `{valor_formatado}` | `2.500,00` |
| `{vencimento}` | `10/12/2026` |
| `{competencia}` | `05/12/2026` (data de emissão) |

Exemplo:
`"PRESTAÇÃO DE SERVIÇOS DE MANUTENÇÃO DE PROGRAMAS. MÊS DE REFERÊNCIA: {mes_referencia}. VALOR: R$ {valor_formatado}. VENCIMENTO: {vencimento}"`

</details>

### 4. Conferir tudo

```bash
./emitir.sh verificar
```

Esse comando valida os cadastros, abre o certificado e mostra a validade dele. Nada é enviado.

## Emitindo notas

**Sempre comece pela homologação** (produção restrita, sem validade jurídica):

```bash
./emitir.sh --tomador cliente-exemplo --mes 11/2026
```

Quando estiver tudo certo, emita a nota real:

```bash
./emitir.sh --producao --tomador cliente-exemplo --mes 11/2026
```

| Opção | Padrão | Descrição |
|---|---|---|
| `--tomador APELIDO` | pergunta (ou usa o único cadastrado) | Cliente da nota. |
| `--producao` | homologação | Emite a nota **real**. |
| `--mes MM/AAAA` | mês anterior | Mês de referência usado na descrição. |
| `--valor 2500.00` | `valor_padrao` do tomador | Valor só desta nota. |
| `--vencimento DD/MM/AAAA` | `dia_vencimento` do tomador | Vencimento só desta nota. |
| `--descricao "..."` | `descricao_modelo` do tomador | Descrição só desta nota (aceita as variáveis). |
| `--so-gerar` | | Gera, assina e valida o XML, mas **não envia**. |
| `--dados PASTA` | `./dados` | Usa outra pasta de cadastros (ex.: para outro prestador). Também pode ser definida pela variável `NFSE_DADOS`. |

O emissor mostra um resumo e só envia depois que você digitar `sim`. Os arquivos ficam em
`dados/saida/<ambiente>/<data>_DPS<número>_<apelido>/`:

| Arquivo | Conteúdo |
|---|---|
| `dps_assinada.xml` | A declaração enviada, assinada. |
| `resposta.json` | Resposta da Sefin (inclui a chave de acesso). |
| `nfse.xml` | XML da NFS-e gerada. |
| `NFSe_<chave>.pdf` | PDF da nota (DANFSe), gerado pelo emissor a partir do `nfse.xml`. |

A numeração da DPS de cada ambiente fica em `dados/estado.json` e **só avança quando a nota é
aceita**.

### PDF (DANFSe) de notas já emitidas

O PDF sai junto com cada emissão. Para gerar (ou gerar de novo) o PDF de uma nota já emitida,
informe a pasta dela, só o nome da pasta ou o próprio `nfse.xml`:

```bash
./emitir.sh danfse dados/saida/producao/2026-12-05_DPS1_cliente-exemplo
```

```bash
./emitir.sh danfse --todas
```

| Opção | Descrição |
|---|---|
| `NOTA ...` | Uma ou mais pastas de nota (ou arquivos `nfse.xml`). |
| `--todas` | Gera o PDF de todas as notas em `dados/saida/`. |
| `--cancelada` / `--substituida` | Acrescenta a marca d'água CANCELADA ou SUBSTITUÍDA (o emissor não consulta os eventos da nota: use quando você cancelou ou substituiu a nota no portal). |

O PDF segue o modelo do Anexo I da NT 008: uma página A4 em retrato, QR Code para a consulta
pública e, em homologação, a expressão **NFS-e SEM VALIDADE JURÍDICA**. Ele mostra só o que está
no XML da NFS-e; campos vazios aparecem com um traço. O nome do município do tomador vem do
próprio XML ou, quando o XML só traz o código IBGE, da
[API de localidades do IBGE](https://servicodados.ibge.gov.br/api/docs/localidades) (só o código é
enviado; sem internet, o PDF mostra o código). A logomarca oficial da NFS-e é opcional: salve-a
como `recursos/logo-nfse.png`; sem ela, o cabeçalho escreve "NFS-e" em texto.

## Onde encontrar cada dado

| Dado | Onde consultar |
|---|---|
| **Código de Tributação Nacional** e **NBS** | [Códigos de Tributação Nacional e NBS (gov.br/nfse)](https://www.gov.br/nfse/pt-br/mei-e-demais-empresas/codigos-de-tributacao-nacional-nbs). Os dois códigos precisam ser coerentes entre si e com a descrição do serviço. Não escolha só pelo nome mais parecido. |
| **NBS** (Nomenclatura Brasileira de Serviços) | [Página da NBS no MDIC](https://www.gov.br/mdic/pt-br/assuntos/sdic/comercio-e-servicos/nbs-nomenclatura-brasileira-de-servicos) |
| **Lista de serviços (LC 116/2003)** | [Lei Complementar 116/2003](https://www.planalto.gov.br/ccivil_03/leis/lcp/lcp116.htm). Os itens dela (ex.: 1.07) são a base do código de tributação nacional. |
| **CNAE** da sua empresa | No [Comprovante de CNPJ da Receita](https://solucoes.receita.fazenda.gov.br/servicos/cnpjreva/cnpjreva_solicitacao.asp). Para pesquisar a descrição de um CNAE, use a [busca da CONCLA/IBGE](https://concla.ibge.gov.br/busca-online-cnae.html). O CNAE não vai na nota, mas o serviço faturado precisa ser compatível com as atividades da empresa. |
| **Código IBGE do município** (7 dígitos) | [Códigos dos municípios (IBGE)](https://www.ibge.gov.br/explica/codigos-dos-municipios.php), ou deixe o assistente descobrir pelo CEP. |
| **CEP** | [Busca CEP dos Correios](https://buscacepinter.correios.com.br/app/endereco/index.php) |
| **Dados de um CNPJ** (razão social, endereço) | [Comprovante de CNPJ da Receita](https://solucoes.receita.fazenda.gov.br/servicos/cnpjreva/cnpjreva_solicitacao.asp), ou deixe o assistente consultar. |
| **Situação no Simples Nacional** e **alíquota efetiva** | [Portal do Simples Nacional](https://www8.receita.fazenda.gov.br/simplesnacional/). A alíquota efetiva muda conforme o faturamento dos últimos 12 meses: veja o extrato do PGDAS-D ou peça à sua contabilidade. |
| **Certificado digital A1** | [Obter certificado digital (gov.br)](https://www.gov.br/pt-br/servicos/obter-certificacao-digital). É emitido por uma Autoridade Certificadora credenciada na ICP-Brasil. |
| **Regras técnicas da NFS-e** | [Documentação técnica do Sistema Nacional NFS-e](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual) (leiautes, esquemas XSD, notas técnicas e manuais da API). |

> [!TIP]
> Na dúvida sobre código de serviço, NBS, retenção de ISS ou alíquota, **pergunte à sua
> contabilidade**. Esses dados definem os impostos da nota.

## Conferindo as notas no portal

As notas emitidas pela API aparecem normalmente no **Portal de Gestão NFS-e - Contribuinte**:

- Produção: <https://www.nfse.gov.br/EmissorNacional>
- Homologação (produção restrita): <https://www.producaorestrita.nfse.gov.br/EmissorNacional>

![Tela de login do Portal de Gestão NFS-e - Contribuinte](docs/img/portal-nfse-login.png)

Prefira entrar com o **certificado digital**, a mesma forma de acesso que a contabilidade
costuma usar para enxergar as notas emitidas e recebidas. Em **Notas emitidas** você pode
consultar, baixar o XML e o PDF, cancelar ou substituir uma nota.

## Estrutura do projeto

```
.
├── emitir_nfse.py        # o emissor (comentado; dá para ler de cima a baixo)
├── emitir.sh             # atalho para macOS/Linux: prepara o Python e roda o emissor
├── requirements.txt      # dependências Python
├── exemplos/             # dados FICTÍCIOS mostrando o formato dos cadastros
│   ├── prestador.json
│   └── tomadores/
│       ├── cliente-exemplo.json
│       └── pessoa-fisica-exemplo.json
├── schemas/              # XSD oficiais da DPS, um por leiaute
├── tests/                # testes automatizados (sem acesso à internet)
├── docs/img/             # imagens do README
└── dados/                # SEUS dados (fora do Git): cadastros, certificado, numeração e notas
```

## Segurança e privacidade

- A pasta `dados/` e qualquer `*.pfx`, `*.p12`, `*.pem` ou `*.key` estão no `.gitignore`.
  **Nunca** faça commit do certificado nem dos cadastros.
- A senha do certificado fica no cofre de senhas do sistema (`./emitir.sh guardar-senha`) ou é
  digitada a cada emissão. Ela não é gravada em arquivo.
- No envio, a chave privada vai para uma pasta temporária com permissão só do seu usuário e é
  apagada logo depois.
- As consultas de preenchimento automático enviam **apenas** o CNPJ (BrasilAPI) ou o CEP (ViaCEP),
  e só se você confirmar. CPF nunca é consultado.
- Para o PDF, o emissor só consulta o IBGE quando precisa do nome de um município que não está no
  XML, e envia apenas o código do município.
- Faça backup da pasta `dados/`: ela tem a numeração das DPS e as notas emitidas.

## Solução de problemas

| Mensagem | O que fazer |
|---|---|
| `Prestador não configurado` | Rode `./emitir.sh configurar`. |
| `Corrija dados/...json` | O emissor lista os campos com problema. Corrija o arquivo ou rode o assistente de novo. |
| `senha incorreta ou arquivo inválido` | Confira a senha. Se ela estiver salva no cofre, rode `./emitir.sh guardar-senha`. |
| `Certificado vencido` | Renove o certificado A1 e troque o arquivo em `dados/certificado/`. |
| `A Sefin recusou a DPS: Exxxx ...` | Leia a descrição do erro. A numeração **não** avança: corrija e rode de novo. Os códigos de erro estão nos anexos da [documentação técnica](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/documentacao-atual). |
| `E1235` (falha de esquema) | O emissor tenta outro leiaute sozinho. Se todos falharem, a Sefin publicou um leiaute novo: veja [Contribuindo](#contribuindo). |
| A nota não aparece no portal logo após a emissão | A nota foi emitida (a chave de acesso e o `nfse.xml` estão salvos). A lista "Notas emitidas" vem de outro sistema da Receita, que recebe a nota alguns minutos depois. Atualize a página mais tarde. |
| Onde está o PDF? | Na pasta da nota, como `NFSe_<chave>.pdf`. A Receita suspendeu a API de geração do PDF (DANFSe) em 03/08/2026 (NT 008), por isso o próprio emissor gera o PDF. Notas emitidas antes desta versão não têm PDF: rode `./emitir.sh danfse --todas`. |
| `Não consegui gerar o PDF` | A nota foi emitida normalmente. Rode `./emitir.sh danfse <pasta da nota>`. Se o erro disser que falta o `reportlab`, rode pelo `./emitir.sh`, que instala as dependências. |
| O município aparece como código no PDF | Não foi possível consultar o IBGE (sem internet). Gere o PDF de novo depois com `./emitir.sh danfse <pasta da nota>`. |
| `Falha de comunicação` | A DPS pode ou não ter sido processada. **Antes de tentar de novo**, confira no portal se a nota apareceu. |
| O macOS pede permissão para acessar o Chaves | Clique em **Permitir sempre** para o Python do `.venv` ler a senha guardada. |

## Limitações conhecidas

- **IBS/CBS (Reforma Tributária)**: o grupo IBS/CBS ainda não é enviado. Ele é dispensado até
  31/12/2026, mas **passará a ser exigido em 2027** e o emissor precisará ser atualizado.
- Testado com prestador **ME/EPP do Simples Nacional**. Os outros regimes (MEI, não optante) geram
  XML válido no XSD, mas teste bem em homologação antes de usar.
- Não suportado: tomador no exterior, intermediário, deduções/reduções, obra/evento, cancelamento e
  substituição. Para esses casos, use o [Emissor Nacional](https://www.nfse.gov.br/EmissorNacional).
- Competência = data de emissão (prática recomendada para não emitir com data retroativa).
- Só certificado A1 em arquivo. A3 (token/cartão) não é suportado.
- O PDF (DANFSe) não traz o canhoto (opcional na NT 008) e só tem a marca d'água de
  cancelada/substituída quando você pede (`--cancelada` / `--substituida`).

## Contribuindo

Contribuições são bem-vindas! Abra uma *issue* para relatar um problema ou sugerir uma melhoria.

Para enviar código:

1. Faça um *fork* e crie um branch: `git checkout -b minha-melhoria`.
2. Rode os testes, que não acessam a internet nem a Sefin:
   ```bash
   .venv/bin/python -m unittest discover -s tests -v
   ```
3. Abra um *pull request* explicando o que mudou e por quê.

**Novo leiaute da Sefin?** Quando a Sefin troca o pacote de esquemas, a recusa vem como `E1235`
(por exemplo, `The 'versao' attribute is invalid`). Para incluir o pacote novo:

1. Baixe o pacote oficial na página da
   [produção restrita](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/producao-restrita)
   e copie os XSD para `schemas/<nome>/`.
2. Acrescente o leiaute em `LEIAUTES_INFO` (versão da DPS, arquivo XSD e regras) e em
   `LEIAUTES_POR_AMBIENTE` no `emitir_nfse.py`. Se a estrutura mudou, trate a diferença em `montar_dps()`.
3. Acrescente um teste em `tests/test_emissor.py` validando a DPS no XSD novo.

## Licença e créditos

O código deste projeto está sob a licença [MIT](LICENSE).

- Os esquemas XSD em `schemas/` são documentos técnicos oficiais do Sistema Nacional NFS-e. Os da
  versão 1.02 (`schemas/v102_20261208/`) vêm do
  [pacote oficial de 08/12/2026](https://www.gov.br/nfse/pt-br/biblioteca/documentacao-tecnica/producao-restrita).
  Os da NT 009 foram obtidos no projeto open source
  [iurijw/emissor-em-planilha](https://github.com/iurijw/emissor-em-planilha), que os copiou dos
  pacotes oficiais da produção restrita (20/10/2026 e 24/11/2026) com um único ajuste no padrão da
  chave da NFS-e, que não é usado na DPS.
- Consultas de CNPJ: [BrasilAPI](https://brasilapi.com.br). Consultas de CEP:
  [ViaCEP](https://viacep.com.br).
