# Meu Informei (grátis)

Bot de Telegram que avisa alta/baixa, proventos e fatos relevantes (com resumo por IA) dos ativos da sua lista.

## Passo a passo (uns 10 min)

1. **Telegram**: no app, fale com **@BotFather**, envie `/newbot` e guarde o token.
   Depois mande qualquer mensagem pro seu bot e abra
   `https://api.telegram.org/bot<SEU_TOKEN>/getUpdates` — o número em `"chat":{"id":...}` é seu `TELEGRAM_CHAT_ID`.
2. **brapi.dev**: crie conta grátis e copie o token (`BRAPI_TOKEN`).
3. **Gemini (opcional, resumos)**: pegue uma chave grátis em https://aistudio.google.com/apikey (`GEMINI_API_KEY`).
4. **GitHub**: crie um repositório **público**, suba estes arquivos e cadastre em
   *Settings → Secrets and variables → Actions* os secrets: `TELEGRAM_TOKEN`, `TELEGRAM_CHAT_ID`, `BRAPI_TOKEN`, `GEMINI_API_KEY`.
5. Aba **Actions** → *bot* → **Run workflow** para testar. Depois ele roda sozinho a cada ~5 min.

## Comandos no Telegram
`atualização`, `/lista`, `/add PETR4`, `/remover PETR4`, `/limite 0.5` (geral), `/limite PETR4 1` (por ativo), `/intervalo 15` (minutos entre avisos)

## Notas
- Repositório público = ilimitado e grátis, mas `state.json` (sua lista) fica visível. Segredos ficam protegidos.
- Os comandos respondem em até ~5 min (o GitHub agenda, não é instantâneo).
- Fatos relevantes vêm da CVM (ações). FIIs publicam na B3/Fnet, ainda não coberto.
- Para rodar no seu PC: exporte as variáveis e rode `python bot.py` a cada 5 min (cron/agendador).
