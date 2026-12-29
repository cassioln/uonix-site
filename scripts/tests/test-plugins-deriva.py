#!/usr/bin/env python3
"""Detector de deriva (P0-1): produção não pode mudar de versão sem a esteira saber.

Em 2026-12-10 o WooCommerce de produção foi de 11.3.1 para 11.3.2 sozinho (atualização automática do
WordPress, causa não provada), com `auto_update=off` em todos os itens. O `inventario` só olhava o
interruptor do painel, então a guarda seguiu verde e a regra de ouro ("o que vai para produção é o que foi
ensaiado") deixou de valer sem aviso.

Aqui: a versão que os ativos públicos e o `<meta generator>` expõem (alarme sem SSH, não prova), a linha de
base do que a última aplicação deixou em produção, a comparação com o inventário lido por SSH e o
`--aceitar-deriva` que move a linha de base.

Sem rede (o servidor HTTP é local), sem Podman e sem SSH."""
from __future__ import annotations

import datetime as dt
import http.server
import json
import os
import pathlib
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time

RAIZ =pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "scripts" / "plugins"))
FIX = RAIZ / "scripts" / "tests" / "fixtures" / "versao-publica"
falhas: list[str] = []


def checar(cond: bool, msg: str) -> None:
    if not cond:
        falhas.append(msg)


try:
    import versao_publica  # noqa: E402
except ModuleNotFoundError:
    print("FAIL:\n  - scripts/plugins/versao_publica.py ainda não existe (P0-1)")
    sys.exit(1)

ACEITES_NOME = "deriva-aceita.json"
HOME = (FIX / "home.html").read_text()
COTACAO = (FIX / "cotacao.html").read_text()

# --------------------------------------------------------------------------- #
# 1. As páginas reais de produção (medidas em 2026-12-12; as versões foram conferidas por SSH no mesmo dia)
# --------------------------------------------------------------------------- #
REAIS = {
    "plugin:woocommerce": "11.3.2",
    "plugin:megamenu": "3.10.11",
    "plugin:kadence-blocks": "3.9.3",
    "plugin:fluentform": "6.2.18",
    "plugin:woocommerce-products-filter": "1.5.1",
    "plugin:google-site-kit": "1.193.0",
    "tema:kadence": "1.6.0.1",
    "nucleo:wordpress": "7.1.5",
}

# As duas armadilhas medidas têm de estar nas fixtures, senão o teste abaixo provaria menos do que diz:
# o slider mostra a versão do WordPress em ?ver= e o woo-rfq troca o ?ver= por um carimbo (mu-plugin 32).
checar("woocommerce-products-slider" in HOME and "ver=7.1.5" in HOME,
       "a fixture da home precisa conter o ?ver= do woocommerce-products-slider (é a versão do WordPress)")
checar("woo-rfq-for-woocommerce" in HOME and "ver=1796871176" in HOME,
       "a fixture da home precisa conter o ?ver= do woo-rfq (um carimbo, não a versão do plugin)")

lido = versao_publica.versoes_publicas([HOME, COTACAO])
checar(lido.get("versoes") == REAIS,
       f"as versões lidas das páginas reais deveriam ser exatamente as conferidas por SSH: {lido.get('versoes')}")
checar(lido.get("ambiguos") == {}, f"as páginas reais não têm ambiguidade: {lido.get('ambiguos')}")
for armadilha in ("plugin:woocommerce-products-slider", "plugin:woo-rfq-for-woocommerce"):
    checar(armadilha not in lido.get("versoes", {}),
           f"{armadilha} não pode virar sinal: o ?ver= dele não é a versão do plugin")

# A home sozinha não traz o filtro de produtos (só a cotação carrega os ativos dele): sem o item, e sem erro.
so_home = versao_publica.versoes_publicas([HOME])["versoes"]
checar("plugin:woocommerce-products-filter" not in so_home and so_home.get("plugin:fluentform") == "6.2.18",
       f"a home sozinha deveria ter o fluentform e não ter o filtro de produtos: {so_home}")

# --------------------------------------------------------------------------- #
# 2. Controle negativo: a divergência injetada aparece, e a ambiguidade não vira sinal
# --------------------------------------------------------------------------- #
# Todos os ativos do WooCommerce passam para 11.3.3 (os quatro formatos de ?ver= medidos).
subido = (HOME.replace("ver=wc-11.3.2", "ver=wc-11.3.3").replace("-wc.11.3.2", "-wc.11.3.3")
              .replace("ver=11.3.2", "ver=11.3.3"))
checar(subido != HOME, "o controle negativo precisa mudar a página (a troca não pegou)")
lido = versao_publica.versoes_publicas([subido, COTACAO.replace("11.3.2", "11.3.3")])
checar(lido["versoes"].get("plugin:woocommerce") == "11.3.3",
       f"com todos os ativos do WooCommerce em 11.3.3, a leitura deveria dizer 11.3.3: {lido['versoes'].get('plugin:woocommerce')}")

# Só uma parte dos ativos muda: a página não sabe dizer qual é a versão, e quem não sabe não alarma.
metade = HOME.replace("add-to-cart.min.js?ver=11.3.2", "add-to-cart.min.js?ver=11.3.3")
checar(metade != HOME, "o controle da ambiguidade precisa mudar a página")
lido = versao_publica.versoes_publicas([metade])
checar("plugin:woocommerce" not in lido["versoes"] and sorted(lido["ambiguos"].get("plugin:woocommerce", [])) == ["11.3.2", "11.3.3"],
       f"ativos do WooCommerce em versões diferentes deveriam virar ambiguidade, sem versão: {lido}")
# duas páginas que discordam entre si também são ambiguidade
lido = versao_publica.versoes_publicas([HOME, COTACAO.replace("ver=3.10.11", "ver=3.10.12")])
checar("plugin:megamenu" not in lido["versoes"] and sorted(lido["ambiguos"].get("plugin:megamenu", [])) == ["3.10.11", "3.10.12"],
       f"páginas que discordam sobre o megamenu deveriam virar ambiguidade: {lido}")

# --------------------------------------------------------------------------- #
# 3. Formas do HTML que o WordPress produz
# --------------------------------------------------------------------------- #
def pagina(*tags: str) -> str:
    return "<html><head>\n" + "\n".join(tags) + "\n</head><body></body></html>"


def css(slug: str, ver: str, tipo: str = "plugins", antes: str = "") -> str:
    return f"<link rel='stylesheet' href='https://x.test/wp-content/{tipo}/{slug}/a.css?{antes}ver={ver}' media='all' />"


def js(slug: str, ver: str, tipo: str = "plugins") -> str:
    return f'<script src="https://x.test/wp-content/{tipo}/{slug}/a.js?ver={ver}"></script>'


def so(tags: str) -> dict:
    return versao_publica.versoes_publicas([pagina(tags)])["versoes"]


checar(so(css("megamenu", "3.10.11")) == {"plugin:megamenu": "3.10.11"}, "aspas simples em <link> deveriam funcionar")
checar(so(js("megamenu", "3.10.11")) == {"plugin:megamenu": "3.10.11"}, "aspas duplas em <script> deveriam funcionar")
# o WordPress escapa o & dos parâmetros: &#038; (wp_enqueue) e &amp; (HTML puro)
checar(so(css("megamenu", "3.10.11", antes="a=1&#038;")) == {"plugin:megamenu": "3.10.11"}, "&#038; antes do ver= deveria funcionar")
checar(so(css("megamenu", "3.10.11", antes="a=1&amp;")) == {"plugin:megamenu": "3.10.11"}, "&amp; antes do ver= deveria funcionar")
checar(so("<link href='https://x.test/wp-content/plugins/megamenu/a.css?ver=3.10.11&other=1'>") == {"plugin:megamenu": "3.10.11"},
       "parâmetro depois do ver= não pode entrar na versão")
# tema pai; o filho é código próprio e não entra
checar(so(css("kadence", "1.6.0.1", tipo="themes")) == {"tema:kadence": "1.6.0.1"}, "o tema pai kadence deveria ser lido")
checar(so(css("kadence-child", "1.4.3.1768277389", tipo="themes")) == {}, "o tema filho é código próprio e não é sinal")
# plugin ou tema que não está na lista de confiáveis nunca vira sinal, nem com cara de versão
checar(so(css("pods", "3.3.1")) == {}, "plugin fora da lista de confiáveis não pode virar sinal")
# As duas armadilhas medidas ficam travadas pela LISTA, mesmo que o ?ver= delas tivesse cara de versão: o formato
# sozinho já descarta o carimbo do woo-rfq, mas é a lista que diz quem é confiável.
checar(so(css("woo-rfq-for-woocommerce", "2.4.20")) == {}, "woo-rfq não é confiável: o mu-plugin 32 troca o ?ver= dele")
checar(so(css("woocommerce-products-slider", "7.1.5")) == {}, "o slider publica a versão do WordPress no ?ver=, não a dele")
# formato que não é versão (carimbo, hash, número solto) é descartado
for lixo in ("1796871176", "f5cc68841eac09027e67", "abc", "", "11"):
    checar(so(css("megamenu", lixo)) == {}, f"?ver={lixo!r} não é versão e deveria ser descartado")
# o ?ver= de um item fora da pasta wp-content/plugins ou themes não conta
checar(so("<link href='https://x.test/wp-content/uploads/megamenu/a.css?ver=3.10.11'>") == {}, "uploads não é a pasta do plugin")
# sem ?ver=
checar(so("<link href='https://x.test/wp-content/plugins/megamenu/a.css'>") == {}, "ativo sem ?ver= não diz nada")
# A URL tem gramática própria: o parâmetro é `ver` (e não um nome que termina em `ver`), o fragmento e o espaço do fim não
# fazem parte da versão, e o WordPress escreve `ver` e os caminhos em minúsculas; outra grafia não é o parâmetro dele, e quem
# não sabe não alarma. Já `<LINK HREF=...>` é HTML válido (tags e atributos não diferenciam caixa) e continua valendo.
checar(so(css("megamenu", "3.10.11", antes="x")) == {}, "?xver= não é o parâmetro ver")
checar(so(css("megamenu", "3.10.11", antes="a=1&x")) == {}, "&xver= não é o parâmetro ver")
checar(so(css("megamenu", "3.10.11#fragmento")) == {"plugin:megamenu": "3.10.11"}, "o fragmento não faz parte da versão")
checar(so(css("megamenu", "3.10.11 ")) == {"plugin:megamenu": "3.10.11"}, "o espaço no fim da URL não faz parte da versão")
checar(so("<link href='https://x.test/wp-content/plugins/megamenu/a.css?VER=3.10.11'>") == {}, "VER= em maiúsculas não é o parâmetro do WordPress")
checar(so("<link href='https://x.test/WP-CONTENT/plugins/megamenu/a.css?ver=3.10.11'>") == {}, "caminho em maiúsculas não é o do WordPress")
checar(so("<link href='https://x.test/wp-content/plugins/MegaMenu/a.css?ver=3.10.11'>") == {}, "slug em maiúsculas não é o plugin (a pasta no Linux diferencia)")
# o caminho do ativo vem ANTES do `?`: uma URL de outro lugar que só cita o caminho na query não é o ativo do plugin
checar(so("<link href='https://x.test/a.css?ver=3.10.11&ref=/wp-content/plugins/megamenu/x.css'>") == {}, "o caminho do ativo dentro da query não conta")
checar(so("<link href='https://x.test/a.css?ref=/wp-content/plugins/megamenu/x.css&ver=3.10.11'>") == {}, "o caminho do ativo dentro da query não conta (ver= depois)")
checar(so("<LINK REL='stylesheet' HREF='https://x.test/wp-content/plugins/megamenu/a.css?ver=3.10.11'>") == {"plugin:megamenu": "3.10.11"},
       "tag e atributo em maiúsculas são HTML válido e deveriam ser lidos")
checar(so('<SCRIPT SRC="https://x.test/wp-content/plugins/megamenu/a.js?ver=3.10.11"></SCRIPT>') == {"plugin:megamenu": "3.10.11"}, "SCRIPT SRC em maiúsculas")
checar(so('<META NAME="generator" CONTENT="WordPress 7.1.5">') == {"nucleo:wordpress": "7.1.5"}, "META em maiúsculas")
# tag aninhada ou aberta duas vezes: cada `<` conta uma vez só, e o que vem depois do lixo ainda é lido
checar(so("<link <link href='https://x.test/wp-content/plugins/megamenu/a.css?ver=3.10.11'>") == {"plugin:megamenu": "3.10.11"},
       "tag aberta duas vezes: o atributo da tag que fecha deveria ser lido")
checar(so("<link href='https://x.test/wp-content/plugins/megamenu/a.css?ver=3.10.11'><link href='https://x.test/wp-content/plugins/fluentform/a.css?ver=6.2.18'>")
       == {"plugin:megamenu": "3.10.11", "plugin:fluentform": "6.2.18"}, "tags coladas: as duas deveriam ser lidas")

# WooCommerce: os quatro formatos medidos
for forma, esperado in (("11.3.2", "11.3.2"), ("wc-11.3.2", "11.3.2"), ("2.7.0-wc.11.3.2", "11.3.2"), ("4.0.3-wc.11.3.2", "11.3.2")):
    checar(so(js("woocommerce", forma)) == {"plugin:woocommerce": esperado}, f"WooCommerce ?ver={forma} deveria ser lido como {esperado}")
checar(so(js("woocommerce", "f5cc68841eac09027e67") + js("woocommerce", "11.3.2")) == {"plugin:woocommerce": "11.3.2"},
       "o hash dos blocos do WooCommerce deve ser ignorado quando há outro ativo com a versão")
checar(so(js("woocommerce", "f5cc68841eac09027e67")) == {}, "só hash, sem versão: nada a dizer")

# `\d` casa dígito de qualquer escrita em Unicode (٣.١٠.١١): a versão que o site publica e a do WP-CLI são ASCII, e o texto
# do site é dado não confiável, então um número escrito em outra escrita não vira versão (nem "igual" a uma de verdade).
checar(so(js("megamenu", "٣.١٠.١١")) == {}, "dígitos árabes no ?ver= não são versão")
checar(so('<meta name="generator" content="WordPress ٧.١.٥" />') == {}, "dígitos árabes no generator não são versão")
checar(so(js("woocommerce", "wc-١١.٣.٢")) == {} and so(js("woocommerce", "2.7.0-wc.١١.٣.٢")) == {}, "dígitos árabes no ?ver= do WooCommerce não são versão")
# o fim de linha na versão do ativo: o `$` deixaria passar "3.10.11\n" (um valor assim nem chega pela URL, mas o contrato é da regex)
checar(versao_publica._versao_do_ativo("megamenu", "plugins", "3.10.11\n") is None, "versão com \\n no fim não é versão")
checar(versao_publica._versao_do_ativo("woocommerce", "plugins", "wc-11.3.2\n") is None, "versão do WooCommerce com \\n no fim não é versão")

# <meta generator>: núcleo e Site Kit; atributos em qualquer ordem e qualquer aspas
checar(so('<meta name="generator" content="WordPress 7.1.5" />') == {"nucleo:wordpress": "7.1.5"}, "generator do WordPress")
checar(so("<meta content='WordPress 7.1.5' name='generator'>") == {"nucleo:wordpress": "7.1.5"}, "generator com atributos invertidos e aspas simples")
checar(so('<meta name="generator" content="Site Kit by Google 1.193.0" />') == {"plugin:google-site-kit": "1.193.0"}, "generator do Site Kit")
checar(so('<meta name="generator" content="Elementor 3.1.0" />') == {}, "generator de outro produto não é sinal")
# o espaço e a quebra de linha AO REDOR do texto do generator não atrapalham (o `.strip()` é deliberado); no meio, atrapalham
checar(so('<meta name="generator" content=" WordPress 7.1.5\n" />') == {"nucleo:wordpress": "7.1.5"}, "espaço e \\n ao redor do generator são tolerados")
checar(so('<meta name="generator" content=" Site Kit by Google 1.193.0\n" />') == {"plugin:google-site-kit": "1.193.0"}, "idem para o Site Kit")
checar(so('<meta name="generator" content="WordPress\n7.1.5" />') == {}, "quebra de linha no meio do generator não é versão")
# Versão que não é limpa (pré-lançamento, texto depois, componentes demais) não vira sinal: o WP-CLI diria "7.2-beta1" e
# lemos "7.2" por engano se o final não fosse exigido.
for gen in ("WordPress 7.2-beta1", "WordPress 7.1.5 beta", "WordPress 7.1.5-alpha", "WordPress 7.1.5.2.3.4", "Site Kit by Google 1.193.0-rc1"):
    checar(so(f'<meta name="generator" content="{gen}" />') == {}, f"generator {gen!r} não é uma versão limpa e não vira sinal")
checar(so('<meta name="generator" content="WordPress" />') == {}, "generator sem versão não é sinal")
checar(so('<meta name="description" content="WordPress 9.9.9" />') == {}, "só o meta generator vale")
lido = versao_publica.versoes_publicas([pagina('<meta name="generator" content="WordPress 7.1.5" />', '<meta name="generator" content="WordPress 7.1.4" />')])
checar("nucleo:wordpress" not in lido["versoes"] and "nucleo:wordpress" in lido["ambiguos"], f"dois generators que discordam são ambiguidade: {lido}")

# Desempenho: o HTML real de produção tem ~1 MB, e a página que o site devolve pode ser hostil. Cada caso hostil abaixo leva mais
# de 10 s com uma expressão regular quadrática (`<link\b[^>]*>` procurando um `>` que não existe, a partir de cada `<link`) e
# menos de 0,2 s com o leitor linear; o limite de 3 s dá folga para um runner lento sem deixar o quadrático passar.
def lido_em_menos_de(segundos: float, nome: str, html: str) -> dict:
    t0 = time.monotonic()
    lido = versao_publica.versoes_publicas([html])
    gasto = time.monotonic() - t0
    checar(gasto < segundos, f"{nome}: {len(html) // 1000} KB levaram {gasto:.1f}s (limite {segundos}s)")
    return lido


GRANDE = (HOME + "\n<p>texto</p>" * 20000) * 4
lido_grande = lido_em_menos_de(3, "HTML real repetido", GRANDE)
checar(lido_grande["versoes"].get("plugin:woocommerce") == "11.3.2", f"HTML grande deveria continuar sendo lido: {lido_grande}")
for nome_tag in ("link", "script", "meta"):
    lido_em_menos_de(3, f"{nome_tag} abrindo 100 mil vezes sem nunca fechar", f"<{nome_tag} " * 100000)
# O `str.find` de um único caractere é `memchr` e varre gigabytes por segundo, então um leitor que procura o `>` de novo
# a cada abertura só aparece com aberturas coladas (`<link<link<link`, 5 bytes cada) em número que a página real nunca tem:
# 600 mil delas são 3 MB (o maior corpo que a busca aceita) e custam mais de 10 s ao leitor que não para quando não há mais `>`.
lido_em_menos_de(3, "link colado 600 mil vezes, sem nenhum > à frente", "<link" * 600000)
# Com um único `>` no fim, o leitor que recomeça dentro da tag que acabou de ler (e não depois dela) copia e varre a tag
# inteira a cada abertura: 20 mil aberturas já levam mais de 10 s. O linear lê UMA tag de 120 KB.
lido_em_menos_de(3, "link aberto 20 mil vezes e um único > no fim", "<link " * 20000 + ">")
lido_em_menos_de(3, "uma tag com 20 mil caminhos de plugin no mesmo atributo", "<link href='" + "/wp-content/plugins/a/" * 20000 + "'>")
lido_em_menos_de(3, "uma tag com 20 mil caminhos de plugin e uma query", "<link href='" + "/wp-content/plugins/a/" * 20000 + "?x=1'>")
HOSTIL = ("<link href='https://x.test/wp-content/plugins/megamenu/" + "a/" * 20000 + "?" + "x=1&" * 30000 + "'>\n") * 5 \
         + "<script " + "src='x' " * 30000 + ">\n" + "<meta " * 30000 + "\n" + "<link " + "a" * 200000
lido_em_menos_de(3, "tags enormes, atributos repetidos e tags sem fechar", HOSTIL)
# Nada disso pode esconder o sinal que vem DEPOIS do lixo: o leitor linear segue em frente e acha a versão.
lido_depois = lido_em_menos_de(3, "lixo e depois um ativo de verdade", "<link " * 5000 + ">\n<link rel='stylesheet' href='https://x.test/wp-content/plugins/megamenu/a.css?ver=3.10.11'>")
checar(lido_depois["versoes"] == {"plugin:megamenu": "3.10.11"}, f"depois do lixo o ativo deveria ser lido: {lido_depois}")

# entrada vazia ou sem nada reconhecível: sem sinal, sem erro
checar(versao_publica.versoes_publicas([]) == {"versoes": {}, "ambiguos": {}}, "sem páginas, sem sinal")
checar(versao_publica.versoes_publicas(["", "<html></html>"]) == {"versoes": {}, "ambiguos": {}}, "páginas sem ativos, sem sinal")

# --------------------------------------------------------------------------- #
# 4. A busca HTTP: só GET anônimo nas duas páginas, e nenhuma leitura parcial
# --------------------------------------------------------------------------- #
os.environ["NO_PROXY"] = "127.0.0.1,localhost"
os.environ["no_proxy"] = "127.0.0.1,localhost"


class Servidor:
    """Servidor HTTP local de teste: rota -> (status, corpo, cabeçalhos); guarda tudo o que recebeu."""

    def __init__(self, rotas: dict, atraso: float = 0.0):
        recebidos: list[tuple[str, str, dict]] = []
        self.recebidos = recebidos

        class H(http.server.BaseHTTPRequestHandler):
            def responder(self):
                recebidos.append((self.command, self.path, dict(self.headers)))
                if atraso:
                    time.sleep(atraso)
                status, corpo, cab = rotas.get(self.path, (404, b"nao existe", {}))
                if self.command != "GET":
                    status, corpo, cab = 405, b"so GET", {}
                self.send_response(status)
                for k, v in cab.items():
                    self.send_header(k, v)
                self.send_header("Content-Length", str(len(corpo)))
                self.end_headers()
                self.wfile.write(corpo)

            def tratar(self):
                # O teste do tempo limite faz o cliente desistir ANTES de o servidor responder, de propósito: escrever numa conexão
                # que o cliente fechou é o esperado, não é erro, e o `socketserver` imprimiria um traceback no meio da saída.
                try:
                    self.responder()
                except (BrokenPipeError, ConnectionResetError):
                    pass

            do_GET = do_POST = do_PUT = do_DELETE = do_HEAD = do_OPTIONS = do_PATCH = tratar

            def log_message(self, *a):
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def __enter__(self):
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()


