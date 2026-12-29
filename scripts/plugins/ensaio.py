#!/usr/bin/env python3
"""Ensaio local de uma atualização de plugins (#393, entrega 2).

Executa, contra o ambiente local (Podman, http://localhost:8080), o plano gerado
por plano.py, e só grava o lock de versões quando tudo fica verde:

1. clone prod -> local (ou reuso de um clone desta esteira com menos de 24 h);
2. alinhamento: versões e ativação do local iguais às de produção, porque o
   clone exclui alguns plugins e preserva a lista de ativos do destino;
3. backup do banco local por mariadb-dump, validado;
4. smoke ANTES, como linha de base, e jornada vital real obrigatória;
5. atualização na ordem do plano: lote (acoplada e comum) e, depois, a camada
   crítica um por vez; `wp wc update` depois do woocommerce; contratos
   estáticos do que mudou, smoke e jornada vital depois de cada etapa;
6. lock e relatório.

O smoke HTTP reprova regressões; vermelhos anteriores aparecem como pré-existentes.
A jornada vital de cotação/lead/notificação reprova qualquer falha, inclusive
na linha de base. Ausência de prova ou limpeza incompleta também bloqueia o lock.

O WP-CLI roda dentro do container do site (mesmo PHP que serve as páginas), a
partir de um phar de uma release fixada (WPCLI_VERSAO), conferido pelo sha512 que
está no próprio código (WPCLI_SHA512).

Saída: 0 verde (lock gravado) ou nada a ensaiar; 20 regressão ou contrato
quebrado; 30 falha de preparação (clone, alinhamento, backup, WP-CLI).
"""
from __future__ import annotations

import argparse
import datetime as dt
import gzip
import hashlib
import http.cookiejar
import json
import os
import pathlib
import re
import subprocess
import sys
import urllib.error
import urllib.request

RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import fidelidade  # noqa: E402
# WP-CLI do ensaio: uma release fixada, com o sha512 dentro do código. A URL anterior seguia a última
# build (builds/gh-pages), e o instrumento mudou sem aviso: 2.12.0 em 25/11 e 30/11, 3.0.1 (major) em
# 09/12. O hash do código não sai do mesmo lugar que o arquivo, então um download adulterado é recusado.
# Para trocar de versão: baixar a release de https://github.com/wp-cli/wp-cli/releases, conferir o
# `.sha512` publicado, atualizar as três linhas e rodar este teste; a mudança aparece no PR.
WPCLI_VERSAO = "3.0.1"
WPCLI_SHA512 = "1483f4d6e463633adf961044b8dee3d231e74a5b44351cc37705ae42d48314262bd8f026218347211fab8b515d270f678d9665b97359de90c050403c70b6b66d"
WPCLI_URL = f"https://github.com/wp-cli/wp-cli/releases/download/v{WPCLI_VERSAO}/wp-cli-{WPCLI_VERSAO}.phar"
WPCLI_TETO_BYTES = 52428800   # 50 MB; o phar real tem 5,8 MB
PHAR = "/tmp/wp-cli.phar"
# No local, o fluent-smtp fica inativo de propósito: o e-mail vai ao Mailpit
# (política de SMTP do clone). Ele é atualizado, mas não ativado.
EXCECOES_ATIVACAO = {"fluent-smtp": "inactive"}
VALIDADE_CLONE = dt.timedelta(hours=24)


class Falha(Exception):
    """Falha de preparação: o ensaio não chegou a testar nada."""


