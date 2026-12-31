#!/usr/bin/env bash
# Esteira de atualização de plugins (#393).
#
#   atualizar.sh inventario [--entrada=ARQ] [--aceitar-deriva=a,b | --aceitar-deriva=@sem-base]
#       Lê de produção, numa única conexão SSH, os plugins e temas com versão,
#       atualização disponível e atualização automática, e classifica pela
#       política. Com --entrada, usa um JSON já salvo e não conecta.
#       Compara também a versão de cada item com o que a última aplicação deixou
#       em produção (a linha de base, lida dos logs de aplicação e de
#       deriva-aceita.json): "deriva: X esperado A, atual B" é bandeira (saída
#       10). Foi assim que o WooCommerce 11.3.1 → 11.3.2, em 2026-12-10, entrou
#       em produção sem ensaio. --aceitar-deriva move a linha de base para a versão
#       que produção tem agora (@sem-base adota os itens que a esteira nunca
#       aplicou); só use depois de conferir que esse é o estado que você quer.
#
#   atualizar.sh deriva-publica
#       Alarme sem SSH e sem janela: lê duas páginas públicas do site e compara
#       a versão que os ativos (?ver=) e o <meta generator> mostram com a linha
#       de base. Cobre só parte dos itens e NÃO é prova: confirme com o
#       inventário. Saída 0 sem alarme, 10 com alarme, 2 se não conseguiu ler ou
#       se nada foi comparado (silêncio não é verde: o relatório diz o motivo).
#
#   atualizar.sh contratos [--plugins-dir=DIR] [--temas-dir=DIR] [SLUG ...]
#       Verifica os contratos contra o fonte instalado. O padrão é o ambiente
#       local, que é onde o ensaio acontece.
#
#   atualizar.sh ensaiar [--entrada=ARQ] [--reusar-clone]
#                        [--aceitar-major=a,b] [--dispensar-quarentena=a,b]
#       Lê o inventário de produção, monta o plano (plano.py) e ensaia no local
#       (ensaio.py): clone prod -> local, alinhamento, backup, smoke antes,
#       atualização na ordem do plano com smoke e contratos a cada etapa.
#       Grava o lock só quando tudo fica verde. Saída 0, 20 ou 30.
#       Muta SOMENTE o ambiente local; produção é só lida.
#       O WP-CLI do ensaio é de uma release fixada no código (versão e sha512).
#       O lock registra o WP-CLI usado e a fidelidade com produção: o código
#       gerenciado (tema filho e mu-plugins) que o contêiner serviu, comparado
#       ao que produção tinha no inventário, e o ambiente (PHP, WP-CLI, banco).
#
#   atualizar.sh aplicar-producao --lock=ARQ --confirmacao='ATUALIZAR PROD <sha12>'
#       Aplica em PRODUÇÃO as versões exatas de um lock verde do ensaio:
#       valida o lock, confere a biblioteca de SSH (sem ela, recusa com 30 antes
#       de qualquer conexão), sonda a janela SSH (na mesma conexão lê o código
#       gerenciado de produção, que tem de ser o que o ensaio exercitou; se
#       não for, recusa antes do backup), faz backup do banco, envia o job
#       (remoto-aplicar.sh) e o executa desacoplado da conexão, e roda o smoke
#       de produção. Saída 0 aplicado; 20 parou, restaurou e o site ficou
#       verde; 30 recusado sem alterar nada; 40 job sem fim conhecido (conexão
#       perdida ou sinal: ver estado); 50 INTERVENÇÃO: restauração incompleta
#       ou site vermelho.
#
#       Ao fim, envia o relatório por e-mail (relatorio_email.py; destino e
#       SMTP no .env). Falha no envio só avisa: não muda a saída.
#
#   atualizar.sh relatorio --aplicacao=ARQ [--saida-final=N] [--sem-enviar]
#       Monta (e envia) de novo o relatório de uma aplicação já registrada:
#       aplicacao-<backup>.json, na pasta do ensaio. Sem --saida-final, ela é
#       recalculada do registro. Com --sem-enviar, só grava a prévia HTML.
#
#   atualizar.sh estado-producao [--backup=ID]
#       Só leitura: manutenção, job vivo, status e fim do log do último job
#       (ou do backup indicado). É o primeiro passo depois de qualquer queda.
#
# Exige a janela SSH da Locaweb aberta para o inventário. As credenciais vêm do
# .env do checkout principal, como no clone e no backup de banco.
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

# O checkout principal guarda o que não é versionado: .env, local/wp-content e
# backups/. Rodando de uma worktree, ROOT_DIR não tem nada disso.
checkout_principal() {
  if [ -n "${UONIX_CHECKOUT_PRINCIPAL:-}" ]; then
    printf '%s\n' "$UONIX_CHECKOUT_PRINCIPAL"
    return
  fi
  local comum
  comum="$(git -C "$ROOT_DIR" rev-parse --path-format=absolute --git-common-dir 2>/dev/null)" || {
    printf '%s\n' "$ROOT_DIR"
    return
  }
  dirname "$comum"
}
CHECKOUT="$(checkout_principal)"
SAIDA_DIR="${UONIX_PLUGINS_SAIDA_DIR:-${CHECKOUT}/tmp/plugins}"