PAGINAS_OK = {"/": (200, HOME.encode(), {}), "/cotacao/": (200, COTACAO.encode(), {})}

with Servidor(PAGINAS_OK) as srv:
    paginas = versao_publica.buscar(srv.url)
    checar(paginas == [HOME, COTACAO], "buscar deveria devolver o HTML das duas páginas, na ordem")
    checar([(m, c) for m, c, _ in srv.recebidos] == [("GET", "/"), ("GET", "/cotacao/")],
           f"buscar deveria fazer só dois GET, em / e /cotacao/: {[(m, c) for m, c, _ in srv.recebidos]}")
    cab = {k.lower(): v for k, v in srv.recebidos[0][2].items()}
    checar(cab.get("user-agent", "").startswith("uonix-deriva/"), f"o User-Agent deveria ser genérico, uonix-deriva/N: {cab.get('user-agent')}")
    checar(not {"cookie", "authorization"} & set(cab), f"a busca é anônima, sem cookie nem credencial: {sorted(cab)}")
    checar(versao_publica.versoes_publicas(paginas)["versoes"] == REAIS, "o que a busca devolve passa pelo leitor e dá as versões reais")

with Servidor({**PAGINAS_OK, "/cotacao/": (404, b"", {})}) as srv:
    try:
        versao_publica.buscar(srv.url)
        falhas.append("página que dá 404 deveria levantar LeituraPublicaFalhou (a que faltou pode ser a que mostrava a versão nova)")
    except versao_publica.LeituraPublicaFalhou as erro:
        checar("/cotacao/" in str(erro) and "404" in str(erro), f"o erro deveria nomear a URL e o status: {erro}")
