<p align="center">
  <img src="apuana/dashboard/static/assets/apuana-app-icon.png" alt="Apuana Monitor" width="136">
</p>

<h1 align="center">Apuana Monitor - CIn UFPE</h1>

<p align="center">
  Dashboard local para acompanhar filas, jobs, GPUs, logs, arquivos remotos e transferências no cluster Apuana.
</p>

<p align="center">
  <a href="https://www.python.org/"><img src="https://img.shields.io/badge/Python-3.9+-3776AB?style=flat&logo=python&logoColor=white" alt="Python 3.9+"></a>
  <a href="https://www.paramiko.org/"><img src="https://img.shields.io/badge/Paramiko-SSH-2F6DB3?style=flat" alt="Paramiko SSH"></a>
  <a href="https://pypi.org/project/keyring/"><img src="https://img.shields.io/badge/Keyring-OS%20Credential%20Store-6A5ACD?style=flat" alt="Keyring credential store"></a>
  <a href="https://pywebview.flowrl.com/"><img src="https://img.shields.io/badge/pywebview-Native%20Window-14C77B?style=flat" alt="pywebview native window"></a>
  <img src="https://img.shields.io/badge/Frontend-HTML%20%7C%20CSS%20%7C%20JS-F7DF1E?style=flat&logo=javascript&logoColor=black" alt="HTML CSS JavaScript">
  <img src="https://img.shields.io/badge/SLURM-Apuana%20Cluster-18A999?style=flat" alt="SLURM Apuana Cluster">
  <img src="https://img.shields.io/badge/%E2%9A%96%EF%B8%8F%20License-MIT-yellow?style=flat" alt="MIT License">
</p>

---

## Motivação

O **Apuana Monitor** foi desenvolvido com o objetivo de tornar o acompanhamento e o gerenciamento de atividades no cluster Apuana do CIn/UFPE mais práticos e organizados. Operações como a verificação de filas, jobs, GPUs, logs e arquivos remotos passaram a ser realizadas de forma mais intuitiva, especialmente durante etapas de desenvolvimento, depuração e execução de experimentos.

O projeto reúne essas operações em uma interface local simples, permitindo acompanhar o estado do cluster, acessar logs e gerenciar arquivos com maior praticidade. Essa iniciativa visa fornecer uma ferramenta de apoio que torne o uso do ambiente mais direto e eficiente, preservando o fluxo operacional e as ferramentas nativas do ambiente.

## Referências oficiais