uso() {
  # O bloco de comentário do topo, sem depender de número de linha.
  awk 'NR > 1 && /^#/ { sub(/^# ?/, ""); print; next } NR > 1 { exit }' "${BASH_SOURCE[0]}"
}

# Credenciais do checkout principal, para a leitura de produção e para o clone
# do ensaio (o clone roda de ROOT_DIR, que numa worktree não tem .env).
carregar_env() {
  if [ -z "${LOCAWEB_DOCUMENT_ROOT:-}" ] && [ -f "${CHECKOUT}/.env" ]; then
    set -a
    # shellcheck source=/dev/null
    source "${CHECKOUT}/.env"
    set +a
  fi
}

# As funções de scripts/lib/ssh-transport.sh de que este script depende: as duas que ele chama, mais `uonix_transport_build_ssh_command`
# (as duas a chamam primeiro, para montar o comando do ssh) e `uonix_env_canonical` (a que ela usa para resolver o ambiente, e que vem
# do `source` da linha 6 da biblioteca, scripts/lib/environment-map.sh). Num checkout sem esse arquivo o resto da biblioteca carrega, as
# duas que o script chama existem, e só a conferência de `uonix_env_canonical` acusa a biblioteca incompleta (#520).
# Limite: as outras 19 funções que essas alcançam (as `uonix_env_*` de campo, por exemplo) não são conferidas. Um environment-map.sh
# presente mas truncado depois de `uonix_env_canonical` passa por aqui (medido); o defeito tratado é o arquivo ausente.
TRANSPORTE_FUNCOES=(uonix_transport_ssh_once uonix_transport_close_master uonix_transport_build_ssh_command uonix_env_canonical)

# Imprime, uma por linha, as funções do transporte que faltam neste shell (nada: estão todas).
transporte_faltando() {
  local funcao
  for funcao in "${TRANSPORTE_FUNCOES[@]}"; do
    declare -F "$funcao" >/dev/null 2>&1 || printf '%s\n' "$funcao"
  done
}

# A biblioteca de SSH entra no shell em que esta função roda, uma vez só, e a carga confere as funções acima: se faltar
# alguma, o chamador recusa antes de qualquer mudança. Um `source` dentro de `$(...)` roda num subshell e a biblioteca não
# chega ao shell pai (#510: saída 127 depois do backup do banco). Por isso quem usa o transporte chama esta função no
# próprio shell, antes de qualquer `$(...)`; de dentro de uma substituição, o que a sonda faz é só conferir.
carregar_transporte() {
  local biblioteca="${ROOT_DIR}/scripts/lib/ssh-transport.sh" falta errexit=0 status=0
  [ -n "$(transporte_faltando)" ] || return 0
  # O arquivo é conferido ANTES do source, para a recusa dizer o que houve (ausente ou ilegível) em vez da mensagem nativa do bash.
  [ -r "$biblioteca" ] || { echo "Erro: a biblioteca de SSH não existe ou não é legível: ${biblioteca}" >&2; return 1; }
  # O errexit fica desligado SÓ durante o source e volta como estava. Medido com a biblioteca real sem o environment-map.sh, que ela
  # carrega por dentro (linha 6): no bash 3.2 do macOS, com `set -e`, o `source` de um arquivo que não existe derruba o shell com
  # saída 1 mesmo dentro de `||` ou de `if`, antes da conferência abaixo, e o operador vê só a mensagem nativa do bash; no bash 5 o
  # `||` do chamador suspende o errexit e a carga segue em silêncio, devolvendo 0. Sem o errexit, os dois bash fazem o mesmo:
  # carregam o que der, e a conferência diz o que faltou. O estado é lido AQUI, no corpo da função: dentro de `$(...)` o `-e` vem
  # sempre limpo e a leitura mentiria.
  case $- in *e*) errexit=1 ;; esac
  set +e
  # shellcheck source=scripts/lib/ssh-transport.sh
  source "$biblioteca"
  status=$?
  if [ "$errexit" = 1 ]; then set -e; fi
  [ "$status" -eq 0 ] || { echo "Erro: não consegui carregar a biblioteca de SSH (${biblioteca})." >&2; return 1; }
  falta="$(transporte_faltando)"
  [ -z "$falta" ] || { echo "Erro: a biblioteca de SSH não define ${falta//$'\n'/ }." >&2; return 1; }
}

