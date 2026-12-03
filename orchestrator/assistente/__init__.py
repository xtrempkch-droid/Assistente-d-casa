"""Assistente de Casa - orquestrador de voz 100% local em CPU.

Pacote Python puro (somente biblioteca padrão). Nenhum módulo aqui importa
pacotes de terceiros: a instalação é feita copiando o diretório e usando o
`python3` do sistema, sem pip, sem venv e sem wheels.

Mapa dos módulos:
    config          carregamento/relocacao do config.json e JSONs editáveis
    logging_setup   logging rotativo em /memoria/log
    db              SQLite WAL + FTS5 (uma conexão por thread)
    cache           cache de respostas com TTL
    memory          fatos pessoais/da casa + comandos de memória
    weather         cache local do Open-Meteo
    triggers        gatilhos contextuais com cooldown e rodízio
    websearch       busca web sob demanda (SearXNG/DDG) com stdlib
    text_utils      limpeza PT-BR, números, filtro <think>, segmentação
    llm_client      cliente SSE do llama.cpp (OpenAI-compatible)
    tts             síntese Kokoro-82M com fallback Piper, cache e RTF
    audio           fila ordenada ALSA local e despacho para a rede
    queueing        fila FIFO de requisições (um worker)
    pipeline        orquestra cache/memória/busca/LLM/TTS
    server          HTTP NDJSON para terminais remotos
    main            CLI (serve, ask, initdb, doctor, facts, cache)
"""

__version__ = "1.0.0"
__all__ = ["__version__"]
