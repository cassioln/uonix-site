#!/usr/bin/env python3
"""O vigia do `com_vigia` (scripts/plugins/atualizar.sh) exercitado de verdade, sem SSH (#521).

`com_vigia` é o limite de tempo real das conexões SSH da esteira: numa janela fechada da Locaweb o `ssh` pendura em silêncio, e
o que destrava o `aplicar-producao`, o inventário, a sonda e o `estado-producao` é um `pkill -9 -f` sobre o diretório de
sockets do transporte, disparado depois do limite. Nenhum teste fazia um comando pendurar: o de fidelidade troca o `com_vigia`
por uma função que só roda o comando, e o de ponta a ponta usa um `ssh` que responde na hora.

Aqui o `com_vigia` real roda num bash de verdade, com processos que imitam o `ssh`: um `python3` com
`-o ControlPath=<sockets>/uonix-%C` na linha de comando, que ignora TERM, HUP e INT e não termina sozinho. Confere:

  1. o comando pendurado morre perto do limite (nem antes, nem sem fim) e o status devolvido é 137;
  2. só morre o que tem o diretório de sockets na linha de comando: um processo sem o caminho e um de um diretório IRMÃO cujo
     nome começa igual (`<sockets>-irmao/...`) continuam vivos, e o diretório vale com ou sem barra final (o transporte monta
     o ControlPath com `${diretorio%/}/uonix-%C`);
  3. o vigia cancelado não dispara depois: um processo com o caminho, vivo quando o comando já acabou, passa do limite vivo;
  4. o status do comando é devolvido, e dentro de `$(...)` (como `ler_producao` e a sonda chamam) o vigia não segura a saída;
  5. depois que o comando acaba, o `sleep <limite>` do vigia não fica órfão, nem dentro de `$(...)`, e o job em segundo plano de
     quem chamou não é tocado.

Não cobre o `ssh` de verdade (nem o título `ssh: <ControlPath> [mux]` do master), metacaracteres de regex no diretório de sockets
(`pkill -f` compara por expressão regular) e o vigia que sobrevive ao pai quando o pai morre por sinal.

Sem rede, sem SSH e sem mexer em nada fora de uma pasta temporária. O `pkill -9 -f` do vigia olha a tabela de processos INTEIRA da
máquina, e um padrão amplo demais (uma regressão, ou um mutante) mataria processos de quem roda o teste: foi medido ao mutar este
vigia com um padrão que casava todo `python3`. Por isso o `pkill` que o vigia encontra no PATH é uma GUARDA: ela pergunta ao
`pgrep` o que o padrão alcançaria e só repassa ao `pkill` de verdade se TODOS os alcançados forem da pasta deste teste; senão não
mata nada, registra a recusa, e o teste reprova por ela. A guarda se confere sozinha (casos "guarda", com um alvo de dentro e um
de fora da pasta), e o teste só mata processos que ele mesmo iniciou (sessões próprias).
"""
from __future__ import annotations

import os
import pathlib
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

RAIZ = pathlib.Path(__file__).resolve().parents[2]
ATUALIZAR = RAIZ / "scripts" / "plugins" / "atualizar.sh"

falhas: list[str] = []
iniciados: list[subprocess.Popen] = []
marcas: list[str] = []

# Um processo que não termina sozinho e ignora os sinais que não são KILL: o `ssh` pendurado numa janela fechada.
CODIGO_PENDURADO = ("import signal, time; "
                    "[signal.signal(s, signal.SIG_IGN) for s in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT)]; "
                    "time.sleep(3600)")

