#!/usr/bin/env python3
"""
Radar de Licitacoes - CONSOL
Coletor: consulta o PNCP (Portal Nacional de Contratacoes Publicas), filtra o que
interessa e grava licitacoes.json. Roda sozinho no GitHub Actions (veja
.github/workflows/coletar.yml). Usa so a biblioteca padrao do Python.

Para ajustar o que e "relevante", edite as listas SERVICOS, CONTEXTOS e PALAVRAS_EXCLUIR
logo abaixo (pode editar direto no site do GitHub, no lapis).

Modos:
  python coletar.py            coleta e grava licitacoes.json (+ novas.md se houver novas)
  python coletar.py --prazos   le licitacoes.json e grava prazos.md (o que encerra logo)
"""
import codecs
import json
import os
import threading
from html.parser import HTMLParser
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone

try:
    from zoneinfo import ZoneInfo
    FUSO = ZoneInfo("America/Sao_Paulo")
except Exception:  # sem base de fusos: o Brasil esta sem horario de verao (UTC-3)
    FUSO = timezone(timedelta(hours=-3))

# ----------------------------------------------------------------- configuracao

UFS = ["AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA",
       "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR", "SC", "SP", "SE", "TO"]

# Modalidades do PNCP: 3 concurso, 4 concorrencia eletronica, 5 concorrencia presencial,
# 6 pregao eletronico, 7 pregao presencial, 12 credenciamento.
# Para incluir outras, acrescente o numero na lista abaixo (mais modalidades = coleta mais demorada).
MODALIDADES = [6, 4, 5]    # as que mais trazem obras e servicos de engenharia, nesta ordem

# Como o Radar decide o que e "relevante" para a CONSOL:
#  1) Tudo que vem de orgao rodoviario/de infraestrutura (DER, DNIT, GOINFRA...) e relevante.
#  2) De qualquer outro orgao (prefeituras etc.), so entra se o objeto tiver um SERVICO
#     de engenharia (projeto, supervisao...) E um CONTEXTO de infraestrutura (rodovia, ponte...).
#  3) Se aparecer qualquer palavra de PALAVRAS_EXCLUIR, nao entra.
# Palavras sem acento e minusculas. Sem $ no fim: vale qualquer palavra que COMECE assim.
# Com $ no fim: so vale a palavra inteira.
SERVICOS = [
    "projeto basico", "projeto executivo", "projetos", "anteprojeto", "elaboracao de projeto",
    "supervis", "gerenciamento", "fiscaliza", "estudo", "topograf", "geotecn", "sondagem",
    "levantamento", "aerolevantamento", "consultoria", "licenciamento", "assessoria tecnica",
    "apoio tecnico", "geoprocessamento", "viabilidade", "desapropria", "bim$",
]
CONTEXTOS = [
    "rodovi", "estrada", "viari", "pavimen", "ponte", "viaduto", "obra de arte", "obras de arte",
    "oae", "drenagem", "terraplen", "trafego", "faixa de dominio",
    "duplicacao", "sinalizacao viaria", "sinalizacao rodoviaria", "malha vi", "acostamento",
]
# Numeros de rodovia (BR-040, MG-050, SP 270...): contam como CONTEXTO
RX_RODOVIA = re.compile(r"\b(?:br|mg|sp|pr|go|ba|rj|es|sc|rs|mt|ms|pe|ce|ma|pa|pi|rn|pb|se|al|to|ro|ac|am|ap|rr|df)[- ]?\d{2,3}\b")

PALAVRAS_EXCLUIR = [
    "medicamento", "merenda", "alimenticio", "alimentacao", "material de limpeza",
    "material de expediente", "uniforme", "aquisicao de", "fornecimento de", "locacao de",
    "rastreamento", "monitoramento de veiculo", "pneu", "combustivel", "software",
    "mobiliario", "ar condicionado", "centro cultural", "hospital", "escola", "creche",
    "chaveiro", "vigilancia", "telefonia", "copeira", "ambulancia", "seguro", "plano de saude", "licenca de uso", "aquisicao", "cafe",
    "papel higienico", "cartoes de memoria", "curadoria", "descartavel", "diarias",
    # edificacoes e arquitetura: fora do escopo (infraestrutura)
    "arquitet", "enfermaria", "centro cirurgico", "ambulatori", "saude", "climatizacao", "unidade basica",
    "universidade", "campus", "museu", "teatro", "ginasio", "quadra poliesportiva", "estadio", "cemiterio",
    "predio", "edificio", "paisagismo",
    "caes e gatos", "coleira", "animais domesticos", "zoonose",
    # terminais e concessoes de area (nao e rodovia)
    "terminal rodoviario", "estacao rodoviaria", "rodoviaria municipal", "lanchonete", "sanitario", "banheiro",
    "corredor de onibus", "brt", "patrimonio historico", "tombad", "solar do", "parque linear",
    "concessao de uso onerosa", "concessao onerosa", "exploracao comercial", "cantina", "estacionamento rotativo",
]

DIAS_A_FRENTE = 180        # consulta propostas que encerram ate daqui a N dias
DIAS_GUARDAR = 30          # quanto tempo manter licitacoes ja encerradas
DIAS_ALERTA_PRAZO = 3      # o aviso diario de prazos olha ate N dias a frente
TAMANHO_PAGINA = 50        # a API aceita no minimo 10; se recusar 50, cai para 10
PARALELO = 2               # consultas ao mesmo tempo (o PNCP limita a velocidade: erro 429)
INTERVALO = 0.6            # segundos minimos entre duas requisicoes (somando todas as consultas)
TEMPO_MAXIMO_MIN = 75      # nunca passar disso (o GitHub corta em 90); o que ficar pendente e pulado
PAGINAS_MAXIMO = 200
MINIMO_DE_SUCESSO = 0.0    # guarda o resultado parcial (a lista anterior nao e apagada); so falha se nada deu certo
PNCP_DESISTIR_MIN = 10     # se o PNCP nao responder NENHUMA consulta nesse tempo, considera fora do ar e segue sem ele
PNCP_FORA_ALERTA_H = 24    # so marca a coleta como "falhou" (e-mail do GitHub) se o PNCP estiver fora ha mais que isso

API = "https://pncp.gov.br/api/consulta/v1/contratacoes/proposta"
# Orgaos que so cuidam de rodovia: tudo deles (que nao seja barrado) interessa.
RX_ORGAO_RODOVIARIO = re.compile(
    r"\b(der|deer|dnit|daer|derba|goinfra|agesul|ageto|deinfra|dertins"
    r"|departamento de estradas|departamento nacional de infraestrutura|"
    r"rodagem|infra-estrutura rodoviaria|edificacoes e de rodovias)\b"
)
# Secretarias e orgaos genericos (infraestrutura, transportes, obras, meio ambiente...): so interessam se o TEXTO for de rodovia.
RX_ORGAO_GENERICO = re.compile(r"\b(sinfra|seinfra|sie|infraestrutura|transportes|seosp)\b")
# O objeto precisa falar de rodovia / obra rodoviaria (nao basta "estrada", "drenagem" ou "viario", que servem para ruas e vicinais)
RX_TEXTO_RODOVIA = re.compile(
    r"rodovias?\b|(?:obras?|infraestrutura|malha|conservacao|pavimento|sinalizacao) rodoviari[ao]s?"
    r"|\b(?:br|brs|ers|rsc|rst|mgc|amg|lmg|sc|pr|sp|mg|go|ba|rj|es|rs|mt|ms|pe|ce|ma|pa|pi|rn|pb|se|al|to|ro|ac|am|ap|rr|df)[- ]?\d{2,3}\b"
    r"|estradas? de rodagem|faixa de dominio|contorno rodoviario|acostamento"
)

ARQUIVO = os.environ.get("RADAR_SAIDA", "licitacoes.json")
ARQ_AVISAR = "avisar.txt"
ARQ_MOCK = os.environ.get("RADAR_MOCK")      # so para testes: lista de registros simulados


# -------------------------------------------------------------------- utilidades

def agora():
    return datetime.now(FUSO).replace(tzinfo=None)


def iso(d):
    return d.isoformat(timespec="seconds")


def sem_acento(s):
    s = unicodedata.normalize("NFKD", str(s or ""))
    return "".join(c for c in s if not unicodedata.combining(c)).lower()


def montar_regex(lista):
    partes = []
    for kw in lista:
        kw = sem_acento(kw).strip()
        if not kw:
            continue
        fim = ""
        if kw.endswith("$"):
            kw, fim = kw[:-1], r"\b"
        partes.append(r"\b" + re.escape(kw) + fim)
    return re.compile("|".join(partes)) if partes else None


def ler_json(caminho, padrao):
    try:
        with open(caminho, "r", encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return padrao


def gravar_json(caminho, obj):
    tmp = caminho + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
    os.replace(tmp, caminho)


def lista_de_itens(dados):
    itens = (dados or {}).get("itens") or []
    return list(itens.values()) if isinstance(itens, dict) else list(itens)


def usuarios_para_avisar():
    nomes = []
    try:
        with open(ARQ_AVISAR, "r", encoding="utf-8") as f:
            for linha in f:
                nome = linha.split("#")[0].strip().lstrip("@")
                if re.fullmatch(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})", nome):
                    nomes.append("@" + nome)
    except FileNotFoundError:
        pass
    return nomes


def limpar_md(texto, limite=260):
    t = re.sub(r"\s+", " ", str(texto or "")).strip()
    if len(t) > limite:
        t = t[:limite].rstrip() + "..."
    t = t.replace("@", "@​").replace("<", "&lt;").replace(">", "&gt;")
    return t.replace("[", "\\[").replace("]", "\\]")


def moeda(v):
    if not isinstance(v, (int, float)):
        return "valor nao informado"
    return "R$ " + format(v, ",.2f").replace(",", "X").replace(".", ",").replace("X", ".")


def data_br(s):
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})", s or "")
    return "%s/%s/%s %sh%s" % (m.group(3), m.group(2), m.group(1), m.group(4), m.group(5)) if m else "sem prazo informado"


def linha_md(r):
    local = "/".join(x for x in (r.get("municipio"), r.get("uf")) if x)
    link = r.get("link_pncp") or ""
    final = " - [edital no PNCP](%s)" % link if link.startswith("https://") else ""
    return "- **%s** | %s (%s)  \n  %s  \n  %s%s\n" % (
        data_br(r.get("encerramento")), limpar_md(r.get("orgao"), 90), limpar_md(local, 60),
        limpar_md(r.get("objeto")), moeda(r.get("valor")), final)


# ------------------------------------------------------------------- PNCP

