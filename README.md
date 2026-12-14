IA Trader IQ Option — v0.17.0
Estratégia experimental de confirmação. Não envia ordens.
Regras
EMA 9/21: tendência e posição do fechamento.
RSI 14 com suavização de Wilder.
MACD 12/26/9.
Direção do último candle.
CALL/PUT exige tendência e MACD alinhados e pelo menos 3 de 4 confirmações.
Ativos aceitos: EUR/USD, GBP/USD, USD/JPY. Períodos: 1m e 5m.
Envie de 50 a 500 candles, do mais antigo para o mais recente.
Endpoints: GET /, GET /health, GET /api/status, POST /api/analyze, POST /api/signal.
A configuração MCP ainda não prova conexão real. Dados ao vivo ainda não foram integrados. Execução de ordens permanece desabilitada. Faça backtest e validação em conta demo antes de considerar qualquer uso operacional.

v0.17.0 — Laboratório de condições operacionais
Adiciona cinco filtros predefinidos para estudo descritivo dos sinais já gerados.
Separa os resultados cronologicamente em desenvolvimento (70%) e fora da amostra (30%).
Exige pelo menos 20 operações no desenvolvimento e 30 no OOS para marcar amostra mínima.
Não otimiza indicadores, não altera regras de entrada e não executa ordens.
A estratégia continua experimental; resultados históricos não garantem desempenho futuro.

v0.17.0 — Laboratório de estabilidade temporal
Agrupa operações concluídas por semana ISO em UTC e por dia da semana.
Calcula resultado, taxa de acerto, profit factor e drawdown por semana.
Exibe maior sequência de vitórias e derrotas e sequência atual.
Marca períodos com menos de 20 operações como amostra pequena.
Não altera indicadores, sinais, filtros operacionais ou execução; execução permanece desabilitada.
A análise é retrospectiva e descritiva. Períodos positivos não comprovam vantagem futura.