# A guarda do `pkill` (ver o docstring). Escrita para o bash 3.2 do macOS: sem array vazio com `set -u`.
GUARDA_PKILL = r'''#!/usr/bin/env bash
set -u
dir="${VIGIA_PASTA:?}"; real="${VIGIA_PKILL_REAL:?}"; log="$dir/pkill.log"
pattern=""; depois=0
for a in "$@"; do
  if [ "$depois" = 1 ]; then
    [ -z "$pattern" ] || { echo "RECUSADO mais de um padrao: $*" >> "$log"; exit 3; }
    pattern="$a"; continue
  fi
  case "$a" in
    --) depois=1 ;;
    -f|-[0-9]*|-KILL|-TERM|-HUP|-INT) ;;
    *) echo "RECUSADO argumento desconhecido: $*" >> "$log"; exit 3 ;;
  esac
done
[ -n "$pattern" ] || { echo "RECUSADO sem padrao: $*" >> "$log"; exit 3; }
for pid in $(pgrep -f -- "$pattern" 2>/dev/null); do
  args="$(ps -o args= -p "$pid" 2>/dev/null)" || continue
  case "$args" in
    *"$0"*) continue ;;   # a própria guarda e o subshell dela: a linha de comando deles traz o padrão
    *"$dir"*) ;;
    *) echo "RECUSADO pid=$pid fora da pasta do teste: ${args:0:90} (padrao: $pattern)" >> "$log"; exit 3 ;;
  esac
done
echo "OK padrao=$pattern" >> "$log"
exec "$real" "$@"
'''


def checar(cond: bool, msg: str) -> None:
    if not cond:
        falhas.append(msg)


def nova_marca() -> str:
    """Um tempo de `sleep` que só este teste usa (até ~66 min: se algo sobrar, some sozinho) e que o `ps` mostra por inteiro."""
    marca = f"{random.randint(3000, 3999)}.{random.randint(1000, 9999)}"
    marcas.append(marca)
    return marca


def listar() -> list[tuple[int, str]]:
    """(pid, linha de comando) de tudo o que roda, pelo `ps` (a mesma sintaxe no macOS e no Linux)."""
    saida = subprocess.run(["ps", "-axo", "pid=,args="], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                           errors="replace").stdout
    pares = []
    for linha in saida.splitlines():
        pid, _, args = linha.strip().partition(" ")
        if pid.isdigit():
            pares.append((int(pid), args.strip()))
    return pares


def sleeps_com(marca: str) -> list[int]:
    """Os `sleep <marca>` vivos: a comparação é pela linha de comando inteira, e a marca é só deste teste."""
    return [pid for pid, args in listar() if args.split() == ["sleep", marca]]


def esperar_sumir(marca: str, ate: float = 3.0) -> list[int]:
    """Espera até `ate` segundos os `sleep <marca>` sumirem; devolve os que sobraram (nenhum: sumiram)."""
    fim = time.monotonic() + ate
    sobrou = sleeps_com(marca)
    while sobrou and time.monotonic() < fim:
        time.sleep(0.1)
        sobrou = sleeps_com(marca)
    return sobrou


