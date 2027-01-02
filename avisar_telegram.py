#!/usr/bin/env python3
"""
Radar de Licitacoes - CONSOL
Avisa num grupo do Telegram as licitacoes novas que a coleta encontrou. Usa so a
biblioteca padrao do Python.

O token do robo fica SO no secret TELEGRAM_TOKEN do GitHub: nunca escreva o token aqui, porque
este repositorio e publico. Sem o secret, este script nao faz nada.

O grupo e descoberto sozinho: basta por o robo no grupo e rodar o teste em ate 24 horas.
O numero do grupo e ate onde ja foi avisado ficam em telegram.json (sem o token, nao servem para nada).

Modos:
  python avisar_telegram.py          avisa as licitacoes novas (roda depois de cada coleta)
  python avisar_telegram.py --teste  acha o grupo e manda uma mensagem de teste
"""
import base64
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta

from coletar import ARQUIVO, agora, data_br, iso, ler_json, lista_de_itens, moeda

# ----------------------------------------------------------------- configuracao
MAXIMO_POR_AVISO = 30         # acima disso, o aviso diz quantas faltam e aponta para o site
SILENCIO = (22, 7)            # entre estas horas (Brasilia) a mensagem chega sem som

ESTADO = "telegram.json"
LIMITE = 3800                 # o Telegram aceita ate 4096 caracteres por mensagem
API = os.environ.get("TELEGRAM_API", "https://api.telegram.org")      # so muda nos testes
API_GITHUB = os.environ.get("GITHUB_API_URL", "https://api.github.com")
REPO = os.environ.get("GITHUB_REPOSITORY", "")
_achado = re.search(r"\d{5,}:[A-Za-z0-9_-]{30,}", os.environ.get("TELEGRAM_TOKEN", ""))
TOKEN = _achado.group(0) if _achado else ""      # aceita ate a mensagem inteira do BotFather colada no secret


class ErroTelegram(Exception):
    """definitivo = nao adianta tentar de novo sem alguem arrumar (token errado, robo fora do grupo...)."""

    def __init__(self, texto, definitivo=False, migrou=None):
        super().__init__(texto)
        self.definitivo = definitivo
        self.migrou = migrou


# --------------------------------------------------------------------- Telegram

def explicar(codigo, descricao):
    if codigo in (401, 404):
        return "O Telegram nao aceitou o token. Confira o secret TELEGRAM_TOKEN."
    if codigo == 403:
        return "O robo foi tirado do grupo ou nao pode escrever nele. Ponha o robo de novo e rode o teste."
    if codigo == 409:
        return "Este robo ja e usado por outro programa. Crie um robo so para o Radar."
    if "chat not found" in descricao.lower():
        return "O grupo nao existe mais para o robo. Ponha o robo num grupo e rode o teste."
    return "O Telegram recusou o pedido (erro %s: %s)." % (codigo, descricao[:200])


def telegram(metodo, dados, tentativas=3):
    """Chama o Telegram. Nenhum erro daqui mostra o endereco chamado, porque ele contem o token."""
    pedido = json.dumps(dados).encode("utf-8")
    for n in range(tentativas):
        espera = 3 * (n + 1)
        try:
            req = urllib.request.Request("%s/bot%s/%s" % (API, TOKEN, metodo), data=pedido,
                                         headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=20) as r:
                return json.loads(r.read().decode("utf-8"))["result"]
        except urllib.error.HTTPError as e:
            try:
                corpo = json.loads(e.read().decode("utf-8"))
            except (ValueError, OSError):
                corpo = {}
            extra = corpo.get("parameters") or {}
            if extra.get("migrate_to_chat_id"):
                raise ErroTelegram("O grupo mudou de numero.", migrou=extra["migrate_to_chat_id"]) from None
            if e.code != 429 and e.code < 500:
                raise ErroTelegram(explicar(e.code, str(corpo.get("description") or "")), definitivo=True) from None
            espera = min(int(extra.get("retry_after") or espera), 60)
        except (OSError, ValueError, KeyError):      # rede, tempo esgotado ou resposta estranha
            pass
        if n + 1 < tentativas:
            time.sleep(espera)
    raise ErroTelegram("O Telegram nao respondeu.")


def achar_grupo():
    """Grupo em que o robo esta, pelo que o Telegram guardou nas ultimas 24 horas (o mais recente vale)."""
    grupo = None
    for u in telegram("getUpdates", {"offset": -100, "allowed_updates": ["message", "my_chat_member"]}):
        evento = u.get("my_chat_member") or u.get("message") or {}
        chat = evento.get("chat") or {}
        if chat.get("type") not in ("group", "supergroup"):
            continue
        if "my_chat_member" in u:
            novo = evento.get("new_chat_member") or {}
            if novo.get("status") in ("member", "administrator") or novo.get("is_member"):
                grupo = chat["id"]
            elif grupo == chat["id"]:
                grupo = None
        elif evento.get("migrate_to_chat_id"):
            grupo = evento["migrate_to_chat_id"]
        elif not evento.get("left_chat_member"):
            grupo = chat["id"]
    return grupo