# Roda um comando com limite de tempo real para as conexões SSH deste projeto.
# Janela da Locaweb fechada pendura em silêncio, e este Mac não tem `timeout`.
# Um alarme no processo pai não basta: o ssh filho manteria o stdout aberto e
# o chamador esperaria por ele. O cão de guarda mata os ssh que usam o diretório
# de sockets do transporte, ou seja, só os deste projeto.
# O padrão do pkill termina em barra, como o ControlPath do transporte (`${diretório%/}/uonix-%C`): sem ela, `<sockets>`
# casaria também um processo de `<sockets>-outro/` (medido, #521).
# Quando o comando acaba antes do limite, o `kill` no subshell sozinho deixava o `sleep <limite>` dele vivo (até 1800 s por
# chamada do job; medido nos bash 3.2 e 5.2): o subshell trata o TERM matando o próprio `sleep` e sai com 0. `kill -- -PID`
# (grupo) não serve sem job control: o subshell não é líder de grupo, o `kill` falha em silêncio e o vigia dispara tarde.
# Uso: com_vigia SEGUNDOS comando [args...]; devolve o status do comando.
com_vigia() {
  local limite="$1" vigia status=0
  shift
  local sockets="${UONIX_SSH_CONTROL_DIR:-${RUNNER_TEMP:-/tmp/uonix-ssh-${UID:-0}}}"
  sockets="${sockets%/}/"
  (
    trap 'kill $(jobs -p) 2>/dev/null; exit 0' TERM
    sleep "$limite" &
    wait
    pkill -9 -f -- "$sockets"
  ) >/dev/null 2>&1 &
  vigia=$!
  "$@" || status=$?
  kill "$vigia" 2>/dev/null || true
  return "$status"
}

# O comando que roda em produção na leitura do inventário. Uma conexão só: plugins, temas, núcleo, o
# ambiente (PHP, WP-CLI e banco) e o manifesto do código gerenciado (P0-2). O manifesto é a lista
# `<sha256>  <caminho>` de themes/kadence-child e mu-plugins; quem filtra o escopo é fidelidade.py, que
# usa o mesmo critério do bundle de deploy. O total vem DEPOIS da última linha: se a conexão cortar no
# meio, o total não bate (ou nem chega) e o manifesto é descartado, sem derrubar o inventário.
# Separado de ler_producao para o teste executar este texto de verdade.
montar_comando_leitura() {
  : "${LOCAWEB_DOCUMENT_ROOT:?Defina LOCAWEB_DOCUMENT_ROOT}"
  : "${LOCAWEB_PHP_BIN:?Defina LOCAWEB_PHP_BIN}"
  : "${LOCAWEB_WP_BIN:?Defina LOCAWEB_WP_BIN}"
  local wp campos eval_ambiente
  wp="$(printf '%q -d disable_functions= %q --path=%q' "$LOCAWEB_PHP_BIN" "$LOCAWEB_WP_BIN" "$LOCAWEB_DOCUMENT_ROOT")"
  campos='name,status,version,update,update_version,auto_update'
  # O mesmo PHP que o ensaio roda no contêiner (fidelidade.EVAL_AMBIENTE; o teste confere que o comando
  # contém exatamente esse texto): a comparação só vale se os dois lados medem a mesma coisa.
  # $GLOBALS é do PHP e tem de chegar literal, então as aspas simples são de propósito.
  # shellcheck disable=SC2016
  eval_ambiente='echo json_encode(array("php" => PHP_VERSION, "wp_cli" => defined("WP_CLI_VERSION") ? WP_CLI_VERSION : "", "db" => $GLOBALS["wpdb"]->db_server_info()));'
  # O printf com quebra de linha antes do marcador é necessário: o WP-CLI imprime o JSON sem quebra
  # final, e o marcador grudaria na última linha.
  printf '%s\n' "cd $(printf '%q' "$LOCAWEB_DOCUMENT_ROOT") || exit 1
echo '@@PLUGINS'; ${wp} plugin list --fields=${campos} --format=json 2>/dev/null || exit 3
printf '\n@@TEMAS\n'; ${wp} theme list --fields=${campos} --format=json 2>/dev/null || exit 3
printf '\n@@NUCLEO_VERSAO\n'; ${wp} core version 2>/dev/null || true
printf '\n@@NUCLEO_ATUALIZACOES\n'; ${wp} core check-update --format=json 2>/dev/null || true
printf '\n@@AMBIENTE\n'; ${wp} eval '${eval_ambiente}' 2>/dev/null || true
printf '\n'; $(comando_manifesto)
printf '\n@@FIM\n'"
}

# O manifesto do código gerenciado, para o servidor (P0-2). SOMENTE LEITURA: nada é gravado em produção,
# nem arquivo temporário; o total sai do próprio pipe, pelo awk (NR). POSIX puro: não sei qual shell a
# hospedagem usa para `ssh host 'comando'`, e o dash do CI e o bash em modo POSIX recusam `<(...)`. Um
# sha256sum por lote de arquivos (find -exec ... +), e não um por arquivo. O total é impresso DEPOIS da
# lista: se a conexão cortar no meio, ele não chega ou não bate. O `|| true` não deixa uma falha aqui
# derrubar o inventário (quem decide é ler_saida.py). O stderr do `find` e do `sha256sum` entra na lista (`2>&1`):
# um arquivo ou uma pasta ilegível (`Permission denied`) só se mostra ali, e engolido ele deixava o manifesto
# "completo" sem aquele arquivo. Com a reclamação na lista, a leitura é recusada e diz qual arquivo.
comando_manifesto() {
  local base
  base="$(printf '%q' "$LOCAWEB_DOCUMENT_ROOT/wp-content")"
  cat <<EOF
( cd ${base} 2>/dev/null && { echo '@@MANIFESTO'; find themes/kadence-child mu-plugins -type f -exec sha256sum {} + 2>&1 | LC_ALL=C sort -k2 | awk '{ print } END { print "@@MANIFESTO_TOTAL"; print NR }'; }; ) || true
EOF
}

