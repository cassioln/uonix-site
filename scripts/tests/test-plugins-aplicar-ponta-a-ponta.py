#!/usr/bin/env python3
"""`atualizar.sh aplicar-producao` de ponta a ponta, com o transporte SSH falso (#510).

Em 2026-12-29, a primeira aplicação real depois do #495 saiu 127 DEPOIS do backup do banco: a sonda da janela
(`resposta="$(sondar_janela_e_ler_codigo)"`) carregava a biblioteca de SSH dentro de um subshell, e o shell pai ficou
sem `uonix_transport_ssh_once` e sem `uonix_transport_close_master`. Nenhum teste executava `cmd_aplicar_producao`
até o job: os de fidelidade trocam a sonda por um `cat`, e o backup falha de propósito antes dele.

Aqui o `atualizar.sh` roda como o operador o chama (`bash atualizar.sh aplicar-producao ...`), numa árvore de teste cujo
`scripts/lib/ssh-transport.sh` é falso. Nenhuma conexão é aberta: `ssh`, `sshpass`, `scp`, `rsync` e `curl` do PATH são
armadilhas que reprovam o teste se alguém os chamar, e o ambiente não tem credencial de produção nem `.env`. A árvore
falsa também deixa o teste igual em qualquer checkout: a biblioteca real carrega o `.env` da raiz do repositório.

É código real: `atualizar.sh`, `lock.py`, `fidelidade.py conferir`, `remoto-aplicar.sh` (entregue ao "servidor" pelo stdin),
o registro, o relatório e `saida_final`. São falsos só o backup do banco (o real abre SSH) e o smoke HTTP (o real faz GET em
produção e o script não aceita outra URL). Num cenário, o "servidor" é uma pasta local: o comando remoto roda de verdade, e
o job real aplica o lock com um `php` falso.

Sem rede e sem SSH.
"""
from __future__ import annotations

import atexit
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types

RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "scripts" / "plugins"))
import fidelidade  # noqa: E402

falhas: list[str] = []


def checar(cond: bool, msg: str) -> None:
    if not cond:
        falhas.append(msg)


# --------------------------------------------------------------------------- #
# O mundo simulado
# --------------------------------------------------------------------------- #

# O código gerenciado de "produção": o que a sonda lê e o que o lock diz que o ensaio exercitou.
MANIFESTO = {
    "themes/kadence-child/functions.php": "<?php // tema filho\n",
    "mu-plugins/uonix-core.php": "<?php // core\n",
    "mu-plugins/uonix-seo/seo.php": "<?php // seo\n",
}
ITENS = [
    {"slug": "google-site-kit", "tipo": "plugin", "de": "1.188.0", "para": "1.189.0", "camada": "acoplada", "aplicacao": "lote"},
    {"slug": "kadence-blocks", "tipo": "plugin", "de": "3.7.12", "para": "3.7.12.1", "camada": "critica", "aplicacao": "um_por_vez"},
]
LEITURA = ('@@PLUGINS\n[{"name":"woocommerce","status":"active","version":"11.3.2","update":"none","update_version":"","auto_update":"off"}]\n'
           '@@TEMAS\n[{"name":"kadence","status":"parent","version":"1.5.2","update":"none","update_version":"","auto_update":"off"}]\n'
           '@@FIM\n')
ESTADO_REMOTO = "== manutenção\ndesligada\n== jobs de aplicação vivos\n(nenhum)\n== job: plugins-20261230-120000\nstatus: 0\n"