def enviar(estado, texto):
    dados = {"text": texto, "parse_mode": "HTML", "link_preview_options": {"is_disabled": True},
             "disable_notification": agora().hour >= SILENCIO[0] or agora().hour < SILENCIO[1]}
    try:
        telegram("sendMessage", dict(dados, chat_id=estado["grupo"]))
    except ErroTelegram as e:
        if not e.migrou:
            raise
        estado["grupo"] = e.migrou      # o Telegram troca o numero quando o grupo vira supergrupo
        telegram("sendMessage", dict(dados, chat_id=estado["grupo"]))


# ---------------------------------------------------------------------- estado

def github(metodo, dados=None):
    req = urllib.request.Request("%s/repos/%s/contents/%s" % (API_GITHUB, REPO, ESTADO), method=metodo,
                                 data=json.dumps(dados).encode("utf-8") if dados else None,
                                 headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                                          "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8"))


def no_github():
    return bool(REPO and os.environ.get("GH_TOKEN"))


def ler_estado():
    """Le direto do repositorio: a copia desta execucao pode ter sido baixada antes de o grupo ser ligado."""
    if no_github():
        try:
            return json.loads(base64.b64decode(github("GET")["content"]).decode("utf-8"))
        except (OSError, ValueError, KeyError):
            pass
    return ler_json(ESTADO, {})


def gravar_estado(estado):
    texto = json.dumps(estado, ensure_ascii=False, indent=1) + "\n"
    with open(ESTADO, "w", encoding="utf-8") as f:
        f.write(texto)
    if not no_github():
        return
    for n in range(4):
        try:
            sha = None
            try:
                sha = github("GET")["sha"]
            except urllib.error.HTTPError as e:
                if e.code != 404:
                    raise
            dados = {"message": "Atualiza avisos do Telegram", "content": base64.b64encode(texto.encode()).decode()}
            github("PUT", dict(dados, sha=sha) if sha else dados)
            return
        except (OSError, ValueError, KeyError):
            time.sleep(2 * (n + 1))
    dizer("warning", "Nao consegui guardar o telegram.json; o proximo aviso pode repetir licitacoes.")


# ------------------------------------------------------------------- mensagens

def dizer(nivel, texto):
    """Mostra o recado na pagina da execucao no GitHub."""
    print("::%s title=Telegram::%s" % (nivel, texto), flush=True)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(texto + "\n\n")


def tamanho(texto):
    return len(texto.encode("utf-16-le")) // 2      # o Telegram conta assim


def curto(texto, limite):
    t = re.sub(r"\s+", " ", str(texto or "")).strip()
    return html.escape(t if len(t) <= limite else t[:limite].rstrip() + "...")


def bloco(r):
    local = "/".join(x for x in (r.get("municipio"), r.get("uf")) if x)
    valor = moeda(r["valor"]) if isinstance(r.get("valor"), (int, float)) else "valor não informado"
    link = next((x for x in (r.get("link_pncp"), r.get("link_origem")) if re.match(r"https?://", str(x or ""))), "")
    prazo = "Encerra " + data_br(r["encerramento"]) if r.get("encerramento") else "Sem prazo informado"
    return "<b>%s</b>\n%s%s\n%s\n%s%s" % (
        prazo, curto(r.get("orgao"), 90), " (%s)" % curto(local, 60) if local else "",
        curto(r.get("objeto"), 300), valor,
        ' | <a href="%s">abrir edital</a>' % html.escape(link) if link and len(link) < 1000 else "")


def site():
    if "/" not in REPO:
        return ""
    dono, nome = REPO.split("/", 1)
    return '<a href="https://%s.github.io/%s/">Ver a lista completa</a>' % (dono.lower(), nome)


def montar(novas):
    """Divide as licitacoes em mensagens que cabem no Telegram: [(texto, [ids])]."""
    total = len(novas)
    texto = "<b>Radar de Licitações: %s</b>" % ("1 licitação nova" if total == 1 else "%d licitações novas" % total)
    partes, ids = [], []
    for r in novas[:MAXIMO_POR_AVISO]:
        b = bloco(r)
        if ids and tamanho(texto) + tamanho(b) + 2 > LIMITE:
            partes.append((texto, ids))
            texto, ids = "", []
        texto = (texto + "\n\n" + b).strip()
        ids = ids + [r["id"]]
    fim = "\n\n" + ("E mais %d. " % (total - MAXIMO_POR_AVISO) if total > MAXIMO_POR_AVISO else "") + site()
    partes.append((texto + fim.rstrip(), ids))
    return partes