_trava = threading.Lock()
_proxima = [0.0]       # instante em que a proxima requisicao pode sair (vale para todas as consultas)
_pncp = {"inicio": None, "sucessos": 0}   # para perceber logo quando o PNCP esta fora do ar


class PncpForaDoAr(Exception):
    pass


def _pncp_fora():
    """Verdadeiro se, desde o inicio da coleta, o PNCP nao respondeu nenhuma consulta por PNCP_DESISTIR_MIN minutos."""
    ini = _pncp["inicio"]
    return bool(ini) and _pncp["sucessos"] == 0 and time.time() - ini > PNCP_DESISTIR_MIN * 60


def _esperar_vez(extra=0.0):
    """Todas as consultas passam por aqui: mantem o ritmo e respeita pausas pedidas pelo PNCP."""
    with _trava:
        if extra:
            _proxima[0] = max(_proxima[0], time.time() + extra)
        agora_t = time.time()
        espera = max(0.0, _proxima[0] - agora_t)
        _proxima[0] = max(agora_t, _proxima[0]) + INTERVALO
    if espera:
        time.sleep(espera)


def pedir(url, tentativas=7):
    ultimo = None
    for i in range(tentativas):
        if _pncp_fora():
            raise PncpForaDoAr("o PNCP nao respondeu nenhuma consulta em %d min" % PNCP_DESISTIR_MIN)
        _esperar_vez()
        try:
            req = urllib.request.Request(url, headers={
                "Accept": "application/json", "User-Agent": "CONSOL-RadarLicitacoes/2.0"})
            with urllib.request.urlopen(req, timeout=60) as r:
                corpo = r.read()
            resposta = json.loads(corpo) if corpo else {"data": [], "totalPaginas": 0}
            with _trava:
                _pncp["sucessos"] += 1
            return resposta
        except urllib.error.HTTPError as e:
            ultimo = e
            if e.code == 400:
                raise
            if e.code == 429 and i < tentativas - 1:
                try:
                    pausa = float(e.headers.get("Retry-After") or 0)
                except (TypeError, ValueError):
                    pausa = 0
                _esperar_vez(extra=max(pausa, 20 * (i + 1)))   # todas as consultas param juntas
                continue
            if e.code in (500, 502, 503, 504) and i < tentativas - 1:
                time.sleep(3 * (i + 1))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, json.JSONDecodeError) as e:
            ultimo = e
            if i < tentativas - 1:
                time.sleep(3 * (i + 1))
                continue
            raise
    raise ultimo


def coletar_par(uf, modalidade, data_final, prazo_final):
    if ARQ_MOCK:
        with open(ARQ_MOCK, "r", encoding="utf-8") as f:
            todos = json.load(f)
        return [r for r in todos if (r.get("unidadeOrgao") or {}).get("ufSigla") == uf
                and str(r.get("modalidadeId")) == str(modalidade)]
    itens, tamanho, pagina = [], TAMANHO_PAGINA, 1
    while True:
        if time.time() > prazo_final:
            raise TimeoutError("tempo maximo da coleta")
        params = {"dataFinal": data_final, "codigoModalidadeContratacao": modalidade,
                  "uf": uf, "pagina": pagina, "tamanhoPagina": tamanho}
        try:
            dados = pedir(API + "?" + urllib.parse.urlencode(params))
        except urllib.error.HTTPError as e:
            if e.code == 400 and tamanho > 10:
                tamanho, pagina, itens = 10, 1, []
                continue
            raise
        lote = dados.get("data") or []
        itens.extend(lote)
        total = min(dados.get("totalPaginas") or 0, PAGINAS_MAXIMO)
        if not lote or pagina >= total:
            return itens
        pagina += 1


def normalizar(r):
    org = r.get("orgaoEntidade") or {}
    un = r.get("unidadeOrgao") or {}
    cnpj, ano, seq = org.get("cnpj") or "", r.get("anoCompra"), r.get("sequencialCompra")
    return {
        "id": r.get("numeroControlePNCP") or "%s-%s-%s" % (cnpj, ano, seq),
        "orgao": (org.get("razaoSocial") or "").strip(),
        "unidade": (un.get("nomeUnidade") or "").strip(),
        "uf": un.get("ufSigla") or "",
        "municipio": un.get("municipioNome") or "",
        "objeto": (r.get("objetoCompra") or "").strip(),
        "modalidade": r.get("modalidadeNome") or "",
        "situacao": r.get("situacaoCompraNome") or "",
        "numero": r.get("numeroCompra") or "",
        "ano": ano,
        "abertura": r.get("dataAberturaProposta"),
        "encerramento": r.get("dataEncerramentoProposta"),
        "valor": r.get("valorTotalEstimado"),
        "link_pncp": ("https://pncp.gov.br/app/editais/%s/%s/%s" % (cnpj, ano, seq)) if cnpj and ano and seq else "",
        "link_origem": r.get("linkSistemaOrigem") or "",
    }


# ------------------------------------------------------------------- GOINFRA (site proprio)
# A GOINFRA divulga no portal SGL; parte do que publica la nao aparece no PNCP.

# A pagina inicial mostra so as 5 mais novas; a primeira da lista abaixo traz todas as "em andamento".
GOINFRA_URLS = ["https://sgl.goinfra.go.gov.br/portal_licitacao/index.php?pesquisa=1&modalidade=0&edital=&situacao=A",
                "http://sgl.goinfra.go.gov.br/portal_licitacao/index.php",
                "https://sgl.goinfra.go.gov.br/portal_licitacao/index.php"]
GOINFRA_BASE = "http://sgl.goinfra.go.gov.br/portal_licitacao/"
GOINFRA_MODALIDADES = {"PE": "Pregão Eletrônico", "PE SRP": "Pregão Eletrônico (SRP)", "PP": "Pregão Presencial",
                       "PP SRP": "Pregão Presencial (SRP)", "CO": "Concorrência", "CO SRP": "Concorrência (SRP)",
                       "TP": "Tomada de Preços", "DL": "Dispensa de Licitação", "IN": "Inexigibilidade",
                       "CV": "Convite", "CP": "Concurso"}


