# kvm-agente — o agente do Multi PC - KVM em Rust

Experimento: o **agente** (o processo que fica no ar recebendo teclado e mouse)
reescrito em Rust, falando o **mesmo protocolo** do programa em Python. A janela
de configuração, o supervisor do início automático e o papel de servidor
continuam em Python. Um agente Rust conversa com um servidor Python sem que ele
perceba a diferença.

**Estado: v0.5.2, papel CLIENTE (receber e injetar). Ainda não substitui nada**
— o `MultiPC-KVM.exe` não o usa. Nada aqui altera o programa que vai nos Releases.

## Por que

Medido em 01/12/2026, nesta máquina (Windows 11):

| | agente Python (PyInstaller `--onefile`) | kvm-agente (Rust, release) |
|---|---|---|
| tamanho do executável | 26,2 MB | **1,04 MB** (1 043 456 B; 0,58 MB na 0.1.0, antes de farol, clipboard, OLE e desktop) |
| do lançamento até conectado e com handshake feito | ~10 s medidos ao desbloquear a tela | **38 ms** |
| memória (working set), conectado | — | 7,4 MB |
| precisa de Python, venv, `_MEI` extraído em `%TEMP%` | sim (e já foi apagado por baixo) | não |

O número do Python vem do README/histórico do projeto (o agente nasce a cada
bloqueio e desbloqueio da tela e a pessoa espera ele conectar para digitar a
senha); o do Rust foi medido contra um servidor de teste local. O ganho que
importa é a **tela de senha**: o agente é recriado ali.

## O que faz (e o que não faz)

Faz, igual ao `cliente.py`: handshake HMAC + Fernet (`protocolo.rs`), ping/pong,
`config`/`opcoes` do servidor, `entrar`/`soltar`, movimento com posição virtual,
saída por aresta (`sair`), regras da troca (troca desligada, canto, tela cheia),
espera pela decisão do servidor com teto de 5 s, botões, roda, teclas (Shift
direito sem prefixo, numpad por virtual-key), `bloquear`, "manter acordado",
watchdog de servidor mudo (10 s), reconexão a cada 0,5 s, **descoberta do
servidor** pelo farol UDP (se o IP do layout não responde mas o servidor se
anuncia em outro, vai nele; `descoberta.rs`, só escuta) e **MACs das placas no
hello** para o Wake-on-LAN do servidor (`redes.rs`), e **área de transferência
de texto, imagem e arquivos** nos dois sentidos (`prancheta.rs`, `imagem.rs`,
`arquivos.rs`): polling da sequência a cada 0,3 s, sem eco, opção
`compartilhar_clipboard`, PNG ≤ 8 MB, e o DIB que grava é **byte a byte o do
Pillow** (testado). Arquivos: blocos de 2 MiB, até 500 MB, pasta recusada, o que
acabou de chegar não volta, recebidos em `%APPDATA%\MultiPC-KVM\recebidos` de
quem está logado (como SYSTEM, pelo `WTSQueryUserToken`: **ainda não testado como SYSTEM**). O remetente e o `Recepcao` do Python são o
gabarito dos testes.

**Endurece em relação ao Python** (nome e id vêm da rede): o id também passa por
`nome_seguro` (no Python vira nome de pasta sem filtro: um id com `..` + barra
invertida escapa de `recebidos`); `:` (fluxo alternativo NTFS), nomes de
dispositivo (`NUL`, `COM1`…) e ponto/espaço final são neutralizados; nomes
repetidos viram `a (2).txt`; a recepção para se chegar mais byte que o anunciado.
Corrige também um furo: o Python **nunca cria arquivo vazio** recebido (sem bloco,
falha em "faltou chegar").