with Servidor({**PAGINAS_OK, "/": (500, b"erro", {})}) as srv:
    try:
        versao_publica.buscar(srv.url)
        falhas.append("página que dá 500 deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou:
        pass
with Servidor({**PAGINAS_OK, "/cotacao": (301, b"", {"Location": "/cotacao/"})}) as srv:
    checar(versao_publica.buscar(srv.url, caminhos=("/", "/cotacao"))[1] == COTACAO, "um redirecionamento do próprio site deveria ser seguido")
with Servidor(PAGINAS_OK) as srv:
    try:
        versao_publica.buscar(srv.url, limite=100)
        falhas.append("corpo maior que o limite deveria levantar LeituraPublicaFalhou, e não ser lido pela metade")
    except versao_publica.LeituraPublicaFalhou as erro:
        checar("limite" in str(erro).lower() or "passa de" in str(erro), f"o erro deveria dizer que passou do limite: {erro}")
with Servidor({"/": (200, b"\xff\xfe<link href='https://x.test/wp-content/plugins/megamenu/a.css?ver=3.10.11'>", {})}) as srv:
    try:
        checar(versao_publica.versoes_publicas(versao_publica.buscar(srv.url, caminhos=("/",)))["versoes"] == {"plugin:megamenu": "3.10.11"},
               "bytes inválidos em UTF-8 não podem derrubar a leitura")
    except Exception as erro:  # noqa: BLE001
        falhas.append(f"bytes inválidos em UTF-8 derrubaram a busca: {erro!r}")
with Servidor(PAGINAS_OK, atraso=1.5) as srv:
    inicio = time.monotonic()
    try:
        versao_publica.buscar(srv.url, timeout=0.3)
        falhas.append("servidor lento deveria estourar o tempo e levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou:
        checar(time.monotonic() - inicio < 1.2, "o tempo limite deveria valer por conexão e cortar antes de o servidor responder")
with Servidor(PAGINAS_OK) as srv:
    porta_fechada = srv.url
try:
    versao_publica.buscar(porta_fechada, timeout=2)
    falhas.append("conexão recusada deveria levantar LeituraPublicaFalhou")
except versao_publica.LeituraPublicaFalhou:
    pass
# Redirecionamento: o urllib seguiria um Location para ftp:// e abriria a conexão. Um socket que registra quem conecta prova
# que a busca nem tenta; o redirecionamento para file:// e o laço de redirecionamentos também têm de falhar, e rápido.
import socket  # noqa: E402

escuta = socket.socket()
escuta.bind(("127.0.0.1", 0))
escuta.listen(5)
escuta.settimeout(0.2)
conectaram: list[int] = []
parar = threading.Event()


def aceitar_e_registrar() -> None:
    while not parar.is_set():
        try:
            c, _ = escuta.accept()
        except OSError:
            continue
        conectaram.append(1)
        c.close()


threading.Thread(target=aceitar_e_registrar, daemon=True).start()
for destino in (f"ftp://127.0.0.1:{escuta.getsockname()[1]}/x", f"FTP://127.0.0.1:{escuta.getsockname()[1]}/x", "file:///etc/hosts", "gopher://127.0.0.1:1/"):
    with Servidor({"/": (302, b"", {"Location": destino})}) as srv:
        try:
            versao_publica.buscar(srv.url, caminhos=("/",), timeout=2)
            falhas.append(f"redirecionamento para {destino.split(':')[0]}:// deveria levantar LeituraPublicaFalhou")
        except versao_publica.LeituraPublicaFalhou:
            pass
time.sleep(0.5)
parar.set()
escuta.close()
checar(conectaram == [], f"a busca não pode nem tentar conectar em ftp:// por redirecionamento ({len(conectaram)} conexão(ões) chegaram ao socket)")
with Servidor({"/": (302, b"", {"Location": "/"})}) as srv:
    inicio = time.monotonic()
    try:
        versao_publica.buscar(srv.url, caminhos=("/",), timeout=2)
        falhas.append("laço de redirecionamentos deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou:
        checar(time.monotonic() - inicio < 5 and len(srv.recebidos) <= 12, f"o laço de redirecionamentos tem de parar cedo: {len(srv.recebidos)} pedidos")

# o urllib abriria file:// e ftp://: a busca só aceita http e https
for esquema in ("file:///etc/hosts", "ftp://127.0.0.1/", "javascript:alert(1)", "//uonix.com.br", "uonix.com.br", ""):
    try:
        versao_publica.buscar(esquema)
        falhas.append(f"{esquema!r}: só http e https são aceitos")
    except versao_publica.LeituraPublicaFalhou:
        pass


# Redirecionamento de https para http: a página passaria a ser lida numa conexão sem proteção no meio da cadeia, e quem estiver no
# caminho serviria uma página "verde" que cala o alarme. O de http para https é o que o site real faz (medido em 13/12:
# `http://uonix.com.br/` responde 301 para `https://uonix.com.br/`; o `https://` responde 200 sem Location). A decisão é de uma
# função só, e o teste a chama direto, com URLs absolutas (o urllib já resolve o `Location` relativo antes de chegar nela).
import urllib.error as _uerr  # noqa: E402
import urllib.request as _ureq  # noqa: E402

_so_http = versao_publica._SoHttp()


def _redirecionar(de: str, para: str):
    return _so_http.redirect_request(_ureq.Request(de), None, 301, "Moved Permanently", {}, para)


for de_, para_ in (("http://x.test/", "https://x.test/"), ("https://x.test/", "https://y.test/"), ("http://x.test/", "http://y.test/"),
                   ("HTTP://x.test/", "HTTPS://x.test/")):
    try:
        checar(_redirecionar(de_, para_).full_url == para_, f"controle: {de_} -> {para_} segue para o destino")
    except Exception as erro_:  # noqa: BLE001
        falhas.append(f"redirecionamento {de_} -> {para_} deveria ser seguido, e levantou {type(erro_).__name__}: {erro_}")
for de_, para_ in (("https://x.test/", "http://x.test/"), ("https://x.test/", "HTTP://y.test/"), ("HTTPS://x.test/", "http://x.test/")):
    try:
        _redirecionar(de_, para_)
        falhas.append(f"redirecionamento {de_} -> {para_} (de https para http) deveria ser recusado")
    except _uerr.HTTPError as erro_:
        checar("de https para http" in str(erro_), f"a recusa do rebaixamento diz o motivo: {erro_}")


class ServidorBruto:
    """Servidor de socket que responde BYTES prontos (o `http.server` sempre manda o `Content-Length` certo e nunca
    corta a resposta nem manda lixo). `respostas` é uma lista de bytes, uma por conexão; depois dela, a última se repete."""

    def __init__(self, respostas: list[bytes]):
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.sock.settimeout(0.2)
        self.respostas, self.parar, self.n = respostas, threading.Event(), 0
        self.url = f"http://127.0.0.1:{self.sock.getsockname()[1]}"

    def servir(self) -> None:
        while not self.parar.is_set():
            try:
                c, _ = self.sock.accept()
            except OSError:
                continue
            with c:
                c.settimeout(2)
                try:
                    c.recv(65536)
                    c.sendall(self.respostas[min(self.n, len(self.respostas) - 1)])
                except OSError:
                    pass
                self.n += 1

    def __enter__(self):
        threading.Thread(target=self.servir, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.parar.set()
        self.sock.close()


def http_(corpo: bytes, content_length: int | None = None, extra: bytes = b"") -> bytes:
    n = len(corpo) if content_length is None else content_length
    return b"HTTP/1.1 200 OK\r\nContent-Type: text/html\r\nContent-Length: " + str(n).encode() + b"\r\n" + extra + b"Connection: close\r\n\r\n" + corpo


PAGINA_CERTA = b'<meta name="generator" content="WordPress 7.1.5">'
# L1: a página chega CORTADA (Content-Length maior que o corpo). O `read()` do http.client devolve o que veio sem erro,
# e uma página cortada lida como completa dá "conferem" (saída 0) quando a página inteira daria alarme.
# L3: tudo o que o http.client levanta fora do OSError (chunked cortado, resposta que não é HTTP, porta que não é número)
# também é "a leitura falhou", e nunca um traceback.
for rotulo, bruto in (
    ("página cortada (Content-Length maior que o corpo)", http_(PAGINA_CERTA, content_length=len(PAGINA_CERTA) + 5000)),
    ("chunked cortado no meio de um bloco", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n10\r\n0123456789abcdef\r\n"),
    ("chunked sem o bloco final", b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n5\r\nhello\r\n"),
    ("lixo no lugar da resposta HTTP", b"ISSO NAO E HTTP\r\n\r\n"),
    ("status que não é número", b"HTTP/1.1 abc OK\r\nContent-Length: 0\r\n\r\n"),
    ("conexão fechada sem resposta", b""),
):
    with ServidorBruto([bruto]) as srv:
        try:
            lidas = versao_publica.buscar(srv.url, caminhos=("/",), timeout=3)
            falhas.append(f"{rotulo}: deveria levantar LeituraPublicaFalhou e leu {[len(x) for x in lidas]} bytes como se estivesse completa")
        except versao_publica.LeituraPublicaFalhou:
            pass
        except Exception as erro:  # noqa: BLE001
            falhas.append(f"{rotulo}: deveria levantar LeituraPublicaFalhou, e levantou {type(erro).__name__}: {str(erro)[:80]}")
with ServidorBruto([http_(PAGINA_CERTA)]) as srv:
    checar(versao_publica.buscar(srv.url, caminhos=("/",), timeout=3) == [PAGINA_CERTA.decode()], "controle: a página completa continua sendo lida")
# o corte também vale pela CLI: a saída é 2 (a comparação não aconteceu), e nunca 0 "conferem"
with ServidorBruto([http_(PAGINA_CERTA, content_length=len(PAGINA_CERTA) + 5000)]) as srv, tempfile.TemporaryDirectory() as tmp_c:
    r = subprocess.run([sys.executable, str(RAIZ / "scripts/plugins/deriva.py"), "publico", "--saidas", tmp_c, "--site", srv.url, "--timeout", "3"],
                       capture_output=True, text=True)
    checar(r.returncode == 2 and "Traceback" not in r.stderr, f"deriva.py publico com página cortada deveria sair 2 sem traceback (saiu {r.returncode}): {r.stdout[-120:]} {r.stderr[-120:]}")
# endereço com porta que não é número, e com `\n` no fim (o `$` do regex do endereço o aceitaria). `http://[::1` e `http://[` passam
# no regex e o `urllib.request.Request` os recusa com ValueError ("Invalid IPv6 URL"), que escapava porque a requisição era
# montada fora do `try`; `http://exemplo..invalido` falha na codificação do nome (UnicodeError, que é ValueError), sem consultar DNS.
for endereco in ("http://127.0.0.1:abc", "http://127.0.0.1:1\n", "http://127.0.0.1:1\r\n", "http://[::1", "http://[", "http://exemplo..invalido"):
    try:
        versao_publica.buscar(endereco, caminhos=("/",), timeout=2)
        falhas.append(f"endereço {endereco!r}: deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou as erro:
        if endereco.endswith(("\n", "\r\n")):
            checar("inválido" in str(erro), f"endereço {endereco!r}: a recusa deveria ser a do endereço inválido, antes de abrir conexão: {erro}")
    except Exception as erro:  # noqa: BLE001
        falhas.append(f"endereço {endereco!r}: deveria levantar LeituraPublicaFalhou, e levantou {type(erro).__name__}: {str(erro)[:80]}")

# A mensagem de erro vai para o terminal e para o relatório: UMA linha, sem controle e curta, qualquer que seja o endereço ou a
# resposta. O `Location` de um redirecionamento vem do site (dado não confiável) e entra na mensagem do HTTPError.
LOCATION_HOSTIL = "ftp://x.test/\x1b[31m" + "a" * 400
resposta_hostil = ("HTTP/1.1 302 Found\r\nLocation: " + LOCATION_HOSTIL + "\r\nContent-Length: 0\r\nConnection: close\r\n\r\n").encode()
with ServidorBruto([resposta_hostil]) as srv:
    try:
        versao_publica.buscar(srv.url, caminhos=("/",), timeout=3)
        falhas.append("redirecionamento para ftp:// deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou as erro:
        msg = str(erro)
        checar("ftp://x.test/" in msg, f"a mensagem deveria ser a do redirecionamento recusado: {msg[:120]!r}")
        checar(msg.isprintable() and len(msg) < 260, f"mensagem do erro de leitura: uma linha, sem controle e curta ({len(msg)} caracteres): {msg[:120]!r}")
for endereco in ("http://127.0.0.1:1\n", "http://x\x1b[31m" + "a" * 500 + " ", "x" * 5000):
    try:
        versao_publica.buscar(endereco, caminhos=("/",), timeout=2)
        falhas.append(f"endereço {endereco[:20]!r}: deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou as erro:
        msg = str(erro)
        checar("inválido" in msg and msg.isprintable() and len(msg) < 260, f"endereço inválido: uma linha, sem controle e curta ({len(msg)} caracteres): {msg[:100]!r}")

# L2 e L4: o texto do site é dado não confiável, e o leitor de HTML nunca levanta exceção
for rotulo, pagina, esperado in (
    ('<meta generator content="">', '<meta name="generator" content="">', {}),
    ("<meta generator content=''>", "<meta name='generator' content=''>", {}),
    ("<meta generator sem content", '<meta name="generator">', {}),
    ("referência numérica de 5000 dígitos", '<link href="/wp-content/plugins/megamenu/a.css?ver=&#' + "9" * 5000 + ';">', {}),
    ("referência hexadecimal de 5000 dígitos", '<link href="/wp-content/plugins/megamenu/a.css?ver=&#x' + "f" * 5000 + ';">', {}),
    ("referência fora do Unicode", '<link href="/wp-content/plugins/megamenu/a.css?ver=&#99999999;">', {}),
):
    try:
        lida = versao_publica.versoes_publicas([pagina])
        checar(lida == {"versoes": esperado, "ambiguos": {}}, f"{rotulo}: sem sinal e sem erro, e leu {lida}")
    except Exception as erro:  # noqa: BLE001
        falhas.append(f"{rotulo}: o leitor não pode levantar exceção, e levantou {type(erro).__name__}: {str(erro)[:80]}")
# uma referência ruim não leva junto o resto da página: o ativo seguinte continua sendo lido
junto = ('<link href="/wp-content/plugins/megamenu/a.css?ver=&#' + "9" * 5000 + ';">'
         '<link href="/wp-content/plugins/fluentform/b.css?ver=6.2.18">')
try:
    lida_junto = versao_publica.versoes_publicas([junto])["versoes"]
    checar(lida_junto == {"plugin:fluentform": "6.2.18"},
           f"um ativo com referência numérica absurda não pode derrubar a leitura dos outros: {lida_junto}")
except Exception as erro:  # noqa: BLE001
    falhas.append(f"um ativo com referência numérica absurda derrubou a leitura da página inteira: {type(erro).__name__}: {str(erro)[:80]}")

# --------------------------------------------------------------------------- #
# 5. A lista de confiáveis só tem nomes que existem na política (nome morto sai de lá)
# --------------------------------------------------------------------------- #
POLITICA = json.loads((RAIZ / "ops" / "plugins" / "politica.json").read_text())
chaves_possiveis = ({f"plugin:{s}" for s in versao_publica.PLUGINS_CONFIAVEIS} | {f"tema:{s}" for s in versao_publica.TEMAS_CONFIAVEIS}
                    | {c for _, c in versao_publica.GENERATORS})
for chave in sorted(chaves_possiveis):
    tipo, slug = chave.split(":")
    lista = {"plugin": "plugins", "tema": "temas", "nucleo": "nucleo"}[tipo]
    checar(slug in POLITICA[lista], f"{chave} está na lista de confiáveis, mas não existe na política")
checar(set(REAIS) <= chaves_possiveis, "toda chave medida em produção precisa estar entre as possíveis")

# --------------------------------------------------------------------------- #
# 6. A linha de base: o que a última aplicação deixou em produção, mais o que foi aceito depois
# --------------------------------------------------------------------------- #
try:
    import deriva  # noqa: E402
except ModuleNotFoundError:
    print("FAIL:\n  - scripts/plugins/deriva.py ainda não existe (P0-1)")
    sys.exit(1)

# O log do job traz a saída do WP-CLI antes do bloco final. No formato novo, um @@VERSAO fora do bloco é ruído
# (ou um plugin que imprimiu a marca): o `versoes_finais` só confia no que vem depois da última "== versões finais".
RUIDO = "Instalando o plugin...\nPlugin atualizado com sucesso.\n  site ok\n"
LOG_RUIDO = RUIDO + "@@VERSAO fantasma 9.9.9\n"


def log_novo(versoes: dict[str, str], status: str | None = "0") -> str:
    corpo = LOG_RUIDO + "== versões finais\n" + "".join(f"@@VERSAO {s} {v}\n" for s, v in versoes.items()) + "CONCLUÍDO (backup em /x)\n"
    return corpo + (f"@@STATUS={status}\n" if status is not None else "")


def log_antigo(versoes: dict[str, str], status: str | None = "0") -> str:
    corpo = RUIDO + "== versões finais\n" + "".join(f"  {s} {v}\n" for s, v in versoes.items()) + "CONCLUÍDO (backup em /x)\n"
    return corpo + (f"@@STATUS={status}\n" if status is not None else "")


def gravar(saidas: pathlib.Path, ensaio: str, stamp: str, texto: str) -> None:
    pasta = saidas / f"ensaio-{ensaio}"
    pasta.mkdir(parents=True, exist_ok=True)
    (pasta / f"aplicar-plugins-{stamp}.log").write_text(texto)


with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    # o histórico real de versões (nomes e versões de plugins são públicos): 25/11 deixou o WooCommerce em 11.3.1,
    # 30/11 o megamenu, 10/12 dez itens.
    gravar(S, "20261125-235012", "20261126-011733", log_novo({"woocommerce": "11.3.1", "kadence-blocks": "3.9.2", "wordpress-importer": "0.9.7"}))
    gravar(S, "20261130-220432", "20261130-224648", log_novo({"kadence": "1.6.0.1", "megamenu": "3.10.11", "wp-crontrol": "2.0.1"}))
    gravar(S, "20261210-004616", "20261210-024539", log_novo({"kadence-blocks": "3.9.3", "fluentform": "6.2.18", "google-site-kit": "1.193.0"}))
    base = deriva.carregar_base(S)
    esperado = {s: i["versao"] for s, i in base["itens"].items()}
    checar(esperado == {"woocommerce": "11.3.1", "kadence-blocks": "3.9.3", "wordpress-importer": "0.9.7", "kadence": "1.6.0.1",
                        "megamenu": "3.10.11", "wp-crontrol": "2.0.1", "fluentform": "6.2.18", "google-site-kit": "1.193.0"},
           f"a aplicação mais recente de cada item define o esperado: {esperado}")
    checar("fantasma" not in esperado, "um @@VERSAO fora do bloco final não é do job e não pode virar linha de base")
    checar(base["itens"]["kadence-blocks"]["origem"] == "aplicação plugins-20261210-024539",
           f"a origem deveria dizer qual aplicação definiu o esperado: {base['itens']['kadence-blocks']['origem']}")
    checar(base["aplicacoes"] == 3 and base["aceites"] == 0 and base["avisos"] == [], f"contagens e avisos: {base}")

    # nada de log: base vazia e sem erro
    vazio = S / "vazio"
    vazio.mkdir()
    checar(deriva.carregar_base(vazio)["itens"] == {}, "sem logs, a base é vazia")
    checar(deriva.carregar_base(S / "nao-existe")["itens"] == {}, "pasta que não existe: base vazia, sem erro")

with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "a", "20261001-000000", log_novo({"x-plugin": "1.0"}, status=None))          # sem @@STATUS: job cortado
    gravar(S, "b", "20261002-000000", log_novo({"y-plugin": "?"}))                         # versão que o job não leu
    gravar(S, "c", "20261003-000000", log_novo({"z-plugin": "1.0"}).replace("@@VERSAO z-plugin 1.0\n", "@@VERSAO z-plugin 1.0\n@@VERSAO z-plugin 2.0\n"))  # slug repetido
    gravar(S, "d", "20261004-000000", log_antigo({"antigo-plugin": "0.9"}))                # formato anterior ao #430
    gravar(S, "e", "20261005-000000", "Plugin atualizado.\n@@STATUS=30\n")                  # preflight recusou: sem bloco final
    (S / "ensaio-f").mkdir()
    (S / "ensaio-f" / "aplicar-sem-padrao.log").write_text(log_novo({"outro": "1.0"}))     # nome fora do padrão
    (S / "ensaio-f" / "aplicar-plugins-20261006-000000.txt").write_text(log_novo({"outro": "1.0"}))
    gravar(S, "g", "20261007-000000", log_novo({"grande": "1.0"}) + "x" * 100)
    # formato anterior ao #430 SEM @@STATUS: o bloco de versões não é protegido pelo relatório_email, e uma linha
    # cortada ("3.8" de "3.8.1") viraria a versão esperada. Só o filtro do @@STATUS segura isto.
    gravar(S, "h", "20261008-000000", log_antigo({"cortado": "3.8"}, status=None))
    (S / "ensaio-i").mkdir()
    (S / "ensaio-i" / "aplicar-plugins-ontem.log").write_text(log_novo({"ontem": "1.0"}))           # passa o glob, não o padrão
    (S / "ensaio-i" / "aplicar-plugins-20261399-000000.log").write_text(log_novo({"mes13": "1.0"}))  # padrão certo, data impossível
    base = deriva.carregar_base(S, limite_log=len(log_novo({"grande": "1.0"})) + 50)       # acima do limite: ignorado
    esperado = {s: i["versao"] for s, i in base["itens"].items()}
    checar(esperado == {"antigo-plugin": "0.9"},
           f"só log com @@STATUS, versão válida, sem slug repetido, dentro do limite e com nome do padrão vale: {esperado}")
    checar(any("grande" in a or "limite" in a for a in base["avisos"]), f"o log acima do limite deveria virar aviso: {base['avisos']}")
    # com @@STATUS e dentro do limite: b (versão "?"), c (slug repetido), d (antigo), e (preflight recusou); a e h são cortados, g passou do limite
    checar(base["aplicacoes"] == 4, f"só conta como aplicação o log que terminou (com @@STATUS) e coube no limite: {base['aplicacoes']}")

# --------------------------------------------------------------------------- #
# 7. Aceites: o que o Cassio reconheceu depois de uma aplicação vale; uma aplicação mais nova vale mais
# --------------------------------------------------------------------------- #
AGORA = dt.datetime(2026, 12, 12, 21, 0, 0)
INV_PROD = {
    "plugins": [
        {"name": "woocommerce", "status": "active", "version": "11.3.2", "update": "none", "update_version": "", "auto_update": "off"},
        {"name": "megamenu", "status": "active", "version": "3.10.11", "update": "none", "update_version": "", "auto_update": "off"},
        {"name": "fluentform", "status": "active", "version": "6.2.18", "update": "none", "update_version": "", "auto_update": "off"},
        {"name": "pods", "status": "active", "version": "3.3.1", "update": "none", "update_version": "", "auto_update": "off"},
        {"name": "uonix-core", "status": "must-use", "version": "", "update": "none", "update_version": "", "auto_update": "off"},
        {"name": "advanced-cache.php", "status": "dropin", "version": "", "update": "none", "update_version": "", "auto_update": "off"},
    ],
    "temas": [
        {"name": "kadence", "status": "parent", "version": "1.6.0.1", "update": "none", "update_version": "", "auto_update": "off"},
        {"name": "kadence-child", "status": "active", "version": "1.4.3.1768277389", "update": "none", "update_version": "", "auto_update": "off"},
    ],
    "nucleo": [{"name": "wordpress", "status": "active", "version": "7.1.5", "update": "none", "update_version": "", "auto_update": "off"}],
}


def montar_saidas(tmp: str) -> pathlib.Path:
    S = pathlib.Path(tmp)
    gravar(S, "20261125-235012", "20261126-011733", log_novo({"woocommerce": "11.3.1", "wordpress-importer": "0.9.7"}))
    gravar(S, "20261130-220432", "20261130-224648", log_novo({"kadence": "1.6.0.1", "megamenu": "3.10.11"}))
    gravar(S, "20261210-004616", "20261210-024539", log_novo({"fluentform": "6.2.18"}))
    return S


with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    r = deriva.comparar_inventario(base, INV_PROD, POLITICA)
    checar([(d["slug"], d["esperado"], d["atual"]) for d in r["derivas"]] == [("woocommerce", "11.3.1", "11.3.2")],
           f"o incidente de 10/12: o WooCommerce subiu sozinho e é a única deriva: {r['derivas']}")
    checar(r["derivas"][0]["origem"] == "aplicação plugins-20261126-011733" and r["derivas"][0]["tipo"] == "plugin",
           f"a deriva deveria dizer de onde vem o esperado e o tipo: {r['derivas'][0]}")
    checar(r["sem_base"] == ["pods", "wordpress"], f"sem linha de base: pods e o núcleo (nunca aplicados pela esteira), e não uonix-core, dropin nem kadence-child: {r['sem_base']}")
    checar(r["conferidos"] == 3, f"megamenu, fluentform e kadence conferem com a base: {r['conferidos']}")
    # controle negativo: versão igual não acusa
    igual = json.loads(json.dumps(INV_PROD))
    igual["plugins"][0]["version"] = "11.3.1"
    checar(deriva.comparar_inventario(base, igual, POLITICA)["derivas"] == [], "versão igual ao esperado não pode acusar")
    # controle positivo em item de camada diferente e em tema: injetar divergência em cada tipo
    for onde, nome, nova in (("plugins", "megamenu", "3.10.12"), ("temas", "kadence", "1.6.0.2"), ("plugins", "fluentform", "6.2.19")):
        div = json.loads(json.dumps(INV_PROD))
        for i in div[onde]:
            if i["name"] == nome:
                i["version"] = nova
        achou = [(d["slug"], d["atual"]) for d in deriva.comparar_inventario(base, div, POLITICA)["derivas"]]
        checar((nome, nova) in achou, f"divergência injetada em {nome} deveria aparecer: {achou}")
    # código próprio (camada propria) nunca é deriva: o deploy o publica e a esteira não o aplica. Mesmo com uma linha de base
    # forjada à mão e diferente da versão de produção, a camada o tira da comparação.
    com_base_propria = deriva.carregar_base(S)
    com_base_propria["itens"]["kadence-child"] = {"versao": "1.0", "origem": "teste", "quando": AGORA}
    checar(all(d["slug"] != "kadence-child" for d in deriva.comparar_inventario(com_base_propria, INV_PROD, POLITICA)["derivas"]),
           "o tema filho é código próprio (camada propria): fica fora da comparação, mesmo com uma linha de base diferente")
    # must-use e drop-in são ignorados, como no inventário
    mu = json.loads(json.dumps(INV_PROD))
    mu["plugins"][4]["version"] = "9.9"      # uonix-core, must-use
    mu["plugins"][5]["version"] = "3.1"      # advanced-cache.php, drop-in
    cmp_mu = deriva.comparar_inventario(base, mu, POLITICA)
    checar(not {"uonix-core", "advanced-cache.php"} & ({d["slug"] for d in cmp_mu["derivas"]} | set(cmp_mu["sem_base"])),
           f"must-use e drop-in não entram, nem como deriva nem como sem base, mesmo com versão: {cmp_mu}")
    # versão ilegível ou vazia no inventário: não vira deriva falsa
    vazia = json.loads(json.dumps(INV_PROD))
    vazia["plugins"][1]["version"] = ""
    checar(all(d["slug"] != "megamenu" for d in deriva.comparar_inventario(base, vazia, POLITICA)["derivas"]),
           "item sem versão no inventário é leitura incompleta, não deriva")

    # --- aceitar ---
    msgs = deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    checar(any("woocommerce" in m and "11.3.1" in m and "11.3.2" in m for m in msgs), f"a mensagem do aceite deveria mostrar de e para: {msgs}")
    arq = S / "deriva-aceita.json"
    dados = json.loads(arq.read_text())
    checar(dados["aceites"]["woocommerce"]["versao"] == "11.3.2" and dados["aceites"]["woocommerce"]["antes"] == "11.3.1"
           and dados["aceites"]["woocommerce"]["aceito_em"] == "2026-12-12T21:00:00Z" and dados["aceites"]["woocommerce"]["tipo"] == "plugin",
           f"o aceite grava versão, o esperado de antes, tipo e hora UTC: {dados}")
    base = deriva.carregar_base(S)
    checar(deriva.comparar_inventario(base, INV_PROD, POLITICA)["derivas"] == [], "depois de aceita, a deriva some")
    checar(base["itens"]["woocommerce"]["origem"].startswith("aceite de 2026-12-12") and base["aceites"] == 1, f"origem e contagem do aceite: {base['itens']['woocommerce']} {base['aceites']}")
    # o aceite vale só para a versão aceita: se mudar de novo, é deriva nova a partir do aceite
    subiu = json.loads(json.dumps(INV_PROD))
    subiu["plugins"][0]["version"] = "11.3.3"
    d = deriva.comparar_inventario(base, subiu, POLITICA)["derivas"]
    checar([(x["slug"], x["esperado"], x["atual"]) for x in d] == [("woocommerce", "11.3.2", "11.3.3")], f"nova subida depois do aceite: {d}")
    # aceitar de novo o que já confere: idempotente, sem regravar
    antes_txt = arq.read_text()
    msgs = deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA + dt.timedelta(hours=1))
    checar(any("já confere" in m for m in msgs) and arq.read_text() == antes_txt, f"aceitar o que confere não grava nada: {msgs}")
    # adoção: item que nunca passou pela esteira
    msgs = deriva.aceitar(S, INV_PROD, POLITICA, ["pods"], AGORA)
    checar(any("adotad" in m and "pods" in m and "3.3.1" in m for m in msgs), f"adoção de item sem linha de base: {msgs}")
    checar("pods" not in deriva.comparar_inventario(deriva.carregar_base(S), INV_PROD, POLITICA)["sem_base"], "item adotado deixa de estar sem linha de base")
    # uma aplicação posterior ao aceite define a nova base (a mais recente vence)
    gravar(S, "20261215-000000", "20261215-020000", log_novo({"woocommerce": "11.3.4"}))
    # `agora` fixo e posterior ao carimbo do log: sem ele valeria o relógio de quem roda o teste, e um log de "dezembro" ficaria
    # no futuro quando o teste rodasse antes de 15/12 (e seria ignorado de propósito: ver o bloco L8).
    b2 = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 20, 0, 0, 0))
    checar(b2["itens"]["woocommerce"]["versao"] == "11.3.4" and b2["itens"]["woocommerce"]["origem"] == "aplicação plugins-20261215-020000",
           f"aplicação mais nova que o aceite vence: {b2['itens']['woocommerce']}")
    # e o contrário: aceite mais novo que a aplicação vence (já visto acima com 12/12 contra 26/11)

with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    arq = S / "deriva-aceita.json"
    estado = lambda: sorted(p.name for p in S.iterdir())  # noqa: E731
    # tudo ou nada, e nada de lixo
    antes = estado()
    for slugs, trecho in ((["nao-existe"], "nao-existe"), (["woocommerce", "nao-existe"], "nao-existe"), (["kadence-child"], "kadence-child"),
                          (["uonix-core"], "uonix-core"), (["../etc"], "../etc"), (["WooCommerce"], "WooCommerce"), ([""], ""), ([], "")):
        try:
            deriva.aceitar(S, INV_PROD, POLITICA, slugs, AGORA)
            falhas.append(f"aceitar {slugs!r} deveria recusar")
        except deriva.DerivaInvalida as erro:
            checar(trecho in str(erro) or not trecho, f"o erro deveria citar {trecho!r}: {erro}")
    checar(estado() == antes and not arq.exists(), f"uma recusa não grava nada: {estado()}")
    # nome de item fora do padrão no inventário: nem aceito explicitamente, nem adotado pelo @sem-base, nem impresso cru
    estranho = json.loads(json.dumps(INV_PROD))
    for nome in ("Mixed Case", "x\nfalso: aceito", "a/b"):
        estranho["plugins"].append({"name": nome, "status": "active", "version": "1.0", "update": "none", "update_version": "", "auto_update": "off"})
    try:
        deriva.aceitar(S, estranho, POLITICA, ["Mixed Case"], AGORA)
        falhas.append("nome fora do padrão deveria ser recusado pelo aceite explícito")
    except deriva.DerivaInvalida as erro:
        checar("inválido" in str(erro), f"a recusa deveria dizer que o nome é inválido, e não que não existe: {erro}")
    msgs = deriva.aceitar(S, estranho, POLITICA, ["@sem-base"], AGORA)
    gravado = (S / "deriva-aceita.json").read_text() if (S / "deriva-aceita.json").exists() else ""
    checar(all("\n" not in m for m in msgs) and not any("Mixed" in m and "adotado" in m or "falso: aceito" in m and "adotado" in m for m in msgs),
           f"@sem-base não adota nome inválido, e cada mensagem é uma linha só: {msgs}")
    checar("Mixed" not in gravado and "falso" not in gravado and "a/b" not in gravado,
           f"nome inválido nunca vai para deriva-aceita.json: {gravado[:300]}")
    checar(sum("nome inválido" in m and "pulado" in m for m in msgs) == 3, f"cada nome inválido pulado é dito, sem derrubar o resto: {msgs}")
    (S / "deriva-aceita.json").unlink(missing_ok=True)
    # versão ilegível no inventário não pode ser aceita
    ruim = json.loads(json.dumps(INV_PROD))
    ruim["plugins"][0]["version"] = "11.3.2; rm -rf /"
    try:
        deriva.aceitar(S, ruim, POLITICA, ["woocommerce"], AGORA)
        falhas.append("versão que não parece versão não pode ser aceita")
    except deriva.DerivaInvalida:
        pass
    # arquivo de aceites ilegível: a base cai para as aplicações dos logs e avisa. Quem tinha só o aceite (a esteira nunca o
    # aplicou) volta a ficar sem linha de base e deixa de ser vigiado até ser adotado de novo: por isso o aviso é obrigatório.
    VALIDO = {"versao": "11.3.2", "aceito_em": "2026-12-12T21:00:00Z"}
    for conteudo in ("{ isto não é json", json.dumps({"aceites": [1, 2]}), json.dumps({"aceites": {"woocommerce": {"versao": "x; y"}}}),
                     json.dumps({"aceites": {"woocommerce": {**VALIDO, "versao": "x; y"}}}),          # só a versão é inválida
                     json.dumps({"aceites": {"woocommerce": VALIDO, "Mixed Case": VALIDO}}),         # um válido e um slug inválido
                     json.dumps({"aceites": {"woocommerce": {"versao": "11.3.2", "aceito_em": "ontem"}}}), "[]"):
        arq.write_text(conteudo)
        b = deriva.carregar_base(S)
        so_valido = "Mixed Case" in conteudo       # neste caso o item válido vale e o inválido é descartado, com aviso
        esperado_woo = "11.3.2" if so_valido else "11.3.1"
        checar(b["itens"]["woocommerce"]["versao"] == esperado_woo and "Mixed Case" not in b["itens"] and any("deriva-aceita.json" in a for a in b["avisos"]),
               f"aceites ilegíveis ({conteudo[:30]!r}) deveriam ser ignorados com aviso: {b['itens'].get('woocommerce')} {b['avisos']}")
    arq.unlink()
    # gravação atômica: nunca fica arquivo temporário para trás. O arquivo da trava (flock) é permanente por desenho: é o que o
    # kernel usa para fazer uma execução esperar a outra, e apagá-lo no fim abriria uma corrida entre quem espera e quem cria.
    deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    checar(sorted(p.name for p in S.iterdir() if "deriva" in p.name) == [deriva.TRAVA, "deriva-aceita.json"],
           f"depois de gravar só ficam os aceites e o arquivo da trava, nenhum temporário: {estado()}")
    checar(not any(n.endswith(".tmp") for n in estado()), f"sobrou arquivo temporário: {estado()}")

# --- o log de aplicação fica ao lado do lock aplicado, e o lock pode estar copiado fora de ensaio-*: vale na pasta de
#     saídas e em cada subpasta direta dela, e só aí ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    (S / "rodada-manual").mkdir()
    (S / "rodada-manual" / "aplicar-plugins-20261201-000000.log").write_text(log_novo({"x-plugin": "1.0"}))
    (S / "aplicar-plugins-20261202-000000.log").write_text(log_novo({"na-raiz": "2.0"}))
    fundo = S / "rodada-manual" / "mais-fundo"
    fundo.mkdir()
    (fundo / "aplicar-plugins-20261203-000000.log").write_text(log_novo({"fundo": "3.0"}))
    b = deriva.carregar_base(S)
    checar({k: v["versao"] for k, v in b["itens"].items()} == {"x-plugin": "1.0", "na-raiz": "2.0"},
           f"o log vale na raiz das saídas e em subpasta direta, e não em subpasta de subpasta: {sorted(b['itens'])}")

# --- @sem-base: adota de uma vez o que a esteira nunca aplicou, sem tocar em nenhuma deriva ---
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    msgs = deriva.aceitar(S, INV_PROD, POLITICA, ["@sem-base"], AGORA)
    adotados = sorted(m.split(" (")[0] for m in msgs if "adotado" in m)
    checar(adotados == ["pods", "wordpress"], f"@sem-base adota só quem não tem linha de base (pods e o núcleo): {msgs}")
    checar(all("woocommerce" not in m for m in msgs), f"@sem-base nunca mexe em item que tem base, mesmo derivado: {msgs}")
    depois = deriva.comparar_inventario(deriva.carregar_base(S), INV_PROD, POLITICA)
    checar([d["slug"] for d in depois["derivas"]] == ["woocommerce"] and depois["sem_base"] == [],
           f"a deriva do WooCommerce continua acusada e a lista de sem base esvazia: {depois}")
    msgs = deriva.aceitar(S, INV_PROD, POLITICA, ["@sem-base"], AGORA)
    checar(len(msgs) == 1 and "nenhum" in msgs[0].lower(), f"@sem-base de novo não tem o que adotar e não grava: {msgs}")
    msgs = deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce", "@sem-base"], AGORA)
    checar(any("esperado 11.3.1 → aceito 11.3.2" in m for m in msgs), f"@sem-base mistura com itens explícitos: {msgs}")
    ruim = json.loads(json.dumps(INV_PROD))
    ruim["plugins"][3]["version"] = "x; y"       # pods
    with tempfile.TemporaryDirectory() as tmp2:
        S2 = montar_saidas(tmp2)
        msgs = deriva.aceitar(S2, ruim, POLITICA, ["@sem-base"], AGORA)
        checar(any("pods" in m and "ilegível" in m for m in msgs) and [m for m in msgs if "adotado" in m and "wordpress" in m],
               f"@sem-base pula a versão ilegível, diz qual, e adota o resto: {msgs}")
        checar("pods" not in deriva.carregar_base(S2)["itens"], "o item de versão ilegível não vira linha de base")
    # item explícito inválido continua recusando tudo, inclusive o @sem-base da mesma chamada
    with tempfile.TemporaryDirectory() as tmp2:
        S2 = montar_saidas(tmp2)
        try:
            deriva.aceitar(S2, INV_PROD, POLITICA, ["nao-existe", "@sem-base"], AGORA)
            falhas.append("item explícito inválido junto de @sem-base deveria recusar tudo")
        except deriva.DerivaInvalida:
            checar(not (S2 / ACEITES_NOME).exists(), "a recusa não pode ter gravado o @sem-base")

# --- o relatório diz como aceitar ---
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    texto = "\n".join(deriva.linhas_inventario(deriva.comparar_inventario(base, INV_PROD, POLITICA), base))
    checar("--aceitar-deriva=woocommerce" in texto and "@sem-base" in texto and "Deriva de versão — 1" in texto,
           f"o relatório deveria trazer o comando para aceitar a deriva e a forma de adotar os sem base: {texto}")
    base_ok = deriva.carregar_base(S)
    texto = "\n".join(deriva.linhas_inventario(deriva.comparar_inventario(base_ok, inv_ok := json.loads(json.dumps(INV_PROD)) | {"plugins": [i for i in INV_PROD["plugins"] if i["name"] != "woocommerce"]}, POLITICA), base_ok))
    checar("Deriva de versão — 0" in texto and "- nenhuma" in texto, f"sem deriva, o relatório diz nenhuma: {texto}")

# --- nome vindo do WP-CLI de produção que não é um slug: nunca é comparado nem aparece cru no relatório ---
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    base["itens"]["Mixed Case"] = {"versao": "1.0", "origem": "teste", "quando": AGORA}
    base["itens"]["x\nfalso"] = {"versao": "1.0", "origem": "teste", "quando": AGORA}
    estranho = json.loads(json.dumps(INV_PROD))
    for nome in ("Mixed Case", "x\nfalso", "novo\nlinha"):
        estranho["plugins"].append({"name": nome, "status": "active", "version": "2.0", "update": "none", "update_version": "", "auto_update": "off"})
    cmp_e = deriva.comparar_inventario(base, estranho, POLITICA)
    texto = "\n".join(deriva.linhas_inventario(cmp_e, base))
    checar(all(d["slug"] in {"woocommerce"} for d in cmp_e["derivas"]) and "Mixed" not in str(cmp_e["sem_base"]) and "linha" not in str(cmp_e["sem_base"]),
           f"nome que não é slug não entra na comparação: {cmp_e}")
    checar("novo" not in texto and "falso" not in texto and "Mixed" not in texto, f"o relatório não imprime nome fora do padrão: {texto}")

# --- com UMA deriva e nenhum item conferindo, algo foi comparado: o aviso de "nada comparado" seria falso ---
BASE_UM = {"itens": {"woocommerce": {"versao": "11.3.1", "origem": "aplicação plugins-20261126-011733", "quando": AGORA}},
           "aplicacoes": 1, "aceites": 0, "avisos": []}
INV_UM = {"plugins": [{"name": "woocommerce", "status": "active", "version": "11.3.2", "update": "none", "update_version": "", "auto_update": "off"}]}
cmp_um = deriva.comparar_inventario(BASE_UM, INV_UM, POLITICA)
texto_um = "\n".join(deriva.linhas_inventario(cmp_um, BASE_UM))
checar(cmp_um["conferidos"] == 0 and len(cmp_um["derivas"]) == 1 and "nada foi comparado" not in texto_um and "nenhuma aplicação nem aceite" not in texto_um,
       f"uma deriva e zero conferidos: a deriva é a comparação, e o aviso de nada comparado ficaria falso: {texto_um}")
# e o contrário: base com itens, inventário sem nenhum deles em comum: nada foi comparado, e o relatório diz isso (e não "base vazia")
cmp_nada = deriva.comparar_inventario(BASE_UM, {"plugins": [{"name": "pods", "status": "active", "version": "3.3.1"}]}, POLITICA)
texto_nada = "\n".join(deriva.linhas_inventario(cmp_nada, BASE_UM))
checar("AVISO: nada foi comparado" in texto_nada and "nenhuma aplicação nem aceite" not in texto_nada, f"base sem item em comum: nada foi comparado: {texto_nada}")

# --- `$` casa antes de um \n no fim: o slug e a versão que vêm de produção (e o que é gravado no arquivo de aceites) não podem
#     terminar em quebra de linha, nem passar pelas regex como se estivessem limpos ---
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    inv_nl = json.loads(json.dumps(INV_PROD))
    inv_nl["plugins"][0]["version"] = "11.3.2\n"                       # woocommerce, com \n no fim
    cmp_nl = deriva.comparar_inventario(base, inv_nl, POLITICA)
    woo = [d for d in cmp_nl["derivas"] if d["slug"] == "woocommerce"]
    checar(len(woo) == 1 and "\n" not in woo[0]["atual"], f"versão com \\n no fim sai numa linha só: {woo}")
    try:
        deriva.aceitar(S, inv_nl, POLITICA, ["woocommerce"], AGORA)
        falhas.append("versão com \\n no fim não pode ser aceita: iria para o arquivo de aceites")
    except deriva.DerivaInvalida:
        pass
    checar(not (S / ACEITES_NOME).exists(), "a recusa não grava nada")
    for slug_nl in ("woocommerce\n", "pods\n"):
        try:
            deriva.aceitar(S, INV_PROD, POLITICA, [slug_nl], AGORA)
            falhas.append(f"slug {slug_nl!r} com \\n no fim deveria ser recusado")
        except deriva.DerivaInvalida:
            pass
    nome_nl = json.loads(json.dumps(INV_PROD))
    nome_nl["plugins"].append({"name": "novo-item\n", "status": "active", "version": "1.0", "update": "none", "update_version": "", "auto_update": "off"})
    msgs = deriva.aceitar(S, nome_nl, POLITICA, ["@sem-base"], AGORA)
    checar("novo-item" not in (S / ACEITES_NOME).read_text() and any("nome inválido" in m for m in msgs),
           f"nome com \\n no fim não é adotado pelo @sem-base: {msgs}")
    # um aceite gravado à mão com \n no fim da versão ou do slug não vale
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"woocommerce": {"versao": "11.3.2\n", "aceito_em": "2026-12-12T21:00:00Z"},
                                                         "pods\n": {"versao": "3.3.1", "aceito_em": "2026-12-12T21:00:00Z"}}}))
    b = deriva.carregar_base(S)
    checar(b["itens"]["woocommerce"]["versao"] == "11.3.1" and "pods\n" not in b["itens"] and len(b["avisos"]) == 2,
           f"aceite com \\n no fim é ignorado, com aviso: {b['itens'].get('woocommerce')} {b['avisos']}")

# --- inventário malformado (formato inesperado do WP-CLI ou JSON editado): erro claro e saída 2, nunca traceback (que sai 1,
#     fora do contrato 0/10/2) e nunca "nenhuma deriva": silêncio não é verde ---
ESTRUTURAIS = {
    "item que não é objeto": {"plugins": ["pods"]},
    "lista que é objeto": {"plugins": {"pods": 1}},
    "lista que é objeto vazio": {"plugins": {}},
    "lista que é nulo": {"plugins": None},
    "lista que é número": {"plugins": 5},
    "nome numérico": {"plugins": [{"name": 5, "status": "active", "version": "1.0"}]},
    "nome nulo": {"plugins": [{"name": None, "status": "active", "version": "1.0"}]},
    "estado em lista": {"plugins": [{"name": "pods", "status": ["active"], "version": "1.0"}]},
    "estado em objeto": {"plugins": [{"name": "pods", "status": {"a": 1}, "version": "1.0"}]},
    "estado numérico": {"plugins": [{"name": "pods", "status": 5, "version": "1.0"}]},
    "temas que não é lista": {"plugins": [], "temas": "kadence"},
    "inventário que não é objeto": ["pods"],
}
# O relatório do `inventario.py` também lê `update`, `update_version` e `auto_update`: com tipo errado ele levantava TypeError
# (traceback, saída 1) ao comparar `update` com um conjunto ou ao passar um número a uma expressão regular. O validador recusa
# esses campos quando existem e não são texto, e o inventário sai 2 com mensagem, sem traceback e sem "nenhuma deriva".
ESTRUTURAIS.update({
    "update em lista": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": ["available"]}]},
    "update em objeto": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": {"a": 1}}]},
    "update numérico": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": 1}]},
    "update_version numérico": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": "available", "update_version": 2}]},
    "update_version em lista": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update_version": ["2.0"]}]},
    "auto_update em lista": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "auto_update": ["on"]}]},
    "auto_update em objeto": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "auto_update": {"on": True}}]},
    "tema com update em lista": {"plugins": [], "temas": [{"name": "kadence", "status": "parent", "version": "1.6.0.1", "update": ["x"]}]},
    "núcleo com update em lista": {"plugins": [], "nucleo": [{"name": "wordpress", "status": "active", "version": "7.1.5", "update": ["x"]}]},
})
DE_VERSAO = {
    "versão numérica": {"plugins": [{"name": "pods", "status": "active", "version": 3}]},
    "versão nula": {"plugins": [{"name": "pods", "status": "active", "version": None}]},
    "versão lista": {"plugins": [{"name": "pods", "status": "active", "version": ["3"]}]},
}
# `version` que não é texto, com atualização disponível: é leitura incompleta (como já é sem a atualização) e não derruba o relatório,
# que comparava o major dessa versão e levantava TypeError. Já os campos que o relatório interpreta (`update`, `update_version`,
# `auto_update`) com tipo errado são formato que não se entendeu: o inventário é recusado, como os demais.
DE_VERSAO_COM_UPDATE = {
    "versão numérica com update": {"plugins": [{"name": "pods", "status": "active", "version": 3, "update": "available", "update_version": "4.0"}]},
    "versão nula com update": {"plugins": [{"name": "pods", "status": "active", "version": None, "update": "available", "update_version": "4.0"}]},
}
# Controle positivo, com a forma que o WP-CLI de produção de fato devolve. Medido em 1470 itens dos inventários guardados
# (07/10 a 12/12): `update` é texto ("none", "available") ou booleano falso (76 itens) e `auto_update` é texto ("off"). O
# validador não pode recusar o que é real, nem o booleano verdadeiro que o mesmo campo aceitaria.
LEGITIMOS = {
    "update booleano falso": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": False, "update_version": "", "auto_update": "off"}]},
    "update booleano verdadeiro": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": True, "update_version": "", "auto_update": "off"}]},
    "auto_update booleano falso": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": "none", "update_version": "", "auto_update": False}]},
    "auto_update booleano verdadeiro": {"plugins": [{"name": "pods", "status": "active", "version": "1.0", "update": "none", "update_version": "", "auto_update": True}]},
}
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    for nome, inv in LEGITIMOS.items():
        try:
            deriva.validar_inventario(inv)
            deriva.comparar_inventario(base, inv, POLITICA)
        except Exception as erro:  # noqa: BLE001
            falhas.append(f"inventário legítimo ({nome}) foi recusado: {type(erro).__name__}: {erro}")
    for nome, inv in ESTRUTURAIS.items():
        for fn, chamada in (("comparar_inventario", lambda i=inv: deriva.comparar_inventario(base, i, POLITICA)),
                            ("aceitar @sem-base", lambda i=inv: deriva.aceitar(S, i, POLITICA, ["@sem-base"], AGORA)),
                            ("aceitar pods", lambda i=inv: deriva.aceitar(S, i, POLITICA, ["pods"], AGORA)),
                            ("validar_inventario", lambda i=inv: deriva.validar_inventario(i))):
            try:
                chamada()
                falhas.append(f"{fn} com {nome} deveria levantar DerivaInvalida (e não devolver 'nenhuma deriva')")
            except deriva.DerivaInvalida as erro:
                checar("malformado" in str(erro), f"{fn} com {nome}: a mensagem deveria dizer que o inventário está malformado: {erro}")
            except Exception as erro:  # noqa: BLE001
                falhas.append(f"{fn} com {nome} levantou {type(erro).__name__} em vez de DerivaInvalida: {erro}")
    for nome, inv in DE_VERSAO.items():
        try:
            deriva.validar_inventario(inv)
            r = deriva.comparar_inventario(base, inv, POLITICA)
            checar(r["derivas"] == [], f"{nome}: versão que não é texto é leitura incompleta, não deriva: {r}")
            msgs = deriva.aceitar(S, inv, POLITICA, ["@sem-base"], AGORA)
            checar(any(m.startswith("pods: versão lida ilegível") for m in msgs), f"{nome}: @sem-base pula o item e diz por quê: {msgs}")
        except Exception as erro:  # noqa: BLE001
            falhas.append(f"{nome} levantou {type(erro).__name__}: {erro}")
        try:
            deriva.aceitar(S, inv, POLITICA, ["pods"], AGORA)
            falhas.append(f"{nome}: aceitar pods pelo nome, com versão que não é texto, deveria ser recusado")
        except deriva.DerivaInvalida:
            pass
        except Exception as erro:  # noqa: BLE001
            falhas.append(f"{nome}: aceitar pods levantou {type(erro).__name__} em vez de DerivaInvalida: {erro}")
    checar(not (S / ACEITES_NOME).exists(), "inventário malformado ou com versão ilegível não grava aceite")
    # inventário bem formado (e o vazio) passam
    deriva.validar_inventario(INV_PROD)
    deriva.validar_inventario({"plugins": [], "temas": [], "nucleo": []})
    deriva.validar_inventario({"plugins": []})

