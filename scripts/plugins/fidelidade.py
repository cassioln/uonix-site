#!/usr/bin/env python3
"""Fidelidade entre o ensaio e produção (P0-2).

O ensaio só vale para o que produção de fato roda. Em 2026-11-25 o WooCommerce 11.3.1 só passou na
jornada com o mu-plugin 34, que ainda estava só no master; nada na esteira comparava o código gerenciado,
e a diferença só apareceu na leitura manual do log. Aqui ficam as comparações que a esteira passa a fazer:

- o código gerenciado (tema filho e mu-plugins `uonix-*`, sem `uonix-local`): o manifesto sha256 do que o
  contêiner do ensaio SERVE contra o de produção, com o MESMO escopo do `scripts/prepare-deploy-bundle.sh`.
  A referência é o contêiner, e não o repositório: é o que o ensaio de fato exercitou;
- o ambiente de execução (PHP, WP-CLI e servidor de banco): o do ensaio contra o de produção.

Produção é lida por uma única conexão SSH somente leitura (o snippet está em `atualizar.sh`, junto da
leitura do inventário) e entra aqui como texto. Este módulo nunca abre conexão: são funções puras.

Uso (o `aplicar-producao` o chama; o texto vem de produção pelo stdin):
    fidelidade.py extrair < resposta-da-conexao      imprime só as linhas do manifesto, ou sai 2 se vier parcial
    fidelidade.py conferir --lock ARQ < manifesto    compara com o que o ensaio exercitou
Saída: 0 igual ao do ensaio (ou lock anterior ao P0-2, com aviso), 2 diferente ou ilegível.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys

LINHA = re.compile(r"^([0-9a-f]{64})  (\S.*)$")
# `\Z` e não `$`: o `$` casa antes de um `\n` no fim, e o texto do banco vira parte do lock e do relatório.
HEX64 = re.compile(r"^[0-9a-f]{64}\Z")
VERSAO = re.compile(r"^[0-9][0-9A-Za-z.+_~-]*\Z")
# Sem quebra de linha, tabulação nem controle.
TEXTO_SEGURO = re.compile(r"^[ -~]{1,120}\Z")
LIMITE_LISTA = 20
LIMITE_RELATORIO = 5
# O maior caminho do código gerenciado hoje tem 96 caracteres; 200 dá folga e ainda cabe numa linha do relatório.
LIMITE_CAMINHO = 200

# Os dois comandos abaixo rodam em produção (por SSH, em `atualizar.sh`) e no contêiner do ensaio. O texto
# é o mesmo nos dois lados de propósito: a comparação só vale se ambos medem a mesma coisa. O
# test-plugins-fidelidade.py confere que o `atualizar.sh` contém exatamente estes textos.
#
# A listagem: um sha256sum por lote de arquivos, ordenado, e o total impresso DEPOIS da última linha pelo
# próprio awk. Conexão cortada no meio: o total não chega.
# O stderr do `find` e do `sha256sum` entra na lista (`2>&1`), e não vai para o lixo: um arquivo ou uma pasta que o
# usuário do SSH não consegue ler (`Permission denied`) só aparece ali, e o total do awk conta as linhas que
# passaram por ele. Com `2>/dev/null` o manifesto saía "completo" SEM esse arquivo e a leitura valia. Com a
# reclamação na lista, a linha não é de manifesto e `ler_manifesto` recusa a leitura inteira, nomeando o arquivo.
LISTAGEM = ("find themes/kadence-child mu-plugins -type f -exec sha256sum {} + 2>&1 | LC_ALL=C sort -k2 | "
            "awk '{ print } END { print \"@@MANIFESTO_TOTAL\"; print NR }'")
# No contêiner do ensaio o `wp-content` é fixo (a imagem do WordPress); o `local/compose.yml` monta ali o
# tema filho e os mu-plugins do checkout, e o teste confere que as duas coisas continuam batendo.
RAIZ_CONTEUDO_CONTEINER = "/var/www/html/wp-content"
COMANDO_SERVIDO = f"cd {RAIZ_CONTEUDO_CONTEINER} && echo '@@MANIFESTO' && {LISTAGEM}"
# PHP sem aspas simples: vai entre aspas simples dentro de um comando de shell.
EVAL_AMBIENTE = ('echo json_encode(array("php" => PHP_VERSION, "wp_cli" => defined("WP_CLI_VERSION") ? WP_CLI_VERSION : "", '
                 '"db" => $GLOBALS["wpdb"]->db_server_info()));')


class FidelidadeInvalida(ValueError):
    pass


def linhas_do_servidor(texto: str) -> list[str]:
    """As linhas da saída de produção, divididas como o SERVIDOR as conta: só `\\n` separa (o `awk NR` do total conta registros por
    quebra de linha), e um `\\r` no fim de uma linha (CRLF, de uma saída que passou por um terminal) não faz parte dela.

    Não é `str.splitlines()`: ele também parte em U+2028, U+2029, U+0085 (NEL), VT, FF, FS, GS, RS e `\\r` solto. Um arquivo com um desses
    no nome virava duas "linhas", a segunda não era de manifesto, e a leitura inteira era recusada como "manifesto incompleto" (3 linhas
    lidas de 2), mesmo com o nome fora do escopo gerenciado e sem nomear o arquivo. Quem decide é o filtro de escopo e a regra do nome."""
    partes = texto.split("\n")
    if partes and partes[-1] == "":
        partes.pop()  # a quebra de linha do fim não abre uma linha nova
    return [p[:-1] if p.endswith("\r") else p for p in partes]


# Só dígitos ASCII e até nove: `str.isdigit()` aceita "²" e "①", que `int()` recusa com ValueError, e uma cadeia
# de milhares de dígitos passa do limite de conversão do Python.
TOTAL = re.compile(r"[0-9]{1,9}")


def ler_total(texto: str | None) -> int:
    """O total de arquivos que o servidor imprime DEPOIS da última linha do manifesto. Sem ele, ou com texto que não
    é um número, a conexão foi cortada ou a saída não é de quem se esperava."""
    if not TOTAL.fullmatch(texto or ""):
        raise FidelidadeInvalida("o servidor não informou o total de arquivos do manifesto (conexão cortada?)")
    return int(texto)


def sanear(texto, limite: int = 200) -> str:
    """Texto que vem de fora (saída de produção, exceção do contêiner) e entra no lock selado e no
    relatório: uma linha só, sem caractere de controle ou de formatação, com tamanho limitado."""
    limpo = " ".join("".join(c if c.isprintable() else " " for c in str(texto)).split())
    return limpo[:limite] + ("…" if len(limpo) > limite else "")


def gerenciado(caminho: str) -> bool:
    """O que o deploy publica: `scripts/prepare-deploy-bundle.sh` leva o tema filho, o `uonix-core.php`
    e cada pasta `uonix-*` de mu-plugins, menos `uonix-local`, e nunca `.DS_Store` nem `._*`.
    O `rsync --exclude` do bundle casa o NOME de cada componente do caminho: uma pasta `._x` ou `.DS_Store` sai
    inteira, com tudo o que há dentro. Por isso o filtro olha todos os componentes, e não só o nome do arquivo."""
    if any(parte == ".DS_Store" or parte.startswith("._") for parte in caminho.split("/")):
        return False
    if caminho.startswith("themes/kadence-child/"):
        return True
    if caminho == "mu-plugins/uonix-core.php":
        return True
    m = re.match(r"^mu-plugins/(uonix-[^/]+)/.+", caminho)
    return bool(m and m.group(1) != "uonix-local")


def ler_manifesto(texto: str) -> dict[str, str]:
    """`<sha256>  <caminho>` por linha, como `sha256sum` imprime. Linhas fora do escopo gerenciado são
    ignoradas (o servidor pode ter o `uonix-local`); qualquer outra coisa que não seja manifesto é
    recusada, e manifesto sem nenhum arquivo gerenciado também: uma conexão cortada não pode virar
    "sem diferença"."""
    manifesto: dict[str, str] = {}
    for bruta in linhas_do_servidor(texto):
        if not bruta.strip():
            continue
        m = LINHA.match(bruta.rstrip("\r"))
        if not m:
            raise FidelidadeInvalida(f"linha que não é de manifesto: {sanear(bruta, 200)}")
        sha, caminho = m.groups()
        partes = caminho.split("/")
        if caminho.startswith("/") or ".." in partes or "." in partes or "" in partes:
            raise FidelidadeInvalida(f"caminho inseguro no manifesto: {caminho[:80]!r}")
        if not gerenciado(caminho):
            continue
        # O nome vai cru para o lock selado, o relatório e o stderr: controle (ESC), formatação (U+202E inverte o
        # texto, U+200B é invisível), espaço que não é o comum e tamanho absurdo não entram.
        if len(caminho) > LIMITE_CAMINHO or not caminho.isprintable():
            raise FidelidadeInvalida("nome de arquivo fora do padrão no manifesto (caractere de controle ou de formatação, "
                                     f"ou mais de {LIMITE_CAMINHO} caracteres): {sanear(caminho, 80)}")
        if caminho in manifesto and manifesto[caminho] != sha:
            raise FidelidadeInvalida(f"caminho repetido com hashes diferentes: {caminho[:80]!r}")
        manifesto[caminho] = sha
    if not manifesto:
        raise FidelidadeInvalida("manifesto sem nenhum arquivo gerenciado: a leitura não trouxe o código")
    return manifesto


def comparar(ensaio: dict[str, str], producao: dict[str, str]) -> dict[str, list[str]]:
    """O que diverge, nomeado e em ordem: só no ensaio (falta o deploy), só em produção (o próximo
    deploy o apagaria) e com conteúdo diferente."""
    return {
        "so_ensaio": sorted(set(ensaio) - set(producao)),
        "so_producao": sorted(set(producao) - set(ensaio)),
        "diferentes": sorted(c for c in set(ensaio) & set(producao) if ensaio[c] != producao[c]),
    }


def agregado(manifesto: dict[str, str]) -> str:
    """Um hash do manifesto inteiro: as linhas `<sha>  <caminho>`, ordenadas por caminho."""
    return hashlib.sha256("".join(f"{s}  {p}\n" for p, s in sorted(manifesto.items())).encode()).hexdigest()


def ler_ambiente(texto: str) -> dict[str, str]:
    """`{"php": ..., "wp_cli": ..., "db": ...}` lido de produção. Falta de campo ou texto estranho é recusado."""
    try:
        dados = json.loads(texto)
    except (TypeError, ValueError, RecursionError) as erro:
        # RecursionError: um JSON aninhado fundo demais estoura a pilha do Python 3.9 a 3.12.
        raise FidelidadeInvalida(f"ambiente de produção ilegível: {type(erro).__name__}: {str(erro)[:120]}") from erro
    if not isinstance(dados, dict):
        raise FidelidadeInvalida("ambiente de produção não é um objeto")
    saida: dict[str, str] = {}
    for campo in ("php", "wp_cli", "db"):
        valor = dados.get(campo)
        if not isinstance(valor, str) or not TEXTO_SEGURO.match(valor):
            raise FidelidadeInvalida(f"ambiente de produção sem {campo} válido")
        saida[campo] = valor
    for campo in ("php", "wp_cli"):
        if not VERSAO.match(saida[campo]):
            raise FidelidadeInvalida(f"{campo} de produção com formato inesperado: {saida[campo]!r}")
    return saida


def _serie(valor: str) -> tuple[str, ...]:
    """Série x.y de uma versão: 8.5.12 -> (8, 5). No banco, a versão vem no início ("10.11.19-MariaDB-...");
    o prefixo "5.5.5-" que o MariaDB põe no handshake por compatibilidade não é a versão."""
    valor = re.sub(r"^5\.5\.5-(?=\d)", "", valor)
    m = re.match(r"^\D*(\d+)\.(\d+)", valor)
    return (m.group(1), m.group(2)) if m else (valor,)


def comparar_ambiente(ensaio: dict[str, str], producao: dict[str, str]) -> list[dict[str, str]]:
    """Divergência é série diferente (8.4 x 8.5, WP-CLI 2.x x 3.x, MariaDB 10.6 x 10.11). Só o patch (8.5.12 x 8.5.13) não
    conta: é a regra escolhida (a esteira compara a série), sem medição que a sustente nem que a desminta. Se um patch
    passar a importar, a regra muda aqui e no teste."""
    divergencias = []
    for item in ("php", "wp_cli", "db"):
        a, b = ensaio.get(item, ""), producao.get(item, "")
        if _serie(a) != _serie(b):
            divergencias.append({"item": item, "ensaio": a, "producao": b})
    return divergencias


def avaliar(manifesto_ensaio: dict[str, str], ambiente_ensaio: dict[str, str], producao: dict | None) -> dict:
    """O que o lock selado grava (JSON puro). `producao` é o que o inventário leu: {"manifesto", "ambiente"}
    ou {"erro": motivo}; sem ele (inventário antigo), o resultado é vermelho, com o motivo.
    O `codigo_confere` só é verdadeiro sem NENHUMA diferença. Divergência de ambiente é aviso, e ambiente
    que não pôde ser lido (de um lado ou do outro) também: o código ainda é comparado."""
    ambiente_ensaio = ambiente_ensaio or {}
    base = {"codigo_confere": False, "arquivos": len(manifesto_ensaio), "manifesto_sha256": agregado(manifesto_ensaio),
            "ambiente_ensaio": ambiente_ensaio}
    if not isinstance(producao, dict):
        return {**base, "motivo": "o inventário de produção não trouxe o código gerenciado (leitura anterior ao P0-2); refaça o inventário"}
    if "erro" in producao or "manifesto" not in producao:
        return {**base, "motivo": f"a leitura do código de produção falhou: {sanear(producao.get('erro', 'sem manifesto'))}"}
    d = comparar(manifesto_ensaio, producao["manifesto"])
    ambiente_prod = producao.get("ambiente") or {}
    saida = {
        **base,
        "codigo_confere": not any(d.values()),
        "so_ensaio": d["so_ensaio"][:LIMITE_LISTA], "total_so_ensaio": len(d["so_ensaio"]),
        "so_producao": d["so_producao"][:LIMITE_LISTA], "total_so_producao": len(d["so_producao"]),
        "diferentes": d["diferentes"][:LIMITE_LISTA], "total_diferentes": len(d["diferentes"]),
        "ambiente_producao": ambiente_prod,
        "divergencias_ambiente": [],
    }
    if not ambiente_ensaio:
        saida["motivo_ambiente"] = "o ambiente do ensaio não foi lido (PHP, WP-CLI, banco)"
    elif not ambiente_prod:
        saida["motivo_ambiente"] = f"o ambiente de produção não foi lido: {sanear(producao.get('erro_ambiente', 'sem registro'))}"
    else:
        saida["divergencias_ambiente"] = comparar_ambiente(ambiente_ensaio, ambiente_prod)
    return saida


def descrever(fid: dict) -> list[str]:
    """As linhas do relatório do ensaio sobre a fidelidade com produção (o que o lock grava)."""
    if fid.get("codigo_confere") is True:
        linhas = [f"- fidelidade com produção: código gerenciado igual ao de produção ({fid.get('arquivos')} arquivos)"]
    elif fid.get("motivo"):
        linhas = [f"- fidelidade com produção: NÃO CONFERIDA: {fid['motivo']}"]
    else:
        linhas = ["- fidelidade com produção: DIVERGE: o ensaio exercitou código gerenciado diferente do que produção roda hoje"]
        for chave, rotulo in (("so_ensaio", "falta em produção"), ("diferentes", "conteúdo diferente em produção"),
                              ("so_producao", "só existe em produção")):
            lista = [str(x) for x in (fid.get(chave) or [])]
            if lista:
                mais = max(int(fid.get(f"total_{chave}") or 0), len(lista)) - LIMITE_RELATORIO
                linhas.append(f"  - {rotulo}: {', '.join(lista[:LIMITE_RELATORIO])}" + (f" (e mais {mais})" if mais > 0 else ""))
        linhas.append("  - publique o master por deploy antes de aplicar: a aplicação confere produção de novo e recusa "
                      "enquanto o código não for o mesmo")
    for d in fid.get("divergencias_ambiente") or []:
        linhas.append(f"  - ambiente: {d['item']} no ensaio {d['ensaio']}, em produção {d['producao']} (série diferente)")
    if fid.get("motivo_ambiente"):
        linhas.append(f"  - ambiente: {fid['motivo_ambiente']}")
    return linhas


def formato_invalido(fidelidade) -> str | None:
    """Motivo para o `lock.py` e o `conferir` recusarem o lock por estar MALFORMADO, ou None. Quem chama só chega
    aqui com o campo PRESENTE: o lock anterior ao P0-2 é o que não tem o campo, e é aceito sem chamar esta função.
    O campo presente e nulo não é lock antigo (o ensaio de hoje sempre grava um objeto) e é recusado.
    Divergência de código registrada no ensaio NÃO recusa o lock aqui: o deploy pendente pode ter saído depois
    do ensaio, e quem decide é `conferir_producao`, lendo produção na hora de aplicar."""
    if fidelidade is None:
        return "campo fidelidade do lock é nulo (o lock anterior ao P0-2 é o que não tem o campo)"
    if not isinstance(fidelidade, dict):
        return "campo fidelidade do lock malformado (não é um objeto)"
    if not isinstance(fidelidade.get("codigo_confere"), bool):
        return "campo fidelidade do lock malformado (codigo_confere ausente ou não booleano)"
    sha = fidelidade.get("manifesto_sha256")
    if not isinstance(sha, str) or not HEX64.match(sha):
        return "campo fidelidade do lock malformado (manifesto_sha256 ausente ou inválido)"
    return None


def conferir_producao(bruto: str, fidelidade) -> tuple[bool, str]:
    """No momento de aplicar: o manifesto lido AGORA de produção tem de ser o que o ensaio exercitou.
    O ensaio pode ter achado diferença (deploy pendente) e o deploy ter saído depois; ou produção pode
    ter mudado depois do ensaio. Só vale o que produção tem agora. Lock anterior ao P0-2 passa, com
    aviso, porque não tem o que comparar."""
    if fidelidade is None:
        return True, "AVISO: lock anterior ao P0-2; o código gerenciado de produção não foi conferido contra o ensaio"
    try:
        lido = ler_manifesto(bruto)
    except FidelidadeInvalida as erro:
        return False, f"não consegui ler o manifesto do código gerenciado de produção: {erro}"
    if agregado(lido) == fidelidade.get("manifesto_sha256"):
        if fidelidade.get("codigo_confere") is True:
            return True, f"código gerenciado de produção igual ao do ensaio ({len(lido)} arquivos)"
        if any(fidelidade.get(f"total_{k}") for k in ("so_ensaio", "so_producao", "diferentes")):
            return True, (f"código gerenciado de produção igual ao do ensaio ({len(lido)} arquivos); "
                          "o deploy que faltava no dia do ensaio já foi feito")
        return True, (f"código gerenciado de produção igual ao do ensaio ({len(lido)} arquivos); o ensaio não pôde comparar "
                      f"com produção ({sanear(fidelidade.get('motivo', 'sem motivo'))}), mas a leitura de agora confere")
    nomes = []
    for chave, rotulo in (("so_ensaio", "falta em produção"), ("diferentes", "conteúdo diferente em produção"),
                          ("so_producao", "só existe em produção")):
        lista = fidelidade.get(chave) or []
        if isinstance(lista, list) and lista:
            nomes.append(f"{rotulo}: {', '.join(str(x) for x in lista[:5])}")
    if fidelidade.get("codigo_confere") is False and nomes:
        return False, (f"o ensaio exercitou código gerenciado que produção ainda não tem ({'; '.join(nomes)}); "
                       "publique o master por deploy e rode a aplicação de novo (o lock continua válido até vencer)")
    return False, ("o código gerenciado de produção mudou desde o ensaio (o manifesto de produção não é o que o ensaio exercitou); "
                   "refaça o ensaio")


def extrair_manifesto(saida: str) -> str:
    """O que vem entre `@@MANIFESTO` e `@@MANIFESTO_TOTAL` na resposta da conexão do `aplicar-producao`
    (que também traz `JANELA-ABERTA` e ruído de banner). O total é impresso DEPOIS da última linha e
    precisa bater com as linhas lidas: sem ele, ou com outro número, a conexão foi cortada e o manifesto
    é parcial. Devolve só as linhas do manifesto."""
    linhas = linhas_do_servidor(saida)
    if "@@MANIFESTO" not in linhas:
        raise FidelidadeInvalida("a resposta de produção não trouxe o manifesto do código gerenciado")
    inicio = len(linhas) - 1 - linhas[::-1].index("@@MANIFESTO")
    corpo: list[str] = []
    total = None
    for n in range(inicio + 1, len(linhas)):
        if linhas[n] == "@@MANIFESTO_TOTAL":
            total = linhas[n + 1].strip() if n + 1 < len(linhas) else ""
            break
        corpo.append(linhas[n])
    esperado = ler_total(total)
    util = [l for l in corpo if l.strip()]
    if len(util) != esperado:
        raise FidelidadeInvalida(f"manifesto incompleto: {len(util)} linhas lidas de {total}")
    if not util:
        raise FidelidadeInvalida("manifesto com zero linhas: o servidor não listou nenhum arquivo")
    return "\n".join(util)


def ler_stdin_utf8() -> str:
    """O stdin como texto UTF-8 estrito. O `sys.stdin.read()` troca o erro por um traceback (UnicodeDecodeError) ou, no
    locale C, devolve caracteres de escape que quebram adiante; um nome de arquivo que não é texto não é o código
    gerenciado que o ensaio exercitou, e a resposta é recusada com o motivo."""
    bruto = sys.stdin.buffer.read()
    try:
        return bruto.decode("utf-8")
    except UnicodeDecodeError as erro:
        raise FidelidadeInvalida(f"a resposta de produção não é texto UTF-8 ({erro.reason}, no byte {erro.start})") from erro


def main(argv: list[str]) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="comando", required=True)
    sub.add_parser("extrair")
    c = sub.add_parser("conferir")
    c.add_argument("--lock", required=True, type=pathlib.Path)
    c.add_argument("--resposta-bruta", action="store_true",
                   help="o stdin é a resposta inteira da conexão (JANELA-ABERTA, manifesto marcado e total), e não só o manifesto")
    a = p.parse_args(argv)
    if a.comando == "extrair":
        try:
            print(extrair_manifesto(ler_stdin_utf8()))
        except FidelidadeInvalida as erro:
            print(f"Erro: {erro}", file=sys.stderr)
            return 2
        return 0
    try:
        lock = json.loads(a.lock.read_text())
    except (OSError, ValueError, RecursionError) as erro:
        print(f"Erro: lock ilegível: {type(erro).__name__}: {str(erro)[:120]}", file=sys.stderr)
        return 2
    if not isinstance(lock, dict):
        print("Erro: lock malformado (não é um objeto)", file=sys.stderr)
        return 2
    fid = None  # lock anterior ao P0-2: sem o campo, não há o que comparar
    if "fidelidade" in lock:
        motivo = formato_invalido(lock["fidelidade"])
        if motivo:
            print(f"Erro: {motivo}", file=sys.stderr)
            return 2
        fid = lock["fidelidade"]
    try:
        entrada = ler_stdin_utf8()
    except FidelidadeInvalida as erro:
        print(f"não consegui ler o manifesto do código gerenciado de produção: {erro}", file=sys.stderr)
        return 2
    if a.resposta_bruta and fid is not None:
        # Lock anterior ao P0-2 (sem o campo) não precisa do manifesto na resposta: nada a comparar.
        try:
            entrada = extrair_manifesto(entrada)
        except FidelidadeInvalida as erro:
            print(f"não consegui ler o manifesto do código gerenciado de produção: {erro}", file=sys.stderr)
            return 2
    ok, mensagem = conferir_producao(entrada, fid)
    print(mensagem, file=sys.stdout if ok else sys.stderr)
    return 0 if ok else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