# ----------------------------------------------------------------------- modos

def relevantes():
    return [r for r in lista_de_itens(ler_json(ARQUIVO, {})) if r.get("relevante") and r.get("id")]


def abertas(lista):
    limite = iso(agora())
    return [r for r in lista if not r.get("encerramento") or r["encerramento"] >= limite]


def ligar(estado, desde):
    """Procura o grupo e guarda no estado. O que ja estava na lista antes de ligar nao vira aviso."""
    estado["grupo"] = achar_grupo()
    estado.setdefault("avisado_ate", desde)
    return bool(estado["grupo"])


def testar():
    estado = ler_estado()
    antes = json.dumps(estado)
    texto = ("<b>Radar de Licitações ligado neste grupo</b>\nMensagem de teste. Daqui em diante, quando uma coleta "
             "achar licitação nova relevante, o aviso chega aqui. Sem novidade, não chega nada.")
    exemplo = max(abertas(relevantes()), key=lambda r: r.get("primeira_vez") or "", default=None)
    if exemplo:
        texto += "\n\nExemplo, com uma que já está na lista:\n\n" + bloco(exemplo)
    texto = (texto + "\n\n" + site()).strip()
    try:
        if not estado.get("grupo"):
            raise ErroTelegram("sem grupo", definitivo=True)
        enviar(estado, texto)
    except ErroTelegram as e:
        if not e.definitivo:
            raise
        # sem grupo guardado, ou o robo saiu dele: procura outro. Enquanto o guardado funcionar, ninguem o troca.
        if not ligar(estado, iso(agora())):
            raise ErroTelegram("O robo ainda nao esta em nenhum grupo, ou entrou ha mais de 24 horas. "
                               "Tire o robo do grupo, ponha de novo e rode este teste outra vez.", definitivo=True)
        enviar(estado, texto)
    if json.dumps(estado) != antes:
        gravar_estado(estado)
    dizer("notice", "Mensagem de teste enviada. Olhe o grupo no Telegram.")


def avisar():
    lista = relevantes()
    estado = ler_estado()
    if not estado.get("grupo"):
        # ligou o robo mas nao rodou o teste: liga agora, avisando so o que esta coleta trouxe
        ultima = max((r.get("ultima_vez") or "" for r in lista), default="") or iso(agora())
        desde = iso(datetime.fromisoformat(ultima) - timedelta(seconds=1))
        if not ligar(estado, desde):
            dizer("warning", "O robo ainda nao esta em nenhum grupo. Ponha o robo no grupo e rode o teste.")
            return
        enviar(estado, "<b>Radar de Licitações ligado neste grupo</b>")
        gravar_estado(estado)
    desde, feitas = estado.get("avisado_ate") or iso(agora()), set(estado.get("ja_enviadas") or [])
    recentes = [r for r in lista if (r.get("primeira_vez") or "") > desde]
    novas = [r for r in abertas(recentes) if r["id"] not in feitas]
    novas.sort(key=lambda r: r.get("encerramento") or "9999")
    print("Telegram: %d licitacoes novas para avisar" % len(novas))
    if not novas:
        return
    antes = json.dumps(estado)
    try:
        for texto, ids in montar(novas):
            enviar(estado, texto)
            feitas.update(ids)
            estado["ja_enviadas"] = sorted(feitas)      # se parar no meio, a proxima coleta manda so o resto
        estado["avisado_ate"] = max(r["primeira_vez"] for r in recentes)
        estado.pop("ja_enviadas", None)
    finally:
        if json.dumps(estado) != antes:
            gravar_estado(estado)


def main():
    teste = "--teste" in sys.argv
    if not os.environ.get("TELEGRAM_TOKEN", "").strip():
        dizer("notice", "Telegram ainda nao ligado: falta o secret TELEGRAM_TOKEN.")
        return 1 if teste and os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch" else 0
    try:
        if not TOKEN:
            raise ErroTelegram("O secret TELEGRAM_TOKEN nao parece um token do BotFather. Copie de novo e salve.",
                               definitivo=True)
        testar() if teste else avisar()
    except ErroTelegram as e:
        dizer("error" if e.definitivo else "warning", str(e))
        if teste:
            return 1
        if e.definitivo:      # o ultimo passo da coleta falha com este recado, para o GitHub mandar e-mail
            with open("alerta.md", "a", encoding="utf-8") as f:
                f.write("Telegram: %s\n" % e)
        else:
            print("O que faltou avisar sai na proxima coleta.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
