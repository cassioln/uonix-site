#!/usr/bin/env python3
"""Versão que produção expõe ao público, sem SSH (P0-1).

Serve de ALARME para a deriva, não de prova: a janela SSH da Locaweb só abre por pedido e expira, e a página
pública se lê sem ela. Quem prova é o inventário (WP-CLI por SSH).

O que vale, medido em 2026-12-12 nas páginas `/` e `/cotacao/` de produção contra o WP-CLI no mesmo dia:
o `?ver=` dos ativos de um punhado de plugins e do tema pai, e o `<meta generator>` do núcleo e do Site Kit.
O que NÃO vale, e por isso a lista abaixo é de confiáveis e não de "tudo que tem cara de versão":
- `woocommerce-products-slider` publica o `?ver=` com a versão do WordPress (7.1.5), não a dele (1.13.63);
- `woo-rfq-for-woocommerce` tem o `?ver=` trocado por um carimbo pelo mu-plugin 32;
- ativos com hash ou carimbo no lugar da versão (blocos do WooCommerce, por exemplo) não dizem nada;
- o `Stable tag` do readme também não: o do pacote do WooCommerce 11.3.2 ainda dizia 11.3.1.

Quando os ativos de um item discordam entre si (ou duas páginas discordam), o item vira ambiguidade e não
sinal: quem não sabe não alarma. Uma página em cache (WP Super Cache) pode mostrar a versão anterior por
algum tempo depois de uma mudança; por isso é alarme.

Só GET, sem credencial, só http e https (inclusive nos redirecionamentos). O leitor é linear no tamanho da página:
a página que o site devolve é dado não confiável, e uma expressão regular que procura o fim de cada tag a partir de cada
abertura leva minutos num HTML de 1 MB feito de aberturas sem fechamento."""
from __future__ import annotations

import html as _html
import http.client
import re
import urllib.error
import urllib.parse
import urllib.request

# Plugins e temas cujo `?ver=` foi conferido contra o WP-CLI de produção. Item novo entra só depois de medido:
# o `?ver=` tem de igualar a versão do `wp plugin list` em ao menos duas páginas. O teste confere que todos
# existem na política (nome morto sai daqui).
PLUGINS_CONFIAVEIS = frozenset({"woocommerce", "megamenu", "kadence-blocks", "fluentform", "woocommerce-products-filter"})
TEMAS_CONFIAVEIS = frozenset({"kadence"})

SITE_PADRAO = "https://uonix.com.br"
# `/` e a página de cotação: juntas expõem 8 dos itens que a esteira acompanha (a cotação carrega o filtro de
# produtos, que a home não carrega).
PAGINAS = ("/", "/cotacao/")
LIMITE_BYTES = 3_000_000
PRAZO_MAXIMO = 3600

# `[0-9]` e `\Z`: `\d` casa dígito de qualquer escrita em Unicode (٣.١٠.١١) e `$` casa antes de um `\n` no fim. O texto do site é
# dado não confiável, e a versão que o WP-CLI imprime é ASCII.
_NUM = r"[0-9]+(?:\.[0-9]+){1,3}"
_VERSAO = re.compile(rf"^{_NUM}\Z")
# O WooCommerce publica o `?ver=` em quatro formatos: `11.3.2`, `wc-11.3.2`, `2.7.0-wc.11.3.2` (biblioteca de
# terceiro, com a versão dele na frente) e hash. Só os três primeiros dizem a versão do plugin.
_VERSAO_WOO = (re.compile(rf"^(?:wc-)?({_NUM})\Z"), re.compile(rf"^{_NUM}-wc\.({_NUM})\Z"))