ler_producao() {
  local destino="$1"
  carregar_env
  local remoto bruto
  remoto="$(montar_comando_leitura)" || return 1

  # Primeiro plano, sem retry: uma leitura, uma conexão (a Locaweb bloqueia
  # rajadas de conexões curtas), com limite de tempo real (com_vigia).
  carregar_transporte || return 1
  local limite="${UONIX_PLUGINS_LIMITE_SSH:-150}" status=0
  bruto="$(com_vigia "$limite" uonix_transport_ssh_once prod "$remoto")" || status=$?
  uonix_transport_close_master prod
  if [ "$status" -ne 0 ]; then
    echo "Erro: leitura de produção falhou (exit ${status}; janela SSH aberta? limite ${limite}s)" >&2
    return 1
  fi

  # Separa pelos marcadores; falha de qualquer tipo guarda a saída bruta (#413).
  printf '%s\n' "$bruto" | python3 "${ROOT_DIR}/scripts/plugins/ler_saida.py" "$destino"
}

cmd_inventario() {
  local entrada="" aceitar="" tem_aceitar=0
  for arg in "$@"; do
    case "$arg" in
      --entrada=*) entrada="${arg#*=}" ;;
      --aceitar-deriva=*)
        [ "$tem_aceitar" = 0 ] || { echo "Erro: --aceitar-deriva foi dado mais de uma vez; junte os itens com vírgula" >&2; return 2; }
        tem_aceitar=1; aceitar="${arg#*=}" ;;
      *) echo "Erro: argumento desconhecido: $arg" >&2; return 2 ;;
    esac
  done
  if [ "$tem_aceitar" = 1 ] && [ -z "$aceitar" ]; then
    echo "Erro: --aceitar-deriva pede os itens (ex.: --aceitar-deriva=woocommerce,megamenu ou --aceitar-deriva=@sem-base)" >&2
    return 2
  fi
  if [ -z "$entrada" ]; then
    mkdir -p "$SAIDA_DIR"
    entrada="${SAIDA_DIR}/inventario-prod-$(date -u +%Y%m%d-%H%M%S).json"
    ler_producao "$entrada" || return 1
    echo "Inventário salvo em ${entrada#"${ROOT_DIR}"/}"
    echo
  fi
  # Aceitar vem ANTES do relatório: depois de aceita, a deriva não aparece mais na mesma chamada.
  if [ "$tem_aceitar" = 1 ]; then
    python3 "${ROOT_DIR}/scripts/plugins/deriva.py" aceitar --saidas "$SAIDA_DIR" --entrada "$entrada" --slugs "$aceitar" || return 2
    echo
  fi
  local status=0
  python3 "${ROOT_DIR}/scripts/plugins/inventario.py" --entrada="$entrada" --saidas="$SAIDA_DIR" || status=$?
  return "$status"
}

# Alarme de deriva sem SSH (P0-1): só GET em duas páginas públicas. Serve para as semanas em que a janela da
# Locaweb está fechada; o veredito vem do inventário.
cmd_deriva_publica() {
  [ "$#" -eq 0 ] || { echo "Erro: argumento desconhecido: $1" >&2; return 2; }
  python3 "${ROOT_DIR}/scripts/plugins/deriva.py" publico --saidas "$SAIDA_DIR" --site "${UONIX_SITE_PUBLICO:-https://uonix.com.br}"
}

cmd_contratos() {
  local plugins_dir="${CHECKOUT}/local/wp-content/plugins"
  local temas_dir="${CHECKOUT}/local/wp-content/themes"
  local slugs=()
  for arg in "$@"; do
    case "$arg" in
      --plugins-dir=*) plugins_dir="${arg#*=}" ;;
      --temas-dir=*) temas_dir="${arg#*=}" ;;
      --*) echo "Erro: argumento desconhecido: $arg" >&2; return 2 ;;
      *) slugs+=("$arg") ;;
    esac
  done
  python3 "${ROOT_DIR}/scripts/plugins/contratos.py" verificar \
    --plugins-dir="$plugins_dir" --temas-dir="$temas_dir" ${slugs[@]+"${slugs[@]}"}
}