- [Página do Apuana](https://apuana.cin.ufpe.br/)
- [Helpdesk CIn: Cluster Apuana](https://helpdesk.cin.ufpe.br/servicos/cluster-apuana)

<p align="center">
  <img src="apuana/dashboard/static/assets/front.png" alt="Dashboard do Apuana Monitor" width="900">
</p>

## O que ele faz

- mostra o estado geral do cluster e das partições SLURM
- acompanha jobs, filas e uso de GPU
- abre logs `.out` e `.err`
- navega por arquivos remotos em `/home/CIN/<usuario>`
- faz upload e download por sessão SSH autenticada
- cria um app/atalho **Apuana Monitor** na Área de Trabalho na primeira execução

## Integração opcional com o Codex

O servidor MCP `apuana` funciona com o painel fechado. O Codex inicia o processo
local por stdio e o servidor autentica no primeiro uso, com o SSH ou login salvo
do Monitor. Cada processo mantém sua própria sessão. A VPN ou rede do CIn precisa
estar disponível durante as consultas.

Para instalar em outro Mac, prepare o app com Python 3.10+ e execute na raiz do projeto:

```sh
.venv/bin/python -m pip install -r requirements-mcp.txt
codex mcp add apuana -- "$PWD/.venv/bin/python" -E -s "$PWD/apuana_mcp.py"
codex mcp get apuana
```

No Windows (PowerShell), o equivalente é:

```powershell
.venv\Scripts\python.exe -m pip install -r requirements-mcp.txt
codex mcp add apuana -- "$PWD\.venv\Scripts\python.exe" -E -s "$PWD\apuana_mcp.py"
codex mcp get apuana
```

Em um novo chat de qualquer projeto, peça “Consulte meus jobs no Apuana”.
O MCP consulta partições, fila, detalhes, GPUs, histórico, arquivos e logs.
Se o serviço de contabilidade estiver indisponível, `job_history` sinaliza
`partial: true` e mostra apenas registros retidos pelo controlador.

Também é possível submeter scripts remotos, cancelar jobs e transferir arquivos
ou pastas. Transferências podem substituir arquivos no destino. Use caminhos
locais absolutos e caminhos remotos dentro da home. Para transferências longas,
ajuste `tool_timeout_sec = 3700` em `[mcp_servers.apuana]` no arquivo
`~/.codex/config.toml`. Se recriar o ambiente virtual, reinstale as dependências
opcionais. Para remover o registro, execute `codex mcp remove apuana`.

## Requisitos

- Python 3.9+ (no Windows, prefira 3.10–3.13: o `run.bat` escolhe automaticamente uma dessas versões pelo launcher `py`)
- conta SSH ativa no Apuana
- VPN/rede com acesso aos hosts do CIn (obrigatório)

Nenhum arquivo de configuração é necessário para o Apuana: os hosts `slurm-client2.cin.ufpe.br` (SSH) e `slurm-client1.cin.ufpe.br` (transferências) já são o padrão. Veja [Outro cluster](#outro-cluster) para apontar o Monitor para outro lugar.

O repositório inclui `.tool-versions` para `asdf`/`mise`, com Python 3.12.12 e fallback para o Python do sistema. Quem não usa gerenciador de versões precisa apenas manter Python 3.9+ instalado.

## Rodar pela primeira vez

Primeiro, clone o projeto e entre na pasta:

```bash
git clone <repository-url>
cd apuana_cluster_monitoring
```

Depois escolha uma das formas abaixo. Em todos os sistemas, a primeira execução instala as dependências locais apenas quando necessário e prepara uma forma simples de abrir o Apuana Monitor novamente.

| Sistema | Como rodar | O que é criado |
| --- | --- | --- |
| macOS | `./run.sh` | `Apuana Monitor.app` na Área de Trabalho |
| Linux | `./run.sh` | atalho `.desktop` na Área de Trabalho |
| Windows | `./run.bat` | launcher `Apuana Monitor` na Área de Trabalho |

### 1. macOS

<p align="center">
  <img src="apuana/dashboard/static/assets/apuana-app-icon.png" alt="Apuana Monitor para macOS" width="108">
</p>

Use esta opção se quiser abrir o projeto como um app local, com nome e ícone próprios na Área de Trabalho.

```bash
./run.sh
```

Depois da primeira preparação, basta abrir **Apuana Monitor.app** pelo ícone.

Para apenas preparar o app sem abrir a interface imediatamente:

```bash
python run.py --prepare-only
```

### 2. Linux

Use esta opção para iniciar o servidor local e criar um atalho de Área de Trabalho compatível com ambientes Linux que suportam arquivos `.desktop` (o atalho também aparece no menu de aplicativos).

```bash
./run.sh
```

A janela nativa no Linux usa o WebKitGTK do sistema. Sem ele, o Monitor abre no navegador padrão, com as mesmas funções. Para a janela nativa no Debian/Ubuntu, instale antes da primeira execução:

```bash
sudo apt install python3-gi gir1.2-webkit2-4.1 zenity
```

O `zenity` (ou `kdialog`, no KDE) é usado para escolher pastas locais nas transferências.

### 3. Windows

No Windows, dê dois cliques em `run.bat` ou rode no terminal:

```bat
run.bat
```

No PowerShell, use `.\run.bat`. O atalho **Apuana Monitor** é criado na Área de Trabalho real do usuário, inclusive quando ela está no OneDrive. A janela nativa usa o Microsoft Edge WebView2, que já vem no Windows 10/11 atualizado; sem ele, o Monitor abre no navegador padrão.

As transferências no Windows usam SFTP pela própria sessão SSH, sem depender de `rsync`.

Em qualquer uma das opções, a primeira execução instala dependências apenas quando necessário e abre a interface local em:

```text
http://127.0.0.1:8501/
```

Quando a janela nativa estiver disponível, o Apuana Monitor abre como app local. Caso contrário, o projeto mantém fallback para o navegador padrão.

## Próximas execuções

<p align="center">
  <img src="apuana/dashboard/static/assets/apuana-app-icon.png" alt="Ícone do app Apuana Monitor" width="96">
</p>

Depois da primeira execução, você pode abrir o **Apuana Monitor** pela Área de Trabalho quando o app/atalho tiver sido criado, ou rodar novamente `./run.sh` no macOS/Linux e `run.bat` no Windows. Se o app já estiver rodando, o launcher reaproveita a sessão local. Se o código mudou (por exemplo, depois de um `git pull`), o launcher encerra o servidor antigo e sobe o novo na mesma porta.

O servidor iniciado pelo atalho encerra sozinho cerca de 15 minutos depois que todas as janelas e abas do Monitor forem fechadas (nunca durante um upload em andamento).

Logs de inicialização ficam no diretório padrão do sistema:

```text
macOS: ~/Library/Logs/Apuana Monitor/
Windows: %LOCALAPPDATA%\Apuana Monitor\logs\
Linux: ~/.cache/apuana-monitor/
```

## Login e segurança

O servidor roda apenas na máquina do usuário, em `127.0.0.1`, e só abre uma sessão SSH com o Apuana depois do login no navegador.

Faça login com seu usuário e senha SSH do Apuana. Se marcar **Lembrar neste computador**, a senha é salva no cofre seguro do sistema operacional via `keyring` e usada apenas para abrir novas sessões SSH locais. Nenhuma senha é salva no repositório.

<p align="center">
  <img src="apuana/dashboard/static/assets/readme-login.png" alt="Tela de login do Apuana Monitor" width="780">
</p>

## Opções

```bash
./run.sh --port 8520
./run.sh --host slurm-client1.cin.ufpe.br
./run.sh --transfer-host slurm-client1.cin.ufpe.br
./run.sh --no-browser
```

Também é possível configurar por ambiente:

```bash
SLURM_MONITOR_PORT=8520 ./run.sh
SLURM_MONITOR_SSH_HOST=slurm-client1.cin.ufpe.br ./run.sh
SLURM_MONITOR_TRANSFER_HOST=slurm-client1.cin.ufpe.br ./run.sh
```

As opções `--host` e `--transfer-host` valem só para aquela execução; o atalho da Área de Trabalho não as repassa. Para uma configuração permanente, use o arquivo abaixo.

### Outro cluster

Crie um `apuana.config.json` (veja `apuana.config.example.json`). O Monitor procura o arquivo nesta ordem:

1. caminho em `APUANA_MONITOR_CONFIG`;
2. raiz do projeto;
3. pasta de dados do usuário: `~/Library/Application Support/Apuana Monitor/` (macOS), `%LOCALAPPDATA%\Apuana Monitor\` (Windows) ou `~/.local/share/apuana-monitor/` (Linux).

Campos vazios ou ausentes mantêm os padrões do Apuana.

## Solução de problemas

- **"VPN do CIn desconectada" com a VPN ligada**: o aviso aparece só quando a conexão TCP com o host SSH falha (timeout, DNS, conexão recusada). Confira o host em uso no log do servidor e se há um `apuana.config.json` antigo apontando para outro lugar. Erros de senha aparecem como "Falha no login SSH".
- **Tela parada em "Carregando dados do cluster" depois de suspender o computador ou reconectar a VPN**: a sessão SSH agora tem keepalive e é refeita sozinha; se persistir, feche e abra o Monitor.
- **Logs**: macOS `~/Library/Logs/Apuana Monitor/`, Windows `%LOCALAPPDATA%\Apuana Monitor\logs\`, Linux `~/.cache/apuana-monitor/`.

## Estrutura

```text
run.py
run.sh
run.bat
requirements.txt          # dependências obrigatórias (paramiko, keyring)
requirements-desktop.txt  # janela nativa opcional (pywebview)
apuana/dashboard/
  run.sh
  server/
  static/
apuana/bin/
apuana/lib/
```

## Validação local

```bash
python -m compileall -q apuana/dashboard/server
bash -n run.sh
bash -n apuana/dashboard/run.sh
```

Se tiver Node.js instalado:

```bash
npm ci
npm run build:code-vendor
npm test
npm run check:js
python -m unittest discover -s tests -t . -v
```

O CI (`.github/workflows/ci.yml`) roda esses testes em Linux, macOS e Windows.

O build gera localmente os bundles versionados do Monaco Editor e do xterm.js.
O aplicativo em execução não depende de CDN nem exige Node.js instalado.

## Licença

Este projeto usa a **MIT License**.

Você pode usar, estudar, modificar e contribuir livremente. A única exigência é manter o aviso de copyright e a licença nas cópias ou partes substanciais do projeto.