# --------------------------------------------------------------------------- #
# Ambiente local real
# --------------------------------------------------------------------------- #
class Local:
    def __init__(self, checkout: pathlib.Path):
        self.checkout = checkout
        self.app = os.environ.get("UONIX_LOCAL_APP_CONTAINER", "uonix-local-app")
        self.db = os.environ.get("LOCAL_DB_CONTAINER", "uonix-local-db")
        self.db_name = os.environ.get("LOCAL_DB_NAME", "uonix_db")
        self.db_user = os.environ.get("LOCAL_DB_USER", "uonix_user")
        self.db_pass = os.environ.get("LOCAL_DB_PASSWORD", "uonix_pass")
        self.base = os.environ.get("UONIX_LOCAL_URL", "http://localhost:8080").rstrip("/")
        self.wp_content = checkout / "local" / "wp-content"

    def _exec(self, args: list[str], timeout: int = 600) -> subprocess.CompletedProcess:
        return subprocess.run(["podman", "exec", self.app, *args], capture_output=True, text=True, timeout=timeout)

    def preparar_wpcli(self) -> str:
        """Deixa em PHAR exatamente o WP-CLI fixado (WPCLI_VERSAO, conferido por WPCLI_SHA512) e
        devolve a versão que ele mesmo informa. Baixa para um arquivo à parte e só põe no lugar de
        uso depois de conferir o hash: um download adulterado nunca chega a ser executado."""
        atual = self._exec(["sh", "-c", f"sha512sum {PHAR} 2>/dev/null | cut -d' ' -f1"]).stdout.strip()
        novo = f"{PHAR}.novo"
        if atual == WPCLI_SHA512:
            # O phar de uso já é o fixado e nada será baixado. A sobra de uma queda anterior (SIGKILL, falta de luz no meio do download) ficaria
            # no contêiner para sempre: nada a executa, mas também ninguém a apagaria. Melhor-esforço, como a limpeza abaixo.
            try:
                self._exec(["sh", "-c", f"rm -f {novo}"], 60)
            except Exception:  # noqa: BLE001
                pass
        else:
            try:
                # Só https, inclusive nos redirecionamentos, e com teto de tamanho e de tempo: o phar real tem 5,8 MB, e um
                # download sem limite poderia encher o disco do contêiner antes de o hash recusá-lo.
                r = self._exec(["sh", "-c", f"curl -fsSL --proto '=https' --proto-redir '=https' --max-filesize {WPCLI_TETO_BYTES} "
                                f"--max-time 240 -o {novo} {WPCLI_URL}"], 300)
                if r.returncode != 0:
                    raise Falha(f"download do wp-cli.phar falhou: {r.stderr.strip()}")
                baixado = self._exec(["sh", "-c", f"sha512sum {novo} | cut -d' ' -f1"]).stdout.strip()
                if baixado != WPCLI_SHA512:
                    raise Falha(f"wp-cli.phar baixado não confere com o sha512 fixado para a versão {WPCLI_VERSAO}")
                r = self._exec(["sh", "-c", f"mv {novo} {PHAR}"])
                if r.returncode != 0:
                    raise Falha(f"não foi possível pôr o wp-cli.phar no lugar: {r.stderr.strip()}")
            except BaseException:
                # Nada sobra de um download que não terminou: nem o pedaço de uma conexão cortada, nem o adulterado
                # que o hash recusou, nem a sobra de uma rodada anterior. A limpeza é melhor-esforço; a falha que
                # importa é a original, e ela segue.
                try:
                    self._exec(["sh", "-c", f"rm -f {novo}"], 60)
                except Exception:  # noqa: BLE001
                    pass
                raise
        return self.wp("cli", "version").strip()

    def manifesto_servido(self) -> str:
        """O código gerenciado que o contêiner SERVE (o bind mount do checkout), no mesmo formato e com o
        mesmo comando que produção lê (fidelidade.COMANDO_SERVIDO): marcador, `<sha256>  <caminho>` e o total."""
        r = self._exec(["sh", "-c", fidelidade.COMANDO_SERVIDO], 120)
        if r.returncode != 0:
            raise Falha(f"não consegui listar o código servido pelo contêiner (exit {r.returncode}): {r.stderr.strip()[-200:]}")
        return r.stdout

    def wp(self, *args: str, verificar: bool = True, timeout: int = 900) -> str:
        r = self._exec(["php", "-d", "memory_limit=512M", PHAR, "--allow-root", "--path=/var/www/html", *args], timeout)
        if verificar and r.returncode != 0:
            raise RuntimeError(f"wp {' '.join(args)} falhou (exit {r.returncode}): {r.stderr.strip()[-400:]}")
        return r.stdout

    def locale(self) -> str:
        """Locale do site (pt_BR); o WP-CLI baixa o pacote do núcleo nesse idioma."""
        return self.wp("eval", "echo get_locale();").strip() or "en_US"

    def eval_json(self, php: str):
        saida = self.wp("eval", php)
        m = re.search(r"@@J(.*)@@J", saida, re.S)
        if not m:
            raise RuntimeError(f"wp eval sem retorno marcado: {saida[-300:]}")
        return json.loads(m.group(1))

    def backup_banco(self, destino: pathlib.Path) -> int:
        cmd = ["podman", "exec", "-e", f"MYSQL_PWD={self.db_pass}", self.db, "mariadb-dump", "-u", self.db_user,
               "--skip-ssl", "--single-transaction", "--default-character-set=utf8mb4", self.db_name]
        with subprocess.Popen(cmd, stdout=subprocess.PIPE) as dump, gzip.open(destino, "wb") as saida:
            for bloco in iter(lambda: dump.stdout.read(1 << 20), b""):
                saida.write(bloco)
        if dump.returncode != 0:
            raise Falha(f"mariadb-dump saiu com {dump.returncode}")
        tabelas = int(subprocess.run(
            ["podman", "exec", "-e", f"MYSQL_PWD={self.db_pass}", self.db, "mariadb", "-u", self.db_user,
             "--skip-ssl", "-N", "-e",
             f"select count(*) from information_schema.tables where table_schema='{self.db_name}'"],
            capture_output=True, text=True, check=True).stdout.strip())
        criadas, completo = 0, False
        with gzip.open(destino, "rt", errors="ignore") as f:
            for linha in f:
                criadas += linha.startswith("CREATE TABLE")
                completo = completo or linha.startswith("-- Dump completed")
        if not completo or criadas != tabelas:
            raise Falha(f"backup inválido: {criadas} de {tabelas} tabelas, completo={completo}")
        return tabelas

    def http(self, caminho: str, jar=None, dados: bytes | None = None, cabecalhos: dict | None = None):
        url = caminho if caminho.startswith("http") else self.base + caminho
        req = urllib.request.Request(url, data=dados, headers=cabecalhos or {})
        abridor = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar or http.cookiejar.CookieJar()))
        try:
            with abridor.open(req, timeout=60) as r:
                return r.status, r.read().decode(errors="ignore"), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode(errors="ignore"), dict(e.headers)

    def tamanho_log(self) -> int:
        log = self.wp_content / "debug.log"
        return log.stat().st_size if log.exists() else 0

    def log_desde(self, posicao: int) -> str:
        log = self.wp_content / "debug.log"
        if not log.exists():
            return ""
        with log.open("rb") as f:
            f.seek(posicao)
            return f.read().decode(errors="ignore")