cmd_ensaiar() {
  local entrada="" reusar="" opcoes=()
  for arg in "$@"; do
    case "$arg" in
      --entrada=*) entrada="${arg#*=}" ;;
      --reusar-clone) reusar="--reusar-clone" ;;
      --aceitar-major=*|--dispensar-quarentena=*) opcoes+=("$arg") ;;
      *) echo "Erro: argumento desconhecido: $arg" >&2; return 2 ;;
    esac
  done
  carregar_env
  local dir
  dir="${SAIDA_DIR}/ensaio-$(date -u +%Y%m%d-%H%M%S)"
  mkdir -p "$dir"
  if [ -n "$entrada" ]; then
    cp "$entrada" "${dir}/inventario-prod.json"
  else
    ler_producao "${dir}/inventario-prod.json" || return 30
  fi
  python3 "${ROOT_DIR}/scripts/plugins/plano.py" --inventario "${dir}/inventario-prod.json" \
    --saida "${dir}/plano.json" ${opcoes[@]+"${opcoes[@]}"} || return 30
  echo
  python3 "${ROOT_DIR}/scripts/plugins/ensaio.py" --inventario "${dir}/inventario-prod.json" \
    --plano "${dir}/plano.json" --checkout "$CHECKOUT" --saida "$dir" ${reusar:+"$reusar"}
}

sondar_janela() {
  carregar_transporte || return 1
  local saida
  saida="$(com_vigia "${UONIX_PLUGINS_LIMITE_SONDA:-30}" uonix_transport_ssh_once prod 'echo JANELA-ABERTA')" || true
  uonix_transport_close_master prod
  [[ "$saida" == *JANELA-ABERTA* ]]
}

# A sonda da janela e a leitura do código gerenciado de produção numa conexão só (P0-2): a Locaweb conta
# conexões, e uma a mais por aplicação não se justifica. Imprime a resposta inteira (JANELA-ABERTA, o
# manifesto marcado e o total); quem a interpreta é fidelidade.py. Sem a palavra JANELA-ABERTA, a janela
# está fechada. Só leitura em produção.
montar_comando_sonda() {
  : "${LOCAWEB_DOCUMENT_ROOT:?Defina LOCAWEB_DOCUMENT_ROOT}"
  printf '%s\n' "echo JANELA-ABERTA; $(comando_manifesto)"
}

sondar_janela_e_ler_codigo() {
  # Roda dentro de `$(...)`: aqui a biblioteca não pode ser carregada (ver carregar_transporte). Só confere que o chamador já o fez.
  [ -z "$(transporte_faltando)" ] \
    || { echo "Erro: a biblioteca de SSH não está carregada; chame carregar_transporte no shell que usa a sonda." >&2; return 1; }
  local saida status=0 remoto
  remoto="$(montar_comando_sonda)" || return 1
  saida="$(com_vigia "${UONIX_PLUGINS_LIMITE_SONDA:-30}" uonix_transport_ssh_once prod "$remoto")" || status=$?
  uonix_transport_close_master prod
  printf '%s\n' "$saida"
  return "$status"
}

cmd_aplicar_producao() {
  local lock="" confirmacao="" max_horas="${UONIX_PLUGINS_LOCK_MAX_HORAS:-72}"
  for arg in "$@"; do
    case "$arg" in
      --lock=*) lock="${arg#*=}" ;;
      --confirmacao=*) confirmacao="${arg#*=}" ;;
      *) echo "Erro: argumento desconhecido: $arg" >&2; return 2 ;;
    esac
  done
  [ -f "$lock" ] || { echo "Erro: informe --lock=<lock.json de um ensaio verde>" >&2; return 30; }
  # Caminho absoluto: o registro e o relatório podem rodar de outra pasta.
  LOCK_APLICADO="$(cd "$(dirname "$lock")" && pwd)/$(basename "$lock")"
  local validado sha lista dir
  validado="$(python3 "${ROOT_DIR}/scripts/plugins/lock.py" validar --lock "$lock" --max-horas "$max_horas")" || return 30
  sha="$(head -1 <<<"$validado")"
  lista="$(tail -n +2 <<<"$validado")"
  dir="$(cd "$(dirname "$lock")" && pwd)"
  echo "== lock ${sha} ($(wc -l <<<"$lista" | tr -d ' ') item(ns)):"
  while IFS= read -r linha; do printf '   %s\n' "$linha"; done <<<"$lista"
  if [ "$confirmacao" != "ATUALIZAR PROD ${sha}" ]; then
    echo "Erro: confirmação ausente ou errada. Para aplicar, repita com:" >&2
    echo "  --confirmacao='ATUALIZAR PROD ${sha}'" >&2
    return 30
  fi

  carregar_env
  : "${LOCAWEB_ACCOUNT_ROOT:?Defina LOCAWEB_ACCOUNT_ROOT}" "${LOCAWEB_DOCUMENT_ROOT:?}" "${LOCAWEB_PHP_BIN:?}" "${LOCAWEB_WP_BIN:?}"
  # Antes da sonda e do backup do banco: o job e o fechamento do master, lá embaixo, rodam neste shell e precisam das funções do transporte.
  carregar_transporte || { echo "Erro: sem o transporte SSH não há como aplicar. Nada foi alterado." >&2; return 30; }
  echo "== sonda da janela SSH e leitura do código gerenciado de produção"
  local resposta
  resposta="$(sondar_janela_e_ler_codigo)" || true
  [[ "$resposta" == *JANELA-ABERTA* ]] \
    || { echo "Erro: produção não respondeu em ${UONIX_PLUGINS_LIMITE_SONDA:-30}s (janela SSH fechada?). Nada foi alterado." >&2; return 30; }
  echo "   janela aberta"
  # P0-2: o código gerenciado de produção tem de ser o que o ensaio exercitou. Vem antes do backup do banco:
  # recusar aqui não custa nada, e o motivo diz se falta deploy ou se produção mudou depois do ensaio.
  local codigo
  codigo="$(python3 "${ROOT_DIR}/scripts/plugins/fidelidade.py" conferir --lock "$lock" --resposta-bruta <<<"$resposta" 2>&1)" \
    || { echo "Erro: ${codigo}. Nada foi alterado." >&2; return 30; }
  echo "   ${codigo}"

  local stamp bk
  stamp="plugins-$(date -u +%Y%m%d-%H%M%S)"
  bk="${LOCAWEB_ACCOUNT_ROOT}/_uonix-deploy-backups/${stamp}"
  echo "== backup do banco: ${stamp}"
  com_vigia "${UONIX_PLUGINS_LIMITE_BACKUP:-900}" bash "${ROOT_DIR}/scripts/backup-remote-database.sh" \
    --environment=prod --output-dir="$bk" --backup-id="$stamp" \
    || { echo "Erro: backup do banco falhou. Nada foi alterado." >&2; return 30; }

  # O job vai pelo stdin, é gravado no servidor e roda sob nohup; a conexão só
  # acompanha o log. Se ela cair, o job termina sozinho (ver estado-producao).
  local args q_bk remoto saida status
  args="$(printf '%q ' "$LOCAWEB_DOCUMENT_ROOT" "$LOCAWEB_PHP_BIN" "$LOCAWEB_WP_BIN" "$bk" "$lista")"
  q_bk="$(printf '%q' "$bk")"
  remoto="set -u; mkdir -p ${q_bk} && chmod 700 ${q_bk} && cat > ${q_bk}/aplicar.sh || exit 1