def processo(*argv_extra: str) -> subprocess.Popen:
    """Um processo pendurado, numa sessão só dele: nenhum sinal do teste nem do código sob teste o alcança, só o `pkill`."""
    p = subprocess.Popen([sys.executable, "-c", CODIGO_PENDURADO, *argv_extra], start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    iniciados.append(p)
    return p


def vivo(p: subprocess.Popen) -> bool:
    return p.poll() is None


def escrever(caminho: pathlib.Path, texto: str, modo: int = 0o755) -> None:
    caminho.parent.mkdir(parents=True, exist_ok=True)
    caminho.write_text(texto)
    caminho.chmod(modo)


def rodar_bash(roteiro: str, extra_env: dict | None = None, timeout: int = 40) -> tuple[int, str, str, float]:
    """Roda o roteiro num bash de verdade, numa sessão própria: se estourar o tempo, o grupo inteiro morre (o comando pendurado
    inclusive). Devolve (saída, stdout, stderr, segundos); saída -999 quer dizer que estourou o tempo."""
    env = dict(ENV)
    env.update(extra_env or {})
    t0 = time.monotonic()
    proc = subprocess.Popen(["bash", "-c", CARGA + roteiro, str(ATUALIZAR)], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            stdin=subprocess.DEVNULL, text=True, errors="replace", env=env, start_new_session=True)
    try:
        saida, erro = proc.communicate(timeout=timeout)
        return proc.returncode, saida, erro, time.monotonic() - t0
    except subprocess.TimeoutExpired:
        os.killpg(proc.pid, signal.SIGKILL)
        saida, erro = proc.communicate()
        return -999, saida, f"estourou {timeout}s\n{erro}", time.monotonic() - t0


def linhas_do_log(log: pathlib.Path) -> list[str]:
    return log.read_text().splitlines() if log.exists() else []


def confere_guarda() -> bool:
    """A guarda do pkill precisa funcionar ANTES de qualquer caso que dispare o vigia: sem ela, um padrão amplo mataria processos
    alheios. Alvo FORA da pasta: recusa (saída 3), não mata e registra. Alvo DENTRO: repassa ao pkill de verdade e ele morre."""
    pasta = W / "guarda-teste"
    pasta.mkdir()
    log = pasta / "pkill.log"
    env = dict(os.environ)
    env.update({"VIGIA_PASTA": str(pasta), "VIGIA_PKILL_REAL": PKILL_REAL})
    guarda = str(W / "guarda" / "pkill")

    marca_fora = f"vigia-fora-da-pasta-{random.randint(10**8, 10**9)}"
    fora = processo(marca_fora)
    dentro = processo("-o", f"ControlPath={pasta}/alvo-dentro")
    time.sleep(0.5)
    r = subprocess.run([guarda, "-9", "-f", "--", marca_fora], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    checar(r.returncode == 3 and vivo(fora) and any(l.startswith(f"RECUSADO pid={fora.pid} ") for l in linhas_do_log(log)),
           f"[guarda] um alvo FORA da pasta do teste deveria ser recusado (saída 3), ficar vivo e a recusa citar o pid dele ({fora.pid}): "
           f"rc={r.returncode} vivo={vivo(fora)} log={linhas_do_log(log)} err={r.stderr[-200:]!r}")
    r = subprocess.run([guarda, "-9", "-f", "--", f"{pasta}/alvo-dentro"], env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    time.sleep(0.5)
    checar(r.returncode == 0 and not vivo(dentro),
           f"[guarda] um alvo DENTRO da pasta do teste deveria ser repassado ao pkill de verdade e morrer: rc={r.returncode} "
           f"vivo={vivo(dentro)} log={linhas_do_log(log)} err={r.stderr[-200:]!r}")
    return not falhas


def casos() -> None:
    # --- 5. o `sleep` do vigia não fica órfão depois que o comando acaba (direto e dentro de $(...)) -------------------------
    marca = nova_marca()
    rc, out, err, _ = rodar_bash(f'rc=0; com_vigia {marca} sleep 0.3 || rc=$?; echo "rc=$rc"')
    sobrou = esperar_sumir(marca)
    checar(rc == 0 and "rc=0" in out, f"[órfão] com_vigia deveria devolver 0 (o comando terminou): rc={rc} out={out!r} err={err[-200:]!r}")
    checar(not sobrou, f"[órfão] depois que o comando acabou, o `sleep {marca}` do vigia ainda está vivo (pid {sobrou}): ficaria até o limite inteiro")

    marca = nova_marca()
    rc, out, err, _ = rodar_bash(f'x="$(com_vigia {marca} sleep 0.3)"; echo "rc=$? x=[$x]"')
    sobrou = esperar_sumir(marca)
    checar(rc == 0 and "rc=0" in out, f"[órfão em $(...)] com_vigia dentro de uma substituição deveria devolver 0: rc={rc} out={out!r} err={err[-200:]!r}")
    checar(not sobrou, f"[órfão em $(...)] o `sleep {marca}` do vigia sobrou depois de `$(com_vigia ...)` (pid {sobrou}): é assim que a sonda e a leitura o chamam")

    # --- o job em segundo plano de quem chamou não é tocado (o vigia cancelado mexe só nos jobs dele) -------------------------
    dele, limite = nova_marca(), nova_marca()
    rc, out, err, _ = rodar_bash(f'sleep {dele} & bg=$!; for _ in $(seq 1 30); do com_vigia {limite} true; done; '
                                 'if kill -0 "$bg" 2>/dev/null; then echo bg-vivo; else echo bg-morto; fi; kill "$bg" 2>/dev/null; true')
    checar("bg-vivo" in out, f"[job do chamador] com_vigia cancelado não pode matar o job em segundo plano de quem o chamou: rc={rc} out={out!r} err={err[-200:]!r}")

    # --- 1 e 2. o pendurado morre perto do limite; o que não tem o caminho (nem o de um diretório irmão) continua vivo -------
    sem_caminho = processo("sem-caminho-nenhum")
    irmao = processo("-o", f"ControlPath={IRMAO}/uonix-%C", "diretorio-irmao")
    time.sleep(0.4)
    rc, out, err, seg = rodar_bash('rc=0; com_vigia 2 "$PENDURADO" || rc=$?; echo "rc=$rc"', timeout=15)
    checar(rc == 0 and "rc=137" in out, f"[pendurado] o comando pendurado deveria morrer por KILL (status 137): rc={rc} out={out!r} err={err[-300:]!r}")
    checar(1.5 <= seg <= 14, f"[pendurado] deveria morrer perto do limite de 2 s (nem antes, nem sem fim): levou {seg:.1f}s")
    time.sleep(0.3)
    checar(vivo(sem_caminho), "[sem o caminho] um processo SEM o caminho dos sockets na linha de comando morreu junto")
    checar(vivo(irmao),
           f"[diretório irmão] um processo de {IRMAO.name}/ (o nome começa igual ao dos sockets) morreu junto: o padrão do pkill "
           "compara por substring e precisa terminar em barra")

    # --- 2. o diretório com barra final vale igual (o transporte monta `${diretorio%/}/uonix-%C`) --------------------------
    rc, out, err, seg = rodar_bash('rc=0; com_vigia 2 "$PENDURADO" || rc=$?; echo "rc=$rc"', extra_env={"UONIX_SSH_CONTROL_DIR": f"{SOCK}/"}, timeout=15)
    checar(rc == 0 and "rc=137" in out,
           f"[barra final] com UONIX_SSH_CONTROL_DIR terminado em barra, o comando pendurado também deveria morrer: rc={rc} out={out!r} err={err[-300:]!r}")

    # --- 3 e 4. o vigia cancelado não dispara depois; o status do comando volta ---------------------------------------------
    com_caminho = processo("-o", f"ControlPath={SOCK}/uonix-%C", "vivo-no-inicio")
    time.sleep(0.4)
    rc, out, err, _ = rodar_bash('rc=0; com_vigia 2 sh -c "exit 7" || rc=$?; echo "rc=$rc"')
    checar("rc=7" in out, f"[status] com_vigia deveria devolver o status do comando (7): rc={rc} out={out!r} err={err[-200:]!r}")
    rc, out, err, _ = rodar_bash('rc=0; com_vigia 2 sleep 0.2 || rc=$?; echo "rc=$rc"')
    checar("rc=0" in out, f"[cancelado] com_vigia deveria devolver 0: rc={rc} out={out!r} err={err[-200:]!r}")
    time.sleep(4.0)                                # o limite de 2 s já passou: se o vigia não foi cancelado, ele disparou
    checar(vivo(com_caminho),
           "[cancelado] o vigia deveria ter sido cancelado quando o comando acabou: um processo com o caminho dos sockets, vivo "
           "antes, morreu DEPOIS do limite (o vigia disparou tarde e mataria o ssh de outra execução)")

    # --- 4. dentro de $(...) o vigia não segura a saída (o motivo do `>/dev/null 2>&1` no subshell dele) ----------------------
    rc, out, err, seg = rodar_bash('x="$(com_vigia 8 echo oi)"; echo "x=$x"')
    checar(rc == 0 and "x=oi" in out and seg < 4,
           f"[substituição] `$(com_vigia 8 echo oi)` deveria voltar na hora com a saída do comando: rc={rc} out={out!r} {seg:.1f}s err={err[-200:]!r}")

    # --- a guarda do pkill: nenhuma recusa, e ela foi realmente usada (senão o vigia a contornou e nada protege a máquina) -----
    log = linhas_do_log(W / "pkill.log")
    recusas = [l for l in log if l.startswith("RECUSADO")]
    checar(not recusas,
           "[guarda] o vigia tentou matar processos FORA da pasta do teste (o padrão do pkill ficou amplo demais); a guarda "
           f"recusou e nada foi morto: {recusas[:3]}")
    checar(bool(log),
           "[guarda] o `pkill` do vigia nunca passou pela guarda do PATH (nenhuma linha em pkill.log): o vigia deixou de usar o `pkill` do "
           "PATH, por exemplo chamando-o por caminho absoluto, e o teste deixou de proteger a máquina")


W = pathlib.Path(tempfile.mkdtemp(prefix="vigia-", dir="/tmp"))   # /tmp: caminho curto e sem metacaracteres de regex (o pkill compara por regex)
SOCK = W / "sockets"            # o diretório de sockets do transporte, deste teste
IRMAO = W / "sockets-irmao"     # o nome começa igual ao de SOCK: um padrão por prefixo o alcançaria
SOCK.mkdir()
IRMAO.mkdir()

PKILL_REAL = shutil.which("pkill") or ""
FERRAMENTAS = {n: shutil.which(n) for n in ("pkill", "pgrep", "ps", "bash")}
if not all(FERRAMENTAS.values()):
    print(f"FAIL: faltam ferramentas no PATH (procps/bash): {FERRAMENTAS}")
    shutil.rmtree(W, ignore_errors=True)
    sys.exit(1)

escrever(W / "guarda" / "pkill", GUARDA_PKILL)
# O `ssh` pendurado, como um arquivo: o bash que roda o `com_vigia` NÃO pode ter o caminho dos sockets na própria linha de comando
# (nem o subshell do vigia, que herda essa linha): o `pkill -f` o mataria junto, e o teste passaria pelo motivo errado.
escrever(W / "bin" / "ssh-pendurado",
         f'#!/bin/sh\nexec "{sys.executable}" -c "{CODIGO_PENDURADO}" -o "ControlPath={SOCK}/uonix-%C" prod\n')

ENV = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAWEB_", "UONIX_", "RUNNER_", "VIGIA_"))}
ENV.update({
    "PATH": f"{W / 'guarda'}{os.pathsep}{os.environ.get('PATH', '')}",   # o pkill do vigia é a guarda
    "VIGIA_PASTA": str(W),
    "VIGIA_PKILL_REAL": PKILL_REAL,
    "UONIX_ATUALIZAR_BIBLIOTECA": "1",            # só define as funções
    "UONIX_CHECKOUT_PRINCIPAL": str(W),
    "UONIX_PLUGINS_SAIDA_DIR": str(W / "saidas"),
    "UONIX_SSH_CONTROL_DIR": str(SOCK),           # por variável de ambiente: ela não aparece na linha de comando de ninguém
    "PENDURADO": str(W / "bin" / "ssh-pendurado"),
})
CARGA = 'source "$0"\n'                           # o atualizar.sh como biblioteca, com as opções de shell dele (set -euo pipefail)

try:
    print("bash:", subprocess.run(["bash", "--version"], stdout=subprocess.PIPE, text=True).stdout.splitlines()[0])
    if confere_guarda():
        casos()
    else:
        falhas.append("[guarda] a guarda do pkill não se conferiu: nenhum caso que dispara o vigia foi executado, para não arriscar processos alheios")
finally:
    for p in iniciados:
        try:
            os.killpg(p.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    for m in marcas:                              # o que a falha de um caso deixou: só `sleep <marca>` deste teste
        for pid in sleeps_com(m):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    shutil.rmtree(W, ignore_errors=True)

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: o vigia do com_vigia mata o ssh pendurado perto do limite, só alcança o que tem o diretório de sockets, é cancelado "
      "quando o comando acaba e não deixa o sleep dele órfão")