def sha(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


def linhas_manifesto() -> str:
    return "".join(f"{sha(c)}  {p}\n" for p, c in MANIFESTO.items())


def resposta_sonda() -> str:
    """O que a conexão da sonda devolve: a janela aberta e o manifesto marcado, com o total depois da última linha."""
    return f"JANELA-ABERTA\n\n@@MANIFESTO\n{linhas_manifesto()}@@MANIFESTO_TOTAL\n{len(MANIFESTO)}\n"


def resposta_job(status: str | None) -> str:
    """O que o job devolveria pela conexão. `None`: a conexão caiu no meio, sem o @@STATUS."""
    corpo = "== job remoto pid=4242\n== preflight: versões de origem\n  sem drift\n  site ok\n"
    if status in ("0", "20", "50"):
        novas = status == "0"
        corpo += ("== versões finais\n"
                  f"@@VERSAO google-site-kit {'1.189.0' if novas else '1.188.0'}\n"
                  f"@@VERSAO kadence-blocks {'3.7.12.1' if novas else '3.7.12'}\n")
    elif status == "30":
        corpo += "ABORTADO: produção divergiu do ensaio; nada foi alterado\n"
    elif status == "143":
        corpo += "INTERROMPIDO por sinal\n"
    return corpo + (f"@@STATUS={status}\n" if status is not None else "")


def gravar_lock(pasta: pathlib.Path) -> tuple[pathlib.Path, str]:
    """Um lock verde, recente e selado, com a fidelidade do código gerenciado que a sonda vai devolver."""
    corpo = {"gerado_em": dt.datetime.now().isoformat(timespec="seconds"), "php_local": "8.5.11", "resultado": "verde", "fora": [],
             "itens": ITENS,
             "fidelidade": {"codigo_confere": True,
                            "manifesto_sha256": fidelidade.agregado(fidelidade.ler_manifesto(linhas_manifesto()))}}
    corpo["sha256"] = hashlib.sha256(json.dumps(corpo, ensure_ascii=False, indent=1).encode()).hexdigest()
    arq = pasta / "lock.json"
    arq.write_text(json.dumps(corpo, ensure_ascii=False, indent=1))
    return arq, corpo["sha256"][:12]


# --------------------------------------------------------------------------- #
# Os falsos. O estado de cada cenário vem de $FALSO_DIR, lido na hora de usar.
# --------------------------------------------------------------------------- #

# Substitui scripts/lib/ssh-transport.sh. Cada carga e cada chamada deixam uma linha; a resposta de cada tipo de
# conexão (sonda, job, leitura do inventário, estado) vem de um arquivo do cenário.
TRANSPORTE_FALSO = r'''#!/usr/bin/env bash
# Transporte FALSO (teste do #510): não abre conexão.
printf 'carga\n' >> "${FALSO_DIR:?FALSO_DIR indefinido}/cargas"

falso_evento() { printf '%s\n' "$1" >> "${FALSO_DIR:?}/eventos"; }

# O contrato do atualizar.sh também exige esta (a que o `source` aninhado da biblioteca real define): sem ela a carga recusa.
uonix_env_canonical() { printf '%s\n' "$1"; }

uonix_transport_build_ssh_command() {
  falso_evento "build $1"
  UONIX_TRANSPORT_REMOTE="falso@servidor-de-teste"
}

uonix_transport_ssh_once() {
  local ambiente="$1" comando="$2" tipo
  uonix_transport_build_ssh_command "$ambiente" || return
  case "$comando" in
    "echo JANELA-ABERTA") tipo=janela ;;
    "echo JANELA-ABERTA;"*) tipo=sonda ;;
    *"== manutenção"*) tipo=estado ;;
    *aplicar.sh*) tipo=job ;;
    *@@PLUGINS*) tipo=leitura ;;
    *) tipo=inesperada ;;
  esac
  falso_evento "ssh_once $tipo $ambiente"
  printf '%s' "$comando" > "${FALSO_DIR:?}/comando-$tipo"
  [ "$tipo" != inesperada ] || return 98
  if [ "$tipo" = job ]; then
    # O job chega pelo stdin, como no ssh de verdade. Fica guardado para o teste conferir byte a byte.
    cat > "${FALSO_DIR:?}/stdin-job"
    if [ "${FALSO_JOB:-simular}" = executar ]; then
      # O "servidor" é uma pasta local: o comando remoto roda de verdade, com o stdin que o Mac mandou.
      bash -c "$comando" < "${FALSO_DIR:?}/stdin-job" || return $?
    else
      cat "${FALSO_DIR:?}/resposta-job"
    fi
  else
    cat "${FALSO_DIR:?}/resposta-$tipo"
  fi
  return "$(cat "${FALSO_DIR:?}/rc-$tipo" 2>/dev/null || echo 0)"
}

uonix_transport_close_master() {
  falso_evento "close_master $1"
  return 0
}
'''

# A biblioteca que carrega, mas perdeu uma das duas funções que o atualizar.sh chama (uma renomeação): o contrato é conferido na
# carga, e cada função tem a sua biblioteca, porque a conferência tem de nomear as duas (o #510 perdeu as duas de uma vez).
TRANSPORTE_SEM_SSH_ONCE = r'''#!/usr/bin/env bash
# Transporte FALSO sem uonix_transport_ssh_once (teste do #510).
printf 'carga\n' >> "${FALSO_DIR:?FALSO_DIR indefinido}/cargas"
uonix_env_canonical() { printf '%s\n' "$1"; }
uonix_transport_build_ssh_command() { UONIX_TRANSPORT_REMOTE="falso@servidor-de-teste"; }
uonix_transport_close_master() { printf 'close_master %s\n' "$1" >> "${FALSO_DIR:?}/eventos"; return 0; }
'''
TRANSPORTE_SEM_CLOSE_MASTER = r'''#!/usr/bin/env bash
# Transporte FALSO sem uonix_transport_close_master (teste do #510).
printf 'carga\n' >> "${FALSO_DIR:?FALSO_DIR indefinido}/cargas"
uonix_env_canonical() { printf '%s\n' "$1"; }
uonix_transport_build_ssh_command() { UONIX_TRANSPORT_REMOTE="falso@servidor-de-teste"; }
uonix_transport_ssh_once() { printf 'ssh_once sonda prod\n' >> "${FALSO_DIR:?}/eventos"; cat "${FALSO_DIR:?}/resposta-sonda"; }
'''

# As duas funções que o atualizar.sh chama existem, mas a que as duas usam primeiro (monta o comando do ssh) não (#520).
TRANSPORTE_SEM_BUILD = r'''#!/usr/bin/env bash
# Transporte FALSO sem uonix_transport_build_ssh_command (teste do #520).
printf 'carga\n' >> "${FALSO_DIR:?FALSO_DIR indefinido}/cargas"
uonix_env_canonical() { printf '%s\n' "$1"; }
uonix_transport_ssh_once() { printf 'ssh_once sonda prod\n' >> "${FALSO_DIR:?}/eventos"; cat "${FALSO_DIR:?}/resposta-sonda"; }
uonix_transport_close_master() { printf 'close_master %s\n' "$1" >> "${FALSO_DIR:?}/eventos"; return 0; }
'''
# Define tudo o que o contrato pede e mesmo assim falha ao carregar (a última linha devolve 1): a carga tem de recusar (#520).
TRANSPORTE_CARGA_FALHA = r'''#!/usr/bin/env bash
# Transporte FALSO que define as funções e termina com status 1 (teste do #520).
printf 'carga\n' >> "${FALSO_DIR:?FALSO_DIR indefinido}/cargas"
uonix_env_canonical() { printf '%s\n' "$1"; }
uonix_transport_build_ssh_command() { UONIX_TRANSPORT_REMOTE="falso@servidor-de-teste"; }
uonix_transport_ssh_once() { printf 'ssh_once sonda prod\n' >> "${FALSO_DIR:?}/eventos"; cat "${FALSO_DIR:?}/resposta-sonda"; }
uonix_transport_close_master() { printf 'close_master %s\n' "$1" >> "${FALSO_DIR:?}/eventos"; return 0; }
return 1
'''

BACKUP_FALSO = r'''#!/usr/bin/env bash
# Backup de banco FALSO (teste do #510): só registra a chamada. O real abre SSH, com retry.
printf 'backup\n' >> "${FALSO_DIR:?FALSO_DIR indefinido}/eventos"
printf '%s\n' "$@" > "${FALSO_DIR:?}/backup-args"
printf 'DB_BACKUP_FILE=falso\n'
exit "$(cat "${FALSO_DIR:?}/rc-backup" 2>/dev/null || echo 0)"
'''

SMOKE_FALSO = r'''#!/usr/bin/env python3
"""Smoke de produção FALSO (teste do #510): o real faz GET em https://uonix.com.br, e o script não aceita outra URL."""
import json
import os
import pathlib
import sys

d = pathlib.Path(os.environ["FALSO_DIR"])
with open(d / "eventos", "a") as f:
    f.write("smoke\n")
(d / "smoke-args").write_text("\n".join(sys.argv[1:]) + "\n")
rc = int((d / "rc-smoke").read_text()) if (d / "rc-smoke").exists() else 0
if "--saida" in sys.argv:
    pathlib.Path(sys.argv[sys.argv.index("--saida") + 1]).write_text(
        json.dumps({"pagina /": {"ok": rc == 0, "detalhe": "http 200" if rc == 0 else "http 500"}}) + "\n")
sys.exit(rc)
'''

# "php -d disable_functions= WPCLI --path=DOC <comando do WP-CLI>", como o job chama. Só o que ele usa neste lock.
PHP_FALSO = r'''#!/usr/bin/env bash
shift 3
doc="${1#--path=}"; shift
p="$doc/wp-content/plugins"
case "$1 $2" in
  "plugin get") [ -f "$p/$3/VERSION" ] && cat "$p/$3/VERSION" || exit 1 ;;
  "plugin update") printf '%s\n' "${4#--version=}" > "$p/$3/VERSION" ;;
  "maintenance-mode activate") : > "$doc/.maintenance" ;;
  "maintenance-mode deactivate") rm -f "$doc/.maintenance" ;;
  *) : ;;
esac
'''

# Para o cenário com a biblioteca REAL de transporte: `ssh` e `sshpass` falsos no PATH. A biblioteca monta a linha de comando de
# verdade e chama o `ssh`, que aqui só classifica pelo último argumento (o comando remoto, como o servidor o leria) e responde.
SSH_FALSO = r'''#!/usr/bin/env bash
# ssh FALSO (teste do #510): não abre conexão.
d="${FALSO_DIR:?FALSO_DIR indefinido}"
for a in "$@"; do
  if [ "$a" = -O ]; then printf 'close_master\n' >> "$d/eventos"; exit 0; fi
done
comando="${!#}"
case "$comando" in
  "echo JANELA-ABERTA;"*) tipo=sonda ;;
  *aplicar.sh*) tipo=job ;;
  *) tipo=inesperada ;;
esac
printf '%s\n' "$tipo" >> "$d/eventos"
printf '%s' "$comando" > "$d/comando-$tipo"
printf '%s\0' "$@" > "$d/ssh-args-$tipo"
[ "$tipo" != inesperada ] || exit 98
[ "$tipo" != job ] || cat > "$d/stdin-job"
cat "$d/resposta-$tipo"
'''
SSHPASS_FALSO = '#!/usr/bin/env bash\n[ "${1:-}" = "-e" ] && shift\nexec "$@"\n'


def escrever(caminho: pathlib.Path, texto: str, modo: int = 0o755) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_text(texto)
    caminho.chmod(modo)


def montar_arvore(destino: pathlib.Path, transporte: str | None, biblioteca_real: bool = False) -> pathlib.Path:
    """O código real de scripts/plugins (e a política de ops/plugins) numa pasta de teste, com o transporte, o backup do banco
    e o smoke trocados por falsos. `transporte=None`: a árvore sem a biblioteca de SSH; `biblioteca_real`: com a de verdade
    (só para conferir o contrato: nenhum cenário com ela abre conexão)."""
    ignora = shutil.ignore_patterns("__pycache__", "*.pyc")
    shutil.copytree(RAIZ / "scripts" / "plugins", destino / "scripts" / "plugins", ignore=ignora)
    shutil.copytree(RAIZ / "ops" / "plugins", destino / "ops" / "plugins")
    if biblioteca_real:
        shutil.copytree(RAIZ / "scripts" / "lib", destino / "scripts" / "lib", ignore=ignora)
    elif transporte is not None:
        escrever(destino / "scripts" / "lib" / "ssh-transport.sh", transporte, 0o644)
    escrever(destino / "scripts" / "backup-remote-database.sh", BACKUP_FALSO)
    escrever(destino / "scripts" / "plugins" / "smoke_producao.py", SMOKE_FALSO)
    return destino


def preparar_estado(tmp: pathlib.Path, nome: str, ssh_falso: bool = False) -> types.SimpleNamespace:
    """O estado de um cenário: armadilhas de rede no PATH, o "servidor" (pasta local), o lock e as respostas das conexões.
    `ssh_falso`: no lugar das armadilhas de `ssh` e `sshpass`, os falsos que respondem (para o cenário da biblioteca real)."""
    estado = tmp / nome
    estado.mkdir()
    for ferramenta in ("ssh", "sshpass", "scp", "rsync", "curl"):
        escrever(estado / "tripwire" / ferramenta, f"#!/bin/sh\necho {ferramenta} >> '{estado}/tripwire.log'\nexit 99\n")
    if ssh_falso:
        escrever(estado / "tripwire" / "ssh", SSH_FALSO)
        escrever(estado / "tripwire" / "sshpass", SSHPASS_FALSO)
    escrever(estado / "php", PHP_FALSO)
    servidor = estado / "servidor"
    for slug, versao in (("google-site-kit", "1.188.0"), ("kadence-blocks", "3.7.12")):
        escrever(servidor / "public_html" / "wp-content" / "plugins" / slug / "VERSION", versao + "\n", 0o644)
        escrever(servidor / "public_html" / "wp-content" / "plugins" / slug / "plugin.php", "<?php // " + slug + "\n", 0o644)
    (servidor / "conta").mkdir()
    for pasta in ("principal", "saidas", "ensaio"):
        (estado / pasta).mkdir()
    lock, sha12 = gravar_lock(estado / "ensaio")
    (estado / "ensaio" / "smoke-antes.json").write_text(json.dumps({
        "pagina /": {"ok": True}, "pagina /cotacao/": {"ok": True}, "pagina /servico/a/": {"ok": True}, "home ld+json": {"ok": True}}))
    (estado / "resposta-sonda").write_text(resposta_sonda())
    (estado / "resposta-janela").write_text("JANELA-ABERTA\n")
    (estado / "resposta-leitura").write_text(LEITURA)
    (estado / "resposta-estado").write_text(ESTADO_REMOTO)
    return types.SimpleNamespace(dir=estado, pasta=estado / "ensaio", lock=lock, sha12=sha12, servidor=servidor)


def ambiente(estado: types.SimpleNamespace, extra: dict | None = None) -> dict:
    """Sem nenhuma variável de produção do ambiente de quem roda, sem `.env` e com todo vigia preso a um caminho só deste teste."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAWEB_", "UONIX_", "RELATORIO_", "FALSO_", "HOSTGATOR_"))}
    env.update({
        "PATH": f"{estado.dir / 'tripwire'}:{os.environ['PATH']}",
        "PYTHONDONTWRITEBYTECODE": "1",
        "FALSO_DIR": str(estado.dir),
        "UONIX_CHECKOUT_PRINCIPAL": str(estado.dir / "principal"),  # sem .env
        "UONIX_PLUGINS_SAIDA_DIR": str(estado.dir / "saidas"),
        # O vigia do com_vigia faz `pkill -9 -f <este caminho>`: só pode casar com o que é deste teste.
        "UONIX_SSH_CONTROL_DIR": str(estado.dir / "sockets"),
        "UONIX_PLUGINS_LIMITE_SONDA": "30", "UONIX_PLUGINS_LIMITE_BACKUP": "30", "UONIX_PLUGINS_LIMITE_SSH": "30",
        "UONIX_PLUGINS_LIMITE_JOB": "120",
        "UONIX_RELATORIO_EMAIL": "0",
        "UONIX_SMOKE_CMD": "true",  # o job remoto confere o site por este comando, e não por curl
        "LOCAWEB_ACCOUNT_ROOT": str(estado.servidor / "conta"),
        "LOCAWEB_DOCUMENT_ROOT": str(estado.servidor / "public_html"),
        "LOCAWEB_PHP_BIN": str(estado.dir / "php"),
        "LOCAWEB_WP_BIN": "/falso/wp-cli.phar",
    })
    env.update(extra or {})
    return env


def rodar(argv: list[str], estado: types.SimpleNamespace, extra_env: dict | None = None, timeout: int = 240) -> subprocess.CompletedProcess:
    """Roda numa sessão própria: se estourar o tempo, o grupo inteiro morre (o job e o `tail -f` que ele deixou, inclusive),
    e só o que este teste iniciou. Nunca se mata por PID guardado em arquivo: o PID de um job que já acabou pode ser de outro."""
    proc = subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, stdin=subprocess.DEVNULL, text=True,
                            errors="replace", env=ambiente(estado, extra_env), start_new_session=True)
    try:
        saida, erro = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        saida, erro = proc.communicate()
        return subprocess.CompletedProcess(argv, -999, saida, f"estourou {timeout}s\n{erro}")
    return subprocess.CompletedProcess(argv, proc.returncode, saida, erro)


def marcos(estado: types.SimpleNamespace) -> tuple[list[str], list[str]]:
    """Os marcos do que o fluxo fez, na ordem (sonda, close_master, backup, job, smoke...), e as linhas cruas."""
    arq = estado.dir / "eventos"
    brutos = arq.read_text().splitlines() if arq.exists() else []
    saida = []
    for linha in brutos:
        partes = linha.split()
        if partes[0] == "build":
            continue
        saida.append(partes[1] if partes[0] == "ssh_once" else partes[0])
    return saida, brutos


def cargas(estado: types.SimpleNamespace) -> int:
    arq = estado.dir / "cargas"
    return len(arq.read_text().splitlines()) if arq.exists() else 0


TMP_RAIZ = ""  # a pasta temporária da execução; sai das mensagens para elas caberem numa linha


def curto(texto: str) -> str:
    return texto.replace(TMP_RAIZ, "<tmp>") if TMP_RAIZ else texto


def resumo(r: subprocess.CompletedProcess, estado: types.SimpleNamespace) -> str:
    return f"rc={r.returncode}; marcos={marcos(estado)[0]}; stderr(fim)={curto(r.stderr)[-700:]!r}"


ESPERA_ORFAO = 15.0  # segundos; só se paga quando o ambiente não recolhe órfãos


def init_recolhe_orfaos(espera: float = ESPERA_ORFAO) -> bool:
    """O job do "servidor" é órfão (`nohup` num subshell) e o comando remoto o espera com `kill -0`. Sem um PID 1 que recolha
    órfãos, o job acabado vira zumbi, o `kill -0` o enxerga vivo e o cenário só acaba no tempo limite do `rodar`.
    Mede isso com um órfão curto, antes de gastar esse tempo. Se não conseguir medir, não bloqueia (o cenário tem o próprio limite)."""
    proc = subprocess.run(["bash", "-c", "( sleep 0.2 >/dev/null 2>&1 </dev/null & echo $! )"], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=30)
    if proc.returncode != 0 or not proc.stdout.strip().isdigit():
        return True
    pid = int(proc.stdout.strip())
    limite = time.monotonic() + espera
    while time.monotonic() < limite:
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return True  # sumiu; ou o número já é de outro usuário (o órfão deste teste seria nosso): foi recolhido e o PID reaproveitado
        time.sleep(0.1)
    return False


ATUALIZAR_REL = "scripts/plugins/atualizar.sh"
SHA_JOB_REAL = hashlib.sha256((RAIZ / "scripts" / "plugins" / "remoto-aplicar.sh").read_bytes()).hexdigest()


def aplicar(arvore: pathlib.Path, estado: types.SimpleNamespace, precarregado: bool = False, confirmacao: str | None = None,
            extra_env: dict | None = None) -> subprocess.CompletedProcess:
    """`atualizar.sh aplicar-producao`. `precarregado`: o contorno do ciclo de 29/12, com a biblioteca de SSH carregada
    no shell pai antes de chamar a função. É o controle: prova que os falsos servem e que o defeito é só a ordem de carga."""
    atualizar = str(arvore / ATUALIZAR_REL)
    args = [f"--lock={estado.lock}", f"--confirmacao={confirmacao or 'ATUALIZAR PROD ' + estado.sha12}"]
    if precarregado:
        roteiro = ('UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; carregar_env; source "${ROOT_DIR}/scripts/lib/ssh-transport.sh"; '
                   'cmd_aplicar_producao "$@"')
        return rodar(["bash", "-c", roteiro, atualizar, *args], estado, extra_env)
    return rodar(["bash", atualizar, "aplicar-producao", *args], estado, extra_env)


def registro(estado: types.SimpleNamespace) -> dict:
    achados = sorted(estado.pasta.glob("aplicacao-plugins-*.json"))
    return json.loads(achados[-1].read_text()) if achados else {}


def checar_sem_rede(estado: types.SimpleNamespace, rotulo: str) -> None:
    tripwire = estado.dir / "tripwire.log"
    checar(not tripwire.exists(),
           f"[{rotulo}] alguém chamou ssh, sshpass, scp, rsync ou curl de verdade: {tripwire.read_text() if tripwire.exists() else ''}")


def so_prod(brutos: list[str], rotulo: str) -> None:
    ruins = [linha for linha in brutos if linha.split()[0] in ("build", "ssh_once", "close_master") and linha.split()[-1] != "prod"]
    checar(not ruins, f"[{rotulo}] toda conexão e todo fechamento são do ambiente prod: {ruins}")


# --------------------------------------------------------------------------- #
# Cenários
# --------------------------------------------------------------------------- #
controle_ssh = pathlib.Path(tempfile.mkdtemp(prefix="uxo-", dir="/tmp"))  # sockets do ssh: caminho curto (o transporte recusa mais de 100 bytes)
atexit.register(shutil.rmtree, controle_ssh, ignore_errors=True)
with tempfile.TemporaryDirectory() as t:
    tmp = pathlib.Path(t)
    TMP_RAIZ = str(tmp)
    arvore = montar_arvore(tmp / "arvore", TRANSPORTE_FALSO)
    arvore_sem_funcao = montar_arvore(tmp / "arvore-sem-ssh-once", TRANSPORTE_SEM_SSH_ONCE)
    arvore_sem_close = montar_arvore(tmp / "arvore-sem-close-master", TRANSPORTE_SEM_CLOSE_MASTER)
    arvore_sem_lib = montar_arvore(tmp / "arvore-sem-lib", None)
    arvore_real = montar_arvore(tmp / "arvore-real", None, biblioteca_real=True)
    arvore_sem_build = montar_arvore(tmp / "arvore-sem-build", TRANSPORTE_SEM_BUILD)
    arvore_carga_falha = montar_arvore(tmp / "arvore-carga-falha", TRANSPORTE_CARGA_FALHA)
    # A biblioteca REAL de um checkout incompleto: falta o environment-map.sh que o ssh-transport.sh carrega na linha 6 (#520).
    arvore_sem_mapa = montar_arvore(tmp / "arvore-sem-environment-map", None, biblioteca_real=True)
    (arvore_sem_mapa / "scripts" / "lib" / "environment-map.sh").unlink()
    atualizar = str(arvore / ATUALIZAR_REL)

    VERDE = ["sonda", "close_master", "backup", "job", "close_master", "smoke"]

    # 0. CONTROLE: a mesma aplicação, com a biblioteca carregada no shell pai antes (o contorno de 29/12). Passa com o código
    #    de antes e de depois da correção; se falhar, o defeito é dos falsos, e os cenários abaixo não provam nada.
    e = preparar_estado(tmp, "controle")
    (e.dir / "resposta-job").write_text(resposta_job("0"))
    r = aplicar(arvore, e, precarregado=True)
    checar(r.returncode == 0 and marcos(e)[0] == VERDE,
           f"[controle com a biblioteca pré-carregada] os falsos deveriam levar a aplicação até o fim: {resumo(r, e)}")
    checar_sem_rede(e, "controle")

    # 1. O CAMINHO REAL (o que o operador roda): o job tem de ser alcançado e receber remoto-aplicar.sh pelo stdin.
    e = preparar_estado(tmp, "verde")
    (e.dir / "resposta-job").write_text(resposta_job("0"))
    r = aplicar(arvore, e)
    mar, brutos = marcos(e)
    checar(r.returncode == 0 and "uonix_transport" not in r.stderr and "command not found" not in r.stderr,
           f"[verde] aplicar-producao deveria sair 0, sem 'command not found' (foi o #510, saída 127): {resumo(r, e)}")
    checar(mar == VERDE, f"[verde] a ordem do fluxo é sonda, fechar, backup, job, fechar, smoke: {mar}")
    checar(cargas(e) == 1, f"[verde] a biblioteca de SSH é carregada UMA vez no fluxo inteiro, no shell que depois a usa: {cargas(e)} cargas")
    so_prod(brutos, "verde")
    checar_sem_rede(e, "verde")
    stdin_job = e.dir / "stdin-job"
    checar(stdin_job.exists() and hashlib.sha256(stdin_job.read_bytes()).hexdigest() == SHA_JOB_REAL,
           "[verde] o job remoto deveria receber scripts/plugins/remoto-aplicar.sh inteiro pelo stdin")
    comando_job = (e.dir / "comando-job").read_text() if (e.dir / "comando-job").exists() else ""
    checar("cat >" in comando_job and "nohup bash" in comando_job and "google-site-kit" in comando_job and "kadence-blocks" in comando_job,
           f"[verde] o comando do job grava o stdin em <backup>/aplicar.sh, roda sob nohup e leva a lista do lock: {comando_job[:200]!r}")
    # O backup é chamado com o ambiente de produção e a pasta do backup é a do id (o job grava ali)
    argumentos = (e.dir / "backup-args").read_text().split() if (e.dir / "backup-args").exists() else []
    carimbo = next((a.split("=", 1)[1] for a in argumentos if a.startswith("--backup-id=")), "")
    checar(re.fullmatch(r"plugins-\d{8}-\d{6}", carimbo) is not None and "--environment=prod" in argumentos
           and f"--output-dir={e.servidor / 'conta' / '_uonix-deploy-backups' / carimbo}" in argumentos,
           f"[verde] o backup do banco deveria ir para <conta>/_uonix-deploy-backups/<id>, em prod: {argumentos}")
    # O log do job, o registro, o smoke e o relatório
    log = e.pasta / f"aplicar-{carimbo}.log"
    texto_log = log.read_text() if log.exists() else ""
    checar("@@STATUS=0" in texto_log and "@@VERSAO kadence-blocks 3.7.12.1" in texto_log,
           f"[verde] o log do job deveria ficar na pasta do lock, com o status e as versões finais: {carimbo}")
    reg = registro(e)
    checar(reg.get("status_job") == "0" and reg.get("smoke_producao") == "0" and reg.get("lock_sha12") == e.sha12 and reg.get("backup") == carimbo,
           f"[verde] o registro da aplicação deveria dizer job 0, smoke 0, o lock e o backup: {reg}")
    smoke_args = (e.dir / "smoke-args").read_text().split() if (e.dir / "smoke-args").exists() else []
    checar("--saida" in smoke_args and "--extra=/servico/a/" in smoke_args and not any(a.startswith("--extra=/cotacao") for a in smoke_args),
           f"[verde] o smoke deveria receber as páginas extras do smoke-antes.json (e só elas): {smoke_args}")
    checar((e.pasta / f"relatorio-{carimbo}.html").exists(), "[verde] o relatório deveria rodar depois do job (a prévia HTML fica ao lado do lock)")
    checar("== APLICADO" in r.stdout, f"[verde] a saída deveria dizer APLICADO: {r.stdout[-200:]!r}")

    # 2. Cada fim do job (e do smoke do Mac) tem a sua saída; o 30, o 40 e o 143 não rodam o smoke; o relatório roda em todas.
    for nome, status, rc_ssh, rc_smoke, esperado, roda_smoke in (
            ("parou e restaurou", "20", 0, 0, 20, True),
            ("intervenção", "50", 0, 0, 50, True),
            ("preflight recusou", "30", 0, 0, 30, False),
            ("conexão perdida", None, 255, 0, 40, False),
            ("job interrompido por sinal", "143", 0, 0, 40, False),
            ("job verde e smoke vermelho", "0", 0, 20, 50, True)):
        e = preparar_estado(tmp, "job-" + re.sub(r"\W+", "-", nome))
        (e.dir / "resposta-job").write_text(resposta_job(status))
        (e.dir / "rc-job").write_text(str(rc_ssh))
        (e.dir / "rc-smoke").write_text(str(rc_smoke))
        r = aplicar(arvore, e)
        mar, brutos = marcos(e)
        checar(r.returncode == esperado, f"[{nome}] deveria sair {esperado}: {resumo(r, e)}")
        checar(mar == VERDE[:5] + (["smoke"] if roda_smoke else []), f"[{nome}] marcos errados (smoke {'roda' if roda_smoke else 'não roda'}): {mar}")
        reg = registro(e)
        checar(reg.get("status_job") == (status if status is not None else "conexao-perdida")
               and reg.get("smoke_producao") == (str(rc_smoke) if roda_smoke else ""),
               f"[{nome}] o registro deveria guardar o status do job e o do smoke: {reg}")
        checar(list(e.pasta.glob("relatorio-plugins-*.html")), f"[{nome}] o relatório deveria rodar também nesta saída")
        so_prod(brutos, nome)
        checar_sem_rede(e, nome)

    # 2b. O que vem ANTES do job continua recusando com 30, sem job: janela fechada e backup do banco que falha.
    e = preparar_estado(tmp, "janela-fechada")
    (e.dir / "resposta-sonda").write_text("")
    (e.dir / "rc-sonda").write_text("255")
    r = aplicar(arvore, e)
    checar(r.returncode == 30 and marcos(e)[0] == ["sonda", "close_master"] and "janela SSH" in r.stderr and "Nada foi alterado" in r.stderr,
           f"[janela fechada] deveria sair 30 dizendo que é a janela, sem backup nem job: {resumo(r, e)}")
    checar_sem_rede(e, "janela fechada")
    e = preparar_estado(tmp, "backup-falhou")
    (e.dir / "rc-backup").write_text("1")
    r = aplicar(arvore, e)
    checar(r.returncode == 30 and marcos(e)[0] == ["sonda", "close_master", "backup"] and "backup do banco falhou" in r.stderr,
           f"[backup falhou] deveria sair 30 sem enviar o job: {resumo(r, e)}")
    checar_sem_rede(e, "backup falhou")

    # 3. Biblioteca de SSH sem a função, ou que nem carrega: recusa com 30 ANTES de qualquer conexão e do backup do banco
    #    (antes do #510 a falta só aparecia como 127, depois do dump gravado), dizendo o motivo, e não "janela fechada".
    #    O `motivo` de cada caso é o texto que o operador lê. Na biblioteca ausente ele é o que fixa a conferência `[ -r ]` antes do
    #    `source`: no bash 5 o `||` pega o erro de qualquer jeito (a saída é 30 com ou sem a conferência), e só a mensagem muda.
    for nome, a, nomeada, motivo in (
            ("biblioteca sem uonix_transport_ssh_once", arvore_sem_funcao, "uonix_transport_ssh_once", "não define"),
            ("biblioteca sem uonix_transport_close_master", arvore_sem_close, "uonix_transport_close_master", "não define"),
            ("biblioteca sem uonix_transport_build_ssh_command", arvore_sem_build, "uonix_transport_build_ssh_command", "não define"),
            ("biblioteca ausente", arvore_sem_lib, "scripts/lib/ssh-transport.sh", "não existe ou não é legível")):
        e = preparar_estado(tmp, "sem-" + re.sub(r"\W+", "-", nome))
        (e.dir / "resposta-job").write_text(resposta_job("0"))
        r = aplicar(a, e)
        mar, brutos = marcos(e)
        checar(r.returncode == 30, f"[{nome}] deveria sair 30: {resumo(r, e)}")
        checar(mar == [] and not (e.dir / "backup-args").exists(), f"[{nome}] nenhuma conexão, fechamento nem backup antes da recusa: {mar}")
        checar("biblioteca de SSH" in r.stderr and motivo in r.stderr and nomeada in r.stderr and "Nada foi alterado" in r.stderr
               and "janela SSH" not in r.stderr,
               f"[{nome}] a recusa deveria dizer que é a biblioteca, o motivo ({motivo}), o que falta ({nomeada}) e que nada foi alterado: "
               f"{curto(r.stderr)[-300:]!r}")
        checar_sem_rede(e, nome)

    # 3b. A biblioteca REAL de um checkout incompleto (sem o environment-map.sh que ela carrega por dentro): as duas funções que o
    #     atualizar.sh chama existem, e só a conferência de `uonix_env_canonical` acusa a falta. Antes do #520 o bash 5 seguia (o `source`
    #     aninhado que falha é ignorado dentro de `carregar_transporte || ...`), a sonda saía 127 e a recusa dizia "janela SSH fechada?",
    #     o motivo errado; e o bash 3.2 do Mac derrubava o shell na carga aninhada: saída 1, sem "Nada foi alterado". Nos dois: 30, a biblioteca.
    e = preparar_estado(tmp, "sem-environment-map")
    r = aplicar(arvore_sem_mapa, e)
    mar, brutos = marcos(e)
    checar(r.returncode == 30, f"[sem environment-map.sh] deveria sair 30, e não 1 (bash 3.2 derrubado na carga) nem outro código: {resumo(r, e)}")
    checar(mar == [] and not (e.dir / "backup-args").exists(), f"[sem environment-map.sh] nenhuma conexão, fechamento nem backup antes da recusa: {mar}")
    checar("biblioteca de SSH" in r.stderr and "não define" in r.stderr and "uonix_env_canonical" in r.stderr and "Nada foi alterado" in r.stderr
           and "janela SSH" not in r.stderr,
           f"[sem environment-map.sh] a recusa deveria dizer que é a biblioteca, que não define uonix_env_canonical e que nada foi alterado, e NÃO "
           f"mandar olhar a janela SSH: {curto(r.stderr)[-400:]!r}")
    checar_sem_rede(e, "sem environment-map.sh")

    # 4. As recusas anteriores à biblioteca continuam sem carregá-la: confirmação errada sai 30 e não toca no transporte. A mensagem
    #    é conferida porque outra recusa com 30 (lock vencido ou inválido) também sai sem carregar nada, e não é esta.
    e = preparar_estado(tmp, "confirmacao-errada")
    r = aplicar(arvore, e, confirmacao="ATUALIZAR PROD errado")
    checar(r.returncode == 30 and cargas(e) == 0 and marcos(e)[0] == [] and "confirmação ausente ou errada" in r.stderr,
           f"[confirmação errada] deveria sair 30, dizendo que a confirmação é a errada, sem carregar a biblioteca nem abrir conexão "
           f"(cargas={cargas(e)}): {resumo(r, e)}")

    # 5. A carga: idempotente, e a sonda não carrega nada dentro de $(...) (o source ficaria no subshell, que foi o defeito).
    #    Cada roteiro trata o status à mão: o atualizar.sh liga `set -e` no shell que o carrega.
    e = preparar_estado(tmp, "carga")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; carregar_transporte && carregar_transporte && carregar_transporte || rc=$?; '
               'echo "rc=$rc"; declare -F uonix_transport_ssh_once uonix_transport_close_master', atualizar], e)
    checar(r.returncode == 0 and "rc=0" in r.stdout and "uonix_transport_ssh_once" in r.stdout and "uonix_transport_close_master" in r.stdout,
           f"[carga] carregar_transporte deveria existir, sair 0 e deixar as duas funções no shell: rc={r.returncode} {r.stdout!r} {r.stderr[-200:]!r}")
    checar(cargas(e) == 1, f"[carga] três chamadas deveriam carregar a biblioteca UMA vez (idempotente): {cargas(e)}")

    e = preparar_estado(tmp, "carga-sem-funcao")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; carregar_transporte || rc=$?; echo "rc=$rc"',
               str(arvore_sem_funcao / ATUALIZAR_REL)], e)
    checar("rc=1" in r.stdout and "uonix_transport_ssh_once" in r.stderr and "uonix_transport_close_master" not in r.stderr,
           f"[carga] a biblioteca sem a função deveria falhar e nomear só a que falta: {r.stdout!r} {r.stderr[-300:]!r}")

    e = preparar_estado(tmp, "sonda-sem-carga")
    roteiro = ('UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; saida="$(sondar_janela_e_ler_codigo 2>&1)" || rc=$?; '
               'echo "rc=$rc"; printf "saida=%s\\n" "$saida"; '
               'declare -F uonix_transport_ssh_once >/dev/null && echo "pai=com-funcao" || echo "pai=sem-funcao"')
    r = rodar(["bash", "-c", roteiro, atualizar], e)
    checar(cargas(e) == 0 and "pai=sem-funcao" in r.stdout and "rc=0" not in r.stdout and "biblioteca de SSH" in r.stdout,
           f"[sonda] a sonda roda dentro de $(...) e não pode carregar a biblioteca (cargas={cargas(e)}): só recusa, dizendo que ela não está carregada: {r.stdout!r}")
    e = preparar_estado(tmp, "sonda-carregada")
    # Só a primeira linha da resposta da sonda: a que diz se a janela está aberta.
    roteiro = ('UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; carregar_transporte; rc=0; saida="$(sondar_janela_e_ler_codigo)" || rc=$?; '
               'echo "rc=$rc"; printf "primeira=%s\\n" "$(printf "%s\\n" "$saida" | sed -n 1p)"')
    r = rodar(["bash", "-c", roteiro, atualizar], e)
    checar("rc=0" in r.stdout and "primeira=JANELA-ABERTA" in r.stdout,
           f"[sonda] carregada no shell pai, a sonda dentro de $(...) deveria responder: {r.stdout!r} {r.stderr[-200:]!r}")

    e = preparar_estado(tmp, "sonda-simples")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; sondar_janela || rc=$?; echo "rc=$rc"; '
               'declare -F uonix_transport_ssh_once >/dev/null && echo "pai=com-funcao" || echo "pai=sem-funcao"', atualizar], e)
    checar("rc=0" in r.stdout and "pai=com-funcao" in r.stdout,
           f"[sondar_janela] chamada direto, carrega no shell em que roda e responde: {r.stdout!r} {r.stderr[-200:]!r}")

    # 5a. A carga direta (sem o `aplicar-producao` em volta) com a biblioteca real sem environment-map.sh: o shell tem de SOBREVIVER à carga
    #     (no bash 3.2 ele morria no `source` aninhado, e o `echo` abaixo nem rodava), devolver 1 e nomear o que falta. O errexit de quem
    #     chamou volta como estava: o teste fica ligado aqui porque o atualizar.sh o liga ao ser carregado.
    e = preparar_estado(tmp, "carga-sem-environment-map")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; carregar_transporte || rc=$?; echo "rc=$rc"; '
               'case $- in *e*) echo "errexit=ligado";; *) echo "errexit=desligado";; esac', str(arvore_sem_mapa / ATUALIZAR_REL)], e)
    checar("rc=1" in r.stdout and "uonix_env_canonical" in r.stderr and "não define" in r.stderr and "errexit=ligado" in r.stdout,
           f"[carga sem environment-map.sh] o shell deveria sobreviver à carga, devolver 1, nomear uonix_env_canonical e manter o errexit ligado: "
           f"rc={r.returncode} {r.stdout!r} {curto(r.stderr)[-300:]!r}")

    # Chamada NUA, sem `||` nem `if`: o errexit está efetivo, e é o caso em que o bash 5 também derrubaria o shell dentro do `source`
    # aninhado, antes da mensagem. A recusa tem de ser a mesma de quem chama com `||`: a mensagem sai, o shell termina com 1 (o `return 1`
    # sob `set -e`) e o que vem depois da chamada não roda.
    e = preparar_estado(tmp, "carga-sem-environment-map-nua")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; carregar_transporte; echo "SEGUIU-DEPOIS-DA-RECUSA"',
               str(arvore_sem_mapa / ATUALIZAR_REL)], e)
    checar(r.returncode == 1 and "não define uonix_env_canonical" in r.stderr and "SEGUIU-DEPOIS-DA-RECUSA" not in r.stdout,
           f"[carga nua sem environment-map.sh] sem `||`, a recusa deveria sair com a mensagem, terminar o shell com 1 e não seguir: "
           f"rc={r.returncode} {r.stdout!r} {curto(r.stderr)[-300:]!r}")

    e = preparar_estado(tmp, "carga-que-falha")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; carregar_transporte || rc=$?; echo "rc=$rc"',
               str(arvore_carga_falha / ATUALIZAR_REL)], e)
    checar("rc=1" in r.stdout and "não consegui carregar a biblioteca de SSH" in r.stderr and "não define" not in r.stderr,
           f"[carga que falha] uma biblioteca que define tudo mas termina com status 1 deveria ser recusada como falha de carga, e não como falta de função: "
           f"{r.stdout!r} {curto(r.stderr)[-300:]!r}")

    # A carga não mexe no errexit de quem a chama: ligado continua ligado, desligado continua desligado (ela o desliga só durante o `source`).
    #     A leitura é feita aqui, no corpo do roteiro: dentro de `$(...)` o -e vem sempre limpo e a leitura mentiria.
    for antes, esperado in (("set -e", "ligado"), ("set +e", "desligado")):
        e = preparar_estado(tmp, f"errexit-{esperado}")
        r = rodar(["bash", "-c", f'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; {antes}; carregar_transporte; rc=$?; echo "rc=$rc"; '
                   'case $- in *e*) echo "errexit=ligado";; *) echo "errexit=desligado";; esac', str(arvore_real / ATUALIZAR_REL)], e)
        checar("rc=0" in r.stdout and f"errexit={esperado}" in r.stdout,
               f"[errexit] a carga deveria deixar o errexit {esperado} (como estava antes dela): {r.stdout!r} {curto(r.stderr)[-200:]!r}")
        # E ele continua EFETIVO (e não só aparente): um comando que falha depois derruba o shell antes do `echo`.
        if esperado == "ligado":
            r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; carregar_transporte; false; echo "SEGUIU-COM-ERREXIT-PERDIDO"',
                       str(arvore_real / ATUALIZAR_REL)], e)
            checar(r.returncode == 1 and "SEGUIU-COM-ERREXIT-PERDIDO" not in r.stdout,
                   f"[errexit] com o errexit ligado antes, um `false` depois da carga deveria derrubar o shell (rc=1): rc={r.returncode} {r.stdout!r}")

    # 5b. A biblioteca REAL tem o que o atualizar.sh chama (os falsos acima só valem se imitam o que existe de verdade), e o
    #     carregamento dela, sem credencial nem `.env`, só define funções: não abre conexão.
    #     Carregada de dentro de uma função, a biblioteca também tem de deixar as VARIÁVEIS dela no shell pai (um `declare` no topo dela viraria
    #     local da função e sumiria ao retornar): o `ssh_retry` do backup e o limite de tentativas dependem delas.
    e = preparar_estado(tmp, "biblioteca-real")
    r = rodar(["bash", "-c", 'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; rc=0; carregar_transporte || rc=$?; echo "rc=$rc"; '
               'echo "tentativas=${UONIX_TRANSPORT_MAX_ATTEMPTS:-AUSENTE} espera=${UONIX_TRANSPORT_RETRY_DELAY:-AUSENTE} conteiner=${UONIX_LOCAL_APP_CONTAINER:-AUSENTE}"; '
               'declare -p UONIX_TRANSPORT_SSH >/dev/null 2>&1 && echo "vetor-ssh=presente" || echo "vetor-ssh=AUSENTE"; '
               'declare -F uonix_transport_ssh_once uonix_transport_close_master uonix_transport_build_ssh_command uonix_env_canonical',
               str(arvore_real / ATUALIZAR_REL)], e)
    checar("rc=0" in r.stdout and all(n in r.stdout for n in ("uonix_transport_ssh_once", "uonix_transport_close_master", "uonix_transport_build_ssh_command",
                                                              "uonix_env_canonical")),
           f"[biblioteca real] scripts/lib/ssh-transport.sh deveria carregar e definir as funções que o atualizar.sh chama: {r.stdout!r} {r.stderr[-300:]!r}")
    checar("tentativas=5 espera=10 conteiner=uonix-local-app" in r.stdout and "vetor-ssh=presente" in r.stdout,
           f"[biblioteca real] as variáveis da biblioteca deveriam sobreviver à carga feita dentro de uma função: {r.stdout!r}")
    checar_sem_rede(e, "biblioteca real")

    # 5c. A APLICAÇÃO INTEIRA com a biblioteca REAL de transporte: só `ssh` e `sshpass` são falsos, no PATH. Os falsos dos cenários acima só
    #     valem se imitam a biblioteca de verdade; aqui o `atualizar.sh` chama `uonix_transport_ssh_once` e `uonix_transport_close_master` reais,
    #     que montam a linha de comando do ssh, passam o stdin adiante e fecham o master com `ssh -O exit`.
    e = preparar_estado(tmp, "biblioteca-real-aplicar", ssh_falso=True)
    senha, hosts = e.dir / "senha", e.dir / "known-hosts"
    senha.write_text("senha-de-teste\n")
    hosts.write_text("host-de-teste ssh-ed25519 AAAA\n")
    senha.chmod(0o600)
    hosts.chmod(0o600)
    (e.dir / "resposta-job").write_text(resposta_job("0"))
    r = aplicar(arvore_real, e, extra_env={
        "LOCAWEB_SSH_HOST": "host-de-teste", "LOCAWEB_SSH_PORT": "22", "LOCAWEB_SSH_USER": "usuario",
        "LOCAWEB_SSH_PASSWORD_FILE": str(senha), "LOCAWEB_SSH_KNOWN_HOSTS_FILE": str(hosts), "UONIX_SSH_CONTROL_DIR": str(controle_ssh),
        "UONIX_TRANSPORT_RETRY_DELAY": "0"})
    mar, brutos = marcos(e)
    checar(r.returncode == 0 and mar == VERDE and "command not found" not in r.stderr,
           f"[biblioteca real] a aplicação com o transporte de verdade (ssh falso) deveria sair 0 e fazer sonda, backup, job e smoke: {resumo(r, e)}")
    stdin_job = e.dir / "stdin-job"
    checar(stdin_job.exists() and hashlib.sha256(stdin_job.read_bytes()).hexdigest() == SHA_JOB_REAL,
           "[biblioteca real] o job remoto deveria receber scripts/plugins/remoto-aplicar.sh inteiro pelo stdin, passando pela biblioteca de verdade")
    args_job = (e.dir / "ssh-args-job").read_bytes().split(b"\0")[:-1] if (e.dir / "ssh-args-job").exists() else []
    checar(b"usuario@host-de-teste" in args_job and b"PreferredAuthentications=password" in args_job and any(a.startswith(b"ControlPath=") for a in args_job),
           f"[biblioteca real] a conexão do job deveria ser a de produção, com senha e ControlPath: {[a[:50] for a in args_job]}")
    checar_sem_rede(e, "biblioteca real (aplicar)")

    # 6. Os outros comandos que usam o transporte também carregam no shell em que o usam (antes do #510, só o aplicar quebrava;
    #    o estado-producao e a leitura do inventário não tinham nenhum teste que passasse pelo transporte).
    e = preparar_estado(tmp, "estado")
    r = rodar(["bash", atualizar, "estado-producao", "--backup=plugins-20261230-120000"], e)
    mar, brutos = marcos(e)
    checar(r.returncode == 0 and "status: 0" in r.stdout and mar == ["estado", "close_master"],
           f"[estado-producao] deveria ler o estado e fechar o master: {resumo(r, e)} stdout={r.stdout[-200:]!r}")
    so_prod(brutos, "estado-producao")
    checar_sem_rede(e, "estado-producao")

    e = preparar_estado(tmp, "inventario")
    r = rodar(["bash", atualizar, "inventario"], e)
    mar, brutos = marcos(e)
    gravados = list((e.dir / "saidas").glob("inventario-prod-*.json"))
    checar(r.returncode in (0, 10) and mar == ["leitura", "close_master"] and len(gravados) == 1,
           f"[inventario] sem --entrada, deveria ler produção, fechar o master e salvar o inventário: {resumo(r, e)} saidas={gravados}")
    so_prod(brutos, "inventario")
    checar_sem_rede(e, "inventario")
    e = preparar_estado(tmp, "inventario-entrada")
    r = rodar(["bash", atualizar, "inventario", f"--entrada={gravados[0]}" if gravados else "--entrada=/nao/existe"], e)
    checar(r.returncode in (0, 10) and cargas(e) == 0 and marcos(e)[0] == [],
           f"[inventario --entrada] o modo offline não pode nem carregar a biblioteca de SSH (cargas={cargas(e)}): {resumo(r, e)}")

    # 6b. Com a biblioteca incompleta, a leitura de produção e o estado recusam (saída 1) dizendo que é a biblioteca: nada de 127 nem de
    #     "leitura falhou (exit 127)", e nenhum fechamento de master (que só existe depois de uma conexão que não houve).
    for comando in ("estado-producao", "inventario"):
        e = preparar_estado(tmp, f"{comando}-sem-funcao")
        r = rodar(["bash", str(arvore_sem_funcao / ATUALIZAR_REL), comando], e)
        checar(r.returncode == 1 and "biblioteca de SSH" in r.stderr and "uonix_transport_ssh_once" in r.stderr
               and "leitura de produção falhou" not in r.stderr and "command not found" not in r.stderr and marcos(e)[0] == [],
               f"[{comando}, biblioteca sem a função] deveria recusar com 1, dizendo que é a biblioteca, sem conexão nem fechamento: {resumo(r, e)}")
        checar_sem_rede(e, f"{comando}, biblioteca sem a função")
        # E com a biblioteca REAL sem o environment-map.sh (#520): a mesma recusa, nomeando o que falta.
        e = preparar_estado(tmp, f"{comando}-sem-environment-map")
        r = rodar(["bash", str(arvore_sem_mapa / ATUALIZAR_REL), comando], e)
        checar(r.returncode == 1 and "biblioteca de SSH" in r.stderr and "uonix_env_canonical" in r.stderr
               and "leitura de produção falhou" not in r.stderr and "command not found" not in r.stderr and marcos(e)[0] == [],
               f"[{comando}, sem environment-map.sh] deveria recusar com 1, dizendo que é a biblioteca e que falta uonix_env_canonical, sem conexão: "
               f"{resumo(r, e)}")
        checar_sem_rede(e, f"{comando}, sem environment-map.sh")

    # 7. O servidor é uma pasta local e o job REAL roda por ela: o comando remoto que o Mac monta, o remoto-aplicar.sh que
    #    ele grava a partir do stdin, o log, o status e as versões. É o que nenhum teste executava fora de produção.
    #    O comando remoto espera o job com `kill -0`, e o job é órfão (nohup num subshell): o cenário só termina se o sistema
    #    recolhe o órfão. Medido: o Mac e o runner do CI recolhem; um contêiner cujo PID 1 não recolhe (o PID 1 era o próprio
    #    python), não. Nele o job acabado vira zumbi, o `kill -0` o enxerga vivo e o cenário estouraria o tempo do `rodar`: por
    #    isso o ambiente é medido antes (`init_recolhe_orfaos`), e sem recolhimento o teste falha na hora, dizendo o motivo.
    if not init_recolhe_orfaos():
        checar(False, f"[servidor local] este ambiente não recolhe processos órfãos: um órfão de 0,2 s ainda existia (zumbi) {ESPERA_ORFAO:g} s depois, "
                      "e o job acabado ficaria igual, com o `kill -0` do comando remoto esperando para sempre. O cenário não foi executado.")
    else:
        e = preparar_estado(tmp, "servidor-local")
        r = aplicar(arvore, e, extra_env={"FALSO_JOB": "executar"})
        mar, brutos = marcos(e)
        checar(r.returncode == 0 and mar == VERDE, f"[servidor local] o job real deveria aplicar o lock e sair 0: {resumo(r, e)} stdout={r.stdout[-300:]!r}")
        reg = registro(e)
        carimbo = reg.get("backup", "sem-backup")
        bk = e.servidor / "conta" / "_uonix-deploy-backups" / carimbo
        checar((bk / "aplicar.sh").exists() and hashlib.sha256((bk / "aplicar.sh").read_bytes()).hexdigest() == SHA_JOB_REAL,
               "[servidor local] o comando remoto deveria gravar o remoto-aplicar.sh recebido pelo stdin em <backup>/aplicar.sh")
        checar((bk / "aplicar.status").exists() and (bk / "aplicar.status").read_text().strip() == "0",
               f"[servidor local] o job deveria gravar o status 0: {sorted(p.name for p in bk.glob('*'))}")
        plugins = e.servidor / "public_html" / "wp-content" / "plugins"
        checar((plugins / "google-site-kit" / "VERSION").read_text().strip() == "1.189.0"
               and (plugins / "kadence-blocks" / "VERSION").read_text().strip() == "3.7.12.1",
               "[servidor local] as versões do lock deveriam estar instaladas no servidor")
        checar((bk / "plugin-google-site-kit.tar.gz").exists() and (bk / "plugin-kadence-blocks.tar.gz").exists(),
               "[servidor local] o job deveria guardar a pasta de cada plugin antes de mudá-lo")
        log_servidor = (bk / "aplicar.log").read_text() if (bk / "aplicar.log").exists() else ""
        checar("@@VERSAO google-site-kit 1.189.0" in log_servidor and "@@VERSAO kadence-blocks 3.7.12.1" in log_servidor and "CONCLUÍDO" in log_servidor,
               f"[servidor local] o log do job no servidor deveria trazer as versões finais e CONCLUÍDO: {log_servidor[-300:]!r}")
        # O que o Mac guarda vem da conexão, e o `tail -f` do comando remoto não garante as últimas linhas (depende do tail): só o que é certo.
        texto_log = (e.pasta / f"aplicar-{carimbo}.log").read_text() if (e.pasta / f"aplicar-{carimbo}.log").exists() else ""
        checar("== job remoto pid=" in texto_log and "@@STATUS=0" in texto_log,
               f"[servidor local] o log que o Mac guarda deveria trazer o pid do job e o status que o comando remoto lê do servidor: {texto_log[-200:]!r}")
        checar(not (e.servidor / "public_html" / ".maintenance").exists(), "[servidor local] o site não pode ficar em manutenção")
        checar_sem_rede(e, "servidor local")

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: aplicar-producao de ponta a ponta com o transporte falso (carga da biblioteca, job pelo stdin, saídas 0/20/30/40/50)")