( nohup bash ${q_bk}/aplicar.sh ${args} > ${q_bk}/aplicar.log 2>&1 < /dev/null & echo \$! > ${q_bk}/aplicar.pid )
sleep 2; pid=\$(cat ${q_bk}/aplicar.pid); echo \"== job remoto pid=\$pid\"
tail -n +1 -f ${q_bk}/aplicar.log & t=\$!
while kill -0 \"\$pid\" 2>/dev/null; do sleep 3; done
sleep 1; kill \"\$t\" 2>/dev/null
echo \"@@STATUS=\$(cat ${q_bk}/aplicar.status 2>/dev/null || echo ausente)\""
  echo "== job remoto (se a conexão cair, ele continua: rode estado-producao --backup=${stamp})"
  saida="$(com_vigia "${UONIX_PLUGINS_LIMITE_JOB:-1800}" uonix_transport_ssh_once prod "$remoto" \
    < "${ROOT_DIR}/scripts/plugins/remoto-aplicar.sh" | tee /dev/stderr)" || true
  uonix_transport_close_master prod
  # Produção já pode ter mudado: uma falha de escrita aqui não pode abortar o
  # script (set -e) antes do registro e do smoke.
  printf '%s\n' "$saida" 2>/dev/null > "${dir}/aplicar-${stamp}.log" \
    || echo "AVISO: log do job não gravado em ${dir}; o relatório vai sem as versões finais" >&2
  status="$(sed -n 's/^@@STATUS=//p' <<<"$saida" | tail -1)"
  case "$status" in
    0|20|30|50) ;;
    *)
      # Sem status (conexão caiu) ou 143 (job interrompido por sinal): o estado
      # das pastas é incerto. Nunca reexecutar às cegas.
      echo "Erro: o job não terminou normalmente (status '${status:-desconhecido}')." >&2
      echo "  Não reexecute. Leia o estado: atualizar.sh estado-producao --backup=${stamp}" >&2
      registrar_aplicacao "$dir" "$stamp" "$sha" "${status:-conexao-perdida}" ""
      enviar_relatorio "$dir" "$stamp" 40
      return 40 ;;
  esac
  if [ "$status" = 30 ]; then
    registrar_aplicacao "$dir" "$stamp" "$sha" "$status" ""
    enviar_relatorio "$dir" "$stamp" 30
    return 30
  fi

  # 0, 20 e 50 mudaram produção: o smoke do Mac roda em todos. Ele é a segunda
  # opinião sobre o site, e não depende do job ter avaliado certo.
  local smoke_rc=0 extras=()
  echo "== smoke de produção (só leitura)"
  while IFS= read -r caminho; do extras+=("--extra=${caminho}"); done < <(
    python3 -c 'import json,sys; [print(k[len("pagina "):]) for k in json.load(open(sys.argv[1])) if k.startswith("pagina ")]' \
      "${dir}/smoke-antes.json" 2>/dev/null | grep -vxE '/|/blog/|/servicos/|/produtos/|/cotacao/|/sitemap_index.xml|/wp-json/|/wp-login.php' || true)
  python3 "${ROOT_DIR}/scripts/plugins/smoke_producao.py" --saida "${dir}/smoke-producao-${stamp}.json" ${extras[@]+"${extras[@]}"} || smoke_rc=$?
  registrar_aplicacao "$dir" "$stamp" "$sha" "$status" "$smoke_rc"

  local final
  final="$(saida_final "$status" "$smoke_rc")"
  case "$final" in
    0) echo "== APLICADO: ${stamp}" ;;
    20) echo "== PARADO e restaurado; site verde. Backup: ${stamp}" ;;
    50)
      {
        echo "!! INTERVENÇÃO NECESSÁRIA (job ${status}, smoke de produção ${smoke_rc})."
        echo "   Estado: atualizar.sh estado-producao --backup=${stamp}"
        echo "   Pastas: ${bk}/plugin-<slug>.tar.gz ou tema-<slug>.tar.gz (e descartado-<slug>); banco: ${bk}/db-prod-${stamp}.sql.gz"
      } >&2 ;;
  esac
  enviar_relatorio "$dir" "$stamp" "$final"
  return "$final"
}

