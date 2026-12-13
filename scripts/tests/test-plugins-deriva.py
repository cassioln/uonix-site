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
import subprocess
import sys
import tempfile
import threading
import time

RAIZ = pathlib.Path(__file__).resolve().parents[2]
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
    # código próprio (camada propria) nunca é deriva: a versão do kadence-child muda a cada deploy
    com_base_propria = deriva.carregar_base(S)
    com_base_propria["itens"]["kadence-child"] = {"versao": "1.0", "origem": "teste", "quando": AGORA}
    checar(all(d["slug"] != "kadence-child" for d in deriva.comparar_inventario(com_base_propria, INV_PROD, POLITICA)["derivas"]),
           "o tema filho é código próprio: a versão dele muda a cada deploy e não é deriva")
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
    b2 = deriva.carregar_base(S)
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
    # arquivo de aceites ilegível: a base cai para os logs (acusa mais, nunca menos) e avisa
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
    # gravação atômica: nunca fica arquivo temporário para trás
    deriva.aceitar(S, INV_PROD, POLITICA, ["woocommerce"], AGORA)
    checar(sorted(p.name for p in S.iterdir() if "deriva" in p.name) == ["deriva-aceita.json"], f"sobrou arquivo temporário: {estado()}")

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
DE_VERSAO = {
    "versão numérica": {"plugins": [{"name": "pods", "status": "active", "version": 3}]},
    "versão nula": {"plugins": [{"name": "pods", "status": "active", "version": None}]},
    "versão lista": {"plugins": [{"name": "pods", "status": "active", "version": ["3"]}]},
}
with tempfile.TemporaryDirectory() as tmp:
    S = montar_saidas(tmp)
    base = deriva.carregar_base(S)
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
    # e o inventário bem formado continua saindo como antes: com o incidente de 10/12 (WooCommerce 11.3.2 contra 11.3.1), 10
    arq.write_text(json.dumps(INV_PROD))
    r = subprocess.run([sys.executable, "-I", str(INVENTARIO_PY), "--entrada", str(arq), "--saidas", str(S)], capture_output=True, text=True, timeout=60)
    checar(r.returncode == 10 and "deriva: plugin woocommerce esperado 11.3.1, atual 11.3.2" in r.stdout,
           f"inventário bem formado continua saindo 10 com a deriva nomeada (rc={r.returncode}): {(r.stdout + r.stderr)[-300:]}")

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

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: detector de deriva")