_ABRE_TAG = re.compile(r"<(link|script|meta)\b", re.I)
_ATRIBUTO_URL = re.compile(r"""\b(?:href|src)\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)
# O valor do atributo é HTML: o WordPress escreve o separador como `&amp;` ou `&#038;`, e isso é decodificado antes
# de olhar a URL. A URL vale até o primeiro `#` ou espaço; o caminho do ativo vem antes do primeiro `?` e o `ver=`
# vem na query, no começo dela ou depois de um `&`. Caminho e parâmetro valem como o WordPress os escreve, em minúsculas
# (o servidor é Linux, então `/WP-CONTENT/` nem seria o ativo do site): outra grafia não é sinal, e quem não sabe não alarma.
_FIM_DA_URL = re.compile(r"[#\s]")
_CAMINHO_ATIVO = re.compile(r"/wp-content/(plugins|themes)/([a-z0-9_-]+)/")
_VER = re.compile(r"(?:^|&)ver=([^&]+)")
_META_GENERATOR = re.compile(r"""\bname\s*=\s*["']generator["']""", re.I)
_META_CONTEUDO = re.compile(r"""\bcontent\s*=\s*(?:"([^"]*)"|'([^']*)')""", re.I)


class LeituraPublicaFalhou(Exception):
    pass


def sanear_endereco(texto, limite: int = 160) -> str:
    """O endereço dado e a mensagem de uma exceção entram numa mensagem de uma linha: sem quebra de linha nem controle
    (o `\n` de um endereço virava a segunda linha do erro), e com tamanho limitado."""
    limpo = " ".join("".join(c if c.isprintable() else " " for c in str(texto)).split())
    return limpo[:limite] + ("…" if len(limpo) > limite else "")


GENERATORS = (
    (re.compile(rf"^WordPress ({_NUM})\Z"), "nucleo:wordpress"),
    (re.compile(rf"^Site Kit by Google ({_NUM})\Z"), "plugin:google-site-kit"),
)


def _tags(html: str):
    """(nome, texto) de cada `<link>`, `<script>` e `<meta>`: do `<` ao primeiro `>` depois dele, sem sobreposição.

    Linear: o primeiro `>` à frente é procurado uma vez e reaproveitado enquanto vale, e a busca recomeça depois
    dele. Sem `>` à frente, nenhuma tag seguinte fecha e a leitura termina."""
    pos = 0
    while True:
        abre = _ABRE_TAG.search(html, pos)
        if not abre:
            return
        fecha = html.find(">", abre.end())
        if fecha < 0:
            return
        yield abre.group(1).lower(), html[abre.start():fecha + 1]
        pos = fecha + 1


def _ativo(valor: str) -> tuple[str, str, str] | None:
    """(pasta, slug, ver bruto) da URL de um ativo, ou None quando a URL não é de um ativo com `?ver=`."""
    try:
        url = _html.unescape(valor)
    except ValueError:
        # Referência numérica de milhares de dígitos (`&#9999...`): o `int()` do Python recusa. O valor é do site, e uma
        # URL que não se lê não é sinal: sem ela, a leitura segue nos outros ativos.
        return None
    fim = _FIM_DA_URL.search(url)
    if fim:
        url = url[:fim.start()]
    caminho, _, query = url.partition("?")
    ativo, ver = _CAMINHO_ATIVO.search(caminho), _VER.search(query)
    if not ativo or not ver:
        return None
    return ativo.group(1), ativo.group(2), ver.group(1)


def _versao_do_ativo(slug: str, tipo: str, bruta: str) -> str | None:
    if tipo == "plugins" and slug == "woocommerce":
        for padrao in _VERSAO_WOO:
            m = padrao.match(bruta)
            if m:
                return m.group(1)
        return None
    return bruta if _VERSAO.match(bruta) else None


def _chave(tipo: str, slug: str) -> str | None:
    if tipo == "plugins" and slug in PLUGINS_CONFIAVEIS:
        return f"plugin:{slug}"
    if tipo == "themes" and slug in TEMAS_CONFIAVEIS:
        return f"tema:{slug}"
    return None


def versoes_publicas(paginas: list[str]) -> dict:
    """{"versoes": {chave: versão}, "ambiguos": {chave: [versões]}} a partir do HTML das páginas.

    A chave é `plugin:<slug>`, `tema:<slug>` ou `nucleo:wordpress`, a mesma do tipo no lock da esteira."""
    vistas: dict[str, set[str]] = {}
    for html in paginas:
        for nome, tag in _tags(html or ""):
            if nome == "meta":
                if not _META_GENERATOR.search(tag):
                    continue
                conteudo = _META_CONTEUDO.search(tag)
                # `content=""` (aspas duplas vazias) deixa o grupo 1 vazio e o 2 sem valor: os dois são "sem texto".
                texto = ((conteudo.group(1) or conteudo.group(2) or "") if conteudo else "").strip()
                for padrao, chave in GENERATORS:
                    m = padrao.match(texto)
                    if m:
                        vistas.setdefault(chave, set()).add(m.group(1))
                continue
            for aspas_duplas, aspas_simples in _ATRIBUTO_URL.findall(tag):
                ativo = _ativo(aspas_duplas or aspas_simples)
                if not ativo:
                    continue
                tipo, slug, bruta = ativo
                chave = _chave(tipo, slug)
                versao = _versao_do_ativo(slug, tipo, bruta) if chave else None
                if chave and versao:
                    vistas.setdefault(chave, set()).add(versao)
    return {
        "versoes": {k: next(iter(v)) for k, v in sorted(vistas.items()) if len(v) == 1},
        "ambiguos": {k: sorted(v) for k, v in sorted(vistas.items()) if len(v) > 1},
    }


class _SoHttp(urllib.request.HTTPRedirectHandler):
    """O urllib segue redirecionamento para `ftp://`, e o servidor (ou quem estiver no meio de um `http://`) escolhe
    o destino: a busca só vai para http e https, e recusa o resto sem abrir conexão. Também não rebaixa: quem começou em
    https não termina em http (uma página lida sem proteção no meio da cadeia poderia ser trocada por uma "verde"). O
    caminho contrário, de http para https, é o que o site faz."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # urlsplit já devolve o esquema em minúsculas (`FTP://` chega como `ftp`).
        destino = urllib.parse.urlsplit(newurl).scheme
        if destino not in ("http", "https"):
            raise urllib.error.HTTPError(newurl, code, f"redirecionamento para fora de http e https: {newurl}", headers, fp)
        if destino == "http" and urllib.parse.urlsplit(req.full_url).scheme == "https":
            raise urllib.error.HTTPError(newurl, code, f"redirecionamento de https para http: {newurl}", headers, fp)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_ABRIDOR = urllib.request.build_opener(_SoHttp)


def buscar(base: str = SITE_PADRAO, caminhos: tuple[str, ...] = PAGINAS, timeout: float = 30.0,
           limite: int = LIMITE_BYTES) -> list[str]:
    """O HTML de cada página, por GET anônimo. Qualquer falha de conexão, de status, de protocolo ou de tamanho levanta
    LeituraPublicaFalhou: uma página que faltou pode ser justamente a que mostrava a versão nova, então com uma página
    a menos não há comparação. O corte só é detectável quando o servidor prometeu o tamanho (Content-Length ou chunked):
    uma resposta sem tamanho, que termina quando a conexão fecha, cortada no meio, é indistinguível de uma completa. É
    mais um motivo para o resultado ser alarme e não prova.

    `timeout` vale por operação de socket (a conexão e cada leitura), não é prazo total: um servidor que entrega um byte
    de cada vez, sempre antes do timeout, estende a leitura enquanto durar (medido: 15 s e contando com timeout=1)."""
    # `\Z` e não `$`: o `$` aceitaria um `\n` no fim do endereço, que o http.client recusa já com a conexão aberta.
    if not re.match(r"^https?://[^/\s]+/?\Z", base or "", re.I):
        raise LeituraPublicaFalhou(f"endereço inválido (só http e https, sem caminho): {sanear_endereco(base)}")
    # O prazo é um número finito e maior que zero. `inf`, `1e999` e `1e308` passam pelo `float()` e estouram no socket com OverflowError
    # (não é OSError nem ValueError: traceback e saída 1); `nan` e `-1` chegam ao socket e voltam com a mensagem do urllib; `0` vira
    # "Operation now in progress" (socket não bloqueante). Aqui a recusa é uma só, antes de abrir qualquer conexão. O teto é o de
    # uma hora: o prazo é por operação de socket, e passar disso não é um prazo, é a falta dele.
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= PRAZO_MAXIMO:
        raise LeituraPublicaFalhou(f"prazo (timeout) inválido: {sanear_endereco(timeout, 40)}; use um número de segundos maior que 0 e até {PRAZO_MAXIMO}")
    paginas = []
    for caminho in caminhos:
        url = base.rstrip("/") + caminho
        try:
            # A requisição é montada aqui dentro: `http://[::1` passa no regex do endereço e o `Request` o recusa com ValueError.
            req = urllib.request.Request(url, headers={"User-Agent": "uonix-deriva/1.0", "Accept-Encoding": "identity"})
            with _ABRIDOR.open(req, timeout=timeout) as r:
                corpo = r.read(limite + 1)
                # O `read()` do http.client devolve o que veio, sem erro, quando a conexão fecha antes do `Content-Length`: uma
                # página cortada seria lida como completa, e a versão que estava no pedaço que faltou nunca seria vista.
                # `r.length` é o que o servidor prometeu e ainda não entregou; só zera quando a página veio inteira.
                if len(corpo) <= limite and getattr(r, "length", 0):
                    raise LeituraPublicaFalhou(f"{url} chegou cortada: faltaram {r.length} bytes do que o servidor prometeu")
        except (http.client.HTTPException, OSError, ValueError) as erro:
            # OSError cobre URLError e HTTPError (subclasses) e os erros de rede e de tempo. HTTPException (IncompleteRead de um
            # chunked cortado, BadStatusLine de uma resposta que não é HTTP, InvalidURL de uma porta que não é número) não é
            # OSError: sem ela aqui, a falha sairia como traceback e exit 1. ValueError cobre o endereço que o `Request` recusa
            # (`http://[::1`) e o nome que não se codifica (`exemplo..invalido`, UnicodeError).
            raise LeituraPublicaFalhou(f"não consegui ler {url}: {sanear_endereco(erro)}") from erro
        if len(corpo) > limite:
            raise LeituraPublicaFalhou(f"{url} passa do limite de {limite} bytes")
        if not corpo.strip():
            # Um 200 sem corpo (ou um 204) não é página: a comparação a leria como "esta página não mostra nenhum item", e o que só ela mostra
            # (o filtro de produtos está em `/cotacao/`) sairia da vigília sem aviso, com a saída 0. Silêncio não é verde.
            raise LeituraPublicaFalhou(f"{url} veio vazia (HTTP 200 ou 204 sem corpo): a página não foi lida e a comparação não pode seguir sem ela")
        paginas.append(corpo.decode("utf-8", errors="replace"))
    return paginas