# Relatório por e-mail de uma aplicação. Nunca muda a saída do chamador: o
# resultado da atualização já está decidido e registrado quando ele roda.
# UONIX_RELATORIO_EMAIL=0 desliga o envio (a prévia HTML é gravada mesmo assim).
enviar_relatorio() {
  local dir="$1" stamp="$2" final="$3" enviar=(--enviar)
  [ "${UONIX_RELATORIO_EMAIL:-1}" = 0 ] && enviar=()
  echo "== relatório por e-mail"
  # Produção já mudou e a saída final já está decidida (#431): um servidor SMTP lento não pode
  # segurar o comando por minutos, e um Ctrl-C na espera não pode trocar a saída final por 130.
  # Limite total (UONIX_RELATORIO_LIMITE, 90 s) e SIGINT ignorado só durante o envio.
  trap '' INT
  com_vigia_total "${UONIX_RELATORIO_LIMITE:-90}" python3 "${ROOT_DIR}/scripts/plugins/relatorio_email.py" --dir "$dir" \
    --aplicacao "${dir}/aplicacao-${stamp}.json" --saida-final "$final" \
    --log "${dir}/aplicar-${stamp}.log" --previa "${dir}/relatorio-${stamp}.html" ${enviar[@]+"${enviar[@]}"} \
    || echo "   AVISO: relatório não enviado; reenvie com: atualizar.sh relatorio --aplicacao=${dir}/aplicacao-${stamp}.json" >&2
  trap - INT
  return 0
}

# Roda um comando com limite de tempo TOTAL e o mata (TERM, depois KILL) se passar. Diferente do
# com_vigia, que mata os ssh do projeto: aqui o alvo é o próprio processo (o relatório em Python).
com_vigia_total() {
  local limite="$1" pid vigia status=0
  shift
  "$@" &
  pid=$!
  ( sleep "$limite"; kill "$pid" 2>/dev/null; sleep 2; kill -9 "$pid" 2>/dev/null ) >/dev/null 2>&1 &
  vigia=$!
  wait "$pid" || status=$?
  kill "$vigia" 2>/dev/null || true
  wait "$vigia" 2>/dev/null || true
  return "$status"
}

cmd_relatorio() {
  local aplicacao="" final="" quer_enviar=1
  for arg in "$@"; do
    case "$arg" in
      --aplicacao=*) aplicacao="${arg#*=}" ;;
      --saida-final=*) final="${arg#*=}" ;;
      --sem-enviar) quer_enviar=0 ;;
      *) echo "Erro: argumento desconhecido: $arg" >&2; return 2 ;;
    esac
  done
  [ -f "$aplicacao" ] || { echo "Erro: informe --aplicacao=<aplicacao-<backup>.json>" >&2; return 2; }
  local dir stamp status_job smoke
  dir="$(cd "$(dirname "$aplicacao")" && pwd)"
  stamp="$(basename "$aplicacao" .json)"; stamp="${stamp#aplicacao-}"
  if [ -z "$final" ]; then
    status_job="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("status_job", ""))' "$aplicacao")" || return 2
    smoke="$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1])).get("smoke_producao", ""))' "$aplicacao")" || return 2
    final="$(saida_final "$status_job" "$smoke")"
  fi
  carregar_env
  local enviar_args=(--enviar)
  [ "$quer_enviar" = 1 ] || enviar_args=()
  python3 "${ROOT_DIR}/scripts/plugins/relatorio_email.py" --dir "$dir" --aplicacao "$aplicacao" \
    --saida-final "$final" --log "${dir}/aplicar-${stamp}.log" --previa "${dir}/relatorio-${stamp}.html" \
    ${enviar_args[@]+"${enviar_args[@]}"}
}