class _Tabelas(HTMLParser):
    """Le todas as tabelas da pagina: lista de {secao, linhas:[[{texto, href}...]]}."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.tabelas, self._tab, self._linha, self._cel = [], None, None, None
        self._texto_solto, self.secao = [], ""

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "table":
            self._tab = {"secao": self.secao, "linhas": []}
        elif tag == "tr" and self._tab is not None:
            self._linha = []
        elif tag in ("td", "th") and self._linha is not None:
            self._cel = {"texto": "", "href": ""}
        elif tag == "a" and self._cel is not None and a.get("href") and not self._cel["href"]:
            self._cel["href"] = a["href"]
        elif tag in ("br", "p") and self._cel is not None:
            self._cel["texto"] += " "

    def handle_endtag(self, tag):
        if tag in ("td", "th") and self._cel is not None and self._linha is not None:
            self._cel["texto"] = re.sub(r"\s+", " ", self._cel["texto"]).strip()
            self._linha.append(self._cel)
            self._cel = None
        elif tag == "tr" and self._linha is not None and self._tab is not None:
            if self._linha:
                self._tab["linhas"].append(self._linha)
            self._linha = None
        elif tag == "table" and self._tab is not None:
            self.tabelas.append(self._tab)
            self._tab = None

    def handle_data(self, data):
        if self._cel is not None:
            self._cel["texto"] += data
        else:
            t = sem_acento(data).strip()
            if t:
                if "andamento" in t and "licita" in t:
                    self.secao = "andamento"
                elif "conclu" in t and "licita" in t:
                    self.secao = "concluidas"


def _byte_latin1(erro):
    """Paginas que misturam UTF-8 com algum byte em Latin-1 (caso da GOINFRA): corrige so o byte, nao a pagina toda."""
    return erro.object[erro.start:erro.end].decode("cp1252", "replace"), erro.end


codecs.register_error("byte_latin1", _byte_latin1)


def _ler_pagina(url, tempo=60):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (CONSOL-RadarLicitacoes/2.0)",
                                               "Accept": "text/html"})
    with urllib.request.urlopen(req, timeout=tempo) as r:
        bruto = r.read()
    return bruto.decode("utf-8", "byte_latin1")


def interpretar_goinfra(html):
    """Transforma o HTML do portal em registros no mesmo formato do PNCP (ja normalizados)."""
    p = _Tabelas()
    p.feed(html)
    itens = []
    for tab in p.tabelas:
        if tab["secao"] == "concluidas":
            continue
        linhas = tab["linhas"]
        cab = None
        for i, l in enumerate(linhas):
            nomes = [sem_acento(c["texto"]) for c in l]
            if "edital" in nomes and "objeto" in nomes:
                cab = {n: j for j, n in enumerate(nomes)}
                dados = linhas[i + 1:]
                break
        if not cab:
            continue
        col = lambda *chaves: next((cab[k] for k in chaves if k in cab), None)
        c_ed, c_lote, c_mod, c_obj = col("edital"), col("lote"), col("modalidade"), col("objeto")
        c_val, c_data = col("orcamento", "valor"), col("data realizacao", "data")
        for l in dados:
            if len(l) <= max(x for x in (c_ed, c_obj) if x is not None):
                continue
            ed = l[c_ed]
            num_ano = re.search(r"(\d+)\s*/\s*(\d{4})", ed["texto"])
            href = ed["href"]
            if href and not href.lower().startswith("http"):
                href = urllib.parse.urljoin(GOINFRA_BASE, href.strip())
            idl = re.search(r"idLicitacao=(\d+)", href or "")
            lote = (l[c_lote]["texto"] if c_lote is not None and c_lote < len(l) else "").strip()
            cod = (l[c_mod]["texto"] if c_mod is not None and c_mod < len(l) else "").strip()
            val = None
            if c_val is not None and c_val < len(l):
                m = re.search(r"([\d.]+,\d{2})", l[c_val]["texto"])
                if m:
                    val = float(m.group(1).replace(".", "").replace(",", "."))
            enc = None
            if c_data is not None and c_data < len(l):
                m = re.search(r"(\d{2})/(\d{2})/(\d{4})(?:\s+(\d{2}):(\d{2})(?::(\d{2}))?)?", l[c_data]["texto"])
                if m:
                    enc = "%s-%s-%sT%s:%s:%s" % (m.group(3), m.group(2), m.group(1), m.group(4) or "00", m.group(5) or "00", m.group(6) or "00")
            objeto = l[c_obj]["texto"].strip().strip('"').strip()
            if not (num_ano or idl) or not objeto:
                continue
            # a lista completa guarda anos de sessoes passadas; sem data, so vale o edital deste ano ou do proximo
            if (enc and enc < iso(agora() - timedelta(days=DIAS_GUARDAR))) or (
                    not enc and num_ano and int(num_ano.group(2)) < agora().year):
                continue
            itens.append({
                "id": "goinfra-%s-%s" % (idl.group(1) if idl else ed["texto"], lote or "0"),
                "orgao": "AGENCIA GOIANA DE INFRAESTRUTURA E TRANSPORTES - GOINFRA",
                "unidade": "", "uf": "GO", "municipio": "",
                "objeto": objeto,
                "modalidade": GOINFRA_MODALIDADES.get(cod.upper(), cod),
                "situacao": "Em andamento",
                "numero": (num_ano.group(1) if num_ano else ed["texto"]) + (" (lote %s)" % lote if lote and lote not in ("0", "00", "1", "01") else ""),
                "ano": int(num_ano.group(2)) if num_ano else None,
                "abertura": enc, "encerramento": enc, "valor": val,
                "link_pncp": "", "link_origem": href or GOINFRA_URLS[0],
                "fonte": "site da GOINFRA (SGL)", "_casar": r"goinfra|goiana de infra",
            })
    return itens


def coletar_goinfra():
    """Devolve a lista da GOINFRA, ou None se o site nao respondeu (a coleta segue sem ela)."""
    try:
        arq = os.environ.get("RADAR_MOCK_GOINFRA")
        if arq:
            with open(arq, "r", encoding="utf-8") as f:
                html = f.read()
        else:
            html, ultimo = None, None
            for url in GOINFRA_URLS:
                try:
                    html = _ler_pagina(url)
                    break
                except Exception as e:  # noqa: BLE001
                    ultimo = e
            if html is None:
                raise ultimo
        itens = interpretar_goinfra(html)
        print("GOINFRA (site proprio): %d licitacao(oes) em andamento lida(s)." % len(itens))
        if not itens:
            print("  aviso: a pagina da GOINFRA abriu, mas nenhuma licitacao foi reconhecida (o formato pode ter mudado).")
        return itens
    except Exception as e:  # noqa: BLE001 - nunca derrubar a coleta do PNCP por causa de um site
        print("GOINFRA (site proprio): nao foi possivel ler (%s). A coleta segue so com o PNCP." % e)
        return None


# ------------------------------------------------------------------- DER-MG (site proprio)
# Pagina "Concorrencias <ano>": uma tabela (edital, data de publicacao, descricao, situacao).
# A data da sessao e o valor orcado ficam na pagina de cada edital; so abrimos as que estao abertas.

DERMG_BASE = "https://www.der.mg.gov.br/"
DERMG_ORGAO = "DEPARTAMENTO DE EDIFICACOES E ESTRADAS DE RODAGEM DE MINAS GERAIS - DER-MG"
DERMG_MAX_DETALHES = 60
RX_DERMG_ENCERRADA = re.compile(r"homologa|extrato de contrato|revoga|deserta|fracassad|anulad|cancelad|encerrad")


def _texto_da_pagina(html):
    class _T(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.partes, self._ignorar = [], 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self._ignorar += 1
            elif tag in ("br", "p", "div", "tr", "li", "h1", "h2", "h3", "h4", "td", "th"):
                self.partes.append(" ")

        def handle_endtag(self, tag):
            if tag in ("script", "style") and self._ignorar:
                self._ignorar -= 1

        def handle_data(self, d):
            if not self._ignorar:
                self.partes.append(d)
    t = _T()
    t.feed(html)
    return re.sub(r"\s+", " ", " ".join(t.partes)).strip()


def interpretar_dermg_lista(html):
    p = _Tabelas()
    p.feed(html)
    saida = []
    for tab in p.tabelas:
        for l in tab["linhas"]:
            if len(l) < 3:
                continue
            ed = l[0]
            m = re.search(r"(\d{5,8})\s+(\d{1,6})\s*/\s*(\d{4})", ed["texto"])
            if not m or not ed["href"]:
                continue
            saida.append({
                "numero_completo": "%s %s/%s" % (m.group(1), m.group(2), m.group(3)),
                "numero": m.group(2), "ano": int(m.group(3)),
                "descricao": l[2]["texto"] if len(l) > 2 else "",
                "situacao": l[3]["texto"] if len(l) > 3 else "",
                "href": urllib.parse.urljoin(DERMG_BASE, ed["href"]),
            })
    return saida


def interpretar_dermg_detalhe(html):
    t = _texto_da_pagina(html)
    det = {}
    m = re.search(r"Modalidade\s*:?\s*(.+?)\s+(?:Objeto|Valor|Data Abertura)\b", t)
    if m:
        det["modalidade"] = m.group(1).strip(" :")
    m = re.search(r"Objeto\s*:?\s*(.+?)\s+(?:Valor Or[cç]ado|Data Abertura|Acessos|Fone|E-mail)\b", t)
    if m:
        det["objeto"] = m.group(1).strip(" :")
    m = re.search(r"Valor Or[cç]ado\s*:?\s*R\$\s*([\d.]+,\d{2})", t)
    if m:
        det["valor"] = float(m.group(1).replace(".", "").replace(",", "."))
    m = re.search(r"Data Abertura\s*:?\s*(\d{2})/(\d{2})/(\d{4})(?:\s*(?:[aàá]s)?\s*(\d{1,2})[:h](\d{2}))?", t)
    if m:
        det["encerramento"] = "%s-%s-%sT%02d:%s:00" % (m.group(3), m.group(2), m.group(1), int(m.group(4) or 0), m.group(5) or "00")
    return det


def _ler_dermg(url):
    mock = os.environ.get("RADAR_MOCK_DERMG")      # pasta de testes: lista.html e det-<id>.html
    if mock:
        m = re.search(r"/(\d+)-edital", url)
        nome = ("det-%s.html" % m.group(1)) if m else "lista.html"
        with open(os.path.join(mock, nome), "r", encoding="utf-8") as f:
            return f.read()
    return _ler_pagina(url)


def coletar_dermg():
    """Concorrencias abertas do DER-MG, ou None se o site nao respondeu."""
    try:
        inicio = time.time()
        itens, ano = [], agora().year
        lista = []
        for a in (ano, ano + 1):
            try:
                lista += interpretar_dermg_lista(_ler_dermg(DERMG_BASE + "transparencia/licitacoes/concorrencias-%d" % a))
            except Exception as e:  # noqa: BLE001 - a pagina do ano seguinte pode nao existir ainda
                if a == ano:
                    raise
        abertas = [r for r in lista if not RX_DERMG_ENCERRADA.search(sem_acento(r["situacao"]))]
        print("DER-MG (site proprio): %d edital(is) na pagina, %d sem homologacao/contrato." % (len(lista), len(abertas)))
        for r in abertas[:DERMG_MAX_DETALHES]:
            if time.time() - inicio > 600:
                break
            det = {}
            try:
                det = interpretar_dermg_detalhe(_ler_dermg(r["href"]))
            except Exception as e:  # noqa: BLE001
                print("  aviso: nao abri %s (%s)" % (r["numero_completo"], e))
            enc = det.get("encerramento")
            if isinstance(enc, str) and enc < iso(agora() - timedelta(days=1)):
                continue        # sessao ja passou: nao esta mais aberta para propostas
            itens.append({
                "id": "dermg-" + re.sub(r"\W+", "", r["numero_completo"]),
                "orgao": DERMG_ORGAO, "unidade": "", "uf": "MG", "municipio": "",
                "objeto": det.get("objeto") or r["descricao"],
                "modalidade": det.get("modalidade") or "Concorrência",
                "situacao": r["situacao"][:80], "numero": r["numero"].lstrip("0") or r["numero"], "ano": r["ano"],
                "abertura": enc, "encerramento": enc, "valor": det.get("valor"),
                "link_pncp": "", "link_origem": r["href"],
                "fonte": "site do DER-MG", "_casar": r"estradas de rodagem de minas|edificacoes e estradas",
            })
            time.sleep(0.8)
        print("DER-MG (site proprio): %d licitacao(oes) aberta(s) lida(s)." % len(itens))
        if abertas and not itens:
            print("  aviso: havia editais sem homologacao, mas nenhum foi aproveitado (datas passadas ou formato novo).")
        return itens
    except Exception as e:  # noqa: BLE001 - nunca derrubar a coleta do PNCP por causa de um site
        print("DER-MG (site proprio): nao foi possivel ler (%s). A coleta segue so com o PNCP." % e)
        return None


# ------------------------------------------------------------------- DER-PR (site proprio)
# Pagina "Licitacoes em andamento": blocos de texto (Publicacao, Objeto, Valor estimado, GMS).
# A pagina nao traz data da sessao nem link por edital (o detalhe fica no Compras Parana).

DERPR_URL = "https://www.der.pr.gov.br/Pagina/Licitacoes-em-andamento"
DERPR_ORGAO = "DEPARTAMENTO DE ESTRADAS DE RODAGEM DO PARANA - DER-PR"
RX_DERPR = re.compile(
    r"(\d{2}/\d{2}/\d{4})\s+(?:Objeto\s*:?\s*)?((?:(?!\d{2}/\d{2}/\d{4}).){10,1800}?)\s+"
    r"Valor\s+estimado\s*:?\s*(R\$\s*[\d.]+,\d{2}|[A-Za-zÀ-ú]+)\s+"
    r"GMS\s*:?\s*(\d+)\s*/\s*(\d{4})"
    r"(?:\s+((?:Concorr[êe]ncia|Preg[ãa]o|Dispensa|Inexigibilidade|Tomada|Credenciamento|Chamamento|Di[áa]logo)"
    r"[^()]{0,40}(?:\([^)]{0,90}\))?))?", re.I)


def interpretar_derpr(html):
    t = _texto_da_pagina(html)
    itens = []
    for m in RX_DERPR.finditer(t):
        pub, objeto, val, num, ano, mod = m.groups()
        objeto = re.sub(r"^(Objeto\s*:?\s*)", "", objeto.strip(), flags=re.I).strip(" :")
        v = None
        mv = re.search(r"([\d.]+,\d{2})", val)
        if mv:
            v = float(mv.group(1).replace(".", "").replace(",", "."))
        itens.append({
            "id": "derpr-%s-%s" % (num, ano),
            "orgao": DERPR_ORGAO, "unidade": "", "uf": "PR", "municipio": "",
            "objeto": objeto,
            "modalidade": (mod or "Licitação").strip(),
            "situacao": "Em andamento (publicado em %s)" % pub,
            "numero": num, "ano": int(ano),
            "abertura": None, "encerramento": None, "valor": v,
            "link_pncp": "", "link_origem": DERPR_URL,
            "fonte": "site do DER-PR", "_casar": r"estradas de rodagem do parana|\bder\b",
        })
    return itens


def coletar_derpr():
    """Licitacoes em andamento do DER-PR, ou None se o site nao respondeu."""
    try:
        arq = os.environ.get("RADAR_MOCK_DERPR")
        if arq:
            with open(arq, "r", encoding="utf-8") as f:
                html = f.read()
        else:
            html = _ler_pagina(DERPR_URL)
        itens = interpretar_derpr(html)
        print("DER-PR (site proprio): %d licitacao(oes) em andamento lida(s)." % len(itens))
        if not itens:
            print("  aviso: a pagina do DER-PR abriu, mas nenhuma licitacao foi reconhecida (o formato pode ter mudado).")
            return None      # nao apaga o que ja estava guardado
        return itens
    except Exception as e:  # noqa: BLE001 - nunca derrubar a coleta do PNCP por causa de um site
        print("DER-PR (site proprio): nao foi possivel ler (%s). A coleta segue so com o PNCP." % e)
        return None


# ------------------------------------------------------------------- DER-RO / SEOSP (portal da SUPEL)
# As licitacoes de Rondonia ficam no portal da SUPEL (todos os orgaos juntos). Lemos as primeiras paginas
# da lista (mais novas primeiro), abrimos a pagina de cada edital de obra/servico e ficamos com as abertas.

RO_LISTA = "https://rondonia.ro.gov.br/supel/licitacoes/"
RO_PAGINAS = 30
RO_MAX_DETALHES = 200
RO_TEMPO_MAX = 420
RX_RO_IGNORAR = re.compile(r"dispensa|chamamento|inexigibilidade|leilao|consulta publica|contratacao direta|credenciamento")
RX_RO_ENCERRADA = re.compile(r"deserta|revogad|anulad|homologad|fracassad|cancelad|encerrad|suspens")
RO_ROTULOS = ["Unidade Administrativa", "Modalidade", "Nº Licitação", "Objeto", "Data da Abertura", "Horário da Abertura",
              "Valor Estimado", "Situação", "Fase Processual", "Dotação Orçamentária", "Arquivo", "Endereço Eletrônico"]


class _Ancoras(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.achados, self._href, self._txt = [], None, []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href, self._txt = dict(attrs).get("href") or "", []

    def handle_data(self, d):
        if self._href is not None:
            self._txt.append(d)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            self.achados.append((self._href, re.sub(r"\s+", " ", "".join(self._txt)).strip()))
            self._href = None


def interpretar_ro_lista(html):
    p = _Ancoras()
    p.feed(html)
    saida, vistos = [], set()
    for href, txt in p.achados:
        idm = re.search(r"/licitacao/(\d+)/?|post_type=licitacao&(?:amp;)?p=(\d+)", href)
        m = re.match(r"(.+?)\s*[-–]\s*(\d+)\s*/\s*(\d{4})\s*$", txt)
        if not idm or not m:
            continue
        pid = idm.group(1) or idm.group(2)
        if pid in vistos:
            continue
        vistos.add(pid)
        saida.append({"pid": pid, "modalidade": m.group(1).strip(), "numero": m.group(2), "ano": int(m.group(3)),
                      "href": "https://rondonia.ro.gov.br/licitacao/%s/" % pid})
    return saida


def interpretar_ro_detalhe(html):
    t = _texto_da_pagina(html)
    pos = []
    for r in RO_ROTULOS:
        m = re.search(re.escape(r) + r"\s*(?:\([^)]*\))?\s*:?", t)
        if m:
            pos.append((m.start(), m.end(), r))
    pos.sort()
    campos = {}
    for i, (ini, fim, r) in enumerate(pos):
        fim_valor = pos[i + 1][0] if i + 1 < len(pos) else len(t)
        campos.setdefault(r, t[fim:fim_valor].strip(" :-"))
    det = {}
    if campos.get("Unidade Administrativa"):
        det["unidade"] = campos["Unidade Administrativa"][:90]
    if campos.get("Dotação Orçamentária"):
        det["dotacao"] = campos["Dotação Orçamentária"][:200]
    if campos.get("Objeto"):
        det["objeto"] = campos["Objeto"][:900]
    if campos.get("Situação"):
        det["situacao"] = campos["Situação"][:60]
    m = re.search(r"(\d{2})/(\d{2})/(\d{4})", campos.get("Data da Abertura", ""))
    if m:
        h = re.search(r"(\d{1,2})[:h](\d{2})", campos.get("Horário da Abertura", ""))
        det["encerramento"] = "%s-%s-%sT%02d:%s:00" % (m.group(3), m.group(2), m.group(1), int(h.group(1)) if h else 0, h.group(2) if h else "00")
    m = re.search(r"([\d.]+,\d{2})", campos.get("Valor Estimado", ""))
    if m:
        det["valor"] = float(m.group(1).replace(".", "").replace(",", "."))
    return det


def _ler_ro(url):
    mock = os.environ.get("RADAR_MOCK_RO")        # pasta de testes: lista-<n>.html e det-<id>.html
    if mock:
        m = re.search(r"/pg/(\d+)", url)
        d = re.search(r"/licitacao/(\d+)", url)
        nome = ("det-%s.html" % d.group(1)) if d else ("lista-%s.html" % (m.group(1) if m else "1"))
        with open(os.path.join(mock, nome), "r", encoding="utf-8") as f:
            return f.read()
    return _ler_pagina(url)


def coletar_ro():
    """Licitacoes abertas de obras/servicos da SUPEL-RO (DER e SEOSP), ou None se o portal nao respondeu."""
    try:
        inicio = time.time()
        lista = []
        for n in range(1, RO_PAGINAS + 1):
            try:
                lista += interpretar_ro_lista(_ler_ro(RO_LISTA if n == 1 else RO_LISTA + "pg/%d/" % n))
            except Exception as e:  # noqa: BLE001
                if n == 1:
                    raise
                print("  aviso: pagina %d da SUPEL nao abriu (%s); seguindo com as anteriores." % (n, e))
                break
            time.sleep(0.6)
        candidatas = [r for r in lista if not RX_RO_IGNORAR.search(sem_acento(r["modalidade"]))]
        print("SUPEL-RO: %d licitacao(oes) lida(s) em %d pagina(s); %d de modalidade que interessa." % (len(lista), RO_PAGINAS, len(candidatas)))
        itens = []
        for r in candidatas[:RO_MAX_DETALHES]:
            if time.time() - inicio > RO_TEMPO_MAX:
                print("  aviso: tempo da SUPEL esgotado; o resto fica para a proxima coleta.")
                break
            try:
                det = interpretar_ro_detalhe(_ler_ro(r["href"]))
            except Exception as e:  # noqa: BLE001
                print("  aviso: nao abri %s (%s)" % (r["href"], e))
                continue
            finally:
                time.sleep(0.6)
            enc = det.get("encerramento")
            if RX_RO_ENCERRADA.search(sem_acento(det.get("situacao", ""))):
                continue
            if isinstance(enc, str) and enc < iso(agora() - timedelta(days=1)):
                continue
            unidade = det.get("unidade") or ""
            if not re.search(r"\b(der|seosp)\b", sem_acento(unidade + " " + det.get("dotacao", ""))):
                continue        # so DER e SEOSP (obras e servicos publicos); o resto da SUPEL nao e do nosso setor
            nome_unid = "DER-RO" if re.search(r"\bder\b", sem_acento(unidade)) else "SEOSP-RO"
            orgao = {"DER-RO": "DEPARTAMENTO DE ESTRADAS DE RODAGEM DE RONDONIA - DER-RO",
                     "SEOSP-RO": "SECRETARIA DE ESTADO DE OBRAS E SERVICOS PUBLICOS DE RONDONIA - SEOSP"}[nome_unid]
            objeto = det.get("objeto") or "%s %s/%s (%s)" % (r["modalidade"], r["numero"], r["ano"], nome_unid)
            itens.append({
                "id": "ro-%s" % r["pid"],
                "orgao": orgao, "unidade": unidade, "uf": "RO", "municipio": "",
                "objeto": objeto, "modalidade": r["modalidade"],
                "situacao": det.get("situacao") or "Aberta", "numero": r["numero"], "ano": r["ano"],
                "abertura": enc, "encerramento": enc, "valor": det.get("valor"),
                "link_pncp": "", "link_origem": r["href"],
                "fonte": "portal da SUPEL-RO", "_casar": r"rondonia|estradas de rodagem|\bder\b",
            })
        print("SUPEL-RO: %d licitacao(oes) aberta(s) do DER/SEOSP." % len(itens))
        return itens
    except Exception as e:  # noqa: BLE001 - nunca derrubar a coleta do PNCP por causa de um site
        print("SUPEL-RO: nao foi possivel ler (%s). A coleta segue sem ela." % e)
        return None


# ------------------------------------------------------------------- outras fontes lidas direto
# Cada fonte tem um interpretar_X (texto da pagina -> lista de registros, sem internet: da para testar com amostras)
# e um coletar_X (busca as paginas). Uma fonte fora do ar so gera um aviso; as outras seguem.
# Para desligar uma fonte, apague a linha dela em FONTES_NOVAS.

MESES = {"janeiro": 1, "fevereiro": 2, "marco": 3, "abril": 4, "maio": 5, "junho": 6, "julho": 7, "agosto": 8,
         "setembro": 9, "outubro": 10, "novembro": 11, "dezembro": 12}
FONTES_NOVAS_TEMPO_MAX = 480     # segundos: fonte que passar disso para de abrir paginas e entrega o que ja leu


class _TextoELinks(HTMLParser):
    """Texto da pagina com quebra de linha a cada bloco e cada link marcado como [[endereco]] antes do seu texto."""
    BLOCOS = {"br", "p", "div", "tr", "li", "ul", "table", "blockquote", "article", "section", "td", "th",
              "h1", "h2", "h3", "h4", "h5", "hr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.partes, self._ignorar = [], 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._ignorar += 1
        elif tag in self.BLOCOS:
            self.partes.append("\n")
        elif tag == "a":
            self.partes.append("[[%s]]" % (dict(attrs).get("href") or "").strip())

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self._ignorar = max(0, self._ignorar - 1)
        elif tag in self.BLOCOS:
            self.partes.append("\n")

    def handle_data(self, d):
        if not self._ignorar:
            self.partes.append(re.sub(r"\s+", " ", d))


def texto_e_links(html):
    p = _TextoELinks()
    p.feed(html)
    linhas = (re.sub(r"\s+", " ", l).strip() for l in "".join(p.partes).split("\n"))
    return "\n".join(l for l in linhas if l)


def sem_links(t):
    return re.sub(r"\s+", " ", re.sub(r"\[\[.*?\]\]", " ", t or "")).strip()


def ler_data(texto):
    """Primeira data do texto (05/02/2027, ou 5 de fevereiro de 2027), com a hora que vier logo depois. None se nao houver."""
    t = sem_acento(texto)
    m = re.search(r"(\d{1,2})/(\d{1,2})/(\d{4})", t)
    if m:
        dia, mes, ano = int(m.group(1)), int(m.group(2)), int(m.group(3))
    else:
        m = re.search(r"(\d{1,2})[oº]?\s+de\s+([a-z]+)\s+(?:de\s+)?(\d{4})", t)
        if not m or m.group(2) not in MESES:
            return None
        dia, mes, ano = int(m.group(1)), MESES[m.group(2)], int(m.group(3))
    h = re.search(r"\b(\d{1,2})\s*(?:h|:)\s*(\d{2})?", t[m.end():m.end() + 40])
    hora, minuto = (int(h.group(1)), int(h.group(2) or 0)) if h else (0, 0)
    try:
        return iso(datetime(ano, mes, dia, hora, minuto))
    except ValueError:
        return None


def ler_valor(texto):
    m = re.search(r"R\$\s*([\d.]+,\d{2})", texto or "")
    return float(m.group(1).replace(".", "").replace(",", ".")) if m else None


def ja_passou(encerramento):
    return isinstance(encerramento, str) and encerramento < iso(agora() - timedelta(days=1))


def registro(id_, orgao, uf, objeto, numero, ano, encerramento, link, fonte, casar, **mais):
    r = {"id": id_, "orgao": orgao, "unidade": "", "uf": uf, "municipio": "", "objeto": sem_links(objeto),
         "modalidade": "Licitação", "situacao": "Aberta", "numero": str(numero), "ano": int(ano) if ano else None,
         "abertura": encerramento, "encerramento": encerramento, "valor": None,
         "link_pncp": "", "link_origem": link, "fonte": fonte, "_casar": casar}
    r.update(mais)
    return r


# --- Banco Mundial: selecoes de consultoria dos programas rodoviarios que ele financia nos estados.
# Seguem as regras do banco, entao podem nao sair no PNCP. O banco publica a lista em formato aberto (JSON).
BM_API = "https://search.worldbank.org/api/v2/procnotices?" + urllib.parse.urlencode({
    "format": "json", "project_ctry_name_exact": "Brazil", "rows": 100, "os": 0,
    "srt": "submission_deadline_date", "order": "desc",
    "fl": "id,notice_type,noticedate,submission_deadline_date,submission_deadline_time,project_name,"
          "bid_reference_no,bid_description,procurement_group,procurement_method_name,contact_organization"})
RX_BM_RODOVIA = re.compile(r"\broads?\b|highway|rodovi|estrada|transport|logistic|\bponte|\bbridge")
BM_ESTADOS = {"acre": "AC", "alagoas": "AL", "amapa": "AP", "amazonas": "AM", "bahia": "BA", "ceara": "CE",
              "distrito federal": "DF", "espirito santo": "ES", "goias": "GO", "maranhao": "MA",
              "mato grosso do sul": "MS", "mato grosso": "MT", "minas gerais": "MG", "para": "PA", "paraiba": "PB",
              "parana": "PR", "pernambuco": "PE", "piaui": "PI", "rio de janeiro": "RJ", "rio grande do norte": "RN",
              "rio grande do sul": "RS", "rondonia": "RO", "roraima": "RR", "santa catarina": "SC", "sao paulo": "SP",
              "sergipe": "SE", "tocantins": "TO"}


def interpretar_banco_mundial(dados):
    itens = []
    for a in (dados or {}).get("procnotices") or []:
        projeto, desc = a.get("project_name") or "", a.get("bid_description") or ""
        if a.get("procurement_group") != "CS" or "individual" in (a.get("procurement_method_name") or "").lower():
            continue        # so consultoria, e so de empresa (consultor individual nao interessa)
        if a.get("notice_type") == "Contract Award" or not RX_BM_RODOVIA.search(sem_acento(projeto + " " + desc)):
            continue
        prazo = re.match(r"\d{4}-\d{2}-\d{2}", a.get("submission_deadline_date") or "")
        if not a.get("id") or not prazo:
            continue
        hora = a.get("submission_deadline_time") or ""
        # 00:00 e como o banco grava "sem hora": vale ate o fim do dia
        hora = hora if re.fullmatch(r"\d{2}:\d{2}", hora) and hora != "00:00" else "23:59"
        enc = "%sT%s:00" % (prazo.group(0), hora)
        if ja_passou(enc):
            continue
        onde = sem_acento(projeto + " " + (a.get("contact_organization") or ""))
        uf = next((s for rx in (r"state of (?:the )?%s\b", r"\b%s\b") for n, s in BM_ESTADOS.items() if re.search(rx % n, onde)), "")
        ano = re.search(r"\d{4}$", a.get("noticedate") or "")
        itens.append(registro(
            "bm-" + a["id"], a.get("contact_organization") or "Banco Mundial", uf,
            "Seleção de consultoria em programa de infraestrutura rodoviária do Banco Mundial (%s): %s" % (projeto, desc),
            a.get("bid_reference_no") or a["id"], ano.group(0) if ano else None, enc,
            "https://projects.worldbank.org/en/projects-operations/procurement-detail/" + a["id"],
            "Banco Mundial", "", modalidade="Seleção de consultoria (%s)" % (a.get("procurement_method_name") or "Banco Mundial")))
    return itens


def coletar_banco_mundial():
    return interpretar_banco_mundial(json.loads(_ler_pagina(BM_API)))


# --- Portal de Compras Publicas: usado por prefeituras, consorcios e algumas estatais.
PCP_BASE = "https://www.portaldecompraspublicas.com.br"
PCP_BUSCAS = ["rodovia"]      # a busca do portal e por trecho do objeto; acrescente termos aqui
PCP_PAGINAS = 6


def interpretar_pcp(html):
    itens, resto = [], texto_e_links(html)
    # cada cartao termina no link do processo: o texto entre dois links de processo e de um cartao so
    pedacos = re.split(r"\[\[(\S*?/processos/[a-z]{2}/[^\s\]]+)\]\]", resto)
    for texto, href in zip(pedacos[0::2], pedacos[1::2]):
        texto = texto[max(0, texto.rfind("Nº do Processo:")):]
        m = re.search(r"Nº do Processo:\s*(\S+)", texto)
        p = re.search(r"Abertura das Propostas:\s*([^\n]+)", texto)
        if not m or not p or "recebendo propostas" not in texto.lower():
            continue
        enc = ler_data(p.group(1))
        meio = texto[m.end():p.start()].split("\n")
        objeto = max((sem_links(l) for l in meio), key=len, default="")
        if not objeto or ja_passou(enc):
            continue
        comprador = re.search(r"Comprador:\s*([^\n]+)", texto)
        comprador = sem_links(comprador.group(1)) if comprador else ""
        mod = re.search(r"Modalidade:\s*([^\n]+)", texto)
        cidade = re.sub(r"^.*?\b(?:municipio|prefeitura(?: municipal)?|municipal) (?:de|do|da|dos|das) ", "", sem_acento(comprador))
        ano = re.search(r"(20\d{2})\D*$", m.group(1))
        itens.append(registro(
            "pcp-" + href.rstrip("/").rsplit("-", 1)[-1], comprador, re.search(r"/processos/([a-z]{2})/", href).group(1).upper(),
            objeto, m.group(1), ano.group(1) if ano else agora().year, enc, urllib.parse.urljoin(PCP_BASE, href),
            "Portal de Compras Públicas", re.escape(cidade), modalidade=sem_links(mod.group(1)) if mod else "Licitação"))
    return itens


def coletar_pcp():
    itens = {}
    for termo in PCP_BUSCAS:
        for pagina in range(1, PCP_PAGINAS + 1):
            html = _ler_pagina(PCP_BASE + "/processos?" + urllib.parse.urlencode(
                {"objeto": termo, "filtroEspecial": 3, "pagina": pagina}))
            lote = interpretar_pcp(html)
            novos = [r for r in lote if r["id"] not in itens]
            itens.update({r["id"]: r for r in lote})
            if not novos:
                break
            time.sleep(1)
    return list(itens.values())


# --- ARTESP (agencia que regula as concessoes rodoviarias de SP): pagina unica, misturada com contratos e empenhos.
ARTESP_URL = "https://www.artesp.sp.gov.br/artesp/transparencia/contratos_e_compras_publicas/licitacoes"
RX_ARTESP_TITULO = re.compile(r"^(CONCORR[ÊE]NCIA|PREG[ÃA]O|AVISO DE CONTRATA[ÇC][ÃA]O|DISPENSA|CHAMAMENTO|CREDENCIAMENTO"
                              r"|CONTRATO|EMPENHO)\b(.*)$", re.I | re.M)


def interpretar_artesp(html):
    t, itens = texto_e_links(html), []
    titulos = list(RX_ARTESP_TITULO.finditer(t))
    for i, m in enumerate(titulos):
        num = re.search(r"(\d+)\s*/\s*(\d{4})", m.group(2))
        corpo = t[m.end():titulos[i + 1].start() if i + 1 < len(titulos) else len(t)]
        sessao = re.search(r"DATA DA SESS[ÃA]O[^:\n]*:\s*([^\n]+)", corpo, re.I)
        objeto = re.search(r"^OBJETO\s*:\s*(.+?)(?=\n[´`]?\s*[A-ZÇÃÕÁÉÍÓÚÊÔ !º]{4,}\s*:|\Z)", corpo, re.S | re.M)
        if not num or not sessao or not objeto:      # contratos e empenhos nao tem data de sessao
            continue
        enc = ler_data(sessao.group(1))
        if ja_passou(enc):
            continue
        itens.append(registro(
            "artesp-%s-%s" % (num.group(1), num.group(2)), "AGENCIA DE TRANSPORTE DO ESTADO DE SAO PAULO - ARTESP", "SP",
            objeto.group(1), num.group(1), num.group(2), enc, ARTESP_URL, "site da ARTESP", r"artesp",
            modalidade=(m.group(1) + m.group(2)[:m.group(2).find(num.group(0))]).strip(" ºNnº°.").title()))
    return itens


def coletar_artesp():
    return interpretar_artesp(_ler_pagina(ARTESP_URL))


# --- DER-SE: uma tabela por ano (Modalidade / No, Objeto, Valor, Data de Abertura, Status, Arquivos).
DERSE_URL = "https://der.se.gov.br/acervo_licitacoes/"


def interpretar_derse(html):
    p, itens = _Tabelas(), []
    p.feed(html)
    for tab in p.tabelas:
        for l in tab["linhas"]:
            m = re.search(r"(\d+)\s*/\s*(\d{4})", l[0]["texto"]) if len(l) >= 5 else None
            enc = ler_data(l[3]["texto"]) if m else None
            if not enc or ja_passou(enc) or re.search(r"finaliz|suspens|revog|anulad|cancel|desert|fracass", sem_acento(l[4]["texto"])):
                continue
            itens.append(registro(
                "derse-%s-%s" % (m.group(1), m.group(2)), "DEPARTAMENTO DE ESTRADAS DE RODAGEM DE SERGIPE - DER-SE", "SE",
                l[1]["texto"], m.group(1), m.group(2), enc, DERSE_URL, "site do DER-SE", r"infra-?estrutura rodoviaria|\bder\b|rodagem",
                modalidade=re.sub(r"\s*n[º°o.]*\s*\d+.*$", "", l[0]["texto"], flags=re.I), situacao=l[4]["texto"], valor=ler_valor(l[2]["texto"])))
    return itens


def coletar_derse():
    return interpretar_derse(_ler_pagina(DERSE_URL))


# --- DER-RJ: a lista (5 mais novas) so tem data de publicacao e titulo; prazo e objeto ficam na pagina de cada uma.
DERRJ_BASE = "https://www.der.rj.gov.br/"


def interpretar_derrj_lista(html):
    return [(m.group(1), sem_links(m.group(2))) for m in
            re.finditer(r"\[\[\S*?licitacao_completo\.asp\?ident=(\d+)\]\]([^\n]*)", texto_e_links(html))]


def interpretar_derrj_detalhe(html, ident, titulo):
    t = texto_e_links(html)
    campo = lambda rx: next((m.group(1).strip() for m in [re.search(rx, t, re.I)] if m), "")
    objeto = campo(r"\bOBJETO\s*:\s*([^\n]+)")
    data = campo(r"DATA (?:DA |DE )?(?:ABERTURA|LIMITE)[^:\n]*:\s*([^\n]+)")
    enc = ler_data(data)
    hora = re.search(r"(\d{1,2})\s*(?:h|:)\s*(\d{2})?", campo(r"Prazo para recebimento das propostas\s*:\s*([^\n]+)"))
    if enc and enc.endswith("T00:00:00") and hora:
        enc = "%sT%02d:%s:00" % (enc[:10], int(hora.group(1)), hora.group(2) or "00")
    if not enc or ja_passou(enc) or re.search(r"homologa", sem_acento(t)):
        return None
    num = re.search(r"(\d+)\s*/\s*(20\d{2})", titulo)
    return registro("derrj-" + ident, "DEPARTAMENTO DE ESTRADAS DE RODAGEM DO RIO DE JANEIRO - DER-RJ", "RJ",
                    objeto or titulo, num.group(1) if num else ident, num.group(2) if num else enc[:4], enc,
                    DERRJ_BASE + "licitacao_completo.asp?ident=" + ident, "site do DER-RJ", r"rodagem|\bder\b",
                    modalidade=(campo(r"\bMODALIDADE\s*:\s*([^\n]+)") or titulo)[:80],
                    valor=ler_valor(campo(r"VALOR ESTIMADO\s*:\s*([^\n]+)")))


def coletar_derrj():
    itens = []
    for ident, titulo in interpretar_derrj_lista(_ler_pagina(DERRJ_BASE + "licita.asp"))[:10]:
        r = interpretar_derrj_detalhe(_ler_pagina(DERRJ_BASE + "licitacao_completo.asp?ident=" + ident), ident, titulo)
        if r:
            itens.append(r)
        time.sleep(0.8)
    return itens


# --- SEINF-RR: lista por ano, com o numero e o comeco do objeto; prazo e valor ficam na pagina de cada edital.
SEINFRR_BASE = "https://seinf.rr.gov.br/"


def interpretar_seinfrr_lista(html):
    saida = []
    for href, titulo, resumo in re.findall(
            r"\[\[(https?://seinf\.rr\.gov\.br/download/[^\]]+)\]\]([^\n\[]+)([^\[]*)", texto_e_links(html)):
        num = re.search(r"(\d+)\s*/\s*(20\d{2})", titulo)
        if num and re.search(r"concorrencia|pregao|tomada|credenciamento", sem_acento(titulo)):
            aviso = re.search(r"adiamento|revoga|suspens|cancela|anula|resultado|errata", sem_acento(titulo))
            objeto = re.search(r"OBJETO\s*:\s*([^\n]+)", resumo, re.I)
            saida.append({"href": href, "titulo": titulo.strip(), "objeto": objeto.group(1) if objeto else "", "numero": int(num.group(1)), "ano": num.group(2),
                          "aviso": aviso.group(0) if aviso else ""})
    # edital com aviso de adiamento sem data, revogacao etc. nao e tratado como aberto
    parados = {(r["numero"], r["ano"]) for r in saida if r["aviso"] in ("adiamento", "revoga", "suspens", "cancela", "anula")}
    return [r for r in saida if not r["aviso"] and (r["numero"], r["ano"]) not in parados]


def interpretar_seinfrr_detalhe(html, r):
    t = texto_e_links(html)
    campo = lambda rx: next((m.group(1).strip() for m in [re.search(rx + r"\s*:?\s*\n?\s*([^\n]+)", t, re.I)] if m), "")
    enc = ler_data(campo(r"Data da Abertura da Sess[ãa]o") + " " + campo(r"\nHor[áa]rio"))
    objeto = campo(r"\bOBJETO") or r["objeto"]
    if not enc or ja_passou(enc) or not objeto:
        return None
    return registro("seinfrr-%s-%s-%s" % (r["numero"], r["ano"], re.sub(r"\W+", "", sem_acento(r["titulo"]))[:12]),
                    "SECRETARIA DE ESTADO DA INFRAESTRUTURA DE RORAIMA - SEINF-RR", "RR", objeto, r["numero"], r["ano"], enc,
                    r["href"], "site da SEINF-RR", r"infraestrutura|roraima",
                    modalidade=re.sub(r"^edital (de )?|\s*[-–]?\s*(edital )?n[º°o.]*\s*\d+.*$|^edital\s*[-–]\s*", "", r["titulo"], flags=re.I).strip(" -–").title(),
                    valor=ler_valor(campo(r"Valor Total Estimado")))


def coletar_seinfrr():
    inicio, lista, ano = time.time(), [], agora().year
    for a in (ano, ano + 1):
        for pagina in (1, 2):
            try:
                lista += interpretar_seinfrr_lista(_ler_pagina(SEINFRR_BASE + "download-category/%d/%s" % (a, "page/2/" if pagina == 2 else "")))
            except Exception:  # noqa: BLE001 - a pagina 2 ou o ano seguinte podem nao existir
                if a == ano and pagina == 1:
                    raise
                break
    itens = []
    for r in lista[:30]:
        if time.time() - inicio > FONTES_NOVAS_TEMPO_MAX:
            break
        d = interpretar_seinfrr_detalhe(_ler_pagina(r["href"]), r)
        if d:
            itens.append(d)
        time.sleep(0.8)
    return itens


# --- CODEVASF (estatal, licita pela Lei 13.303): uma lista por superintendencia e ano; prazo na pagina de cada edital.
# So abrimos os editais cujo titulo fala de rodovia/estrada/ponte E de servico de consultoria.
CODEVASF_UNIDADES = {
    "sede-brasilia-df": "DF", "1a-superintendencia-regional-montes-claros-mg": "MG", "2a-superintendencia-regional-bom-jesus-da-lapa-ba": "BA",
    "3a-superintendencia-regional-petrolina-pe": "PE", "4a-superintendencia-regional-aracaju-se": "SE", "5a-superintendencia-regional-penedo-al": "AL",
    "6a-superintendencia-regional-juazeiro-ba": "BA", "7a-superintendencia-regional-teresina-pi": "PI", "8a-superintendencia-regional-sao-luis-ma": "MA",
    "9a-superintendencia-regional-goiania-go": "GO", "10a-superintendencia-regional-palmas-to": "TO", "11a-superintendencia-regional-macapa-ap": "AP",
    "12a-superintendencia-regional-natal-rn": "RN", "13a-superintendencia-regional-joao-pessoa-pb": "PB", "14a-superintendencia-regional-fortaleza-ce": "CE",
    "15a-superintendencia-regional-recife-pe": "PE", "16a-superintendencia-regional-belo-horizonte-mg": "MG"}


def interpretar_codevasf_lista(html):
    saida = []
    for href, titulo in re.findall(r"\[\[([^\]]*/editais-publicados-em-\d{4}/[^\]]+)\]\]([^\n\[]+)", texto_e_links(html)):
        m = re.search(r"Edital\s*(?:n[º°o.]*\s*)?(\d+)\s*/\s*(\d{4})\s*[-–]?\s*(.*)", titulo, re.I)
        t = sem_acento(titulo)
        if m and RX_CONSULTORIA.search(t) and (RX_CONTEXTO_VIARIO.search(t) or RX_TEXTO_RODOVIA.search(t)):
            saida.append({"href": href, "numero": m.group(1), "ano": m.group(2), "objeto": m.group(3).strip()})
    return saida


def interpretar_codevasf_detalhe(html, r, uf):
    t = texto_e_links(html)
    data = re.search(r"Data de Abertura\s*:\s*([^\n]+)", t, re.I)
    enc = ler_data(data.group(1)) if data else None
    if not enc or ja_passou(enc):
        return None
    objeto = re.search(r"^Objeto\s*:?\s*\n([^\n]+)", t, re.I | re.M)
    return registro("codevasf-%s-%s-%s" % (uf.lower(), r["numero"], r["ano"]),
                    "COMPANHIA DE DESENVOLVIMENTO DOS VALES DO SAO FRANCISCO E DO PARNAIBA - CODEVASF", uf,
                    objeto.group(1) if objeto and len(objeto.group(1)) > 30 else r["objeto"], r["numero"], r["ano"], enc,
                    r["href"], "site da CODEVASF", r"codevasf|vale do sao francisco|vales do sao francisco",
                    modalidade="Licitação Eletrônica (Lei 13.303/2016)",
                    valor=ler_valor(t[t.find("Valor estimado"):] if "Valor estimado" in t else ""))


def coletar_codevasf():
    inicio, ano, itens, lidas = time.time(), agora().year, [], 0
    # o endereco muda todo ano (editais2026... / ...publicados-em-2026); o do ano seguinte pode ainda nao existir
    for a in (ano, ano + 1):
        for unidade, uf in CODEVASF_UNIDADES.items():
            if time.time() - inicio > FONTES_NOVAS_TEMPO_MAX:
                break
            url = "https://editais%d.codevasf.gov.br/licitacoes/%s/licitacoes-lei-13-303-2016/editais-publicados-em-%d" % (a, unidade, a)
            try:
                lista = interpretar_codevasf_lista(_ler_pagina(url, 30))
            except Exception as e:  # noqa: BLE001
                if a > ano or lidas == 0 and unidade != "sede-brasilia-df":
                    break        # endereco do ano seguinte ainda nao existe, ou o site todo esta fora
                print("  aviso: CODEVASF %s nao abriu (%s)" % (unidade, e))
                continue
            lidas += 1
            for r in lista[-15:]:
                try:
                    d = interpretar_codevasf_detalhe(_ler_pagina(r["href"], 30), r, uf)
                except Exception as e:  # noqa: BLE001
                    print("  aviso: nao abri %s (%s)" % (r["href"], e))
                    continue
                if d:
                    itens.append(d)
                time.sleep(0.6)
            time.sleep(0.6)
    if not lidas:
        raise OSError("nenhuma lista da CODEVASF abriu")
    return itens


FONTES_NOVAS = [
    ("Banco Mundial", coletar_banco_mundial),
    ("Portal de Compras Publicas", coletar_pcp),
    ("ARTESP", coletar_artesp),
    ("DER-SE", coletar_derse),
    ("DER-RJ", coletar_derrj),
    ("SEINF-RR", coletar_seinfrr),
    ("CODEVASF", coletar_codevasf),
]


def _ler_fonte(nome, funcao):
    """Le uma fonte sem nunca derrubar a coleta: em caso de erro, avisa e devolve lista vazia."""
    try:
        itens = funcao()
        sys.stdout.write("%s: %d licitacao(oes) aberta(s) lida(s).\n" % (nome, len(itens)))
        return itens
    except Exception as e:  # noqa: BLE001
        sys.stdout.write("::warning title=Fonte fora do ar::%s: nao foi possivel ler (%s). A coleta segue sem ela.\n" % (nome, e))
        return []


def semelhanca(a, b):
    """De 0 a 1: quanto do texto menor esta no maior (o PNCP costuma resumir o objeto). O segundo valor diz se os
    numeros do texto menor (rodovia, km, extensao) aparecem todos no maior."""
    pal = lambda t: {p for p in re.findall(r"[a-z0-9]+", sem_acento(t)) if len(p) > 3 or p.isdigit()}
    a, b = sorted((pal(a), pal(b)), key=len)
    return (len(a & b) / len(a) if a else 0.0), {p for p in a if p.isdigit()} <= b


def numeros_da_licitacao(numero):
    """'000054', 'CE0035' e '90017' viram {54}, {35} e {90017, 17} (o Compras.gov soma 90000 ao numero do orgao)."""
    m = re.search(r"\d+", str(numero or "").replace(".", ""))
    n = int(m.group(0)) if m else 0
    return {n, n - 90000} if 90000 < n < 100000 else {n}


def achar_no_pncp(rec, casar, do_pncp):
    """Id da mesma licitacao entre as que vieram do PNCP, ou None.
    Mesmo orgao, UF e ano, e: numero igual com objeto parecido; ou, se o numero for outro (a GOINFRA usa um numero
    no site e outro no PNCP), objeto quase identico com a mesma data de sessao."""
    if not casar:
        return None
    nums = numeros_da_licitacao(rec["numero"])
    for r in do_pncp:
        if r["uf"] != rec["uf"] or r["ano"] != rec["ano"] or not re.search(
                casar, sem_acento("%s %s" % (r["orgao"], r.get("unidade") or ""))):      # a GOINFRA sai no PNCP como "Estado de Goias"
            continue
        parecido, numeros_batem = semelhanca(r["objeto"], rec["objeto"])
        if parecido >= 0.35 and nums & numeros_da_licitacao(r["numero"]):
            return r["id"]
        if parecido >= 0.85 and numeros_batem and rec["encerramento"] and (r["encerramento"] or "")[:10] == rec["encerramento"][:10]:
            return r["id"]
    return None


# ------------------------------------------------------------------- modos

RX_SERVICOS, RX_CONTEXTOS, RX_EXCLUIR = montar_regex(SERVICOS), montar_regex(CONTEXTOS), montar_regex(PALAVRAS_EXCLUIR)


RX_URBANO = re.compile(r"\bruas?\b|\bavenidas?\b|\bav\.|calcament|\bcalcadas?\b|vias? publicas?|\bareas? urbanas?|urbaniza|vias? urbanas?|paralelepipedo"
                       r"|bloquete|\bbairros?\b|\bpracas?\b|loteamento|meio[- ]?fio|sarjeta|mobilidade urbana|drenagem urbana|perimetro urbano"
                       r"|\bviela|\btravessas?\b|\blogradouros?\b")
RX_RODOVIA_FORTE = re.compile(r"rodovias?\b|(?:obras?|infraestrutura|malha|conservacao|pavimento|sinalizacao) rodoviari[ao]s?|\bbr[- ]?\d{2,3}\b|\b(?:mg|sp|pr|go|ba|rj|es|sc|rs|mt|ms|pe|ce|ma|pa|pi|rn|pb|se|al|to|ro|ac|am|ap|rr|df|lmg|amg)[- ]?\d{2,3}\b"
                              r"|travessia urbana|contorno rodoviario|estradas? de rodagem")


# Escopo da CONSOL = CONSULTORIA (projetos, estudos, supervisao, monitoramento). Obra pura de execucao nao interessa.
# Contratacao integrada (projeto + obra no mesmo edital) interessa.
RX_CONSULTORIA = re.compile(
    r"elaboracao d[eoa]s? (?:\w+ )?(?:projetos?|estudos?|anteprojeto)|elaboracao e desenvolvimento|elaborar (?:o )?(?:os )?projetos?"
    r"|projetos? (?:basico|executivo|de engenharia|geometrico|de restauracao|de pavimento)|projetos? basico"
    r"|contratacao (?:semi-?)?integrada|anteprojeto|supervis|fiscaliza[cr]|gerenciament|gerenciador|consultoria"
    r"|\bestudos? (?:de |tecnicos?|ambientais?|geotecnic|hidrolog|viabilidade|trafego|preliminar|complementar)|estudos e projetos|topograf|geotecn|sondagem"
    r"|aerolevantamento|levantamento (?:topografico|cadastral|aerofotogrametrico|planialtimetrico|de campo)"
    r"|monitoramento|instrumenta[cr]|auscultacao|inspe[cr][ca]o (?:de|das|dos|da) (?:obras?|pontes?|oae|pavimento|rodovia|estruturas?)"
    r"|apoio (?:tecnico )?(?:a|ao|na|no) (?:fiscaliza|gerenciament|supervis)|assessoria tecnica|georreferenc|\bbim\b|licenciamento ambiental|desapropria"
    r"|engenharia consultiva|gerencia de pavimento|\biri\b|\bfwd\b|irregularidade (?:longitudinal|do pavimento)"
    r"|avaliacao tecnica independente|controle tecnologico|verificacao independente|auditoria tecnica|controle de qualidade das obras|ensaios (?:de|e) (?:laboratorio|campo)"
)


# Fora do escopo (nao e rodovia / nao e consultoria de engenharia rodoviaria), mesmo vindo de DER ou DNIT.
RX_FORA_ESCOPO = re.compile(r"incendio|bombeiro|\bppci\b|indigena|quilombola")
# Hidrovia, porto, ferrovia, aeroporto: fora, a menos que o texto fale de rodovia (ex.: apoio a fiscalizacao de obras rodoviarias e ferroviarias)
RX_FORA_MODAL = re.compile(r"hidrovi|portuari|ferrovi|aeroport|aeroviari|dragagem|eclusa|navegacao|metroviari|\bvlt\b")
# Estudo/licenca ambiental isolado nao interessa; so entra se tiver projeto, supervisao ou gerenciamento junto.
RX_AMBIENTAL = re.compile(r"ambienta|\bpba\b|\beia\b|\brima\b|passivo|supressao vegetal|fauna|flora|licenciamento|compensacao")
RX_NUCLEO = re.compile(r"projetos? (?:basico|executivo|de engenharia|geometrico)|supervis.{0,40}obra|fiscaliza.{0,40}obra|(?:supervis|fiscaliza).{0,60}rodovi|contratacao (?:semi-?)?integrada")
# Para orgaos so de rodovia, basta o objeto falar de obra rodoviaria (nao precisa escrever a palavra "rodovia")
RX_CONTEXTO_VIARIO = re.compile(
    r"pavimenta|restaura|duplica|\bponte|viaduto|obras? de arte|\btrechos?\b|\bkm\b|travessia|contorno|interseca|\btrevo|talude|encosta"
    r"|conservacao|manutencao rodoviari|acesso rodoviari|implantacao e pavimenta|terraplen|drenagem|sinalizacao|qualidade das obras|obras rodoviari|operac(?:ao|oes) rodoviari|pavimentos?\b"
)
# "acesso ao Hospital Regional" diz onde fica a obra; nao quer dizer que a obra seja um hospital
RX_LUGAR_DE_REFERENCIA = re.compile(r"\b(?:acesso|proximo|junto|ate|entre)\s+(?:ao?s?|do|da|de|o)?\s*(?:hospital|escola|universidade|campus|estadio|cemiterio|museu)\w*")


# "conforme projeto basico" e so referencia a um projeto que ja existe (a obra e de execucao): nao conta como consultoria
RX_REFERENCIA_PROJETO = re.compile(r"(?:conforme|de acordo com|segundo|constante d[eo]s?|previsto n[oa]s?|baseado n[oa]s?|nos termos d[oa]s?)\s+(?:o |a |os |as )?projetos?[^.;,]{0,40}")


def classificar(rec):
    """Define rec['rodoviario'] e rec['relevante'] pelas regras acima."""
    orgao = sem_acento(rec.get("orgao"))
    objeto = sem_acento(rec.get("objeto"))
    rec["rodoviario"] = bool(RX_ORGAO_RODOVIARIO.search(orgao))
    barrado = bool(RX_EXCLUIR.search(RX_LUGAR_DE_REFERENCIA.sub(" ", objeto))) or (bool(RX_URBANO.search(objeto)) and not RX_RODOVIA_FORTE.search(objeto))
    servico = bool(RX_SERVICOS.search(objeto))
    texto_rodovia = bool(RX_TEXTO_RODOVIA.search(objeto))
    consultoria = bool(RX_CONSULTORIA.search(RX_REFERENCIA_PROJETO.sub(' ', objeto)))
    fora = (bool(RX_FORA_ESCOPO.search(objeto))
            or (bool(RX_FORA_MODAL.search(objeto)) and not RX_RODOVIA_FORTE.search(objeto))
            or (bool(RX_AMBIENTAL.search(objeto)) and not RX_NUCLEO.search(objeto)))
    de_rodovia = texto_rodovia or (rec["rodoviario"] and bool(RX_CONTEXTO_VIARIO.search(objeto)))
    rec["relevante"] = (not barrado) and (not fora) and consultoria and de_rodovia
    return rec


def coletar():
    inicio = time.time()
    prazo_final = inicio + TEMPO_MAXIMO_MIN * 60
    data_final = (agora() + timedelta(days=DIAS_A_FRENTE)).strftime("%Y%m%d")
    pares = [(u, m) for m in MODALIDADES for u in UFS]
    limite_encerradas = iso(agora() - timedelta(days=DIAS_GUARDAR))
    coletados, ok, erros = {}, 0, []
    _pncp["inicio"], _pncp["sucessos"] = inicio, 0

    def rodada(lista):
        nonlocal ok
        falhas = []
        with ThreadPoolExecutor(max_workers=PARALELO) as ex:
            futuros = {ex.submit(coletar_par, u, m, data_final, prazo_final): (u, m) for u, m in lista}
            for f in as_completed(futuros):
                u, m = futuros[f]
                try:
                    registros = f.result()
                except Exception as e:  # noqa: BLE001 - registrar e seguir
                    falhas.append((u, m, str(e)))
                    continue
                ok += 1
                feitas = ok + len(falhas)
                if feitas % 10 == 0:
                    print("  progresso: %d de %d consultas (%d min)" % (feitas, len(lista), (time.time() - inicio) / 60), flush=True)
                for r in registros:
                    try:
                        rec = normalizar(r)
                        enc = rec["encerramento"]
                        if isinstance(enc, str) and enc < limite_encerradas:
                            continue
                        classificar(rec)
                    except Exception as e:  # noqa: BLE001 - um registro esquisito nao derruba a coleta
                        print("  aviso: registro ignorado em %s/%s (%s)" % (u, m, e))
                        continue
                    if rec["relevante"] or rec["rodoviario"]:
                        coletados[rec["id"]] = rec
        return falhas

    # As fontes novas sao lidas em paralelo com o PNCP, para nao somar tempo a coleta
    leitor = ThreadPoolExecutor(max_workers=4)
    pedidos = [leitor.submit(_ler_fonte, nome, f) for nome, f in ([] if os.environ.get("RADAR_SEM_FONTES_NOVAS") else FONTES_NOVAS)]

    falhas = rodada(pares)
    pncp_fora = ok == 0 and _pncp["sucessos"] == 0
    if falhas and time.time() < prazo_final and not pncp_fora:      # uma segunda chance para o que falhou
        print("Repetindo %d consulta(s) que falharam..." % len(falhas))
        falhas = rodada([(u, m) for u, m, _ in falhas])
    erros = ["%s/%s: %s" % f for f in falhas]

    # Fontes que nao estao no PNCP (sites proprios dos orgaos)
    lista_derpr = coletar_derpr()
    extras = (coletar_goinfra() or []) + (coletar_dermg() or []) + (lista_derpr or []) + (coletar_ro() or [])
    for p in pedidos:
        try:
            extras += p.result(timeout=max(30, 600 - (time.time() - inicio)))
        except Exception:  # noqa: BLE001 - fonte lenta demais: segue sem ela
            print("  aviso: uma das fontes novas demorou demais e ficou de fora desta coleta.")
    leitor.shutdown(wait=False, cancel_futures=True)
    anterior = ler_json(ARQUIVO, {})
    # compara tambem com o que o PNCP trouxe nas coletas anteriores (ele pode estar fora do ar agora)
    do_pncp = [r for r in list(coletados.values()) + lista_de_itens(anterior) if r.get("link_pncp")]
    repetidas = set()
    for rec in extras:
        if achar_no_pncp(rec, rec.pop("_casar", ""), do_pncp):
            repetidas.add(rec["id"])
            continue    # a mesma licitacao ja veio do PNCP
        classificar(rec)
        if rec["relevante"] or rec["rodoviario"]:
            coletados[rec["id"]] = rec

    print("Consultas ok: %d de %d (%.0f s). Itens guardados desta coleta: %d"
          % (ok, len(pares), time.time() - inicio, len(coletados)))
    for e in erros[:15]:
        print("  erro:", e)
    if ok < len(pares) * MINIMO_DE_SUCESSO:
        print("Poucas consultas deram certo; a lista anterior foi mantida.")
        sys.exit(1)

    # Quando o PNCP esta fora do ar, a coleta NAO falha mais: guarda o que veio dos sites proprios,
    # mantem as licitacoes do PNCP da coleta anterior e mantem a data "gerado_em" antiga (o site
    # avisa quando a lista passa de um dia). So falha se o PNCP estiver fora ha mais de PNCP_FORA_ALERTA_H horas.
    pncp_ok = ok > 0
    alerta_pncp = False
    if not pncp_ok:
        ultimo = anterior.get("gerado_em") if isinstance(anterior, dict) else None
        horas = None
        if isinstance(ultimo, str):
            try:
                horas = (agora() - datetime.fromisoformat(ultimo[:19])).total_seconds() / 3600
            except ValueError:
                horas = None
        alerta_pncp = horas is None or horas > PNCP_FORA_ALERTA_H
        msg = ("Nenhuma consulta ao PNCP deu certo (PNCP fora do ar ou lento demais). "
               "Mantidas as licitacoes da coleta anterior; ultima coleta boa do PNCP: %s." % (ultimo or "nenhuma"))
        print(msg)
        print("::%s title=PNCP fora do ar::%s" % ("error" if alerta_pncp else "warning", msg), flush=True)
    antigos = {r["id"]: classificar(r) for r in lista_de_itens(anterior) if r.get("id")}   # reaplica as regras atuais
    primeira = not antigos
    for id_ in repetidas:       # entrou pelo site do orgao quando o PNCP estava fora; agora a do PNCP basta
        antigos.pop(id_, None)
    if lista_derpr:     # a pagina do DER-PR so lista o que esta aberto e nao tem prazo: o que sumiu dela saiu da lista
        for id_ in [i for i in antigos if str(i).startswith("derpr-") and i not in coletados]:
            del antigos[id_]
    agora_s = iso(agora())
    gerado_s = agora_s if pncp_ok else (anterior.get("gerado_em") if isinstance(anterior, dict) else None) or agora_s
    novas = []
    for id_, rec in coletados.items():
        ant = antigos.get(id_)
        rec["primeira_vez"] = ant["primeira_vez"] if ant and ant.get("primeira_vez") else agora_s
        rec["ultima_vez"] = agora_s
        if not ant and rec["relevante"]:
            novas.append(rec)
        antigos[id_] = rec
    itens = [r for r in antigos.values() if (r["relevante"] or r["rodoviario"])
             and (r["encerramento"] if isinstance(r.get("encerramento"), str)     # sem prazo: sai se sumiu do site ha DIAS_GUARDAR dias
                  else r.get("ultima_vez") or "9999") >= limite_encerradas]
    itens.sort(key=lambda r: r.get("encerramento") or "9999")
    gravar_json(ARQUIVO, {"gerado_em": gerado_s, "consultas": len(pares),
                          "consultas_com_erro": len(pares) - ok, "itens": itens})
    print("Lista gravada: %d licitacoes (%d novas relevantes)" % (len(itens), len(novas)))

    # Aviso de novas (vira uma Issue no GitHub, que manda e-mail). Nao avisa na primeira coleta.
    if os.path.exists("novas.md"):
        os.remove("novas.md")
    novas = [r for r in novas if not r.get("encerramento") or r["encerramento"] >= agora_s]
    if novas and not primeira:
        novas.sort(key=lambda r: r.get("encerramento") or "9999")
        corpo = " ".join(usuarios_para_avisar()) + "\n\n" if usuarios_para_avisar() else ""
        corpo += "%d nova(s) licitacao(oes) relevante(s):\n\n" % len(novas)
        corpo += "\n".join(linha_md(r) for r in novas[:30])
        if len(novas) > 30:
            corpo += "\n... e mais %d. Veja todas no site.\n" % (len(novas) - 30)
        with open("novas.md", "w", encoding="utf-8") as f:
            f.write(corpo)

    # alerta.md faz o ultimo passo do workflow falhar (depois de guardar a lista), para o GitHub avisar por e-mail
    if os.path.exists("alerta.md"):
        os.remove("alerta.md")
    if alerta_pncp:
        with open("alerta.md", "w", encoding="utf-8") as f:
            f.write("O PNCP esta fora do ar (ou sem responder) ha mais de %d h. Ultima coleta boa do PNCP: %s.\n"
                    % (PNCP_FORA_ALERTA_H, gerado_s))


def prazos():
    if os.path.exists("prazos.md"):
        os.remove("prazos.md")
    dados = ler_json(ARQUIVO, {})
    ini, fim = iso(agora()), iso(agora() + timedelta(days=DIAS_ALERTA_PRAZO))
    lista = [r for r in lista_de_itens(dados)
             if r.get("relevante") and r.get("encerramento") and ini <= r["encerramento"] <= fim]
    lista.sort(key=lambda r: r["encerramento"])
    print("Encerram em ate %d dias: %d" % (DIAS_ALERTA_PRAZO, len(lista)))
    if not lista:
        return
    corpo = " ".join(usuarios_para_avisar()) + "\n\n" if usuarios_para_avisar() else ""
    corpo += "%d licitacao(oes) relevante(s) encerram em ate %d dias:\n\n" % (len(lista), DIAS_ALERTA_PRAZO)
    corpo += "\n".join(linha_md(r) for r in lista[:40])
    with open("prazos.md", "w", encoding="utf-8") as f:
        f.write(corpo)


if __name__ == "__main__":
    if "--prazos" in sys.argv:
        prazos()
    else:
        coletar()