# --------------------------------------------------------------------------- #
# Smoke
# --------------------------------------------------------------------------- #
ALVOS_PHP = r"""
$q = function ($tipo) { $p = get_posts(array('post_type' => $tipo, 'post_status' => 'publish', 'numberposts' => 1)); return $p ? get_permalink($p[0]) : null; };
$produto = null;
if (function_exists('wc_get_products')) { foreach (wc_get_products(array('status' => 'publish', 'type' => 'simple', 'limit' => 30)) as $p) { if ($p->is_purchasable()) { $produto = $p->get_id(); break; } } }
echo '@@J' . wp_json_encode(array(
  'paginas' => array_values(array_filter(array(home_url('/'), home_url('/blog/'), home_url('/servicos/'), home_url('/produtos/'),
     function_exists('wc_get_page_id') ? get_permalink(wc_get_page_id('cart')) : null, home_url('/sitemap_index.xml'),
     home_url('/wp-json/'), wp_login_url(), $q('product'), $q('post'), post_type_exists('servicos') ? $q('servicos') : null))),
  'produto' => $produto,
)) . '@@J';
"""


# Marcadores da home, medidos ligando e desligando cada plugin no local
# (2026-10-07). Usados no ensaio e no smoke de produção (smoke_producao.py).
# O texto `mega-menu-item` sozinho NÃO serve: o nosso CSS inline o repete, e
# sobravam 71 ocorrências com o Max Mega Menu desativado.
MARCADORES_HOME = (
    ("megamenu: itens", r"<li[^>]*class=[\"'][^\"']*\bmega-menu-item\b"),  # 32 ligado, 0 desligado
    ("megamenu: widgets nas colunas", r"\bmega-menu-item-type-widget\b"),   # incidente de 2026-10-02
    ("meta description", r"<meta name=[\"']description[\"']"),           # 1 com Rank Math, 0 sem
    ("ld+json", r"application/ld\+json"),                                # 1 com Rank Math, 0 sem
    # Tema pai e filho (#445): medidos com o filho ativo (1) e com o
    # twentytwentythree no lugar (0). A classe do <body> prova que o WordPress
    # carregou o pai e o filho; o CSS global e o rodapé provam que o pai renderizou.
    ("tema: pai carregado", r"<link[^>]*themes/kadence/assets/css/global"),
    ("tema: classe do pai no body", r"\bwp-theme-kadence\b"),
    ("tema: filho carregado", r"\bwp-child-theme-kadence-child\b"),
    ("tema: rodapé", r"<footer[^>]*\bid=[\"']colophon[\"']"),
)


def alvos(local) -> dict:
    return local.eval_json(ALVOS_PHP)


def smoke(local, alvo: dict, contratos: dict) -> dict:
    """Roda os checks e devolve {nome: {"ok": bool, "detalhe": str}}."""
    r: dict[str, dict] = {}
    inicio = local.tamanho_log()

    for url in alvo["paginas"]:
        caminho = re.sub(r"^https?://[^/]+", "", url) or "/"
        status, corpo, _ = local.http(url + ("&" if "?" in url else "?") + "uonix_smoke=1")
        erro = bool(re.search(r"critical error|Fatal error", corpo, re.I))
        r[f"pagina {caminho}"] = {"ok": status == 200 and not erro, "detalhe": f"http {status}{' com erro fatal' if erro else ''}"}

    _, home, _ = local.http("/?uonix_smoke=1")
    for nome, padrao in MARCADORES_HOME:
        n = len(re.findall(padrao, home))
        r[f"home {nome}"] = {"ok": n > 0, "detalhe": f"{n} ocorrência(s)"}

    if alvo.get("produto"):
        jar = http.cookiejar.CookieJar()
        _, _, cab = local.http("/wp-json/wc/store/v1/cart", jar)
        nonce = next((v for k, v in cab.items() if k.lower() == "nonce"), "")
        status, corpo, _ = local.http("/wp-json/wc/store/v1/cart/add-item", jar,
                                      json.dumps({"id": alvo["produto"], "quantity": 1}).encode(),
                                      {"Nonce": nonce, "Content-Type": "application/json"})
        try:
            itens = json.loads(corpo).get("items_count")
        except ValueError:
            itens = None
        r["cotação: adicionar produto (Store API)"] = {"ok": status in (200, 201) and itens == 1,
                                                      "detalhe": f"http {status}, items_count={itens}"}

    tipos = sorted({t for c in contratos.values() for t in c.get("post_types", [])})
    rotas = sorted({t for c in contratos.values() for t in c.get("rotas_rest", [])})
    estado = local.eval_json(
        "$rotas = rest_get_server()->get_routes();"
        f"$t = {json.dumps(tipos)}; $r = {json.dumps(rotas)};"
        "echo '@@J' . wp_json_encode(array("
        "'tipos' => array_combine($t, array_map('post_type_exists', $t)) ?: new stdClass,"
        "'rotas' => array_combine($r, array_map(function ($x) use ($rotas) { return isset($rotas[$x]); }, $r)) ?: new stdClass,"
        "'wc' => defined('WC_VERSION') ? WC_VERSION : null,"
        "'wc_db' => get_option('woocommerce_db_version'))) . '@@J';")
    for t, ok in estado["tipos"].items():
        r[f"post type {t}"] = {"ok": bool(ok), "detalhe": "registrado" if ok else "AUSENTE"}
    for rota, ok in estado["rotas"].items():
        r[f"rota REST {rota}"] = {"ok": bool(ok), "detalhe": "registrada" if ok else "AUSENTE"}
    if estado.get("wc"):
        ok = str(estado.get("wc_db", "")).split("-")[0] == estado["wc"]
        r["banco do WooCommerce migrado"] = {"ok": ok, "detalhe": f"plugin {estado['wc']}, banco {estado.get('wc_db')}"}

    try:
        local.wp("core", "verify-checksums")
        r["núcleo: arquivos íntegros (checksums)"] = {"ok": True, "detalhe": "ok"}
    except RuntimeError as erro:
        r["núcleo: arquivos íntegros (checksums)"] = {"ok": False, "detalhe": str(erro)[-160:]}

    fatais = [l for l in local.log_desde(inicio).splitlines() if "PHP Fatal" in l]
    r["debug.log sem PHP Fatal novo"] = {"ok": not fatais, "detalhe": fatais[0][-200:] if fatais else "0"}
    return r


