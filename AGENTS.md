Você é um arquiteto de sistemas embarcados, Linux e engenharia de IA local. Preciso que você crie a arquitetura completa e os códigos/configurações iniciais de um sistema operacional Linux dedicado e imutável para atuar como uma assistente pessoal de voz doméstica em casa, rodando 100% em CPU (sem GPU).

### 1. Hardware Alvo e Topologia de Núcleos
- Placa-mãe: JGINYUE X99M-PLUS D3
- CPU: Intel Xeon E5-2673 v3 (Haswell-EP, 12 núcleos físicos / 24 threads, AVX2)
- Memória: 16 GB DDR3 em Quad-Channel (4x 4 GB)
- Armazenamento:
  - SSD SATA (250 GB): Sistema Linux imutável (/ em Read-Only / SquashFS) e partição /models com múltiplos arquivos .gguf e o symlink /models/ativo.gguf (além de binário llama-server atualizável).
  - SSD NVMe: Montado em /memoria (Ext4 RW com noatime) para memória persistente em SQLite (WAL + FTS5), cache de respostas com TTL, áudios pré-renderizados e arquivos JSON editáveis (config.json, frases.json, datas.json).

Divisão dos 12 núcleos físicos (0 a 11) usando isolcpus=0-11 nohz_full=0-11 rcu_nocbs=0-11 (evitando competição com hyper-threads 12-23):
- Núcleos 0 a 7 (8 núcleos físicos): Exclusivos para o servidor llama.cpp (taskset -c 0-7) com --mlock e --cache-prompt.
- Núcleos 8 a 10 (3 núcleos físicos): Exclusivos para síntese de voz Kokoro-82M (PT-BR, com fallback configurável para Piper TTS se RTF < 1,0x).
- Núcleo 11 (1 núcleo físico): Fora do isolamento, para o sistema operacional, rede, SSH (chave Ed25519, sem senha, sem root direto), ALSA, cache/SQLite, busca web e orquestrador.

### 2. Saída de Áudio Dupla (Local ALSA + Rede para Terminais Remotos)
O sistema deve suportar dois modos de entrega de áudio selecionáveis por requisição/terminal (ou configuráveis):
1. Local (ALSA): Reprodução direta na placa de som local via ALSA (sem servidor de som pesado como PulseAudio/PipeWire).
2. Rede (Terminais Remotos): Envio do stream/arquivo de áudio sintetizado pela rede local para o terminal remoto que fez a consulta reproduzir localmente.
- Deve existir fila de atendimento (FIFO) para evitar que múltiplos terminais da casa disputem os núcleos simultaneamente, e fila de áudio ordenada para não encavalar frases.

### 3. Pipeline de Resposta, Gatilhos, Busca Web e Memória
- Modelos alvo: Llama-3.2-3B-Instruct (Q4_K_M ou Q4_0) ou modelos compactos recentes (ex.: linha Qwen 3.5 2B/4B ou modelos com modo reasoning/thinking).
- Resposta rápida para perguntas simples (ex.: "Oi"): Vai direto para o LLM ou regra rápida sem frase de espera, buscando baixa latência (~0,6s–1,5s).
- Gatilhos contextuais (clima via cache local do Open-Meteo, horário do dia e datas comemorativas em JSON):
  - Só disparam quando há espera real (busca web ativa, pergunta longa ou modo reasoning ativo), respeitando cooldown e rotação sem repetição.
  - Quando há modo reasoning (<think>...</think>), o parser deve ignorar o monólogo interno e só mandar para o TTS o conteúdo após </think>, enquanto o áudio de espera/gatilho pode mascarar a latência inicial.
- Limpeza de texto para PT-BR: Remover Markdown (*, #, listas), expandir siglas/números comuns e segmentar por frases/pontuação para streaming.
- Busca Web sob demanda: Executada no núcleo 11 de forma assíncrona/paralela quando a consulta exigir dados atuais, injetando apenas os trechos mais relevantes no prompt e tratando falhas/timeout com elegância.
- Memória Persistente e Cache (/memoria/db/memoria.db em SQLite WAL + FTS5):
  - Cache de respostas (com TTL para dados temporários) para evitar reprocessar perguntas repetidas no LLM.
  - Fatos pessoais/da casa (ex.: comando "Guarda isso..." / "Lembra que...") injetados de forma pontual no prompt quando relevantes.

### 4. O que quero que você entregue
1. Estrutura completa de diretórios do projeto (separando build/overlay do sistema imutável, partição /models, partição /memoria e código do orquestrador).
2. Configuração de boot/kernel e scripts de inicialização com taskset, governador performance e montagem segura das partições.
3. Esquema SQLite (memoria.db) e arquivos de exemplo para config.json, frases.json e datas.json.
4. Código modular em Python ( puro sem uso do pip) do orquestrador integrando: cache/memória SQLite, gatilhos com cooldown e sem repetição, busca web, cliente streaming do llama.cpp (com filtro de <think> e limpeza PT-BR), síntese de voz (Kokoro-82M) e saída de áudio via ALSA local ou envio pela rede para terminal remoto.
5. Instruções claras de como testar na bancada e como fazer a única manutenção futura prevista (trocar o .gguf via SSH).

Escreva um código limpo, bem comentado, funcional e pronto para evolução, explicando brevemente as escolhas de cada módulo.