# o contrato de saída do script: 2 com mensagem, nunca traceback (que sai 1)
INVENTARIO_PY = RAIZ / "scripts" / "plugins" / "inventario.py"
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    arq = pathlib.Path(tmp) / "inv.json"
    for nome, inv in ESTRUTURAIS.items():
        arq.write_text(json.dumps(inv))
        r = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(arq), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
        checar(r.returncode == 2 and "Traceback" not in r.stderr + r.stdout and "ERRO" in r.stdout,
               f"inventario.py com {nome} deveria sair 2 com ERRO, sem traceback (rc={r.returncode}): {(r.stdout + r.stderr)[-300:]}")
    for nome, inv in LEGITIMOS.items():
        arq.write_text(json.dumps(inv))
        r = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(arq), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
        checar(r.returncode in (0, 10) and "Traceback" not in r.stderr + r.stdout and "pods" in r.stdout and "ERRO" not in r.stdout,
               f"inventario.py com {nome} (forma real do WP-CLI) deveria sair 0 ou 10 e listar o item (rc={r.returncode}): {(r.stdout + r.stderr)[-300:]}")
    for nome, inv in DE_VERSAO_COM_UPDATE.items():
        arq.write_text(json.dumps(inv))
        r = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(arq), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
        checar(r.returncode in (0, 10) and "Traceback" not in r.stderr + r.stdout and "pods" in r.stdout,
               f"inventario.py com {nome} deveria sair 0 ou 10 e listar o item, sem traceback (rc={r.returncode}): {(r.stdout + r.stderr)[-300:]}")
    # JSON aninhado fundo demais: no Python 3.9 a 3.12 o `json.loads` levanta RecursionError (medido); o 3.14 devolve o valor, e aí a
    # validação do inventário o recusa com mensagem. Nos dois casos a saída é 2, sem traceback.
    # Nos três leitores da esteira o resultado é o mesmo: erro com mensagem e saída 2, nunca traceback.
    fundo = "[" * 100000 + "]" * 100000
    arq.write_text(fundo)
    r = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(arq), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
    checar(r.returncode == 2 and "Traceback" not in r.stderr + r.stdout and "ERRO" in r.stdout,
           f"inventario.py com JSON aninhado fundo deveria sair 2 com ERRO, sem traceback (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")
    (S / ACEITES_NOME).write_text(fundo)
    b_fundo = deriva.carregar_base(S)
    checar(any(ACEITES_NOME in a for a in b_fundo["avisos"]), f"deriva-aceita.json aninhado fundo vira aviso, sem derrubar a leitura: {b_fundo['avisos']}")
    (S / ACEITES_NOME).unlink()
    r = subprocess.run([sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "aceitar", "--saidas", str(S), "--entrada", str(arq), "--slugs", "pods"],
                       capture_output=True, text=True, timeout=60)
    checar(r.returncode == 2 and "Traceback" not in r.stderr + r.stdout and "ERRO" in r.stdout,
           f"deriva.py aceitar com inventário aninhado fundo deveria sair 2 com ERRO, sem traceback (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")
    arq.write_text(json.dumps({"plugins": []}))
    arq.with_name("fundo.json").write_text(fundo)
    r = subprocess.run([sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "aceitar", "--saidas", str(S), "--entrada", str(arq), "--slugs", "pods", "--politica", str(arq.with_name("fundo.json"))],
                       capture_output=True, text=True, timeout=60)
    checar(r.returncode == 2 and "Traceback" not in r.stderr + r.stdout and "ERRO" in r.stdout,
           f"deriva.py aceitar com política aninhada funda deveria sair 2 com ERRO, sem traceback (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")
    # e o inventário bem formado continua saindo como antes: com o incidente de 10/12 (WooCommerce 11.3.2 contra 11.3.1), 10
    arq.write_text(json.dumps(INV_PROD))
    r = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(arq), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
    checar(r.returncode == 10 and "deriva: plugin woocommerce esperado 11.3.1, atual 11.3.2" in r.stdout,
           f"inventário bem formado continua saindo 10 com a deriva nomeada (rc={r.returncode}): {(r.stdout + r.stderr)[-300:]}")

# --- L6: um log que não é arquivo regular não pode pendurar a leitura (um FIFO nomeado como log bloquearia o `read_text()` para sempre) ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    os.mkfifo(S / "ensaio-ok" / "aplicar-plugins-20261202-120000.log")
    # Um link para um dispositivo também não é arquivo regular. /dev/null, e não /dev/zero: o `read_text()` do código sem
    # a guarda leria o /dev/zero sem fim (o `st_size` dele é 0, então o limite de tamanho não o pega) e inflaria a memória.
    (S / "ensaio-ok" / "aplicar-plugins-20261203-120000.log").symlink_to("/dev/null")
    resultado: dict = {}

    def ler_base() -> None:
        resultado["base"] = deriva.carregar_base(S)

    fio = threading.Thread(target=ler_base, daemon=True)
    fio.start()
    fio.join(8)
    if fio.is_alive():
        falhas.append("carregar_base travou num log que não é arquivo regular (FIFO): o inventário inteiro ficaria pendurado")
        try:  # destrava o leitor para o processo de teste poder terminar
            os.close(os.open(S / "ensaio-ok" / "aplicar-plugins-20261202-120000.log", os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        fio.join(3)
    else:
        b6 = resultado["base"]
        checar(b6["itens"].get("woocommerce", {}).get("versao") == "11.3.1" and b6["aplicacoes"] == 1,
               f"o log regular continua valendo, e o que não é arquivo regular não conta como aplicação: {b6['itens']} {b6['aplicacoes']}")
        checar(sum("não é arquivo regular" in a for a in b6["avisos"]) == 2, f"cada log que não é arquivo regular vira aviso: {b6['avisos']}")

# --- L6d: onde os logs são procurados e em que ordem. A pasta de saídas e cada subpasta DIRETA valem (a esteira aceita qualquer caminho de lock);
#     uma sub-subpasta não. No empate de data entre dois logs, vence o último lido (a pasta de saídas primeiro, depois as subpastas por nome).
#     Pasta que não existe, ou que é um arquivo, é "sem logs" e não é aviso; um nome de pasta com caractere fora do ASCII e um log com byte
#     que não é UTF-8 não derrubam a leitura. O limite dos logs vale também para o arquivo de aceites. ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    (S / "aplicar-plugins-20261201-120000.log").write_text(log_novo({"na-raiz": "1.0.0", "empate": "1.0.0"}))
    gravar(S, "b-segunda", "20261202-120000", log_novo({"na-subpasta": "2.0.0"}))
    gravar(S, "a-primeira", "20261202-120000", log_novo({"empate": "2.0.0"}))
    gravar(S, "b-segunda", "20261203-120000", log_novo({"empate": "3.0.0"}))
    fundo = S / "ensaio-fundo" / "mais-fundo"
    fundo.mkdir(parents=True)
    (fundo / "aplicar-plugins-20261204-120000.log").write_text(log_novo({"na-sub-subpasta": "9.9.9"}))
    gravar(S, "ação-ü", "20261205-120000", log_novo({"unicode": "4.0.0"}))
    b6d = deriva.carregar_base(S)
    checar(sorted(b6d["itens"]) == ["empate", "na-raiz", "na-subpasta", "unicode"] and b6d["aplicacoes"] == 5,
           f"a raiz e as subpastas diretas valem (e a sub-subpasta não): {sorted(b6d['itens'])} {b6d['aplicacoes']}")
    checar(b6d["itens"]["empate"]["versao"] == "3.0.0", f"o log mais novo vence, em qualquer pasta: {b6d['itens']['empate']}")
    checar(b6d["avisos"] == [], f"nada disso é aviso: {b6d['avisos']}")
    # empate exato de data: vence o último lido (a-primeira antes de b-segunda, pela ordem do nome)
    empate = pathlib.Path(tmp) / "empate"
    gravar(empate, "b", "20261210-120000", log_novo({"x": "2.0.0"}))
    gravar(empate, "a", "20261210-120000", log_novo({"x": "1.0.0"}))
    gravar(empate, "c", "20261210-120000", log_novo({"x": "3.0.0"}))
    checar(deriva.carregar_base(empate)["itens"]["x"]["versao"] == "3.0.0", "no empate de data entre logs de pastas diferentes, vence a última pasta na ordem do nome")
    # pasta inexistente, ou que é um arquivo: sem logs e sem aviso (o relatório já diz que nada foi lido)
    arquivo6d = pathlib.Path(tmp) / "um-arquivo"
    arquivo6d.write_text("x")
    for rotulo6d, alvo6d in (("pasta que não existe", pathlib.Path(tmp) / "nao-existe"), ("caminho que é um arquivo", arquivo6d)):
        b_ = deriva.carregar_base(alvo6d)
        checar(b_["itens"] == {} and b_["avisos"] == [], f"{rotulo6d}: base vazia, sem aviso e sem exceção: {b_}")
    # log com byte que não é UTF-8 (hook de terceiro que imprimiu latin-1): lê com substituição, e as linhas boas valem
    ruim6d = pathlib.Path(tmp) / "ruim"
    gravar(ruim6d, "x", "20261201-120000", "")
    (ruim6d / "ensaio-x" / "aplicar-plugins-20261201-120000.log").write_bytes(b"aviso do hook: caf\xe9\n" + log_novo({"woocommerce": "11.3.1"}).encode("utf-8"))
    checar(deriva.carregar_base(ruim6d)["itens"].get("woocommerce", {}).get("versao") == "11.3.1", "um byte que não é UTF-8 no log não derruba a leitura nem apaga as linhas boas")
    # o arquivo de aceites passa do limite do chamador: o mesmo limite dos logs
    pequeno6d = pathlib.Path(tmp) / "pequeno-limite"
    pequeno6d.mkdir()
    (pequeno6d / ACEITES_NOME).write_text(json.dumps({"aceites": {"pods": {"tipo": "plugin", "versao": "2.0.0", "antes": None, "aceito_em": "2026-12-04T10:00:00Z"}}}))
    checar(deriva.carregar_base(pequeno6d, agora=dt.datetime(2026, 12, 13))["aceites"] == 1, "controle: com o limite padrão, o aceite pequeno é lido")
    b_lim = deriva.carregar_base(pequeno6d, limite_log=50, agora=dt.datetime(2026, 12, 13))
    checar(b_lim["aceites"] == 0 and any(ACEITES_NOME in a and "acima do limite de 50 bytes" in a for a in b_lim["avisos"]),
           f"o limite que o chamador passa vale também para o arquivo de aceites: {b_lim['aceites']} {b_lim['avisos']}")

# --- L6e: a ordem da listagem é do código, não do sistema de arquivos. O APFS devolve as pastas em ordem alfabética, e o ext4 do CI não: sem o
#     `sorted`, o desempate de data entre logs de pastas diferentes dependeria de onde o teste roda. A listagem é entregue em ordem INVERTIDA. ---
with tempfile.TemporaryDirectory() as tmp:
    empate_o = pathlib.Path(tmp) / "empate-ordem"
    gravar(empate_o, "a", "20261210-120000", log_novo({"x": "1.0.0"}))
    gravar(empate_o, "b", "20261210-120000", log_novo({"x": "2.0.0"}))
    gravar(empate_o, "c", "20261210-120000", log_novo({"x": "3.0.0"}))

    class _ScandirInvertido:
        """O que o sistema de arquivos pode fazer: devolver a listagem em qualquer ordem. Aqui, a pior para o desempate."""
        def __init__(self, it) -> None:
            self._it = it

        def __enter__(self):
            return list(reversed(list(self._it.__enter__())))

        def __exit__(self, *args):
            return self._it.__exit__(*args)

    scandir_original = os.scandir
    os.scandir = lambda caminho: _ScandirInvertido(scandir_original(caminho))
    try:
        b6e = deriva.carregar_base(empate_o)
    finally:
        os.scandir = scandir_original
    checar(b6e["itens"]["x"]["versao"] == "3.0.0",
           f"com a listagem entregue em ordem invertida, o desempate de data continua pela ordem do nome (a última pasta vence): {b6e['itens']['x']['versao']}")

# --- L6f: o arquivo de aceites que não é UTF-8 (JSON é UTF-8) está corrompido, e não vale nem em parte. Com um decodificador que aceita qualquer
#     byte (latin-1), uma entrada válida ao lado do byte ruim passaria a valer, e o arquivo corrompido seria lido como se estivesse inteiro. ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    (S / ACEITES_NOME).write_bytes(b'{"aceites": {"pods": {"tipo": "plugin", "versao": "2.0.0", "antes": "caf\xe9", "aceito_em": "2026-12-04T10:00:00Z"}}}')
    b6f = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 13))
    checar(b6f["aceites"] == 0 and "pods" not in b6f["itens"] and any(ACEITES_NOME in a and "ilegível" in a and "UnicodeDecodeError" in a for a in b6f["avisos"]),
           f"um aceites com byte que não é UTF-8 não vale em parte nenhuma e vira aviso com o tipo do erro: {b6f['aceites']} {sorted(b6f['itens'])} {b6f['avisos']}")
    checar(b6f["itens"].get("woocommerce", {}).get("versao") == "11.3.1", "e o log continua valendo")