def comparar(base: dict, atual: dict) -> tuple[list[str], list[str]]:
    """(regressões, pré-existentes). Check ausente da base conta como novo vermelho, e
    check presente na base e ausente do atual conta como regressão."""
    regressoes, preexistentes = [], []
    for nome in sorted(base.keys() - atual.keys()):
        regressoes.append(f"{nome}: check sumiu da execução atual")
    for nome, res in atual.items():
        if res["ok"]:
            continue
        if base.get(nome, {"ok": True})["ok"]:
            regressoes.append(f"{nome}: {res['detalhe']}")
        else:
            preexistentes.append(f"{nome}: {res['detalhe']}")
    return regressoes, preexistentes


# --------------------------------------------------------------------------- #
# Alinhamento com produção
# --------------------------------------------------------------------------- #
def _estado_alvo(tipo: str, nome: str, status_prod: str) -> str | None:
    """Estado de ativação que o local deve ter, ou None se não se aplica."""
    if tipo == "plugin":
        return EXCECOES_ATIVACAO.get(nome, "active" if status_prod == "active" else "inactive")
    # Tema: só o ativo é alinhado; "parent" decorre do filho ativo.
    return "active" if status_prod == "active" else None


def alinhar(local, inventario: dict, ignorar: set[str] = frozenset()) -> list[str]:
    """Iguala versões e ativação às de produção.

    `ignorar` (camadas `propria` e `decisao_pendente`) não é alinhado por
    VERSÃO, porque não é atualizado pela esteira e pode não existir no
    wordpress.org. A ATIVAÇÃO é alinhada para todos os itens instalados, senão
    o smoke do ensaio não reflete produção (#419)."""
    acoes = []
    acoes += alinhar_nucleo(local, inventario)
    for tipo, chave in (("plugin", "plugins"), ("theme", "temas")):
        locais = {i["name"]: i for i in json.loads(local.wp(tipo, "list", "--fields=name,status,version", "--format=json"))}
        for prod in inventario.get(chave, []):
            nome, versao, status = prod["name"], prod.get("version", ""), prod.get("status", "")
            if status in {"must-use", "dropin"} or not versao:
                continue
            atual = locais.get(nome)
            if nome not in ignorar and (atual is None or atual.get("version") != versao):
                local.wp(tipo, "install", nome, f"--version={versao}", "--force")
                acoes.append(f"{tipo} {nome}: {atual.get('version') if atual else 'ausente'} -> {versao}")
                atual = {**(atual or {}), "version": versao, "status": (atual or {}).get("status", "inactive")}
            if atual is None:
                # Ignorado inativo e ausente não importa; ativo e ausente reprova na
                # verificação abaixo (#428).
                if _estado_alvo(tipo, nome, status) == "active":
                    acoes.append(f"{tipo} {nome}: ausente no local; ativação não alinhada")
                continue
            alvo = _estado_alvo(tipo, nome, status)
            ativo = atual.get("status") == "active"
            if alvo == "active" and not ativo:
                local.wp(tipo, "activate", nome)
                acoes.append(f"{tipo} {nome}: ativado")
            elif alvo == "inactive" and ativo:
                local.wp(tipo, "deactivate", nome)
                acoes.append(f"{tipo} {nome}: desativado")
    divergentes = verificar_alinhamento(local, inventario, ignorar)
    if divergentes:
        raise Falha("alinhamento incompleto: " + "; ".join(divergentes))
    return acoes


