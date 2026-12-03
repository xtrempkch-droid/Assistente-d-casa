-- =============================================================================
-- Assistente de Casa - esquema do banco de memoria persistente
-- Arquivo: /opt/assistente/db/schema.sql  ->  aplicado em /memoria/db/memoria.db
-- Requisitos: SQLite >= 3.9 com FTS5 (WAL e FTS5 verificados em db.py).
--
-- Convencoes:
--   * todos os instantes sao epoch UNIX em INTEGER (segundos, UTC);
--   * 'expira_em' NULL = nunca expira;
--   * textos em UTF-8; buscas usam FTS5 com remocao de acentos;
--   * o esquema e idempotente: pode ser aplicado a cada boot.
-- =============================================================================

PRAGMA journal_mode = WAL;          -- persistente no arquivo; leitores nao bloqueiam
PRAGMA synchronous = NORMAL;        -- seguro com WAL e mais rapido que FULL
PRAGMA foreign_keys = ON;
PRAGMA busy_timeout = 5000;
PRAGMA temp_store = MEMORY;

-- -----------------------------------------------------------------------------
-- Metadados de versao/migracao
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_meta (
    chave TEXT PRIMARY KEY,
    valor TEXT NOT NULL
);
INSERT OR IGNORE INTO schema_meta (chave, valor) VALUES ('versao', '1');

-- -----------------------------------------------------------------------------
-- Fatos pessoais e da casa ("Guarda isso...", "Lembra que...")
-- Pesquisados por FTS5 e injetados no prompt somente quando relevantes.
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fatos (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    chave         TEXT UNIQUE,                 -- ex.: 'casa.wifi', 'pessoa.ana.aniversario'
    texto         TEXT NOT NULL,               -- frase completa, em PT-BR
    categoria     TEXT NOT NULL DEFAULT 'geral' CHECK (categoria IN
                      ('geral','casa','pessoa','rotina','preferencia','dispositivo')),
    origem        TEXT,                        -- terminal/cli que registrou
    criado_em     INTEGER NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)),
    atualizado_em INTEGER NOT NULL DEFAULT (CAST(strftime('%s','now') AS INTEGER)),
    usos          INTEGER NOT NULL DEFAULT 0,
    ultimo_uso    INTEGER
);
CREATE INDEX IF NOT EXISTS idx_fatos_categoria ON fatos (categoria);
CREATE INDEX IF NOT EXISTS idx_fatos_chave     ON fatos (chave);

-- Indice de texto completo com conteudo externo (nao duplica o texto).
CREATE VIRTUAL TABLE IF NOT EXISTS fatos_fts USING fts5(
    texto,
    chave,
    categoria,
    content = 'fatos',
    content_rowid = 'id',
    tokenize = 'unicode61 remove_diacritics 2'
);

CREATE TRIGGER IF NOT EXISTS fatos_ai AFTER INSERT ON fatos BEGIN
    INSERT INTO fatos_fts (rowid, texto, chave, categoria)
    VALUES (new.id, new.texto, new.chave, new.categoria);
END;

CREATE TRIGGER IF NOT EXISTS fatos_ad AFTER DELETE ON fatos BEGIN
    INSERT INTO fatos_fts (fatos_fts, rowid, texto, chave, categoria)
    VALUES ('delete', old.id, old.texto, old.chave, old.categoria);
END;

CREATE TRIGGER IF NOT EXISTS fatos_au AFTER UPDATE ON fatos BEGIN
    INSERT INTO fatos_fts (fatos_fts, rowid, texto, chave, categoria)
    VALUES ('delete', old.id, old.texto, old.chave, old.categoria);
    INSERT INTO fatos_fts (rowid, texto, chave, categoria)
    VALUES (new.id, new.texto, new.chave, new.categoria);
END;