# --- L6a: uma PASTA com nome de log (ou de aceites) também não é arquivo regular, e o aviso diz isso, e não "ilegível (Is a directory)" ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    (S / "ensaio-ok" / "aplicar-plugins-20261204-120000.log").mkdir()
    (S / ACEITES_NOME).mkdir()
    b6a = deriva.carregar_base(S)
    checar(b6a["itens"].get("woocommerce", {}).get("versao") == "11.3.1" and b6a["aplicacoes"] == 1,
           f"o log regular continua valendo ao lado de uma pasta com nome de log: {b6a['itens']} {b6a['aplicacoes']}")
    checar(sum("não é arquivo regular" in a and "aplicar-plugins-20261204-120000.log" in a for a in b6a["avisos"]) == 1
           and sum("não é arquivo regular" in a and ACEITES_NOME in a for a in b6a["avisos"]) == 1
           and not any("Is a directory" in a for a in b6a["avisos"]),
           f"pasta com nome de log ou de aceites: o aviso diz 'não é arquivo regular' (e não o erro do sistema): {b6a['avisos']}")

# --- L6b: o arquivo de aceites tem as mesmas duas lacunas que o log tinha: um FIFO com o nome dele pendura a leitura (e, no `aceitar`, pendura
#     segurando a trava), e um arquivo enorme infla a memória antes de qualquer validação. Mesma regra do log: só arquivo regular, até o limite. ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    os.mkfifo(S / ACEITES_NOME)
    resultado6b: dict = {}

    def ler_base_6b() -> None:
        resultado6b["base"] = deriva.carregar_base(S)

    fio6b = threading.Thread(target=ler_base_6b, daemon=True)
    fio6b.start()
    fio6b.join(8)
    if fio6b.is_alive():
        falhas.append("carregar_base travou num deriva-aceita.json que é um FIFO: o inventário inteiro ficaria pendurado")
        try:  # destrava o leitor para o processo de teste poder terminar
            os.close(os.open(S / ACEITES_NOME, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        fio6b.join(3)
    else:
        b6b = resultado6b["base"]
        checar(b6b["itens"].get("woocommerce", {}).get("versao") == "11.3.1" and b6b["aceites"] == 0
               and any(ACEITES_NOME in a and "não é arquivo regular" in a for a in b6b["avisos"]),
               f"um aceites que não é arquivo regular vira aviso, e o log continua valendo: {b6b['itens']} {b6b['avisos']}")
    # o `aceitar` sobre o mesmo FIFO não pendura (e não segura a trava): conclui, substitui o arquivo e diz que o substituiu
    resultado6c: dict = {}

    def aceitar_6c() -> None:
        try:
            resultado6c["saida"] = deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
        except BaseException as erro_:  # noqa: BLE001
            resultado6c["erro"] = erro_

    fio6c = threading.Thread(target=aceitar_6c, daemon=True)
    fio6c.start()
    fio6c.join(8)
    if fio6c.is_alive():
        falhas.append("aceitar travou num deriva-aceita.json que é um FIFO")
        try:
            os.close(os.open(S / ACEITES_NOME, os.O_WRONLY | os.O_NONBLOCK))
        except OSError:
            pass
        fio6c.join(3)
    else:
        checar("erro" not in resultado6c and any("AVISO" in m and ACEITES_NOME in m for m in resultado6c.get("saida", [])),
               f"aceitar sobre um aceites que é FIFO conclui e avisa que o substituiu: {resultado6c}")
        checar(stat.S_ISREG(os.stat(S / ACEITES_NOME).st_mode) and "woocommerce" in json.loads((S / ACEITES_NOME).read_text())["aceites"],
               "depois do aceitar, o deriva-aceita.json é um arquivo regular com o aceite novo")

with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    # JSON válido e enorme (2,1 MB, acima do limite de 2 MB): não é lido, vira aviso, e o log continua valendo
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {}, "enchimento": "x" * 2_100_000}))
    b6d = deriva.carregar_base(S)
    checar(b6d["itens"].get("woocommerce", {}).get("versao") == "11.3.1" and b6d["aceites"] == 0
           and any(ACEITES_NOME in a and "acima do limite" in a for a in b6d["avisos"]),
           f"um aceites acima do limite não é lido: vira aviso, e o log continua valendo: {b6d['itens']} {b6d['avisos']}")
    # controle: o mesmo arquivo, um pouco abaixo do limite, é lido (o limite não pode recusar o que cabe)
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"pods": {"tipo": "plugin", "versao": "2.0.0", "antes": None, "aceito_em": "2026-12-04T10:00:00Z"}},
                                              "enchimento": "x" * 1_900_000}))
    b6e = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 13, 12, 0, 0))
    checar(b6e["aceites"] == 1 and b6e["itens"].get("pods", {}).get("versao") == "2.0.0" and b6e["avisos"] == [],
           f"controle: um aceites de 1,9 MB cabe no limite e é lido: {b6e['aceites']} {b6e['avisos']}")

# --- L6c: o limite de tamanho é da LEITURA, não do `fstat`: um arquivo que cresce depois dele (um log que ainda está sendo escrito) ou um sistema de
#     arquivos que informa tamanho 0 (/proc, alguns FUSE) passaria por um teste de tamanho prévio. Lê-se `limite + 1` bytes e recusa-se o que passa. ---
import tracemalloc  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    exato = pathlib.Path(tmp) / "exato.bin"
    exato.write_bytes(b"z" * 1000)
    mais_um = pathlib.Path(tmp) / "mais-um.bin"
    mais_um.write_bytes(b"z" * 1001)
    checar(deriva._ler_regular(exato, 1000) == (b"z" * 1000, ""), "o limite é exato: 1000 bytes cabem em 1000")
    dados_m1, motivo_m1 = deriva._ler_regular(mais_um, 1000)
    checar(dados_m1 == b"" and motivo_m1 == "acima do limite de 1000 bytes", f"1001 bytes não cabem em 1000, e nada do arquivo é devolvido: {dados_m1[:8]!r} {motivo_m1!r}")
    vazio6c = pathlib.Path(tmp) / "vazio.bin"
    vazio6c.write_bytes(b"")
    checar(deriva._ler_regular(vazio6c, 1000) == (b"", ""), "o arquivo vazio é regular, cabe e devolve vazio sem motivo")
    # a leitura de um arquivo grande não o carrega inteiro na memória: 64 MB esparsos (sem ocupar disco) contra um limite de 1 MB
    esparso = pathlib.Path(tmp) / "esparso.bin"
    with open(esparso, "wb") as f_:
        f_.truncate(64 * 1024 * 1024)
    tracemalloc.start()
    try:
        dados_e, motivo_e = deriva._ler_regular(esparso, 1024 * 1024)
        _, pico = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    checar(dados_e == b"" and motivo_e == "acima do limite de 1048576 bytes", f"o arquivo esparso de 64 MB é recusado pelo limite de 1 MB: {len(dados_e)} {motivo_e!r}")
    checar(pico < 8 * 1024 * 1024, f"a leitura do arquivo de 64 MB parou perto do limite de 1 MB, sem carregá-lo inteiro: pico de memória {pico / 1024 / 1024:.1f} MB")

# --- L10: `deriva.py publico --timeout`: o prazo tem de ser um número finito e maior que zero. `inf`, `1e999` e `1e308` passavam pelo `float()` e
#     estouravam no socket com OverflowError (medido em 3.14.5: "timestamp out of range for platform time_t"; em 3.9.20: "timestamp too large to
#     convert to C _PyTime_t"), que não é OSError nem ValueError: traceback e saída 1, fora do contrato 0/10/2. `nan` e `-1` já saíam 2 por acaso,
#     com a mensagem do urllib; `0` virava "Operation now in progress" (o socket não bloqueante). Os valores vêm da linha de comando, e a recusa
#     é a mesma para todos, antes de abrir qualquer conexão (o servidor de teste prova que ninguém foi chamado). ---
with Servidor(PAGINAS_OK) as srv_t, tempfile.TemporaryDirectory() as tmp_t:
    for valor in ("inf", "-inf", "1e999", "1e308", "nan", "-1", "0", "0.0", "-0.0", "abc", ""):
        r = subprocess.run([sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "publico", "--saidas", tmp_t, "--site", srv_t.url, "--timeout", valor],
                           capture_output=True, text=True, timeout=60)
        checar(r.returncode == 2 and "Traceback" not in r.stderr and "timeout" in (r.stdout + r.stderr).lower(),
               f"--timeout {valor!r} deveria sair 2 dizendo que o prazo é inválido, sem traceback (saiu {r.returncode}): {(r.stdout + r.stderr)[-200:]!r}")
    checar(srv_t.recebidos == [], f"o prazo inválido é recusado ANTES de qualquer conexão: {srv_t.recebidos}")
    # controle positivo: um prazo comum e a fronteira de baixo (1e-3) seguem funcionando, e a leitura acontece
    for valor in ("30", "2.5", "0.001"):
        r = subprocess.run([sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "publico", "--saidas", tmp_t, "--site", srv_t.url, "--timeout", valor],
                           capture_output=True, text=True, timeout=60)
        checar("Traceback" not in r.stderr and r.returncode in (0, 2, 10) and "prazo" not in r.stdout.lower(),
               f"controle: --timeout {valor} é um prazo válido e não pode ser recusado como inválido (saiu {r.returncode}): {(r.stdout + r.stderr)[-200:]!r}")
# `buscar` chamada direto (outro código pode chamá-la sem passar pelo argparse): o mesmo prazo é recusado ali com LeituraPublicaFalhou, e nunca OverflowError
for valor in (float("inf"), float("-inf"), float("nan"), 1e999, 1e308, 0.0, -1.0):
    try:
        versao_publica.buscar("http://127.0.0.1:1", caminhos=("/",), timeout=valor)
        falhas.append(f"buscar(timeout={valor!r}) deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou as erro_:
        checar("prazo" in str(erro_).lower() or "timeout" in str(erro_).lower(), f"a recusa do prazo {valor!r} diz o que está errado: {erro_}")
    except Exception as erro_:  # noqa: BLE001
        falhas.append(f"buscar(timeout={valor!r}) deveria levantar LeituraPublicaFalhou, e levantou {type(erro_).__name__}: {str(erro_)[:80]}")

# --- L11: uma página de 0 bytes (200 sem corpo, ou 204) não é página: some da comparação sem aviso, e o item que só aquela página mostra
#     (o filtro de produtos está em `/cotacao/`) deixa de ser vigiado enquanto a saída continua 0 ("7 de 7 conferem"). Silêncio não é verde. ---
for rotulo, rota in (("200 sem corpo", (200, b"", {})), ("204", (204, b"", {}))):
    with Servidor({**PAGINAS_OK, "/cotacao/": rota}) as srv_v:
        try:
            lidas = versao_publica.buscar(srv_v.url)
            falhas.append(f"página vazia ({rotulo}) deveria levantar LeituraPublicaFalhou, e leu {[len(x) for x in lidas]} bytes")
        except versao_publica.LeituraPublicaFalhou as erro_:
            checar("cotacao" in str(erro_) and "vazi" in str(erro_).lower(), f"a recusa da página vazia ({rotulo}) nomeia a página e diz que veio vazia: {erro_}")
        except Exception as erro_:  # noqa: BLE001
            falhas.append(f"página vazia ({rotulo}): deveria levantar LeituraPublicaFalhou, e levantou {type(erro_).__name__}: {str(erro_)[:80]}")
        with tempfile.TemporaryDirectory() as tmp_v:
            r = subprocess.run([sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "publico", "--saidas", tmp_v, "--site", srv_v.url, "--timeout", "3"],
                               capture_output=True, text=True, timeout=60)
            checar(r.returncode == 2 and "Traceback" not in r.stderr and "vazi" in r.stdout.lower(),
                   f"CLI com a página vazia ({rotulo}) deveria sair 2 dizendo que veio vazia (saiu {r.returncode}): {r.stdout[-200:]!r} {r.stderr[-120:]!r}")
with Servidor(PAGINAS_OK) as srv_v:
    checar(versao_publica.buscar(srv_v.url) == [HOME, COTACAO], "controle: as duas páginas com corpo continuam sendo lidas")

# --- L9: pasta de saídas (ou subpasta, onde ficam os logs) que não se lê. A afirmação é "o que é ignorado por ilegibilidade vira aviso, nunca
#     silêncio": o `glob` engoliu o erro de permissão nas quatro versões medidas, 3.9, 3.11, 3.12 e 3.14 (a base "sem nenhuma aplicação" passava por saúde), e o `exists()` e o
#     `is_dir()` de um filho da pasta sem travessia levantavam PermissionError no 3.9 a 3.12 (traceback, saída 1, fora do contrato 0/10/2).
#     O aviso é UM só, com a contagem, mesmo com várias pastas. ---
if os.geteuid() == 0:
    print("SKIP: pasta ilegível: o root lê qualquer pasta, e esta parte do teste não provaria nada")
else:
    def base_sem_excecao(pasta: pathlib.Path) -> tuple[dict | None, BaseException | None]:
        try:
            return deriva.carregar_base(pasta), None
        except Exception as erro_:  # noqa: BLE001 - o que importa é o que escapou
            return None, erro_

    def pastas_ilegiveis(avisos_: list[str]) -> list[str]:
        return [a for a in avisos_ if "pasta" in a and "ilegível" in a and "não conta" in a]

    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp)
        gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        gravar(S, "fechado", "20261202-120000", log_novo({"megamenu": "3.10.11"}))
        gravar(S, "fechado2", "20261203-120000", log_novo({"fluentform": "6.2.18"}))
        (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"pods": {"tipo": "plugin", "versao": "2.0.0", "antes": None, "aceito_em": "2026-12-04T10:00:00Z"}}}))
        # controle positivo: com tudo legível, os três logs e o aceite valem e não há aviso nenhum
        b9, e9 = base_sem_excecao(S)
        checar(e9 is None and sorted(b9["itens"]) == ["fluentform", "megamenu", "pods", "woocommerce"] and b9["avisos"] == [],
               f"controle: com tudo legível, os logs e o aceite valem e não há aviso ({e9!r}): {b9 and (sorted(b9['itens']), b9['avisos'])}")
        # (a) duas subpastas sem leitura: o que está nas outras vale, e um aviso só diz quantas e quais
        (S / "ensaio-fechado").chmod(0)
        (S / "ensaio-fechado2").chmod(0)
        inv9 = S / "inv9.json"      # na pasta de saídas: não é pasta e não casa com o padrão de log, então a leitura da base o ignora
        inv9.write_text(json.dumps(INV_PROD))
        try:
            b9, e9 = base_sem_excecao(S)
            cli9 = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(inv9), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
        finally:
            (S / "ensaio-fechado").chmod(0o755)
            (S / "ensaio-fechado2").chmod(0o755)
        checar(e9 is None, f"duas subpastas sem leitura não podem levantar exceção: {e9!r}")
        if e9 is None:
            checar(sorted(b9["itens"]) == ["pods", "woocommerce"] and b9["aplicacoes"] == 1,
                   f"o que está nas pastas legíveis e o aceite continuam valendo: {sorted(b9['itens'])} {b9['aplicacoes']}")
            ilegiveis9 = pastas_ilegiveis(b9["avisos"])
            checar(len(ilegiveis9) == 1 and "2 pasta(s)" in ilegiveis9[0] and "ensaio-fechado" in ilegiveis9[0] and "ensaio-fechado2" in ilegiveis9[0]
                   and "PermissionError" in ilegiveis9[0] and "\n" not in ilegiveis9[0],
                   f"as subpastas sem leitura viram UM aviso, com a contagem, os nomes e o erro: {b9['avisos']}")
        # o inventário (a CLI, em Python 3.9 e 3.14 o mesmo contrato) mostra o aviso ao operador e não sai com traceback
        checar(cli9 is not None and cli9.returncode == 10 and "AVISO" in cli9.stdout and "ensaio-fechado" in cli9.stdout and "Traceback" not in cli9.stdout + cli9.stderr,
               f"inventario.py com subpasta sem leitura avisa e segue o contrato (rc={cli9 and cli9.returncode}): {cli9 and (cli9.stdout + cli9.stderr)[-300:]}")
        # controle: devolvidas as permissões, o mesmo caminho volta a ler os três logs e sem aviso
        b9, e9 = base_sem_excecao(S)
        checar(e9 is None and b9["aplicacoes"] == 3 and pastas_ilegiveis(b9["avisos"]) == [], f"controle: com as permissões de volta não há aviso e os 3 logs valem: {b9 and (b9['aplicacoes'], b9['avisos'])}")

    # (b) a própria pasta de saídas sem leitura (chmod 0): base vazia com aviso, nunca exceção (o `exists()` do 3.9 levantava PermissionError)
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp) / "saidas"
        gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        (S / ACEITES_NOME).write_text(json.dumps({"aceites": {}}))
        S.chmod(0)
        try:
            b9, e9 = base_sem_excecao(S)
        finally:
            S.chmod(0o755)
        checar(e9 is None, f"a pasta de saídas sem leitura não pode levantar exceção: {e9!r}")
        if e9 is None:
            checar(b9["itens"] == {} and b9["aplicacoes"] == 0, f"nada foi lido: {b9['itens']} {b9['aplicacoes']}")
            checar(len(pastas_ilegiveis(b9["avisos"])) == 1 and "PermissionError" in " ".join(b9["avisos"]),
                   f"a pasta de saídas sem leitura vira aviso (e não base vazia em silêncio): {b9['avisos']}")

    # (c) a pasta de saídas com leitura e sem travessia (r--): dá para listar os nomes, não para entrar em nenhum. O `DirEntry.is_dir()` usa o tipo da
    #     listagem e não precisa de travessia, então as subpastas existem e a falha vem ao entrar nelas; o arquivo de aceites também não abre.
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp) / "saidas"
        gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        (S / ACEITES_NOME).write_text(json.dumps({"aceites": {}}))
        S.chmod(0o400)
        try:
            b9, e9 = base_sem_excecao(S)
        finally:
            S.chmod(0o755)
        checar(e9 is None, f"a pasta de saídas sem travessia não pode levantar exceção: {e9!r}")
        if e9 is None:
            checar(b9["itens"] == {} and len(pastas_ilegiveis(b9["avisos"])) == 1, f"sem travessia, nada é lido e há aviso: {b9['itens']} {b9['avisos']}")

    # (f) um link para uma pasta que não se alcança: o tipo da entrada não se sabe (`DirEntry.is_dir()` levanta PermissionError nos dois Pythons,
    #     medido), e a listagem não pode cair nem calar. Vira a mesma pasta ilegível, com o nome do link.
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp) / "saidas"
        gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        fora = pathlib.Path(tmp) / "fora"
        (fora / "sub").mkdir(parents=True)
        (S / "ensaio-link").symlink_to(fora / "sub")
        fora.chmod(0)
        try:
            b9, e9 = base_sem_excecao(S)
        finally:
            fora.chmod(0o755)
        checar(e9 is None and sorted(b9["itens"]) == ["woocommerce"] and len(pastas_ilegiveis(b9["avisos"])) == 1 and "ensaio-link" in " ".join(b9["avisos"]),
               f"um link para pasta inalcançável vira pasta ilegível, com o nome do link, e o resto vale ({e9!r}): {b9 and (sorted(b9['itens']), b9['avisos'])}")

    # (e) um LOG que existe e não abre (chmod 0, ou o disco recusou): vira aviso com o tipo do erro e o texto do sistema, SEM o caminho inteiro
    #     (o nome das pastas de cima vem de quem montou a pasta de saídas), e os outros logs seguem valendo
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp)
        gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        gravar(S, "fechado", "20261202-120000", log_novo({"megamenu": "3.10.11"}))
        trancado = S / "ensaio-fechado" / "aplicar-plugins-20261202-120000.log"
        trancado.chmod(0)
        try:
            b9, e9 = base_sem_excecao(S)
        finally:
            trancado.chmod(0o644)
        checar(e9 is None and sorted(b9["itens"]) == ["woocommerce"] and b9["aplicacoes"] == 1,
               f"um log que não abre não derruba a leitura, e o outro continua valendo ({e9!r}): {b9 and (sorted(b9['itens']), b9['aplicacoes'])}")
        if e9 is None:
            ilegivel9 = [a for a in b9["avisos"] if "aplicar-plugins-20261202-120000.log" in a]
            checar(len(ilegivel9) == 1 and "ilegível" in ilegivel9[0] and "PermissionError" in ilegivel9[0] and "Permission denied" in ilegivel9[0]
                   and str(S) not in ilegivel9[0] and "[Errno" not in ilegivel9[0],
                   f"o aviso do log que não abre traz o tipo e o texto do sistema, e não o caminho nem o errno: {b9['avisos']}")

    # (g) o arquivo de ACEITES que existe e não abre: o mesmo aviso do log (tipo do erro e texto do sistema, sem o caminho nem o errno), a base cai
    #     para as aplicações, e o outro lado continua valendo. Era o OSError que a leitura direta (sem `exists()`) passou a tratar.
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp)
        gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        aceites_g = S / ACEITES_NOME
        aceites_g.write_text(json.dumps({"aceites": {"pods": {"tipo": "plugin", "versao": "2.0.0", "antes": None, "aceito_em": "2026-12-04T10:00:00Z"}}}))
        aceites_g.chmod(0)
        try:
            b9, e9 = base_sem_excecao(S)
        finally:
            aceites_g.chmod(0o644)
        checar(e9 is None and sorted(b9["itens"]) == ["woocommerce"] and b9["aceites"] == 0,
               f"um aceites que não abre não derruba a leitura, e as aplicações continuam valendo ({e9!r}): {b9 and (sorted(b9['itens']), b9['aceites'])}")
        if e9 is None:
            avisos_g = [a for a in b9["avisos"] if a.startswith(ACEITES_NOME)]
            checar(len(avisos_g) == 1 and "ilegível" in avisos_g[0] and "PermissionError" in avisos_g[0] and "Permission denied" in avisos_g[0]
                   and str(S) not in avisos_g[0] and "[Errno" not in avisos_g[0],
                   f"o aviso do aceites que não abre traz o tipo e o texto do sistema, e não o caminho nem o errno: {b9['avisos']}")

    # (d) um aviso que diz o nome da pasta não pode carregar o nome cru: ESC e quebra de linha no nome de uma subpasta saem saneados
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp)
        hostil = S / "ensaio-\x1b[31m\nlinha falsa"
        hostil.mkdir()
        (hostil / "aplicar-plugins-20261201-120000.log").write_text(log_novo({"woocommerce": "11.3.1"}))
        hostil.chmod(0)
        try:
            b9, e9 = base_sem_excecao(S)
        finally:
            hostil.chmod(0o755)
        checar(e9 is None and len(pastas_ilegiveis(b9["avisos"])) == 1 and all("\x1b" not in a and "\n" not in a for a in b9["avisos"]),
               f"o nome da subpasta ilegível sai saneado, numa linha só ({e9!r}): {b9 and b9['avisos']!r}")