def _nucleo_prod(inventario: dict) -> str:
    """Versão do núcleo em produção, ou "" quando a leitura não a trouxe."""
    return next((i.get("version", "") for i in inventario.get("nucleo", []) if i.get("name") == "wordpress"), "")


def alinhar_nucleo(local, inventario: dict) -> list[str]:
    """Iguala os arquivos do núcleo local aos de produção (#448). O banco já vem do clone de
    produção; só os arquivos do container podem estar noutra versão, então não há update-db."""
    prod = _nucleo_prod(inventario)
    if not prod:
        return []
    atual = local.wp("core", "version").strip()
    if atual == prod:
        return []
    local.wp("core", "download", f"--version={prod}", "--force", "--skip-content", "--locale=" + local.locale())
    return [f"núcleo: {atual} -> {prod}"]


def verificar_alinhamento(local, inventario: dict, ignorar: set[str] = frozenset()) -> list[str]:
    divergentes = []
    prod_nucleo = _nucleo_prod(inventario)
    if prod_nucleo and local.wp("core", "version").strip() != prod_nucleo:
        divergentes.append(f"núcleo local {local.wp('core', 'version').strip()} != produção {prod_nucleo}")
    for tipo, chave in (("plugin", "plugins"), ("theme", "temas")):
        locais = {i["name"]: i for i in json.loads(local.wp(tipo, "list", "--fields=name,status,version", "--format=json"))}
        for prod in inventario.get(chave, []):
            nome = prod["name"]
            if prod.get("status") in {"must-use", "dropin"} or not prod.get("version"):
                continue
            atual = locais.get(nome)
            if atual is None:
                if nome not in ignorar:
                    divergentes.append(f"{nome} ausente no local")
                elif _estado_alvo(tipo, nome, prod.get("status", "")) == "active":
                    # Mesmo ignorado (tema próprio, por exemplo): o smoke rodaria sem ele,
                    # com outro tema ou plugin no lugar, e não refletiria produção (#428).
                    divergentes.append(f"{nome} ativo em produção e ausente no local")
                continue
            if nome not in ignorar and atual.get("version") != prod.get("version"):
                divergentes.append(f"{nome} versão local {atual.get('version')} != produção {prod.get('version')}")
            alvo = _estado_alvo(tipo, nome, prod.get("status", ""))
            if alvo is not None and (atual.get("status") == "active") != (alvo == "active"):
                divergentes.append(f"{nome} status local {atual.get('status')} != esperado {alvo}")
    return divergentes


# --------------------------------------------------------------------------- #
# Execução
# --------------------------------------------------------------------------- #
def etapas(plano: dict) -> list[tuple[str, list[dict]]]:
    lote = [i for i in plano["itens"] if i.get("aplicacao") == "lote"]
    criticos = [i for i in plano["itens"] if i.get("aplicacao") == "um_por_vez"]
    seq = [("lote: " + ", ".join(i["slug"] for i in lote), lote)] if lote else []
    return seq + [(i["slug"], [i]) for i in criticos]


def versao_instalada(local, tipo: str, slug: str) -> str:
    if tipo == "nucleo":
        return local.wp("core", "version").strip()
    comando = "theme" if tipo == "tema" else "plugin"
    lista = json.loads(local.wp(comando, "list", "--fields=name,version", "--format=json"))
    return next((i.get("version", "") for i in lista if i.get("name") == slug), "")


def atualizar_nucleo(local, para: str, relatorio: list[str]) -> None:
    """Atualiza o núcleo para a versão exata do lock e migra o banco, como o job de produção
    (remoto-aplicar.sh). Os checksums ficam no smoke, que os compara com a linha de base: um
    local já divergente por motivo alheio não pode reprovar a etapa à toa."""
    local.wp("core", "update", f"--version={para}", "--locale=" + local.locale(), "--force")
    local.wp("core", "update-db")
    relatorio.append("- `wp core update-db` executado")


def ambiente_jornada() -> dict[str, str]:
    """Só configuração de execução local; não propagar o .env de produção."""
    permitidas = {"PATH", "HOME", "TMPDIR", "TMP", "TEMP", "LANG", "LC_ALL", "LC_CTYPE",
                  "CHROME_BIN", "XDG_RUNTIME_DIR", "XDG_CONFIG_HOME", "CONTAINERS_CONF",
                  "CONTAINER_HOST", "CONTAINER_CONNECTION", "DOCKER_HOST"}
    return {chave: valor for chave, valor in os.environ.items() if chave in permitidas}


