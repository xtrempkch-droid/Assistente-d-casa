# Troca de `.gguf` via SSH (manutenção rotineira)

O sistema foi desenhado para que esta seja a **única** manutenção prevista:
trocar o modelo sem reinstalar a imagem, sem editar scripts e com rollback
automático se o novo modelo não carregar.

> A imagem do instalador **não inclui** o `.gguf` (pesos são grandes e
> específicos). Depois de instalar o sistema e entrar por SSH com a chave
> cadastrada no build, use este guia para colocar o modelo em `/models`.

## 1. Acesso

O SSH aceita apenas chave Ed25519; não há senha nem login root direto. O
usuário `assistente` só pode executar o script de troca via sudo restrito:

```bash
# /etc/sudoers.d/assistente-gguf (0440)
assistente ALL=(root) NOPASSWD: /opt/assistente/scripts/swap_gguf.sh
```

Sem essa regra, faça a troca pelo console/root. Não conceda shell root amplo.

## 2. Enviar o modelo

```bash
scp -i ~/.ssh/id_ed25519 \
  llama-3.2-3b-instruct-q4_k_m.gguf \
  assistente@192.168.0.50:/memoria/tmp/
```

> **Não use `/tmp`.** No sistema imutável o `/tmp` é tmpfs (RAM) limitado a
> 256 MB por `deploy/install/fstab.squashfs`; um modelo de 2–3 GB não cabe.
> `/memoria` é o NVMe e tem o espaço real.

Confira o checksum antes de trocar (evita download truncado):

```bash
sha256sum /memoria/tmp/llama-3.2-3b-instruct-q4_k_m.gguf
```

O script valida o magic `GGUF` e o espaço livre; ainda assim, um checksum
comparado com a origem é a garantia mais forte.

## 3. Trocar

```bash
ssh assistente@192.168.0.50
sudo /opt/assistente/scripts/swap_gguf.sh \
  /memoria/tmp/llama-3.2-3b-instruct-q4_k_m.gguf
```

O que acontece, em ordem:

1. valida existência, leitura, magic `GGUF` e tamanho;
2. compara espaço livre em `/models` (com margem de 5%) e avisa se o modelo
   passar de 70% da RAM disponível (por causa do `--mlock`);
3. copia para `destino.tmp.<pid>`, calcula SHA-256 e renomeia (atômico);
4. registra o modelo atual em `/models/.ativo.anterior`;
5. para `assistente-llama.service` e espera o processo sair;
6. troca o symlink `ativo.gguf` com `mv -T` (atômico);
7. inicia o serviço e aguarda `/health` por até 120 s;
8. se falhar, restaura o symlink anterior, reinicia e informa o journal.

## 4. Verificar

```bash
sudo /opt/assistente/scripts/swap_gguf.sh --status
readlink -f /models/ativo.gguf
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8787/v1/health | python3 -m json.tool
```

Teste uma pergunta curta e uma longa com o `bench.sh`:

```bash
/opt/assistente/scripts/bench.sh --audio none "Oi"
/opt/assistente/scripts/bench.sh --audio none "Explique o que é fotossíntese."
```

## 5. Rollback

```bash
sudo /opt/assistente/scripts/swap_gguf.sh --rollback
```

Ele reaplica o modelo apontado por `/models/.ativo.anterior` com o mesmo
procedimento (sem sobrescrever o registro anterior, para permitir repetir o
rollback). Se o rollback também falhar, o problema provavelmente não é o
`.gguf`: veja `journalctl -u assistente-llama -n 100`,
`/memoria/log/llama.ultimo.err` e a memória livre (`free -h`).

## 6. Escolha de modelo

| Modelo | Tamanho Q4 | Observação |
|---|---|---|
| Llama-3.2-3B-Instruct Q4_K_M | ~2,0 GB | boa fluência PT-BR, rápido, sem thinking nativo |
| Qwen2.5-3B-Instruct Q4_K_M | ~1,9 GB | bom em instruções e multilíngue |
| Qwen3-4B-Instruct Q4_K_M | ~2,5 GB | mais capaz; thinking opcional, filtra `<think>` |
| Llama-3.1-8B-Instruct Q4_K_M | ~4,9 GB | cabe em 16 GB, porém ~2× mais lento |

Com `--mlock`, o modelo + KV cache precisam caber na RAM. Para 3B Q4 com
`ctx=4096`, 16 GB são confortáveis; 8B Q4 ainda cabe, mas divide memória com
SQLite/cache e aumenta a latência. Meça antes de promover.

## 7. Trocar o binário `llama-server`

Não é necessário reinstalar a imagem:

```bash
# no servidor, com o serviço parado
sudo systemctl stop assistente-llama.service
sudo cp /tmp/llama-server /models/llama-server.new
sudo chmod 0755 /models/llama-server.new
sudo mv /models/llama-server.new /models/llama-server
sudo systemctl start assistente-llama.service
curl -s http://127.0.0.1:8080/health
```

Mantenha o binário anterior (`llama-server.anterior`) para rollback. O script
`start_llama_server.sh` usa `/models/llama-server` por padrão
(`ASSISTENTE_LLAMA_BIN` pode sobrescrever).

## 8. Modelos Piper (fallback de voz)

O Piper lê `/models/piper/pt_BR-faber-medium.onnx` e o `.json` ao lado. Para
trocar a voz, copie os dois arquivos e ajuste `tts.engines.piper.command` em
`/memoria/config/config.json`; reinicie `assistente.service`. O cache de TTS
invalida sozinho porque a assinatura do comando entra no hash.

## 9. Limpeza

O script **não apaga** modelos antigos de propósito. Quando tiver certeza:

```bash
ls -lh /models/*.gguf
# remova manualmente os que não são ativo nem .ativo.anterior
```

Nunca remova o alvo do symlink `ativo.gguf` nem o `.ativo.anterior` antes de
validar o novo modelo em produção.