# --- L8: log com carimbo no FUTURO (relógio errado, arquivo copiado, nome forjado) vence qualquer aceite e deixaria a deriva sem saída ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    gravar(S, "futuro", "20991231-235959", log_novo({"woocommerce": "99.0.0"}))
    b8 = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 13, 12, 0, 0))
    checar(b8["itens"].get("woocommerce", {}).get("versao") == "11.3.1" and b8["aplicacoes"] == 1,
           f"log com carimbo no futuro não vale como linha de base: {b8['itens']} {b8['aplicacoes']}")
    checar(any("futuro" in a and "20991231-235959" in a for a in b8["avisos"]), f"log com carimbo no futuro vira aviso, com o nome do arquivo: {b8['avisos']}")
    # aceite com data no futuro: também não vale (venceria toda aplicação seguinte), e vira aviso
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"megamenu": {"tipo": "plugin", "versao": "9.9.9", "antes": None, "aceito_em": "2099-01-01T00:00:00Z"}}}))
    b8b = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 13, 12, 0, 0))
    checar("megamenu" not in b8b["itens"] and any("futuro" in a for a in b8b["avisos"]), f"aceite com data no futuro não vale, com aviso: {b8b['itens']} {b8b['avisos']}")
    # a hora de agora tem uma folga pequena (relógios diferentes): um log de poucos minutos à frente ainda vale
    gravar(S, "quase", "20261213-120200", log_novo({"fluentform": "6.2.18"}))
    b8c = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 13, 12, 0, 0))
    checar(b8c["itens"].get("fluentform", {}).get("versao") == "6.2.18", f"dois minutos à frente é diferença de relógio, não futuro: {b8c['itens']}")

# O `aceitar` regrava o arquivo de aceites. O aceite com data no futuro, que a base já ignora, não é regravado, e a saída diz que ele
# saiu (sem o aviso, o que o arquivo tinha sumiria sem ninguém saber). O aceite válido que já estava lá continua.
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {
        "megamenu": {"tipo": "plugin", "versao": "9.9.9", "antes": None, "aceito_em": "2099-01-01T00:00:00Z"},
        "fluentform": {"tipo": "plugin", "versao": "6.2.18", "antes": None, "aceito_em": "2026-12-01T00:00:00Z"}}}))
    msgs_f = deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    gravado_f = json.loads((S / ACEITES_NOME).read_text())["aceites"]
    checar(sorted(gravado_f) == ["fluentform", "woocommerce"], f"o aceite do futuro sai do arquivo e o válido fica: {sorted(gravado_f)}")
    checar(any(m.startswith("AVISO") and "megamenu" in m and "futuro" in m for m in msgs_f), f"o aceitar diz que o aceite do futuro foi ignorado: {msgs_f}")
    # O aceite que a base ignora é APAGADO do arquivo na regravação: o aviso diz "removido", e não só "ignorado" (que sugere que ele ainda está lá).
    checar(any(m.startswith("AVISO") and "megamenu" in m and "removid" in m for m in msgs_f),
           f"o aviso do aceitar diz que o aceite do futuro foi REMOVIDO do arquivo, e não só ignorado: {msgs_f}")

# --- S3: `aceito_em` em dígitos de outra escrita. O `strptime` com `%Y` aceita o ano em dígitos árabes (medido em 3.9.20 e 3.14.5:
#     '٢٠٢٦-12-15T10:00:00Z' vira 2026-12-15 10:00), e o aceite entraria na base com uma data que ninguém escreveu. O formato do arquivo é o
#     que o `aceitar` grava: ASCII. Qualquer outra coisa é entrada inválida, com aviso. ---
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    for rotulo, quando in (("ano em dígitos árabes", "٢٠٢٦-12-15T10:00:00Z"), ("tudo em dígitos árabes", "٢٠٢٦-١٢-١٥T١٠:٠٠:٠٠Z"),
                           ("fullwidth", "２０２６-12-15T10:00:00Z")):
        (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"woocommerce": {"tipo": "plugin", "versao": "11.3.2", "antes": "11.3.1", "aceito_em": quando}}}))
        b_s3 = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 20, 12, 0, 0))
        checar(b_s3["itens"]["woocommerce"]["versao"] == "11.3.1" and b_s3["aceites"] == 0 and any("woocommerce" in a and "inválid" in a for a in b_s3["avisos"]),
               f"aceite com data em {rotulo} não vale, e vira aviso (a base segue com a aplicação): {b_s3['itens']['woocommerce']} {b_s3['avisos']}")
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"woocommerce": {"tipo": "plugin", "versao": "11.3.2", "antes": "11.3.1", "aceito_em": "2026-12-15T10:00:00Z"}}}))
    b_s3 = deriva.carregar_base(S, agora=dt.datetime(2026, 12, 20, 12, 0, 0))
    checar(b_s3["itens"]["woocommerce"]["versao"] == "11.3.2" and b_s3["aceites"] == 1 and b_s3["avisos"] == [],
           f"controle: a mesma data em ASCII vale, sem aviso: {b_s3['itens']['woocommerce']} {b_s3['avisos']}")

# --- S1: o log no formato ANTERIOR ao #430 não tem versão validada pelo job: o que não parece versão não vira linha de base ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    # Medido: a regex do formato antigo (`^  (\S+) ?(\S*)\s*$`) aceita `Notice:` e `Mixed-Case` como NOME de item, com versão boa.
    # Cada defeito tem o seu caso: versão ruim com nome bom (ESC, "Warning:") e nome ruim com versão boa (maiúscula, dois-pontos).
    gravar(S, "antigo", "20261201-120000", log_antigo({"woocommerce": "\x1b[31m11.3.1\x1b[0m", "bnfw": "Warning:", "megamenu": "3.10.11", "x-ok": "1.0",
                                                       "Notice:": "1.0", "Mixed-Case": "2.0"}))
    b1 = deriva.carregar_base(S)
    esp1 = {s: i["versao"] for s, i in b1["itens"].items()}
    checar(esp1 == {"megamenu": "3.10.11", "x-ok": "1.0"}, f"log antigo: só entra o que parece nome e versão (sem ESC, 'Warning:', 'Notice:' nem maiúscula): {esp1}")
    checar(all(a.isprintable() for a in b1["avisos"]), f"o aviso nunca carrega o controle cru: {b1['avisos']!r}")
    checar(any("descartad" in a and "woocommerce" in a and "bnfw" in a and "Notice:" in a and "Mixed-Case" in a for a in b1["avisos"]),
           f"o que foi descartado do log antigo vira UM aviso que nomeia os itens: {b1['avisos']}")
    checar(sum("descartad" in a for a in b1["avisos"]) == 1, f"um aviso só, e não um por item: {b1['avisos']}")

# --- S2: o nome do log e o `@@STATUS=` do job são texto de arquivo, e `\d` casa dígito de qualquer escrita (٠ é 0). Dois casos, cada um
#     com a sua prova (medido em 3.14.5 e 3.9.20):
#       - `@@STATUS=٠`: o log só parece terminado. Valia antes de trocar por `[0-9]` (tem RED).
#       - carimbo com o ANO em dígitos árabes e o resto ASCII (`٢٠٢٦1201-120000`): o `strptime` ACEITA (só recusa quando o carimbo todo,
#         ou a hora, é árabe), então a única guarda dele é o `[0-9]` da regex do nome. O nome com `\n` no fim o `glob` já não lista. ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    pasta_s2 = S / "ensaio-s2"
    pasta_s2.mkdir()
    for carimbo, item in (("٢٠٢٦1201-120000", "ano-arabe"), ("٢٠٢٦١٢٠١-١٢٠٠٠٠", "tudo-arabe"), ("20261201-١٢٠٠٠٠", "hora-arabe")):
        (pasta_s2 / f"aplicar-plugins-{carimbo}.log").write_text(log_novo({item: "1.0"}))
    (pasta_s2 / "aplicar-plugins-20261201-120001.log\n").write_text(log_novo({"quebra-no-nome": "1.0"}))
    (pasta_s2 / "aplicar-plugins-20261201-120002.log").write_text(log_novo({"status-arabe": "1.0"}, status="٠"))
    (pasta_s2 / "aplicar-plugins-20261201-120003.log").write_text(log_novo({"status-com-lixo": "1.0"}, status="0\x00"))
    (pasta_s2 / "aplicar-plugins-20261201-120004.log").write_text(log_novo({"controle-ok": "1.0"}))
    bs2 = deriva.carregar_base(S)
    checar(sorted(bs2["itens"]) == ["controle-ok"] and bs2["aplicacoes"] == 1,
           f"só o log de nome ASCII com `@@STATUS=` ASCII vale (o controle); o resto não é aplicação: {sorted(bs2['itens'])} {bs2['aplicacoes']}")
    # O `\Z` do nome só se prova no padrão em si: o `glob` nunca lista `...log\n`, então pela leitura da pasta o `$` seria equivalente.
    checar(deriva._LOG.match("aplicar-plugins-20261201-120000.log") is not None, "controle: o nome certo casa com o padrão do log")
    checar(deriva._LOG.match("aplicar-plugins-20261201-120000.log\n") is None, "nome com \\n no fim não é nome de log (`\\Z`, e não `$`)")

# --- o `aceitar` não grava por cima de um deriva-aceita.json que não conseguiu ler, sem dizer: os avisos vão para a saída ---
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    (S / ACEITES_NOME).write_text("{ isto nao e json")
    saida_aceite = deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    checar(any("AVISO" in m and ACEITES_NOME in m for m in saida_aceite),
           f"aceitar sobre um arquivo de aceites ilegível deveria dizer que o substituiu: {saida_aceite}")

# --- L7: duas execuções de `aceitar` ao mesmo tempo perdiam um aceite (lê o arquivo, soma o item, grava por cima). A trava é
#     um flock no arquivo `deriva.TRAVA`, e o teste a prova sem depender de sorte: com a trava TOMADA por outro processo, o
#     `aceitar` espera e não grava nada; solta a trava, ele termina e grava. Uma corrida de quatro processos só passaria às vezes
#     sem a correção, e um teste que passa sem a correção não prova nada. ---
import fcntl  # noqa: E402

with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    inv_l7 = {"plugins": [{"name": "woocommerce", "status": "active", "version": "9.9.9", "update": "none", "update_version": "", "auto_update": "off"}]}
    entrada_l7 = pathlib.Path(tmp) / "inv-l7.json"
    entrada_l7.write_text(json.dumps(inv_l7))
    cmd_l7 = [sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "aceitar", "--saidas", str(S), "--entrada", str(entrada_l7), "--slugs", "woocommerce"]
    fd_trava = os.open(S / deriva.TRAVA, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd_trava, fcntl.LOCK_EX)
    proc = subprocess.Popen(cmd_l7, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        try:
            proc.wait(timeout=2)
            falhas.append("aceitar terminou com a trava tomada por outro processo: duas execuções ao mesmo tempo perderiam um aceite")
        except subprocess.TimeoutExpired:
            pass
        checar(not (S / ACEITES_NOME).exists(), "enquanto outro processo tem a trava, o aceitar não grava nada")
    finally:
        fcntl.flock(fd_trava, fcntl.LOCK_UN)
        os.close(fd_trava)
    saida_l7, erro_l7 = proc.communicate(timeout=60)
    gravado_l7 = json.loads((S / ACEITES_NOME).read_text())["aceites"] if (S / ACEITES_NOME).exists() else {}
    checar(proc.returncode == 0 and "woocommerce" in gravado_l7, f"solta a trava, o aceitar termina e grava (rc={proc.returncode}): {saida_l7[-120:]} {erro_l7[-120:]}")
    # a trava é solta quando o aceitar falha: um segundo aceitar logo depois não pode ficar esperando
    (S / ACEITES_NOME).unlink()
    ruim_l7 = pathlib.Path(tmp) / "ruim-l7.json"
    ruim_l7.write_text(json.dumps({"plugins": [{"name": "woocommerce", "status": "active", "version": "9.9.9"}], "temas": "kadence"}))
    r = subprocess.run(cmd_l7[:-4] + ["--entrada", str(ruim_l7), "--slugs", "woocommerce"], capture_output=True, text=True, timeout=30)
    checar(r.returncode == 2, f"aceitar com inventário malformado sai 2 (saiu {r.returncode}): {r.stdout[-100:]}")
    r = subprocess.run(cmd_l7, capture_output=True, text=True, timeout=30)
    checar(r.returncode == 0 and (S / ACEITES_NOME).exists(), f"depois de uma falha a trava foi solta e o aceitar seguinte conclui (rc={r.returncode}): {r.stdout[-100:]} {r.stderr[-100:]}")
    # a trava é solta ao fim do `aceitar`, com sucesso ou com falha DENTRO dela (a gravação que falha): quem tentar tomá-la logo depois
    # consegue sem esperar. Sem isto, uma trava que nunca é solta só apareceria como um teste pendurado, e não como falha.
    def trava_livre() -> bool:
        fd_ = os.open(S / deriva.TRAVA, os.O_RDWR)
        try:
            fcntl.flock(fd_, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            return False
        finally:
            os.close(fd_)
    deriva.aceitar(S, inv_l7, POLITICA, ["woocommerce"], AGORA + dt.timedelta(minutes=5))
    checar(trava_livre(), "depois de um aceitar que concluiu, a trava está livre")
    original_gravar = deriva._gravar_aceites
    def gravar_que_falha(*a, **k):
        raise OSError("disco cheio (simulado)")
    deriva._gravar_aceites = gravar_que_falha
    try:
        inv_novo = {"plugins": [{"name": "megamenu", "status": "active", "version": "9.9.9", "update": "none", "update_version": "", "auto_update": "off"}]}
        deriva.aceitar(S, inv_novo, POLITICA, ["megamenu"], AGORA + dt.timedelta(minutes=6))
        falhas.append("aceitar com a gravação falhando deveria propagar o erro")
    except OSError:
        pass
    finally:
        deriva._gravar_aceites = original_gravar
    checar(trava_livre(), "depois de um aceitar que falhou na gravação, a trava está livre")
    # e quatro aceitar ao mesmo tempo, de verdade, todos saem 0 e nenhum aceite se perde (a trava não pode travar tudo)
    (S / ACEITES_NOME).unlink()
    slugs_l7 = ["woocommerce", "megamenu", "fluentform", "pods"]
    inv_quatro = {"plugins": [{"name": s_, "status": "active", "version": "9.9.9", "update": "none", "update_version": "", "auto_update": "off"} for s_ in slugs_l7]}
    entrada_l7.write_text(json.dumps(inv_quatro))
    procs = [subprocess.Popen(cmd_l7[:-1] + [s_], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for s_ in slugs_l7]
    codigos = [(pr.communicate(timeout=60), pr.returncode) for pr in procs]
    gravados = json.loads((S / ACEITES_NOME).read_text())["aceites"]
    checar(all(rc == 0 for _, rc in codigos) and sorted(gravados) == sorted(slugs_l7),
           f"quatro aceitar simultâneos: todos saem 0 e todos os aceites ficam: {[rc for _, rc in codigos]} {sorted(gravados)}")

# --- pasta de saídas que não dá para usar (disco só leitura, dono errado, caminho que é um arquivo): o `aceitar` precisa dela para a
#     trava, para ler a base e para gravar o aceite, e a falha é erro com mensagem e saída 2, e não traceback (saída 1). Antes da
#     trava, só o pedido que gravava chegava ao erro; com a trava, todo pedido que passa da conferência chega. O erro que o Python
#     levanta não é sempre `PermissionError`: pasta montada só leitura dá `OSError` com errno EROFS, e um caminho que já é um
#     arquivo dá `FileExistsError`/`NotADirectoryError`. Por isso há um caso que não depende de permissão (roda até como root).
#     A mensagem não diz "gravar": o erro pode ter vindo da leitura, e o texto não pode afirmar o que não foi verificado. ---
with tempfile.TemporaryDirectory() as tmp:
    entrada_ro = pathlib.Path(tmp) / "inv-ro.json"
    entrada_ro.write_text(json.dumps({"plugins": [{"name": "woocommerce", "status": "active", "version": "9.9.9", "update": "none", "update_version": "", "auto_update": "off"}]}))

    def aceitar_cli(saidas: pathlib.Path, entrada: pathlib.Path = entrada_ro, slug: str = "woocommerce") -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "aceitar", "--saidas", str(saidas),
                               "--entrada", str(entrada), "--slugs", slug], capture_output=True, text=True, timeout=30)

    def checar_erro_de_pasta(rotulo: str, alvo: pathlib.Path, r: subprocess.CompletedProcess, excecao: str) -> None:
        saida_ = r.stdout + r.stderr
        # `[:100]`: a mensagem corta o caminho em 120 caracteres, e um TMPDIR comprido não pode derrubar o teste
        checar(r.returncode == 2 and "Traceback" not in saida_ and r.stdout.startswith("ERRO: a pasta de saídas não pôde ser usada")
               and str(alvo)[:100] in r.stdout and excecao in r.stdout,
               f"aceitar com {rotulo} deveria sair 2 com ERRO que diz que a pasta não pôde ser usada, nomeia a pasta e a exceção ({excecao}), sem traceback "
               f"(rc={r.returncode}): {saida_[-260:]}")
        checar(len(r.stdout.strip().splitlines()) == 1, f"o ERRO de {rotulo} é uma linha só: {r.stdout[-200:]!r}")

    # (a) o caminho já existe e é um arquivo: não depende de permissão, e o erro não é PermissionError
    arquivo_no_lugar = pathlib.Path(tmp) / "saidas-que-e-arquivo"
    arquivo_no_lugar.write_text("conteúdo que ninguém pode perder\n")
    checar_erro_de_pasta("a pasta de saídas sendo um arquivo", arquivo_no_lugar, aceitar_cli(arquivo_no_lugar), "FileExistsError")
    checar(arquivo_no_lugar.read_text() == "conteúdo que ninguém pode perder\n", "o arquivo que estava no lugar da pasta continua intacto")
    # (b) o pai do caminho é um arquivo: o `mkdir` não consegue criar a pasta por baixo dele
    checar_erro_de_pasta("a pasta-mãe sendo um arquivo", arquivo_no_lugar / "saidas", aceitar_cli(arquivo_no_lugar / "saidas"), "NotADirectoryError")
    checar(arquivo_no_lugar.read_text() == "conteúdo que ninguém pode perder\n", "o arquivo que estava no lugar da pasta-mãe continua intacto")
    # (c) o caminho vem do operador e o erro do Python o repete: quebra de linha e ESC no nome não viram linha falsa na saída
    hostil = pathlib.Path(tmp) / "saidas\x1b[31m\nERRO: linha falsa"
    hostil.write_text("x\n")
    r = aceitar_cli(hostil)
    checar(r.returncode == 2 and "Traceback" not in r.stdout + r.stderr and r.stdout.startswith("ERRO: a pasta de saídas não pôde ser usada")
           and "FileExistsError" in r.stdout and "linha falsa" in r.stdout and "\x1b" not in r.stdout and len(r.stdout.strip().splitlines()) == 1,
           f"o nome da pasta com ESC e quebra de linha sai saneado, numa linha só (rc={r.returncode}): {r.stdout[-200:]!r}")
    # (e) um caminho longo (o sistema aceita 1 KB no macOS e 4 KB no Linux) e o erro do Python o repete inteiro: a mensagem tem tamanho
    #     limitado. O `repr` do nome dentro do OSError já escapa o ESC e a quebra de linha, então só o tamanho depende do `sanear`.
    arquivo_longo = pathlib.Path(tmp) / ("a" * 200)
    arquivo_longo.write_text("x\n")
    r = aceitar_cli(arquivo_longo / ("b" * 200) / ("c" * 200))
    checar(r.returncode == 2 and r.stdout.startswith("ERRO: a pasta de saídas não pôde ser usada") and "NotADirectoryError" in r.stdout
           and len(r.stdout) < 500 and "…" in r.stdout,
           f"a mensagem de uma pasta de caminho longo tem tamanho limitado (rc={r.returncode}, {len(r.stdout)} caracteres): {r.stdout[:140]!r}")

    # (f) uma falha na SAÍDA PADRÃO (pipe fechado, como em `| head`) não é falha da pasta: o aceite já foi gravado, o erro do `print` segue
    #     como está e a mensagem da pasta não aparece. É por isso que o `print` fica fora do `try` do `main`. A saída falha só na primeira
    #     escrita: se o `print` estivesse dentro do `try`, o erro seria convertido e a mensagem "ERRO: a pasta…" iria para a saída.
    class SaidaQueFalhaUmaVez:
        def __init__(self) -> None:
            self.chamadas = 0
            self.escrito: list[str] = []

        def write(self, texto: str) -> int:
            self.chamadas += 1
            if self.chamadas == 1:
                raise BrokenPipeError(32, "Broken pipe")
            self.escrito.append(texto)
            return len(texto)

        def flush(self) -> None:
            pass

    pasta_f = pathlib.Path(tmp) / "saidas-f"
    saida_f, stdout_original, escapou_f = SaidaQueFalhaUmaVez(), sys.stdout, None
    sys.stdout = saida_f
    try:
        deriva.main(["aceitar", "--saidas", str(pasta_f), "--entrada", str(entrada_ro), "--slugs", "woocommerce"])
    except BaseException as erro_f:  # noqa: BLE001 - o que importa é o que escapou
        escapou_f = erro_f
    finally:
        sys.stdout = stdout_original
    checar(isinstance(escapou_f, BrokenPipeError) and "pasta de saídas" not in "".join(saida_f.escrito) and (pasta_f / ACEITES_NOME).exists(),
           f"a saída padrão quebrada não vira erro de pasta (escapou={escapou_f!r}, escrito={''.join(saida_f.escrito)[:120]!r}, "
           f"aceite gravado={(pasta_f / ACEITES_NOME).exists()})")

    if os.geteuid() == 0:
        print("SKIP: pasta sem escrita: o root escreve em qualquer pasta, e esta parte do teste não provaria nada")
    else:
        raiz_ro = pathlib.Path(tmp) / "raiz-ro"
        existente = raiz_ro / "saidas"
        existente.mkdir(parents=True)
        existente.chmod(0o500)      # a pasta existe e não aceita escrita
        raiz_ro.chmod(0o500)        # e a pasta-mãe também não: `nova/saidas` não pode ser criada
        try:
            checar_erro_de_pasta("a pasta de saídas sem escrita", existente, aceitar_cli(existente), "PermissionError")
            checar_erro_de_pasta("a pasta de saídas que não existe, dentro de pasta sem escrita", raiz_ro / "nova" / "saidas",
                                 aceitar_cli(raiz_ro / "nova" / "saidas"), "PermissionError")
            checar(sorted(p.name for p in existente.iterdir()) == [] and not (raiz_ro / "nova").exists(),
                   f"nada é criado nas pastas sem escrita: {sorted(p.name for p in existente.iterdir())} {(raiz_ro / 'nova').exists()}")
        finally:
            raiz_ro.chmod(0o755)
            existente.chmod(0o755)
        r = aceitar_cli(existente)
        checar(r.returncode == 0 and (existente / ACEITES_NOME).exists(), f"controle: a mesma pasta, com escrita, conclui (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")

        # (d) o caso realista: a trava `.deriva-aceita.lock` é permanente e já existe (um aceite anterior a criou); o disco é remontado só
        #     leitura DEPOIS. A trava abre (abrir arquivo que existe não pede escrita na pasta), e a falha vem da gravação do aceite novo.
        #     O aceite anterior segue intacto e nenhum temporário fica. O controle prova a premissa: um pedido que já confere (não grava)
        #     sai 0 na mesma pasta só leitura, e então o erro do pedido novo só pode ter vindo da gravação, não da trava.
        pasta_d = pathlib.Path(tmp) / "saidas-d"
        entrada_d = pathlib.Path(tmp) / "inv-d.json"
        entrada_d.write_text(json.dumps({"plugins": [{"name": "megamenu", "status": "active", "version": "3.3.3", "update": "none", "update_version": "", "auto_update": "off"}]}))
        r = aceitar_cli(pasta_d)
        checar(r.returncode == 0 and (pasta_d / deriva.TRAVA).exists(), f"preparo (d): o primeiro aceite cria a trava e o aceite (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")
        aceite_antes = (pasta_d / ACEITES_NOME).read_text()
        pasta_d.chmod(0o500)
        try:
            r = aceitar_cli(pasta_d)
            checar(r.returncode == 0 and "já confere" in r.stdout, f"controle (d): o pedido que já confere não grava e sai 0 com a pasta só leitura (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")
            r = aceitar_cli(pasta_d, entrada_d, "megamenu")
            checar_erro_de_pasta("a trava que já existia e a pasta que ficou só leitura", pasta_d, r, "PermissionError")
            checar((pasta_d / ACEITES_NOME).read_text() == aceite_antes, "a falha da gravação não mexe no aceite anterior")
            checar(sorted(p.name for p in pasta_d.iterdir()) == sorted([deriva.TRAVA, ACEITES_NOME]),
                   f"a falha da gravação não deixa temporário: {sorted(p.name for p in pasta_d.iterdir())}")
        finally:
            pasta_d.chmod(0o755)
        r = aceitar_cli(pasta_d, entrada_d, "megamenu")
        checar(r.returncode == 0 and "megamenu" in json.loads((pasta_d / ACEITES_NOME).read_text())["aceites"],
               f"controle (d): com escrita de volta, o mesmo pedido grava (rc={r.returncode}): {(r.stdout + r.stderr)[-200:]}")

# --- no empate exato de data, o aceite (uma decisão humana) vence a aplicação ---
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "20261212-210000", "20261212-210000", log_novo({"woocommerce": "11.3.3"}))
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"woocommerce": {"tipo": "plugin", "versao": "11.3.2", "antes": "11.3.3",
                                                                          "aceito_em": "2026-12-12T21:00:00Z"}}}))
    b = deriva.carregar_base(S)
    checar(b["itens"]["woocommerce"]["versao"] == "11.3.2" and b["itens"]["woocommerce"]["origem"].startswith("aceite"),
           f"no empate exato o aceite vence a aplicação: {b['itens']['woocommerce']}")