def jornada_cotacao(local, alvo: dict, saida: pathlib.Path, etapa: str) -> dict:
    """Jornada real isolada; o runner nunca recebe credenciais de produção."""
    if not alvo.get("produto"):
        raise Falha("jornada sem produto obrigatório")
    destino = saida / f"jornada-{etapa}"
    destino.mkdir(parents=True, exist_ok=True)
    comando = ["node", str(RAIZ / "scripts/plugins/jornada.mjs"),
               "--base-url", local.base, "--mailpit-url", os.environ.get("UONIX_MAILPIT_URL", "http://localhost:8025"),
               "--container", local.app, "--produto-id", str(alvo["produto"]),
               "--saida", str(destino)]
    with subprocess.Popen(comando, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          env=ambiente_jornada()) as processo:
        try:
            processo.communicate(timeout=240)
        except subprocess.TimeoutExpired:
            processo.terminate()
            try:
                processo.communicate(timeout=15)
            except subprocess.TimeoutExpired:
                processo.kill()
                processo.communicate()
            raise Falha("jornada excedeu o limite; conferir a limpeza antes de repetir") from None
    try:
        resultado = json.loads((destino / "relatorio.json").read_text())
    except (OSError, ValueError):
        raise Falha("jornada não produziu evidência estruturada; Node/Chrome disponíveis?") from None
    if not isinstance(resultado, dict):
        raise Falha("jornada devolveu evidência malformada")
    if processo.returncode != 0:
        resultado["ok"] = False
    return resultado


def codigo_servido(local) -> dict[str, str]:
    """O manifesto do código gerenciado que o contêiner serve agora. Leitura que falha, resposta cortada ou
    lista sem nenhum arquivo gerenciado levantam exceção: o ensaio nunca segue sem saber o que exercitou."""
    return fidelidade.ler_manifesto(fidelidade.extrair_manifesto(local.manifesto_servido()))


def ambiente_local(local) -> tuple[dict, str]:
    """PHP, WP-CLI e banco do contêiner. Só aviso: se não puder ser lido, devolve ({}, motivo) e o ensaio
    segue, porque o código gerenciado ainda é comparado."""
    try:
        return fidelidade.ler_ambiente(local.wp("eval", fidelidade.EVAL_AMBIENTE)), ""
    except Exception as erro:  # noqa: BLE001
        return {}, fidelidade.sanear(f"{type(erro).__name__}: {erro}")


def jornada_aprovada(resultado: dict) -> bool:
    """Não confiar apenas no exit code ou em um campo ok solto."""
    return (isinstance(resultado, dict) and resultado.get("versao") == 1
            and resultado.get("ok") is True and resultado.get("limpeza") is True
            and bool(re.fullmatch(r"uonix-jornada-[a-f0-9]{32}", str(resultado.get("run_id", ""))))
            and isinstance(resultado.get("notificacoes_habilitadas"), list)
            and bool(resultado["notificacoes_habilitadas"])
            and all(n in ("new_rfq", "customer_rfq") for n in resultado["notificacoes_habilitadas"])
            and isinstance(resultado.get("checks"), dict)
            and all(resultado["checks"].get(chave) is True for chave in ("cotacao", "lead", "notificacoes")))


