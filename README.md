# IA Trader IQ Option — v0.12.0

Estratégia experimental de confirmação. Não envia ordens.

## Regras
- EMA 9/21: tendência e posição do fechamento.
- RSI 14 com suavização de Wilder.
- MACD 12/26/9.
- Direção do último candle.
- CALL/PUT exige tendência e MACD alinhados e pelo menos 3 de 4 confirmações.

Ativos aceitos: EUR/USD, GBP/USD, USD/JPY. Períodos: 1m e 5m.
Envie de 50 a 500 candles, do mais antigo para o mais recente.

Endpoints: GET /, GET /health, GET /api/status, POST /api/analyze, POST /api/signal.

A configuração MCP ainda não prova conexão real. Dados ao vivo ainda não foram integrados. Execução de ordens permanece desabilitada. Faça backtest e validação em conta demo antes de considerar qualquer uso operacional.