**v0.5.0:** `energia` (desligar/hibernar/cancelar pelo `shutdown.exe`, igual ao Python;
em `--simular` só vai para o log), leitura do clipboard publicado por OLE (o Explorer
ao copiar arquivo), **troca de desktop** (`--desktop`, `--bilhete`: a tela bloqueou →
anota o desktop novo e sai com 20, o contrato com o supervisor) e a **trava de instância
única** (mesmo mutex `Global\MultiPCKVM-motor` do motor Python; sai com 3 se já há um).

**Ainda NÃO faz** (cai em "ignorado", sem derrubar a conexão):
a leitura do clipboard de arquivos pelo usuário logado quando o agente é SYSTEM,
áudio, comando bidirecional (os hooks do
teclado/mouse *deste* PC), cursor virtual,
gravar o layout recebido no `config.json` (só em memória),
papel de servidor. O supervisor já o lança **na tela de bloqueio** (opt-in, ver o README
principal), mas isso **ainda não foi visto numa tela de bloqueio de verdade**.

## Compilar e testar

Sem Visual Studio: usa o alvo `x86_64-pc-windows-gnu` (mingw), instalável por
usuário com `scoop install mingw rustup` e `rustup default stable-x86_64-pc-windows-gnu`.

```
cd rust
cargo test                    # 58 testes unitários (geometria, alvo, política, protocolo, injetor, redes, descoberta, imagem, prancheta, arquivos)
cargo test -- --ignored       # injeta no cursor REAL e o devolve (precisa de sessão interativa)
$env:KVM_TESTE_CLIPBOARD_REAL=1; cargo test -- --ignored clipboard_real   # SOBRESCREVE o clipboard (devolve texto/imagem)
cargo build --release         # rust\target\release\kvm-agente.exe

cd ..
.venv\Scripts\python.exe teste_agente_rust.py            # contra o protocolo.py/alvo.py reais
.venv\Scripts\python.exe teste_agente_rust.py --rapido   # pula os ~30 s do watchdog
```

`teste_agente_rust.py` sobe um servidor de mentira (porta livre, **não** a 24810,
nada de hooks, área de transferência de mentira em arquivos) com o `protocolo.aceitar` real do
Python e roda o agente em `--simular`. Inclui um teste **diferencial**: milhares
de movimentos aleatórios, em um monitor, dois com "buraco" e um à esquerda do
principal, dão exatamente o mesmo cursor e a mesma saída de borda no `alvo.Alvo`
do Python e no agente.

## Uso

```
kvm-agente.exe                       lê o config.json do programa em Python e conecta
kvm-agente.exe --config C:\x.json    outro config
kvm-agente.exe --log C:\x.log        onde escrever o log
kvm-agente.exe --sem-descoberta     não escuta o farol UDP (porta 24811)
kvm-agente.exe --porta-farol N       outra porta do farol (testes; a real é 24811)
kvm-agente.exe --desktop NOME --bilhete ARQ   (o supervisor passa; ver a troca de desktop)
kvm-agente.exe --pasta-recebidos PASTA   onde gravar os arquivos recebidos (testes)
kvm-agente.exe --simular --prancheta-simulada PASTA   clipboard de mentira comandado por arquivos (testes)
kvm-agente.exe --simular             não injeta nada: só registra o que injetaria
kvm-agente.exe --simular --telas "0,0,1920,1080;1920,0,1280,720"   monitores de mentira (testes)
kvm-agente.exe -v | --versao
```

## Armadilha medida: `shutdown` não acorda `recv` no Windows

`shutdown(Both)` chamado por **outra thread** não acorda uma leitura bloqueante
de socket: ela só volta, com `WSAETIMEDOUT`, **120 s** depois. No Python quem
acorda é o `close()`, que em Rust não dá para chamar com outra thread lendo o
mesmo socket. Por isso `protocolo.rs` lê com timeout de 200 ms e confere a flag
`fechada` a cada volta (`CADENCIA_DA_LEITURA`): o `fechar()` de qualquer thread
vale em até 0,2 s. Sem isso o watchdog do "servidor mudo" não funcionaria.