def executar(local, plano: dict, inventario: dict, contratos: dict, verificar_contratos, saida: pathlib.Path,
             clonar=None, proprios: set[str] = frozenset(), invalidar_clone=None) -> int:
    relatorio = [f"# Ensaio local — {dt.datetime.now().isoformat(timespec='seconds')}", ""]
    notificacoes_base = None

    def fim(codigo: int, motivo: str) -> int:
        relatorio.extend(["", f"**Resultado: {motivo}** (saída {codigo})"])
        (saida / "relatorio.md").write_text("\n".join(relatorio) + "\n")
        print("\n".join(relatorio))
        return codigo

    def verificar_jornada(etapa: str) -> bool:
        nonlocal notificacoes_base
        try:
            resultado = jornada_cotacao(local, alvo, saida, etapa)
        except Exception as erro:  # dependência/erro operacional também fecha o gate
            resultado = {"ok": False, "detalhe": f"jornada indisponível ({type(erro).__name__})"}
        if not isinstance(resultado, dict):
            resultado = {"ok": False, "detalhe": "evidência da jornada malformada"}
        aprovado = jornada_aprovada(resultado)
        if aprovado:
            notificacoes = frozenset(resultado["notificacoes_habilitadas"])
            if notificacoes_base is None:
                notificacoes_base = notificacoes
            elif notificacoes != notificacoes_base:
                aprovado = False
                resultado["ok"] = False
                resultado["detalhe"] = "configuração de notificações RFQ mudou depois da linha de base"
        arquivo = f"jornada-{etapa}.json"
        (saida / arquivo).write_text(json.dumps(resultado, ensure_ascii=False, indent=1) + "\n")
        relatorio.append(f"- jornada vital ({etapa}): {'ok' if aprovado else 'REPROVADA'}; evidência: {arquivo}")
        if not aprovado:
            (saida / "jornada-falha.json").write_text(json.dumps(resultado, ensure_ascii=False, indent=1) + "\n")
            relatorio.append(f"  - {resultado.get('detalhe', 'evidência incompleta')}")
        return aprovado

    # Item cujo código não carrega no local não pode ir ao lock: o smoke nunca o
    # exercitaria. Hoje é o fluent-smtp, inativo no local por política e ativo
    # em produção, onde manda todo e-mail.
    ativos_prod = {p["name"] for p in inventario.get("plugins", []) if p.get("status") == "active"}
    itens, fora = [], list(plano["fora"])
    for i in plano["itens"]:
        if i["slug"] in EXCECOES_ATIVACAO and i["slug"] in ativos_prod:
            fora.append({**i, "motivo": "código não carrega no local (inativo por política); ensaiar à parte"})
        else:
            itens.append(i)
    plano = {**plano, "itens": itens, "fora": fora}

    if not plano["itens"]:
        relatorio.append("Nada a ensaiar.")
        relatorio += [f"- fora: {f['slug']} {f['de']} -> {f['para']}: {f['motivo']}" for f in plano["fora"]]
        return fim(0, "nada a ensaiar")

    try:
        if clonar:
            relatorio.append(f"- clone: {clonar()}")
        wpcli_local = local.preparar_wpcli()
        relatorio.append(f"- WP-CLI: {wpcli_local}")
        acoes = alinhar(local, inventario, proprios)
        relatorio.append(f"- alinhamento com produção: {len(acoes)} ação(ões)")
        relatorio += [f"  - {a}" for a in acoes]
        # P0-2: o que o contêiner serve, medido antes de qualquer atualização e de novo no fim.
        manifesto_ensaio = codigo_servido(local)
        relatorio.append(f"- código gerenciado servido: {len(manifesto_ensaio)} arquivos (sha256 {fidelidade.agregado(manifesto_ensaio)[:12]})")
        ambiente_ensaio, erro_ambiente = ambiente_local(local)
        if erro_ambiente:
            relatorio.append(f"- ambiente do ensaio não foi lido: {erro_ambiente}")
        tabelas = local.backup_banco(saida / "db-local-antes.sql.gz")
        relatorio.append(f"- backup do banco local: {tabelas} tabelas em {saida.name}/db-local-antes.sql.gz")
        alvo = alvos(local)
        base = smoke(local, alvo, contratos)
    except Exception as erro:  # noqa: BLE001 — qualquer falha aqui é de preparação
        return fim(30, f"falha de preparação: {type(erro).__name__}: {erro}")

    vermelhos_base = [f"{n}: {r['detalhe']}" for n, r in base.items() if not r["ok"]]
    relatorio += ["", f"## Linha de base: {len(base)} checks, {len(vermelhos_base)} já vermelhos"]
    relatorio += [f"- pré-existente: {v}" for v in vermelhos_base]
    (saida / "smoke-antes.json").write_text(json.dumps(base, ensure_ascii=False, indent=1))

    # A própria jornada cria registros. Invalidar o clone antes dela, inclusive
    # quando a baseline vital reprovar, e não só antes das migrações.
    if invalidar_clone:
        invalidar_clone()

    if not verificar_jornada("antes"):
        return fim(20, "jornada vital reprovada na linha de base")

    for numero_etapa, (nome_etapa, itens_etapa) in enumerate(etapas(plano), 1):
        relatorio += ["", f"## {nome_etapa}"]
        try:
            for i in itens_etapa:
                if i["tipo"] == "nucleo":
                    atualizar_nucleo(local, i["para"], relatorio)
                else:
                    local.wp("theme" if i["tipo"] == "tema" else "plugin", "update", i["slug"], f"--version={i['para']}")
                instalada = versao_instalada(local, i["tipo"], i["slug"])
                if instalada != i["para"]:
                    return fim(20, f"{i['slug']}: instalado {instalada or 'nada'}, esperado {i['para']}")
                relatorio.append(f"- {i['slug']} {i['de']} -> {i['para']}")
                if i["slug"] == "woocommerce":
                    local.wp("wc", "update")
                    relatorio.append("- `wp wc update` executado")
            com_contrato = [i["slug"] for i in itens_etapa if i["slug"] in contratos]
            if com_contrato:
                ok, detalhe = verificar_contratos(com_contrato)
                relatorio.append(f"- contratos ({', '.join(com_contrato)}): {'ok' if ok else 'QUEBRADO'}")
                if not ok:
                    relatorio += [f"  {l}" for l in detalhe.splitlines() if l.strip()]
                    return fim(20, f"contrato quebrado em {nome_etapa}")
            atual = smoke(local, alvo, contratos)
        except Exception as erro:  # noqa: BLE001 — um plugin que derruba o WP cai aqui
            return fim(20, f"falha em {nome_etapa}: {type(erro).__name__}: {erro}")
        regressoes, preexistentes = comparar(base, atual)
        relatorio.append(f"- smoke: {len(atual)} checks, {len(regressoes)} regressão(ões), {len(preexistentes)} pré-existente(s)")
        if regressoes:
            relatorio += [f"  - REGRESSÃO {r}" for r in regressoes]
            (saida / "smoke-falha.json").write_text(json.dumps(atual, ensure_ascii=False, indent=1))
            return fim(20, f"regressão depois de {nome_etapa}")

        if not verificar_jornada(f"etapa-{numero_etapa}"):
            return fim(20, f"jornada vital reprovada depois de {nome_etapa}")

    try:
        php_local = local.wp("eval", "echo PHP_VERSION;").strip()
        manifesto_fim = codigo_servido(local)
    except Exception as erro:  # noqa: BLE001
        return fim(20, f"falha ao fechar o ensaio: {erro}")
    if manifesto_fim != manifesto_ensaio:
        # Alguém editou o checkout (que o contêiner serve) no meio do ensaio: o que foi testado deixou de ser
        # uma coisa só. Vale como um ensaio sem prova.
        d = fidelidade.comparar(manifesto_ensaio, manifesto_fim)
        nomes = ", ".join((d["diferentes"] + d["so_ensaio"] + d["so_producao"])[:5])
        return fim(20, f"o código gerenciado servido pelo contêiner mudou durante o ensaio ({nomes}); refaça o ensaio com o checkout parado")
    fid = fidelidade.avaliar(manifesto_ensaio, ambiente_ensaio, inventario.get("producao"))
    relatorio += fidelidade.descrever(fid)
    lock = {
        "gerado_em": dt.datetime.now().isoformat(timespec="seconds"),
        "php_local": php_local,
        "wpcli_local": wpcli_local,
        "fidelidade": fid,
        "itens": [{k: i[k] for k in ("slug", "tipo", "de", "para", "camada", "aplicacao")} for i in plano["itens"]],
        "fora": [{k: f.get(k) for k in ("slug", "de", "para", "motivo")} for f in plano["fora"]],
        "resultado": "verde",
    }
    texto = json.dumps(lock, ensure_ascii=False, indent=1)
    lock["sha256"] = hashlib.sha256(texto.encode()).hexdigest()
    (saida / "lock.json").write_text(json.dumps(lock, ensure_ascii=False, indent=1) + "\n")
    relatorio += ["", f"Lock gravado: {saida.name}/lock.json (sha256 {lock['sha256'][:12]})"]
    relatorio += [f"- fora do ensaio: {f['slug']} {f['de']} -> {f['para']}: {f['motivo']}" for f in plano["fora"]]
    return fim(0, "verde")