-- -----------------------------------------------------------------------------
-- Cache de respostas com TTL
-- 'estavel'   : conhecimento geral (TTL longo, ver config.cache.ttl_estavel_s)
-- 'temporal'  : clima, noticias, precos (TTL curto)
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cache_respostas (
    chave        TEXT PRIMARY KEY,              -- sha256(pergunta normalizada + assinatura)
    pergunta     TEXT NOT NULL,
    resposta     TEXT NOT NULL,
    classe       TEXT NOT NULL DEFAULT 'estavel'
                 CHECK (classe IN ('estavel','temporal')),
    criado_em    INTEGER NOT NULL,
    expira_em    INTEGER,                       -- NULL = sem expiracao
    hits         INTEGER NOT NULL DEFAULT 0,
    ultimo_acesso INTEGER
);
CREATE INDEX IF NOT EXISTS idx_cache_expira ON cache_respostas (expira_em);
CREATE INDEX IF NOT EXISTS idx_cache_acesso ON cache_respostas (ultimo_acesso);

-- -----------------------------------------------------------------------------
-- Audios pre-renderizados (cache de TTS por hash de texto+motor+voz)
-- O WAV fica em /memoria/audio/<2 primeiros chars>/<hash>.wav
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS audios (
    hash         TEXT PRIMARY KEY,              -- sha256(engine|voice|texto|versao)
    texto        TEXT NOT NULL,
    engine       TEXT NOT NULL,
    voz          TEXT,
    caminho      TEXT NOT NULL,
    duracao_ms   INTEGER,
    bytes        INTEGER,
    rtf          REAL,                          -- tempo_sintese / duracao_audio
    criado_em    INTEGER NOT NULL,
    ultimo_acesso INTEGER,
    hits         INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_audios_acesso ON audios (ultimo_acesso);

-- -----------------------------------------------------------------------------
-- Estado dos gatilhos: cooldown por categoria e rodizio sem repeticao
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS gatilhos_estado (
    gatilho        TEXT PRIMARY KEY,            -- 'espera', 'hora', 'clima', 'datas'
    ultima_execucao INTEGER,
    execucoes      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS gatilhos_uso (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    categoria TEXT NOT NULL,
    frase     TEXT NOT NULL,
    usado_em  INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_gatilhos_uso_cat
    ON gatilhos_uso (categoria, usado_em DESC);

-- -----------------------------------------------------------------------------
-- Conversas: historico curto para contexto e auditoria
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS conversas (
    id         TEXT PRIMARY KEY,                -- uuid4 por turno/terminal
    terminal   TEXT,
    modo_audio TEXT,                            -- local | network | none
    inicio     INTEGER NOT NULL,
    fim        INTEGER,
    meta_json  TEXT
);

CREATE TABLE IF NOT EXISTS mensagens (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    conversa_id TEXT NOT NULL REFERENCES conversas (id) ON DELETE CASCADE,
    papel       TEXT NOT NULL CHECK (papel IN ('sistema','usuario','assistente')),
    conteudo    TEXT NOT NULL,
    criado_em   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_mensagens_conversa ON mensagens (conversa_id, id);

-- -----------------------------------------------------------------------------
-- Metricas de bancada/producao (latencia por etapa)
-- etapas: fila, busca, primeiro_token, primeira_frase, tts, total, erro
-- -----------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS metricas (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    conversa_id TEXT,
    etapa       TEXT NOT NULL,
    ms          INTEGER NOT NULL,
    detalhe     TEXT,
    criado_em   INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_metricas_criado ON metricas (criado_em);

-- -----------------------------------------------------------------------------
-- Limpeza de cache expirado (chamada periodicamente pelo orquestrador)
-- -----------------------------------------------------------------------------
CREATE VIEW IF NOT EXISTS v_cache_ativos AS
SELECT chave, pergunta, classe, criado_em, expira_em, hits
FROM cache_respostas
WHERE expira_em IS NULL OR expira_em > CAST(strftime('%s','now') AS INTEGER);

-- -----------------------------------------------------------------------------
-- Nota de migracao:
-- Se uma versao futura alterar o esquema, incremente schema_meta.versao e
-- aplique migracoes em db.py (funcao _migrar). Nunca edite /memoria/db/
-- memoria.db manualmente sem backup: ele e o unico estado persistente.
-- -----------------------------------------------------------------------------
