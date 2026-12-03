# /models - partição SATA (ext4, rw, nosuid, nodev)

Esta pasta do repositório é apenas **documentação**; os binários não entram no
Git. Em produção, `/models` é uma partição separada, montada antes do
`assistente-llama.service`.

## Layout esperado

```
/models/
├── ativo.gguf -> llama-3.2-3b-instruct-q4_k_m.gguf   # symlink atômico
├── .ativo.anterior -> ...                            # usado pelo rollback
├── llama-3.2-3b-instruct-q4_k_m.gguf
├── qwen2.5-3b-instruct-q4_k_m.gguf
├── qwen3-4b-instruct-q4_k_m.gguf
├── llama-server                                      # binário atualizável
└── piper/
    ├── pt_BR-faber-medium.onnx
    └── pt_BR-faber-medium.onnx.json
```

Regras:

- O llama-server é sempre iniciado com `/models/ativo.gguf`; nunca edite o
  caminho no script. A troca é feita por `scripts/swap_gguf.sh`.
- `llama-server` precisa de permissão de execução (`chmod 0755`). Os `.gguf`
  ficam `0644`, dono `root:root`; o usuário `assistente` só lê.
- Mantenha pelo menos dois modelos: o ativo e um anterior conhecido bom. O
  script de troca faz rollback automático se `/health` falhar.
- Com 16 GB DDR3 e `--mlock`, prefira modelos 3B–4B em Q4_K_M/Q4_0. Um 7B Q4
  (~4,5 GB) ainda cabe, mas divide cache/contexto e sobe a latência.
- Modelos com thinking (Qwen 3.x, DeepSeek distills) podem ser usados; o
  pipeline filtra `<think>` e o áudio só recebe o texto após `</think>`.

## Nomes e versões

Use nomes que identifiquem família, tamanho e quantização:

```
llama-3.2-3b-instruct-q4_k_m.gguf
qwen2.5-3b-instruct-q4_k_m.gguf
```

Não renomeie o symlink `ativo.gguf`; scripts, systemd e cache usam esse nome.

## Verificação rápida

```bash
readlink -f /models/ativo.gguf
head -c 4 /models/ativo.gguf     # deve imprimir GGUF
df -h /models
ls -lh /models/*.gguf
```

A partição é montada com `nosuid,nodev`; `noexec` **não** pode ser usado,
porque `llama-server` é executado a partir dela.