# --------------------------------------------------------------------------- #
# Clone
# --------------------------------------------------------------------------- #
def clonar_producao(checkout: pathlib.Path, marcador: pathlib.Path, reusar: bool):
    def rodar() -> str:
        if reusar:
            try:
                m = json.loads(marcador.read_text())
                quando = dt.datetime.fromisoformat(m["concluido_em"])
            except (OSError, ValueError, KeyError):
                raise Falha(f"--reusar-clone sem marcador válido em {marcador}")
            if dt.datetime.now() - quando > VALIDADE_CLONE:
                raise Falha(f"clone de {m['concluido_em']} tem mais de 24 h; rode sem --reusar-clone")
            return f"reusado (backup {m.get('backup')}, {m['concluido_em']})"
        env = dict(os.environ, LOCAL_WP_CONTENT=str(checkout / "local/wp-content"),
                   LOCAL_COMPOSE_FILE=str(checkout / "local/compose.yml"),
                   LOCAL_BACKUP_ROOT=str(checkout / "backups/clone"))
        r = subprocess.run(["bash", str(RAIZ / "scripts/clone-environment.sh"), "--source=prod", "--target=local",
                            "--execute"], env=env, capture_output=True, text=True)
        (marcador.parent / "clone-ultimo.log").write_text(r.stdout + r.stderr)
        m = re.search(r"Clone concluído: prod -> local; backup: (\S+)", r.stdout)
        if r.returncode != 0 or not m:
            raise Falha(f"clone prod -> local falhou (exit {r.returncode}); ver {marcador.parent / 'clone-ultimo.log'}")
        marcador.write_text(json.dumps({"concluido_em": dt.datetime.now().isoformat(timespec="seconds"),
                                        "backup": m.group(1)}) + "\n")
        return f"executado (backup {m.group(1)})"
    return rodar


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--inventario", required=True, type=pathlib.Path)
    p.add_argument("--plano", required=True, type=pathlib.Path)
    p.add_argument("--checkout", required=True, type=pathlib.Path, help="checkout principal (local/, .env, backups/)")
    p.add_argument("--saida", required=True, type=pathlib.Path)
    p.add_argument("--reusar-clone", action="store_true")
    a = p.parse_args(argv)
    inventario = json.loads(a.inventario.read_text())
    plano = json.loads(a.plano.read_text())
    contratos = json.loads((RAIZ / "ops/plugins/contratos.json").read_text())["contratos"]
    a.saida.mkdir(parents=True, exist_ok=True)
    local = Local(a.checkout)

    def verificar_contratos(slugs: list[str]) -> tuple[bool, str]:
        r = subprocess.run([sys.executable, str(RAIZ / "scripts/plugins/contratos.py"), "verificar",
                            "--plugins-dir", str(local.wp_content / "plugins"),
                            "--temas-dir", str(local.wp_content / "themes"), *slugs], capture_output=True, text=True)
        return r.returncode == 0, r.stdout + r.stderr

    politica = json.loads((RAIZ / "ops/plugins/politica.json").read_text())
    # Fora do alinhamento por versão: código próprio (deploy) e decisao_pendente,
    # que não é atualizado pela esteira e pode não existir no wordpress.org.
    proprios = {n for c in ("plugins", "temas") for n, r in politica[c].items()
                if politica["camadas"][r["camada"]]["aplicacao"] == "nunca"}
    marcador = a.checkout / "tmp" / "plugins" / "ultimo-clone.json"
    marcador.parent.mkdir(parents=True, exist_ok=True)
    return executar(local, plano, inventario, contratos, verificar_contratos, a.saida,
                    clonar_producao(a.checkout, marcador, a.reusar_clone), proprios,
                    lambda: marcador.unlink(missing_ok=True))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