# --------------------------------------------------------------------------- #
# 8. O alarme sem SSH: o que o site mostra contra a linha de base
# --------------------------------------------------------------------------- #
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    r = deriva.comparar_publico(base, versao_publica.versoes_publicas([HOME, COTACAO]), POLITICA)
    checar([(a["slug"], a["esperado"], a["publica"]) for a in r["alarmes"]] == [("woocommerce", "11.3.1", "11.3.2")],
           f"o site mostra o WooCommerce 11.3.2 e a base diz 11.3.1: é o incidente de 10/12 e o único alarme: {r['alarmes']}")
    checar(r["alarmes"][0]["origem"] == "aplicação plugins-20261126-011733" and r["alarmes"][0]["tipo"] == "plugin", f"origem e tipo no alarme: {r['alarmes'][0]}")
    checar(r["conferidos"] == 3, f"megamenu, fluentform e kadence conferem: {r['conferidos']}")
    checar(r["sem_base"] == ["google-site-kit", "kadence-blocks", "woocommerce-products-filter", "wordpress"],
           f"o que o site expõe e a esteira nunca aplicou (neste histórico de teste) fica sem linha de base, núcleo incluído: {r['sem_base']}")
    checar(r["expostos"] == 8, f"o site expõe a versão de 8 itens: {r['expostos']}")
    # controle negativo: com a base alinhada ao site, nenhum alarme
    deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    r = deriva.comparar_publico(deriva.carregar_base(S), versao_publica.versoes_publicas([HOME, COTACAO]), POLITICA)
    checar(r["alarmes"] == [] and r["conferidos"] == 4, f"base alinhada, sem alarme: {r}")
    # ambiguidade nunca vira alarme, mas aparece
    amb = {"versoes": {}, "ambiguos": {"plugin:woocommerce": ["11.3.1", "11.3.2"]}}
    r = deriva.comparar_publico(deriva.carregar_base(S), amb, POLITICA)
    checar(r["alarmes"] == [] and r["ambiguos"] == {"woocommerce": ["11.3.1", "11.3.2"]}, f"ambiguidade é informação, não alarme: {r}")
    # código próprio nunca alarma, mesmo que o site mostre outra versão
    base_p = deriva.carregar_base(S)
    base_p["itens"]["kadence-child"] = {"versao": "1.0", "origem": "teste", "quando": AGORA}
    r = deriva.comparar_publico(base_p, {"versoes": {"tema:kadence-child": "2.0"}, "ambiguos": {}}, POLITICA)
    checar(r["alarmes"] == [], f"o tema filho é código próprio: {r}")

# --------------------------------------------------------------------------- #
# 9. O CLI: publico, aceitar
# --------------------------------------------------------------------------- #
DERIVA_PY = RAIZ / "scripts" / "plugins" / "deriva.py"


def cli(*args: str, **kw):
    return subprocess.run([sys.executable, "-I", str(DERIVA_PY), *args], capture_output=True, text=True, timeout=60, **kw)


with tempfile.TemporaryDirectory() as tmp, Servidor(PAGINAS_OK) as srv:
    S = montar_saidas(tmp)
    r = cli("publico", "--saidas", str(S), "--site", srv.url)
    checar(r.returncode == 10 and "ALARME" in r.stdout and "woocommerce" in r.stdout and "11.3.1" in r.stdout and "11.3.2" in r.stdout,
           f"o incidente de 10/12 deveria sair 10 com ALARME nomeando o item e as duas versões (rc={r.returncode}): {r.stdout} {r.stderr}")
    checar("alarme, não prova" in r.stdout.lower() or "não é prova" in r.stdout.lower(), f"o relatório precisa dizer que o sinal público não é prova: {r.stdout}")
    checar("aceitar-deriva=woocommerce" in r.stdout, f"o relatório deveria dizer como aceitar: {r.stdout}")
    checar([(m, c) for m, c, _ in srv.recebidos] == [("GET", "/"), ("GET", "/cotacao/")], f"só dois GET: {srv.recebidos}")
    deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    r = cli("publico", "--saidas", str(S), "--site", srv.url)
    checar(r.returncode == 0 and "ALARME" not in r.stdout and "conferem" in r.stdout and "nada foi comparado" not in r.stdout,
           f"base alinhada deveria sair 0 sem alarme e sem dizer que nada foi comparado (rc={r.returncode}): {r.stdout} {r.stderr}")
    # silêncio não é verde: sem nenhum item COMPARADO, o comando não pode dizer "tudo certo"
    with tempfile.TemporaryDirectory() as vazio:
        r = cli("publico", "--saidas", vazio, "--site", srv.url)
        checar(r.returncode == 2 and "sem linha de base" in r.stdout and "nada foi comparado" in r.stdout and "ALARME" not in r.stdout
               and "nenhum item que o site expõe tem linha de base" in r.stdout and "nenhuma versão reconhecível" not in r.stdout,
               f"sem nenhuma aplicação a saída deveria ser 2 dizendo que nada foi comparado (rc={r.returncode}): {r.stdout} {r.stderr}")
    # com alarme e nenhum item conferindo, algo FOI comparado: o alarme é a comparação, e o aviso de "nada comparado" ficaria falso
    with tempfile.TemporaryDirectory() as so_woo:
        gravar(pathlib.Path(so_woo), "20261201-000000", "20261201-000000", log_novo({"woocommerce": "11.3.1"}))
        r = cli("publico", "--saidas", so_woo, "--site", srv.url)
        checar(r.returncode == 10 and "ALARME" in r.stdout and "0 de 8" in r.stdout and "nada foi comparado" not in r.stdout,
               f"só o alarme, nenhum item conferindo: sai 10 e não diz que nada foi comparado (rc={r.returncode}): {r.stdout} {r.stderr}")
    with tempfile.TemporaryDirectory() as so_estranho:
        gravar(pathlib.Path(so_estranho), "20261201-000000", "20261201-000000", log_novo({"plugin-que-o-site-nao-expoe": "1.0"}))
        r = cli("publico", "--saidas", so_estranho, "--site", srv.url)
        checar(r.returncode == 2 and "nada foi comparado" in r.stdout,
               f"base sem nenhum dos itens que o site expõe também não compara nada (rc={r.returncode}): {r.stdout} {r.stderr}")

# o site responde 200 mas não mostra nenhuma versão (tema trocado, página de manutenção, cache de erro): a leitura ficou cega
with tempfile.TemporaryDirectory() as tmp, Servidor({"/": (200, b"<html><body>em manutencao</body></html>", {}), "/cotacao/": (200, b"<html></html>", {})}) as srv:
    S = montar_saidas(tmp)
    r = cli("publico", "--saidas", str(S), "--site", srv.url)
    checar(r.returncode == 2 and "nada foi comparado" in r.stdout and "nenhuma versão reconhecível" in r.stdout and "ALARME" not in r.stdout
           and "nenhum item que o site expõe" not in r.stdout,
           f"página sem nenhuma versão não pode sair 0 (rc={r.returncode}): {r.stdout} {r.stderr}")

with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    with Servidor({**PAGINAS_OK, "/cotacao/": (503, b"", {})}) as srv:
        r = cli("publico", "--saidas", str(S), "--site", srv.url)
        checar(r.returncode == 2 and "cotacao" in r.stdout + r.stderr and "ALARME" not in r.stdout,
               f"página que falha deveria sair 2, sem inventar alarme (rc={r.returncode}): {r.stdout} {r.stderr}")
    r = cli("publico", "--saidas", str(S), "--site", "file:///etc")
    checar(r.returncode == 2, f"endereço que não é http(s) deveria sair 2 (rc={r.returncode}): {r.stdout} {r.stderr}")
    r = cli("publico", "--saidas", str(S / "nao-existe"), "--site", "http://127.0.0.1:1")
    checar(r.returncode == 2, f"porta fechada deveria sair 2 (rc={r.returncode}): {r.stdout} {r.stderr}")

with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    inv = pathlib.Path(tmp) / "inv.json"
    inv.write_text(json.dumps(INV_PROD))
    r = cli("aceitar", "--saidas", str(S), "--entrada", str(inv), "--slugs", "woocommerce,pods")
    checar(r.returncode == 0 and "esperado 11.3.1 → aceito 11.3.2" in r.stdout and "adotado em 3.3.1" in r.stdout, f"aceitar pelo CLI (rc={r.returncode}): {r.stdout} {r.stderr}")
    checar(json.loads((S / ACEITES_NOME).read_text())["aceites"].keys() == {"woocommerce", "pods"}, "o CLI deveria gravar os dois aceites")
    r = cli("aceitar", "--saidas", str(S), "--entrada", str(inv), "--slugs", "nao-existe")
    checar(r.returncode == 2 and "nao-existe" in r.stdout + r.stderr, f"item que não existe deveria sair 2 citando o nome (rc={r.returncode}): {r.stdout} {r.stderr}")
    r = cli("aceitar", "--saidas", str(S), "--entrada", str(pathlib.Path(tmp) / "sumiu.json"), "--slugs", "woocommerce")
    checar(r.returncode == 2, f"inventário ilegível deveria sair 2 (rc={r.returncode}): {r.stdout} {r.stderr}")
    r = cli("aceitar", "--saidas", str(S), "--entrada", str(inv), "--slugs", " , ")
    checar(r.returncode == 2, f"lista de itens vazia deveria sair 2 (rc={r.returncode}): {r.stdout} {r.stderr}")

# --------------------------------------------------------------------------- #
# 10. O atualizar.sh: `inventario` acusa a deriva (saída 10), `--aceitar-deriva` move a base, e a leitura
#     pública roda sem SSH
# --------------------------------------------------------------------------- #
ATUALIZAR = str(RAIZ / "scripts" / "plugins" / "atualizar.sh")
POLITICA_ARQ = RAIZ / "ops" / "plugins" / "politica.json"


