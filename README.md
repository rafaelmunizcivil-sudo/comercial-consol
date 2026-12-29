# Radar de Licitações

Ferramenta da área comercial da CONSOL para monitorar licitações.

## O que faz
(descreva em 2 ou 3 linhas)

## Como instalar
(em breve)

## Como usar
(em breve)

## Configuração
Credenciais e chaves ficam em um arquivo `.env` (não versionado).

## Avisos no Telegram
Depois de cada coleta, `avisar_telegram.py` manda as licitações novas para um grupo do Telegram.

- **Ligar:** crie um robô no @BotFather, ponha o robô no grupo e guarde o token no secret `TELEGRAM_TOKEN`
  (Settings > Secrets and variables > Actions). Nunca escreva o token em arquivo: este repositório é público.
- **Testar:** Actions > Ligar ou testar o Telegram > Run workflow. O grupo é achado sozinho.
- **Trocar de grupo:** tire o robô do grupo antigo, ponha no novo e rode o teste.
- **Desligar:** apague o secret `TELEGRAM_TOKEN`.