# Saída final a partir do status do job e do smoke de produção do Mac. O smoke
# do Mac é a segunda opinião: vermelho depois de 0 ou 20 é intervenção (50),
# porque o job avaliou o site como verde e não estava.
saida_final() {
  local status="$1" smoke="$2"
  case "$status" in
    0|20) if [ "$smoke" = 0 ]; then printf '%s\n' "$status"; else printf '50\n'; fi ;;
    50) printf '50\n' ;;
    30) printf '30\n' ;;
    *) printf '40\n' ;;
  esac
}

registrar_aplicacao() {
  local dir="$1" stamp="$2" sha="$3" status="$4" smoke="$5"
  # O caminho do lock vai junto (#431): o relatório lê o lock que foi de fato aplicado, e não
  # o "lock.json" que estiver ao lado do registro. Python faz o escape do JSON.
  python3 - "${dir}/aplicacao-${stamp}.json" "$(date -u +%Y-%m-%dT%H:%M:%SZ)" "$stamp" "$sha" "$status" "$smoke" "${LOCK_APLICADO:-}" <<'PY'
import json, sys
arq, quando, backup, sha, status, smoke, lock = sys.argv[1:8]
with open(arq, "w") as f:
    json.dump({"executado_em": quando, "backup": backup, "lock_sha12": sha, "status_job": status,
               "smoke_producao": smoke, "lock": lock}, f)
    f.write("\n")
PY
  echo "== registro: ${dir}/aplicacao-${stamp}.json"
}

cmd_estado_producao() {
  local backup=""
  for arg in "$@"; do
    case "$arg" in
      --backup=*) backup="${arg#*=}" ;;
      *) echo "Erro: argumento desconhecido: $arg" >&2; return 2 ;;
    esac
  done
  case "$backup" in *[!A-Za-z0-9._-]*|.|..|*..*) echo "Erro: backup inválido" >&2; return 2 ;; esac
  carregar_env
  carregar_transporte || return 1
  local raiz="${LOCAWEB_ACCOUNT_ROOT}/_uonix-deploy-backups"
  local remoto
  remoto="cd $(printf '%q' "$LOCAWEB_DOCUMENT_ROOT") || exit 1
echo '== manutenção'; if [ -e .maintenance ]; then echo 'ATIVA (.maintenance existe)'; else echo 'desligada'; fi
echo '== jobs de aplicação vivos'; ps -u \"\$(id -un)\" -o pid,etime,args | grep '[a]plicar.sh' || echo '(nenhum)'
b=$(printf '%q' "$backup"); [ -n \"\$b\" ] || b=\$(ls -1d $(printf '%q' "$raiz")/plugins-* 2>/dev/null | tail -1 | xargs -n1 basename)
d=$(printf '%q' "$raiz")/\$b
echo \"== job: \$b\"; echo \"status: \$(cat \"\$d/aplicar.status\" 2>/dev/null || echo 'ausente (rodando, ou não chegou a começar)')\"
echo '== fim do log'; tail -n 25 \"\$d/aplicar.log\" 2>/dev/null || echo '(sem log)'
echo '== backup'; ls -1 \"\$d\" 2>/dev/null | grep -E '^(plugin-|tema-|descartado-|restaura-|db-prod-)' || echo '(vazio)'
echo '== versão atual dos plugins e temas com pasta salva'
for t in \"\$d\"/plugin-*.tar.gz \"\$d\"/tema-*.tar.gz; do [ -e \"\$t\" ] || continue; s=\$(basename \"\$t\" .tar.gz); k=\${s%%-*}; s=\${s#*-}; [ \"\$k\" = tema ] && k=theme; printf '%s %s\\n' \"\$s\" \"\$($(printf '%q -d disable_functions= %q --path=%q' "$LOCAWEB_PHP_BIN" "$LOCAWEB_WP_BIN" "$LOCAWEB_DOCUMENT_ROOT") \$k get \"\$s\" --field=version 2>/dev/null)\"; done"
  com_vigia "${UONIX_PLUGINS_LIMITE_SSH:-150}" uonix_transport_ssh_once prod "$remoto" \
    || { echo "Erro: leitura de produção falhou (janela SSH aberta?)" >&2; uonix_transport_close_master prod; return 1; }
  uonix_transport_close_master prod
}

main() {
  local comando="${1:-}"
  [ "$#" -gt 0 ] && shift
  case "$comando" in
    inventario) cmd_inventario "$@" ;;
    deriva-publica) cmd_deriva_publica "$@" ;;
    relatorio) cmd_relatorio "$@" ;;
    contratos) cmd_contratos "$@" ;;
    ensaiar) cmd_ensaiar "$@" ;;
    aplicar-producao) cmd_aplicar_producao "$@" ;;
    estado-producao) cmd_estado_producao "$@" ;;
    -h|--help|'') uso ;;
    *) echo "Erro: subcomando desconhecido: $comando" >&2; uso >&2; return 2 ;;
  esac
}

# Com UONIX_ATUALIZAR_BIBLIOTECA=1, só define as funções (testes).
[ "${UONIX_ATUALIZAR_BIBLIOTECA:-}" = 1 ] || main "$@"