def inventario_sh(S: pathlib.Path, entrada: pathlib.Path, *args: str):
    """`atualizar.sh inventario --entrada=...` de verdade, com a pasta de saídas de teste."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAWEB_", "UONIX_"))}
    env.update({"UONIX_PLUGINS_SAIDA_DIR": str(S), "UONIX_CHECKOUT_PRINCIPAL": str(S)})
    return subprocess.run(["bash", ATUALIZAR, "inventario", f"--entrada={entrada}", *args], capture_output=True, text=True, env=env, timeout=120)


def inv_real(**mudancas) -> dict:
    """O inventário de INV_PROD com a política REAL: itens que ela conhece e versões coerentes."""
    inv = json.loads(json.dumps(INV_PROD))
    inv["plugins"] = [i for i in inv["plugins"] if i["name"] != "pods"]
    for slug, versao in mudancas.items():
        for lista in ("plugins", "temas", "nucleo"):
            for i in inv[lista]:
                if i["name"] == slug:
                    i["version"] = versao
    return inv


with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    arq = pathlib.Path(tmp) / "inv.json"
    arq.write_text(json.dumps(inv_real()))
    r = inventario_sh(S, arq)
    checar(r.returncode == 10 and "deriva: plugin woocommerce esperado 11.3.1, atual 11.3.2" in r.stdout,
           f"o incidente de 10/12 deveria sair 10 com a deriva nomeada (rc={r.returncode}): {r.stdout[-700:]} {r.stderr[-300:]}")
    secao = r.stdout.split("## Bandeiras")[1] if "## Bandeiras" in r.stdout else ""
    checar(secao.startswith(" — 1\n") and "- deriva: plugin woocommerce esperado 11.3.1, atual 11.3.2" in secao and "aceitar" not in secao,
           f"a seção Bandeiras traz a deriva, uma só, sem a instrução (ela fica na seção da deriva): {secao[:300]!r}")
    checar("aceitar-deriva=woocommerce" in r.stdout.split("## Bandeiras")[0], f"a seção da deriva diz como aceitar: {r.stdout[-500:]}")
    # o relatório de pendências segue igual
    checar("## critica" in r.stdout and "## Bandeiras" in r.stdout, "o relatório de pendências deveria continuar")
    checar("nenhuma aplicação nem aceite" not in r.stdout and "nada foi comparado" not in r.stdout,
           f"com base e itens comparados, nenhum dos dois avisos pode aparecer: {r.stdout[-600:]}")
    # a base existe, mas o inventário não traz nenhuma versão legível: nada foi comparado, e "nenhuma deriva" não pode soar a saúde
    sem_versao = inv_real()
    for lista in ("plugins", "temas", "nucleo"):
        for item in sem_versao[lista]:
            item["version"] = ""
    arq_sv = pathlib.Path(tmp) / "inv-sem-versao.json"
    arq_sv.write_text(json.dumps(sem_versao))
    r_sv = inventario_sh(S, arq_sv)
    checar("AVISO: nada foi comparado" in r_sv.stdout and "nenhuma aplicação nem aceite" not in r_sv.stdout,
           f"base existente e nenhum item com versão legível: o relatório diz que nada foi comparado: {r_sv.stdout[-500:]}")
    # só aceites (nenhuma aplicação) também é uma base: o aviso de base vazia é para quando não há nem uma coisa nem outra
    so_aceites = {"itens": {"woocommerce": {"versao": "11.3.2", "origem": "aceite de 2026-12-12", "quando": AGORA}}, "aplicacoes": 0, "aceites": 1, "avisos": []}
    checar("nenhuma aplicação nem aceite" not in "\n".join(deriva.linhas_inventario({"derivas": [], "sem_base": [], "conferidos": 1}, so_aceites)),
           "só aceites já é uma linha de base: sem aviso de base vazia")
    so_aplicacoes = dict(so_aceites, aplicacoes=2, aceites=0)
    checar("nenhuma aplicação nem aceite" not in "\n".join(deriva.linhas_inventario({"derivas": [], "sem_base": [], "conferidos": 1}, so_aplicacoes)),
           "só aplicações já é uma linha de base: sem aviso de base vazia")
    # aceitar: tudo em uma chamada, e a base muda
    r = inventario_sh(S, arq, "--aceitar-deriva=woocommerce")
    checar(r.returncode == 0 and "esperado 11.3.1 → aceito 11.3.2" in r.stdout, f"aceitar deveria sair 0 e mostrar de e para (rc={r.returncode}): {r.stdout[-500:]} {r.stderr[-300:]}")
    checar("deriva: plugin woocommerce" not in r.stdout, "depois de aceita, a deriva não aparece mais na mesma chamada")
    r = inventario_sh(S, arq)
    checar(r.returncode == 0 and "deriva: " not in r.stdout, f"depois do aceite, o inventário volta a sair 0 (rc={r.returncode}): {r.stdout[-400:]}")
    # @sem-base pelo script: adota o que falta e o relatório deixa de listar os sem base
    r = inventario_sh(S, arq, "--aceitar-deriva=@sem-base")
    checar(r.returncode == 0 and "wordpress (nucleo): adotado em 7.1.5" in r.stdout and "Deriva de versão — 0" in r.stdout and "sem linha de base" not in r.stdout.split("## Deriva")[1],
           f"o núcleo é o único item sem linha de base neste histórico: @sem-base o adota, e o relatório da mesma chamada já não o lista (rc={r.returncode}): {r.stdout[-400:]} {r.stderr[-200:]}")
    r = inventario_sh(S, arq, "--aceitar-deriva=@sem-base")
    checar(r.returncode == 0 and "nenhum item sem linha de base" in r.stdout, f"na segunda vez não há mais o que adotar (rc={r.returncode}): {r.stdout[-300:]} {r.stderr[-200:]}")
    # item que não existe: erro, sem gravar nada além do que já havia
    def aceites_txt() -> str:
        return (S / "deriva-aceita.json").read_text() if (S / "deriva-aceita.json").exists() else "(sem arquivo)"
    antes = aceites_txt()
    r = inventario_sh(S, arq, "--aceitar-deriva=nao-existe")
    checar(r.returncode == 2 and "nao-existe" in r.stdout + r.stderr and aceites_txt() == antes,
           f"aceitar item que não existe deveria sair 2 e não gravar (rc={r.returncode}): {r.stdout[-300:]} {r.stderr[-300:]}")
    # argumentos
    r = inventario_sh(S, arq, "--aceitar-deriva=")
    checar(r.returncode == 2 and "--aceitar-deriva pede os itens" in r.stderr and "@sem-base" in r.stderr,
           f"--aceitar-deriva vazio deveria sair 2 com o exemplo de uso (rc={r.returncode}): {r.stdout[-200:]} {r.stderr[-200:]}")
    r = inventario_sh(S, arq, "--aceitar-deriva=woocommerce", "--aceitar-deriva=megamenu")
    checar(r.returncode == 2 and "mais de uma vez" in r.stdout + r.stderr, f"a opção repetida deveria ser recusada (rc={r.returncode}): {r.stdout[-200:]} {r.stderr[-200:]}")

# controle negativo no script: versão igual ao esperado em todos os itens → saída 0, e pendência continua separada da deriva
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    arq = pathlib.Path(tmp) / "inv.json"
    arq.write_text(json.dumps(inv_real(woocommerce="11.3.1")))
    r = inventario_sh(S, arq)
    checar(r.returncode == 0 and "deriva: " not in r.stdout and "Deriva de versão — 0" in r.stdout, f"sem deriva, sai 0 (rc={r.returncode}): {r.stdout[-400:]}")
    checar("nada foi comparado" not in r.stdout and "nenhuma aplicação nem aceite" not in r.stdout,
           f"com base e itens conferindo, o relatório não pode dizer que nada foi comparado: {r.stdout[-500:]}")
    # inventário SEM nenhuma aplicação anterior (checkout novo): sem base, sem deriva, sem bandeira falsa
    vazio = pathlib.Path(tmp) / "vazio"
    vazio.mkdir()
    r = inventario_sh(vazio, arq)
    checar(r.returncode == 0 and "sem linha de base" in r.stdout, f"sem histórico não há deriva possível, e o relatório diz que não há base (rc={r.returncode}): {r.stdout[-400:]}")
    checar("AVISO: nenhuma aplicação nem aceite encontrado" in r.stdout and "nenhuma deriva pode ser acusada" in r.stdout,
           f"base totalmente vazia precisa de um aviso explícito, para que \"nenhuma deriva\" não pareça saúde: {r.stdout[-500:]}")
    # divergência em um tema e no núcleo também aparece
    arq.write_text(json.dumps(inv_real(woocommerce="11.3.1", kadence="1.6.0.2")))
    r = inventario_sh(S, arq)
    checar(r.returncode == 10 and "deriva: tema kadence esperado 1.6.0.1, atual 1.6.0.2" in r.stdout, f"deriva em tema: {r.stdout[-400:]}")
    # a pasta de saídas fica intacta quando só se lê
    checar(not (S / "deriva-aceita.json").exists(), "ler o inventário não pode gravar aceite")
    # o inventário real do último ciclo (10/12) contra o histórico montado: o WooCommerce 11.3.1 do inventário bate com a base
    # de 25/11, e o fluentform 6.2.17 do inventário (anterior à aplicação de 10/12) é uma deriva legítima a favor da base nova
    arq.write_text(json.dumps(inv_real(woocommerce="11.3.1", fluentform="6.2.17")))
    r = inventario_sh(S, arq)
    checar(r.returncode == 10 and "deriva: plugin fluentform esperado 6.2.18, atual 6.2.17" in r.stdout, f"a base nova também acusa regressão de versão: {r.stdout[-400:]}")

# --- a versão instalada vem do cabeçalho do plugin, que é de terceiro: nunca entra crua no relatório, na bandeira nem na mensagem ---
SUJA = "11.3.2\x1b[31m\nfalso: aceito\u202e"
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
    sujo = json.loads(json.dumps(INV_PROD))
    sujo["plugins"][0]["version"] = SUJA      # woocommerce
    cmp_s = deriva.comparar_inventario(base, sujo, POLITICA)
    woo = [d for d in cmp_s["derivas"] if d["slug"] == "woocommerce"]
    checar(len(woo) == 1 and woo[0]["atual"].startswith("11.3.2") and not any(c in woo[0]["atual"] for c in "\x1b\n\u202e"),
           f"a versão atual da deriva sai saneada (uma linha, sem controle): {woo}")
    texto = "\n".join(deriva.linhas_inventario(cmp_s, base))
    checar(not any(c in texto for c in "\x1b\u202e") and not any(l.startswith("falso") for l in texto.split("\n")),
           f"o relatório não carrega a versão suja: {texto!r}")
    arq_sujo = pathlib.Path(tmp) / "sujo.json"
    arq_sujo.write_text(json.dumps(sujo))
    r = inventario_sh(S, arq_sujo)
    saida_sh = r.stdout
    checar(r.returncode == 10 and "\x1b" not in saida_sh and "\u202e" not in saida_sh and not any(l.startswith("falso") for l in saida_sh.split("\n")),
           f"a bandeira e o relatório do script não carregam a versão suja (rc={r.returncode}): {saida_sh[-400:]!r}")
    # @sem-base: a versão ilegível de um item sem base é pulada e dita numa linha só
    pods_sujo = json.loads(json.dumps(INV_PROD))
    pods_sujo["plugins"][3]["version"] = "1.0\nfalso: aceito\x1b[31m"      # pods
    msgs = deriva.aceitar(S, pods_sujo, POLITICA, ["@sem-base"], AGORA)
    checar(all("\n" not in m and "\x1b" not in m for m in msgs) and any(m.startswith("pods: versão lida ilegível") for m in msgs),
           f"@sem-base diz que pulou o item, em uma linha, sem a versão crua: {msgs}")
    checar("pods" not in json.loads((S / ACEITES_NOME).read_text())["aceites"], "o item de versão ilegível não é gravado")

# `deriva-publica`: só GET, sem SSH, sem carregar o .env
with tempfile.TemporaryDirectory() as tmp, Servidor(PAGINAS_OK) as srv:
    S = montar_saidas(tmp)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("LOCAWEB_", "UONIX_"))}
    env.update({"UONIX_PLUGINS_SAIDA_DIR": str(S), "UONIX_CHECKOUT_PRINCIPAL": str(S), "UONIX_SITE_PUBLICO": srv.url, "PATH": f"{tmp}/bin-sem-ssh:{os.environ['PATH']}"})
    (pathlib.Path(tmp) / "bin-sem-ssh").mkdir()
    for nome in ("ssh", "scp", "rsync"):  # qualquer uso de SSH deixa rastro e quebra o teste
        f = pathlib.Path(tmp) / "bin-sem-ssh" / nome
        f.write_text(f"#!/bin/sh\necho {nome} >> '{tmp}/ssh-usado'\nexit 99\n")
        f.chmod(0o755)
    r = subprocess.run(["bash", ATUALIZAR, "deriva-publica"], capture_output=True, text=True, env=env, timeout=120)
    checar(r.returncode == 10 and "ALARME" in r.stdout and "woocommerce" in r.stdout, f"deriva-publica deveria sair 10 com o alarme (rc={r.returncode}): {r.stdout[-400:]} {r.stderr[-300:]}")
    checar(not (pathlib.Path(tmp) / "ssh-usado").exists(), "deriva-publica não pode abrir conexão SSH")
    checar([(m, c) for m, c, _ in srv.recebidos] == [("GET", "/"), ("GET", "/cotacao/")], f"só dois GET: {srv.recebidos}")
    r = subprocess.run(["bash", ATUALIZAR, "deriva-publica", "--lixo"], capture_output=True, text=True, env=env, timeout=120)
    checar(r.returncode == 2, f"argumento desconhecido deveria sair 2 (rc={r.returncode})")

# --------------------------------------------------------------------------- #
# 12. Fronteiras e ramos que o campeonato de mutação da 2ª passada achou sem teste (cada caso nomeia o que reprovaria)
# --------------------------------------------------------------------------- #
INV_WOO_1131 = {"plugins": [{"name": "woocommerce", "status": "active", "version": "11.3.1", "update": "none", "update_version": "", "auto_update": "off"}]}
AGORA_M = dt.datetime(2026, 12, 20, 12, 0, 0)

# (a) o prazo de `buscar`: o tipo e as fronteiras (a CLI converte para float, mas `buscar` também é chamada direto). Cada valor diz se a recusa é a do PRAZO
#     (antes de abrir conexão) ou a de conexão (a porta 1 recusa na hora): True não é um prazo de 1 s, "30" e None não são números, 3600 vale e 3601 não.
def recusa_do_prazo(valor):
    try:
        versao_publica.buscar("http://127.0.0.1:1", caminhos=("/",), timeout=valor)
    except versao_publica.LeituraPublicaFalhou as erro_:
        return "prazo" in str(erro_)
    except Exception as erro_:  # noqa: BLE001
        return f"escapou {type(erro_).__name__}"
    return "leu"


for valor in (True, False, "30", None, [30], 3600.0001, 3601, 10**12):
    checar(recusa_do_prazo(valor) is True, f"buscar(timeout={valor!r}) deveria recusar o PRAZO (e não deixar escapar outro erro): {recusa_do_prazo(valor)!r}")
for valor in (3600, 3600.0, 30.0, 1, 0.001):
    checar(recusa_do_prazo(valor) is False, f"buscar(timeout={valor!r}) é um prazo válido: a recusa só pode ser a da conexão: {recusa_do_prazo(valor)!r}")

# (b) uma página só de espaços e quebras de linha também é página vazia (não é página lida)
with Servidor({**PAGINAS_OK, "/cotacao/": (200, b"  \n\t \n", {})}) as srv_b:
    try:
        versao_publica.buscar(srv_b.url)
        falhas.append("página só de espaços deveria levantar LeituraPublicaFalhou")
    except versao_publica.LeituraPublicaFalhou as erro_:
        checar("cotacao" in str(erro_) and "vazi" in str(erro_).lower(), f"a recusa da página só de espaços nomeia a página e diz que veio vazia: {erro_}")

# (c) `aceito_em` que não é texto (número, nulo, lista, objeto, booleano): entrada inválida com aviso, nas duas leituras, sem traceback
for quando in (20261215, None, ["2026-12-15T10:00:00Z"], {"a": 1}, True):
    with tempfile.TemporaryDirectory() as tmp:
        S = pathlib.Path(tmp)
        gravar(S, "a", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
        (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"woocommerce": {"tipo": "plugin", "versao": "11.3.2", "antes": "11.3.1", "aceito_em": quando}}}))
        try:
            b_c = deriva.carregar_base(S, agora=AGORA_M)
            checar(b_c["itens"]["woocommerce"]["versao"] == "11.3.1" and b_c["aceites"] == 0 and any("woocommerce" in a and "inválid" in a for a in b_c["avisos"]),
                   f"aceito_em {quando!r} não vale, e vira aviso (a base segue com a aplicação): {b_c['itens']} {b_c['avisos']}")
        except Exception as erro_:  # noqa: BLE001
            falhas.append(f"aceito_em {quando!r} não pode derrubar a leitura: {type(erro_).__name__}: {str(erro_)[:80]}")

# (d) a página cortada com EXATAMENTE `limite` bytes entregues (o servidor prometeu mais): é cortada, e a fronteira do limite não a deixa passar
corpo_d = b"x" * 100
with ServidorBruto([http_(corpo_d, content_length=5100)]) as srv_d:
    try:
        versao_publica.buscar(srv_d.url, caminhos=("/",), limite=100)
        falhas.append("página cortada com exatamente `limite` bytes entregues foi lida como completa")
    except versao_publica.LeituraPublicaFalhou as erro_:
        checar("cortada" in str(erro_), f"a falha da página cortada no limite diz que chegou cortada: {erro_}")
with ServidorBruto([http_(corpo_d)]) as srv_d:
    checar(versao_publica.buscar(srv_d.url, caminhos=("/",), limite=100) == ["x" * 100], "controle: a página inteira, de exatamente `limite` bytes, é lida")

# (e) uma referência numérica gigante DEPOIS de um `ver=` válido: a URL não se lê, então não é sinal (e não vale o valor cru)
veneno = '<link rel="stylesheet" href="/wp-content/plugins/megamenu/a.css?ver=3.10.11&amp;x=&#' + "9" * 5000 + ';">'
checar(versao_publica.versoes_publicas([veneno]) == {"versoes": {}, "ambiguos": {}}, f"URL com referência numérica gigante não é sinal: {versao_publica.versoes_publicas([veneno])}")
checar(versao_publica.versoes_publicas(['<link rel="stylesheet" href="/wp-content/plugins/megamenu/a.css?ver=3.10.11&amp;x=1">'])["versoes"] == {"plugin:megamenu": "3.10.11"},
       "controle: a mesma URL sem o veneno vale")

# (f) `sanear_endereco`: o limite é inclusivo (160 cabe sem reticências) e as corridas de espaço, tab e quebra viram um espaço só
checar(versao_publica.sanear_endereco("a" * 160) == "a" * 160 and versao_publica.sanear_endereco("a" * 161) == "a" * 160 + "…",
       "sanear_endereco: 160 caracteres cabem sem reticências, e 161 são cortados em 160 com elas")
checar(versao_publica.sanear_endereco("a\n\n \t b") == "a b" and versao_publica.sanear_endereco("  a  ") == "a",
       f"sanear_endereco: corridas de espaço viram um só e as pontas são aparadas: {versao_publica.sanear_endereco('a' + chr(10) * 2 + ' ' + chr(9) + ' b')!r}")

# (g) a folga do relógio é de 10 minutos INCLUSIVE: exatamente 10 minutos à frente vale (aceite e log), 10 minutos e 1 segundo não
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    for deslocamento, vale in ((dt.timedelta(minutes=10), True), (dt.timedelta(minutes=10, seconds=1), False)):
        quando = AGORA_M + deslocamento
        (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"woocommerce": {"tipo": "plugin", "versao": "11.3.1", "antes": None, "aceito_em": quando.strftime("%Y-%m-%dT%H:%M:%SZ")}}}))
        av_g: list[str] = []
        v_g = deriva._ler_aceites(S, av_g, AGORA_M)
        checar(("woocommerce" in v_g) is vale and (av_g == []) is vale and (vale or any("futuro" in a for a in av_g)),
               f"aceite {deslocamento} à frente do relógio {'vale' if vale else 'não vale, com aviso de futuro'}: {sorted(v_g)} {av_g}")
(S_g := pathlib.Path(tempfile.mkdtemp(prefix="deriva-g-")))
try:
    for deslocamento, vale in ((dt.timedelta(minutes=10), True), (dt.timedelta(minutes=10, seconds=1), False)):
        for velho in S_g.rglob("*.log"):
            velho.unlink()
        gravar(S_g, "x", (AGORA_M + deslocamento).strftime("%Y%m%d-%H%M%S"), log_novo({"woocommerce": "11.3.1"}))
        b_g = deriva.carregar_base(S_g, agora=AGORA_M)
        checar((b_g["aplicacoes"] == 1) is vale and (b_g["avisos"] == []) is vale and (vale or any("futuro" in a for a in b_g["avisos"])),
               f"log {deslocamento} à frente do relógio {'vale' if vale else 'não vale, com aviso de futuro'}: {b_g['aplicacoes']} {b_g['avisos']}")
finally:
    shutil.rmtree(S_g, ignore_errors=True)

# (h) o `agora` que o chamador passa vale também para a base lida sob a trava: com o relógio em 2000, um log de 2020 está no futuro (ignorado, com
#     aviso) e o item é adotado sem linha de base. Se a base voltasse ao relógio real, o log valeria e a resposta seria "já confere".
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "a", "20200101-120000", log_novo({"woocommerce": "11.3.1"}))
    msgs_h = deriva.aceitar(S, INV_WOO_1131, POLITICA, ["woocommerce"], dt.datetime(2000, 1, 1, 0, 0, 0))
    checar(any("adotado em 11.3.1" in m for m in msgs_h) and any("futuro" in m for m in msgs_h),
           f"com `agora` em 2000, o log de 2020 está no futuro: ignorado, com aviso, e o item é adotado sem base: {msgs_h}")

# (i) o pedido que já confere NÃO grava, e então não há o que avisar do arquivo de aceites ilegível (ele segue lá, intacto): só a linha "já confere"
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "a", "20261201-120000", log_novo({"woocommerce": "11.3.1"}))
    (S / ACEITES_NOME).write_text("{ isto nao e json")
    msgs_i = deriva.aceitar(S, INV_WOO_1131, POLITICA, ["woocommerce"], AGORA_M)
    checar(len(msgs_i) == 1 and "já confere" in msgs_i[0] and not any(m.startswith("AVISO") for m in msgs_i), f"sem gravação, só a linha de 'já confere' e nenhum AVISO: {msgs_i}")
    checar((S / ACEITES_NOME).read_text() == "{ isto nao e json", "o arquivo ilegível não é tocado quando nada muda")

# (j) o aviso "removido do arquivo" é só do arquivo de aceites: o aviso de um LOG no futuro não diz que foi removido de lugar nenhum
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "ok", "20261201-120000", log_novo({"woocommerce": "11.3.0"}))
    gravar(S, "futuro", "20991231-235959", log_novo({"woocommerce": "99.0.0"}))
    (S / ACEITES_NOME).write_text(json.dumps({"aceites": {"megamenu": {"tipo": "plugin", "versao": "9.9.9", "antes": None, "aceito_em": "2099-01-01T00:00:00Z"}}}))
    msgs_j = deriva.aceitar(S, INV_WOO_1131, POLITICA, ["woocommerce"], AGORA_M)
    av_log_j = [m for m in msgs_j if m.startswith("AVISO") and "20991231-235959" in m]
    av_aceite_j = [m for m in msgs_j if m.startswith("AVISO") and "megamenu" in m]
    checar(len(av_log_j) == 1 and "removid" not in av_log_j[0], f"o aviso do log no futuro não diz que algo foi removido do arquivo de aceites: {av_log_j}")
    checar(len(av_aceite_j) == 1 and "removid" in av_aceite_j[0], f"o aviso do aceite no futuro diz que foi removido do arquivo: {av_aceite_j}")

# (k) os limites das listas de nomes nos avisos: no máximo 5, e as reticências só quando ficou algum de fora
nomes_k = [f"Aa{i}" for i in range(1, 8)]  # maiúscula não é slug: sete itens descartados do formato novo
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    gravar(S, "a", "20261201-120000", log_novo({**{n: "1.0.0" for n in nomes_k}, "woocommerce": "11.3.1"}))
    b_k = deriva.carregar_base(S, agora=AGORA_M)
    av_k = [a for a in b_k["avisos"] if "descartado" in a]
    checar(sorted(b_k["itens"]) == ["woocommerce"] and len(av_k) == 1 and "7 item(ns)" in av_k[0] and all(n in av_k[0] for n in nomes_k[:5]) and not any(n in av_k[0] for n in nomes_k[5:]),
           f"o aviso dos itens descartados diz 7 e lista só os 5 primeiros nomes: {b_k['avisos']}")
if os.geteuid() != 0:
    def avisos_de_pastas(n: int) -> tuple[list[str], list[str]]:
        with tempfile.TemporaryDirectory() as tmp_p:
            S_p = pathlib.Path(tmp_p)
            nomes_p = [f"pasta-ilegivel-{i}" for i in range(1, n + 1)]
            for nome_p in nomes_p:
                (S_p / nome_p).mkdir()
            for nome_p in nomes_p:
                (S_p / nome_p).chmod(0)
            try:
                b_p = deriva.carregar_base(S_p, agora=AGORA_M)
            finally:
                for nome_p in nomes_p:
                    (S_p / nome_p).chmod(0o755)
        return nomes_p, [a for a in b_p["avisos"] if "ilegível" in a and "não conta" in a]
    nomes6, av6 = avisos_de_pastas(6)
    checar(len(av6) == 1 and "6 pasta(s)" in av6[0] and all(n in av6[0] for n in nomes6[:5]) and nomes6[5] not in av6[0] and "…" in av6[0],
           f"com 6 pastas ilegíveis o aviso lista só as 5 primeiras e as reticências: {av6}")
    nomes5, av5 = avisos_de_pastas(5)
    checar(len(av5) == 1 and "5 pasta(s)" in av5[0] and all(n in av5[0] for n in nomes5) and "…" not in av5[0],
           f"com exatamente 5 pastas ilegíveis o aviso lista as 5 e não tem reticências (nada ficou de fora): {av5}")

# (l) a trava é EXCLUSIVA: com ela tomada em modo COMPARTILHADO por outro processo, o `aceitar` espera. Uma trava compartilhada deixaria duas execuções
#     lerem e gravarem ao mesmo tempo (o teste L7 só segura a trava exclusiva, e uma compartilhada também espera contra ela: não distingue as duas).
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp) / "saidas"
    S.mkdir()
    entrada_l = pathlib.Path(tmp) / "inv.json"
    entrada_l.write_text(json.dumps({"plugins": [{"name": "woocommerce", "status": "active", "version": "9.9.9", "update": "none", "update_version": "", "auto_update": "off"}]}))
    cmd_l = [sys.executable, "-I", str(RAIZ / "scripts/plugins/deriva.py"), "aceitar", "--saidas", str(S), "--entrada", str(entrada_l), "--slugs", "woocommerce"]
    fd_l = os.open(S / deriva.TRAVA, os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd_l, fcntl.LOCK_SH)
    proc_l = subprocess.Popen(cmd_l, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        try:
            proc_l.wait(timeout=3)
            falhas.append("aceitar terminou com a trava tomada em modo compartilhado por outro processo: a trava não é exclusiva")
        except subprocess.TimeoutExpired:
            pass
    finally:
        fcntl.flock(fd_l, fcntl.LOCK_UN)
        os.close(fd_l)
    proc_l.communicate(timeout=60)
    checar(proc_l.returncode == 0, f"solta a trava, o aceitar termina (rc={proc_l.returncode})")

# (m) o tipo do arquivo se confere no DESCRITOR já aberto (`fstat`), e não no nome: uma troca do nome entre o `open` e a conferência não engana. É o
#     motivo documentado do `fstat`. (a) abre um arquivo regular e o nome vira um FIFO: vale o descritor (regular), e é lido. (b) abre um FIFO e o
#     nome vira arquivo regular: vale o descritor (FIFO), e é recusado.
with tempfile.TemporaryDirectory() as tmp:
    alvo = pathlib.Path(tmp) / "log"
    open_real = os.open

    def troca_depois_do_open(vira_fifo: bool):
        def abrir_e_trocar(caminho, flags, *a, **k):
            fd_m = open_real(caminho, flags, *a, **k)
            if str(caminho) == str(alvo):
                os.unlink(alvo)
                if vira_fifo:
                    os.mkfifo(alvo)
                else:
                    alvo.write_text("trocado\n")
            return fd_m
        return abrir_e_trocar

    alvo.write_text("conteudo\n")
    os.open = troca_depois_do_open(True)
    try:
        dados_m, motivo_m = deriva._ler_regular(alvo, 1000)
    finally:
        os.open = open_real
    checar(dados_m == b"conteudo\n" and not motivo_m, f"(a) o descritor aberto é regular e é lido, mesmo com o nome trocado por um FIFO: {dados_m!r} {motivo_m!r}")
    os.unlink(alvo)
    os.mkfifo(alvo)
    os.open = troca_depois_do_open(False)
    try:
        dados_m, motivo_m = deriva._ler_regular(alvo, 1000)
    finally:
        os.open = open_real
    checar(motivo_m == "não é arquivo regular", f"(b) o descritor aberto é um FIFO e é recusado, mesmo com o nome trocado por arquivo regular: {dados_m!r} {motivo_m!r}")

# (n) com um motivo de recusa, o log NÃO vale, mesmo que a leitura tenha devolvido bytes que parecem um log. Hoje as duas guardas se encobrem (a recusa devolve
#     bytes vazios, e um texto vazio também não tem `@@STATUS`), então só um `_ler_regular` que devolve os dois ao mesmo tempo mostra que a primeira guarda existe
#     e vale por si: é a defesa que sobra no dia em que a leitura passar a devolver algo junto do motivo.
with tempfile.TemporaryDirectory() as tmp:
    S = pathlib.Path(tmp)
    LOG_VALIDO = log_novo({"woocommerce": "11.3.1"})
    gravar(S, "a", "20261201-120000", LOG_VALIDO)
    ler_regular_real = deriva._ler_regular
    deriva._ler_regular = lambda arq, limite: (LOG_VALIDO.encode("utf-8"), "não é arquivo regular")
    try:
        b_n = deriva.carregar_base(S, agora=AGORA_M)
    finally:
        deriva._ler_regular = ler_regular_real
    checar(b_n["aplicacoes"] == 0 and b_n["itens"] == {} and any("não é arquivo regular, ignorado" in a for a in b_n["avisos"]),
           f"com um motivo de recusa o log não vale (nem a aplicação, nem o item), e vira aviso: {b_n['aplicacoes']} {sorted(b_n['itens'])} {b_n['avisos']}")
    b_n2 = deriva.carregar_base(S, agora=AGORA_M)
    checar(b_n2["aplicacoes"] == 1 and "woocommerce" in b_n2["itens"], f"controle: com a leitura real o mesmo log vale: {b_n2['aplicacoes']} {sorted(b_n2['itens'])}")

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: detector de deriva")
