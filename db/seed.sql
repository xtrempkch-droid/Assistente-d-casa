-- =============================================================================
-- Dados iniciais opcionais do Assistente de Casa.
-- Aplicar DEPOIS de schema.sql, apenas se quiser exemplos de memoria.
-- Estes fatos sao exemplos: apague/edite conforme a sua casa.
-- =============================================================================

INSERT OR IGNORE INTO fatos (chave, texto, categoria, origem) VALUES
    ('casa.wifi',      'O nome da rede Wi-Fi da casa e Casa-Silva; a senha fica no caderno da sala.', 'casa',   'seed'),
    ('casa.lixo',      'O lixo reciclavel e coletado nas tercas e sextas de manha.',                 'rotina', 'seed'),
    ('pessoa.ana',     'Ana e a filha mais velha e faz aniversario em 14 de marco.',                 'pessoa', 'seed'),
    ('preferencia.voz','A casa prefere respostas curtas, sem listas e sem ingles desnecessario.',    'preferencia', 'seed');
