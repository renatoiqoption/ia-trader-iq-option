# IA Trader IQ Option

API inicial para análise técnica e geração de sinais experimentais. **Não executa operações.**

## Estado atual

- API FastAPI com endpoint de saúde.
- Análise de candles recebidos pelo endpoint usando EMA 9, EMA 21 e RSI 14.
- A integração ao MCP da IQ Option ainda não foi validada. O sistema não deve afirmar que recebe cotações ao vivo.
- Execução de ordens desabilitada por projeto.

## Endpoints

- `GET /health` — verificação de funcionamento.
- `GET /api/status` — estado da configuração.
- `POST /api/analyze` — análise técnica de candles fornecidos.
- `POST /api/signal` — retorna CALL, PUT ou WAIT a partir dos candles fornecidos.

Exemplo de corpo para `/api/analyze` ou `/api/signal`:

```json
{
  "asset": "EURUSD",
  "timeframe": "1m",
  "candles": [
    {"timestamp":"2026-01-01T10:00:00Z","open":1.1,"high":1.101,"low":1.099,"close":1.1005}
  ]
}
```

Envie pelo menos 30 candles. O exemplo acima mostra apenas o formato; para análise real, envie uma série completa.

## Rodar localmente

```bash
python -m venv .venv
# Windows: .venv\\Scripts\\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --reload --port 8080
```

Abra `http://localhost:8080/docs`.

## Segurança

1. Nunca envie o token da IQ Option ao GitHub, em mensagens ou em arquivos `.env` versionados.
2. Cadastre `IQOPTION_MCP_TOKEN` somente como variável secreta no Railway.
3. Use permissões somente de leitura.
4. O projeto não deve enviar ordens nem realizar operações.
5. Teste qualquer regra em conta demo e faça backtests antes de considerar seu uso.

## Próxima etapa

Validar o protocolo MCP e as ferramentas efetivamente disponibilizadas pelo endpoint oficial da IQ Option. Só depois implementar o adaptador de mercado ao vivo. Até essa validação, a API trabalha apenas com candles enviados explicitamente na requisição.
