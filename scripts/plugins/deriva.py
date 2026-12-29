#!/usr/bin/env python3
"""Deriva de versão em produção (P0-1): a produção não pode mudar de versão sem a esteira saber.

Em 2026-12-10 o WooCommerce de produção foi de 11.3.1 para 11.3.2 sozinho (atualização automática do
WordPress, causa não provada), com `auto_update=off` em todos os itens. O `inventario` só olhava o
interruptor do painel, então a guarda seguiu verde e a regra de ouro ("o que vai para produção é o que foi
ensaiado") deixou de valer sem aviso.

A LINHA DE BASE é o que a esteira sabe que está em produção, por item:
- o que a última aplicação deixou (as linhas `@@VERSAO` do bloco final do log do job, lidas por
  `relatorio_email.versoes_finais`, que só aceita log com `@@STATUS=` e nunca lê uma versão pela metade);
- o que o Cassio reconheceu depois (`--aceitar-deriva`), gravado em `deriva-aceita.json`, ao lado dos
  registros de ensaio, fora do git;
vale o mais recente, item a item.

DERIVA é a versão atual ser diferente da linha de base. Quem prova é o inventário (WP-CLI por SSH);
o que o site mostra ao público (`versao_publica.py`) só dá o alarme, com a janela SSH fechada.

Código próprio (camada `propria`: o tema filho) nunca entra: a política o define como "publicado pelo deploy, nunca por
atualização", então a esteira não o aplica e não há linha de base para ele. A versão que ele declara nem serve de sinal: o
`Version:` do style.css não mudou desde o primeiro commit (27 commits no tema), e os 42 inventários de produção guardados, de
07/10 a 09/12, trazem todos `1.4.3.1768277389`. Quem prova que o tema publicado é o do repositório é o manifesto (P0-2).
Item que a esteira nunca aplicou não tem linha de base e não pode derivar; `--aceitar-deriva` o adota."""
from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import re
import stat
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import relatorio_email  # noqa: E402
import versao_publica  # noqa: E402
from fidelidade import sanear  # noqa: E402

RAIZ = pathlib.Path(__file__).resolve().parents[2]
POLITICA_PADRAO = RAIZ / "ops" / "plugins" / "politica.json"

ACEITES = "deriva-aceita.json"
# Arquivo de trava (flock) ao lado dos aceites: duas execuções de `aceitar` ao mesmo tempo não se atropelam.
TRAVA = ".deriva-aceita.lock"
# Um log ou um aceite com data à frente do relógio vale mais que qualquer aplicação seguinte e travaria a deriva num valor
# que ninguém conferiu. Passando desta folga (relógios de máquinas diferentes, fuso mal informado), vira aviso e não vale.
FOLGA_RELOGIO = dt.timedelta(minutes=10)
LIMITE_LOG = 2_000_000
IGNORADOS = {"must-use", "dropin"}
# `\Z` e não `$`: o `$` casa antes de um `\n` no fim, e o nome e a versão vêm de produção (terceiro) e vão para um arquivo.
SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*\Z")
SEM_BASE = "@sem-base"
VERSAO = re.compile(r"^[0-9][0-9A-Za-z.+_-]*\Z")
_LOG = re.compile(r"^aplicar-plugins-([0-9]{8}-[0-9]{6})\.log\Z")
# Igual ao `_STATUS_FINAL` do relatorio_email (a mesma marca do job): `[0-9]`, e o `$` com `re.M` é o fim da linha.
_STATUS = re.compile(r"^@@STATUS=[0-9]+$", re.M)
_FORMATO_HORA = "%Y-%m-%dT%H:%M:%SZ"
# O `strptime` com `%Y` aceita o ano em dígitos de outra escrita (medido em 3.9.20 e 3.14.5: '٢٠٢٦-12-15T10:00:00Z' vira 2026-12-15 10:00),
# e o aceite entraria na base com uma data que ninguém escreveu. O que o `aceitar` grava é ASCII; qualquer outra coisa não é data do aceite.
_ACEITO_EM = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")
# (chave no inventário, tipo no lock)
TIPOS = (("plugins", "plugin"), ("temas", "tema"), ("nucleo", "nucleo"))


class DerivaInvalida(Exception):
    pass


def _hora_do_aceite(texto) -> dt.datetime:
    """A hora de um aceite (UTC, sem fuso). ValueError se não for texto no formato que o `aceitar` grava, em dígitos ASCII."""
    if not isinstance(texto, str) or not _ACEITO_EM.fullmatch(texto):
        raise ValueError("data do aceite fora do formato")
    return dt.datetime.strptime(texto, _FORMATO_HORA)


def _ler_regular(arq: pathlib.Path, limite: int) -> tuple[bytes, str]:
    """Lê `arq` só se for arquivo regular de até `limite` bytes: devolve (bytes, "") ou (b"", motivo). OSError de abrir ou ler propaga.

    Abre sem bloquear e confere o tipo no descritor já aberto (`fstat`), não no nome: um FIFO com o nome do arquivo pendura o `open()`
    comum até alguém escrever nele, e um `stat` seguido de `open` deixa uma troca entre as duas chamadas. O link é seguido, e o que
    vale é o destino. O tamanho não vem do `fstat` (um arquivo que ainda cresce, ou um sistema de arquivos que informa tamanho 0, o
    enganaria): a leitura para em `limite + 1` bytes, e passar disso é recusar. Um arquivo de 10 GB custa a leitura de `limite` bytes."""
    try:
        with open(arq, "rb", opener=lambda caminho, flags: os.open(caminho, flags | os.O_NONBLOCK)) as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return b"", "não é arquivo regular"
            dados = f.read(limite + 1)
    except IsADirectoryError:  # uma pasta com o nome do arquivo: o `open` recusa antes do `fstat`, e a mensagem é a mesma do FIFO
        return b"", "não é arquivo regular"
    if len(dados) > limite:
        return b"", f"acima do limite de {limite} bytes"
    return dados, ""


def _ler_aceites(saidas: pathlib.Path, avisos: list[str], agora: dt.datetime, limite: int = LIMITE_LOG) -> dict[str, dict]:
    """As entradas válidas de deriva-aceita.json. O que não vale vira aviso e é ignorado; `agora` (UTC, sem fuso) separa o aceite
    com data à frente do relógio. Sem o aceite, um item que tem versão de uma aplicação volta a acusar a deriva; um item que só
    tinha o aceite (a esteira nunca o aplicou) volta a ficar sem linha de base, e aí ele deixa de ser vigiado até ser adotado de
    novo: por isso o aviso aparece no relatório e na saída do aceitar."""
    arq = saidas / ACEITES
    try:
        # Sem `exists()` antes: numa pasta sem travessia ele levanta PermissionError no Python 3.9 a 3.12 e devolve False no 3.14 (medido),
        # e o `False` esconde o erro. Abrir direto deu o mesmo resultado nas quatro versões medidas (3.9, 3.11, 3.12 e 3.14): não existe
        # (sem aviso) ou não se leu (aviso).
        bruto, motivo = _ler_regular(arq, limite)
    except (FileNotFoundError, NotADirectoryError):
        return {}
    except OSError as erro:
        avisos.append(f"{ACEITES}: ilegível ({type(erro).__name__}: {sanear(erro.strerror or erro, 80)}); só valem as aplicações")
        return {}
    if motivo:
        avisos.append(f"{ACEITES}: {motivo}; só valem as aplicações")
        return {}
    try:
        dados = json.loads(bruto.decode("utf-8"))
    except (ValueError, RecursionError) as erro:
        # RecursionError: um JSON aninhado fundo demais estoura a pilha do Python 3.9 a 3.12.
        avisos.append(f"{ACEITES}: ilegível ({type(erro).__name__}: {sanear(erro, 80)}); só valem as aplicações")
        return {}
    aceites = dados.get("aceites") if isinstance(dados, dict) else None
    if not isinstance(aceites, dict):
        avisos.append(f"{ACEITES}: formato inesperado; só valem as aplicações")
        return {}
    validos: dict[str, dict] = {}
    for slug, entrada in aceites.items():
        try:
            if not SLUG.match(slug) or not isinstance(entrada, dict):
                raise ValueError("entrada inválida")
            if not isinstance(entrada.get("versao"), str) or not VERSAO.match(entrada["versao"]):
                raise ValueError("versão inválida")
            quando = _hora_do_aceite(entrada["aceito_em"])
        except (ValueError, KeyError, TypeError):
            avisos.append(f"{ACEITES}: a entrada de {slug!r} é inválida e foi ignorada")
            continue
        if quando > agora + FOLGA_RELOGIO:
            avisos.append(f"{ACEITES}: o aceite de {slug!r} tem data no futuro ({entrada['aceito_em']}) e foi ignorado")
            continue
        validos[slug] = entrada
    return validos


def _listar_logs(saidas: pathlib.Path, avisos: list[str]) -> list[tuple[pathlib.Path, re.Match]]:
    """Os `aplicar-plugins-<carimbo>.log` da pasta de saídas e de cada subpasta direta (o log fica ao lado do lock aplicado, que
    normalmente está em `ensaio-<carimbo>/`, mas a esteira aceita qualquer caminho), cada um com o resultado de `_LOG.match`.

    Uma pasta que não se lê (permissão, disco) não derruba a leitura nem passa em silêncio. O `glob` engoliu esse erro em todas as
    versões medidas (3.9, 3.11, 3.12 e 3.14): a base saía vazia, e "nenhuma aplicação" parecia saúde. Já o `is_dir()` de uma subpasta, numa
    pasta de saídas sem travessia, levanta PermissionError no 3.9 a 3.12 (traceback, saída 1, fora do contrato 0/10/2) e devolve False
    no 3.14. Por isso a listagem é feita com `os.scandir`, que levantou nas quatro versões medidas. As pastas ilegíveis viram UM aviso, com
    a contagem, os nomes e o primeiro erro: o que há dentro delas não conta, e o operador precisa saber. Pasta que não existe, ou que
    não é pasta, não é erro: é "sem logs", que o relatório já diz."""
    ilegiveis: list[tuple[str, OSError]] = []

    def entradas(pasta: pathlib.Path, nome: str) -> list[os.DirEntry]:
        try:
            with os.scandir(pasta) as it:
                return sorted(it, key=lambda e: e.name)
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError as erro:
            ilegiveis.append((nome, erro))
            return []

    achados: list[tuple[pathlib.Path, re.Match]] = []
    raiz = entradas(saidas, str(saidas))
    listagens: list[list[os.DirEntry]] = [raiz]
    for e in raiz:
        try:
            if e.is_dir():
                listagens.append(entradas(pathlib.Path(e.path), e.name))
        except OSError as erro:  # o tipo da entrada não se sabe (sem `d_type`, e o `stat` recusou): trata como pasta que não se leu
            ilegiveis.append((e.name, erro))
    for lista in listagens:
        for e in lista:
            m = _LOG.match(e.name)
            if m:
                achados.append((pathlib.Path(e.path), m))
    if ilegiveis:
        nomes = ", ".join(sanear(nome, 60) for nome, _ in ilegiveis[:5]) + (", …" if len(ilegiveis) > 5 else "")
        primeiro = ilegiveis[0][1]
        avisos.append(f"{len(ilegiveis)} pasta(s) ilegível(is), e o que há nela(s) não conta: {nomes} "
                      f"({type(primeiro).__name__}: {sanear(primeiro.strerror or primeiro, 60)})")
    return achados


def carregar_base(saidas: pathlib.Path, limite_log: int = LIMITE_LOG, agora: dt.datetime | None = None) -> dict:
    """{"itens": {slug: {"versao", "origem", "quando"}}, "aplicacoes": N, "aceites": N, "avisos": [...]}.
    `agora` (UTC, sem fuso; o padrão é a hora de agora) separa o que tem data à frente do relógio, que não vale."""
    saidas = pathlib.Path(saidas)
    if agora is None:
        agora = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, microsecond=0)
    avisos: list[str] = []
    eventos: list[tuple[dt.datetime, int, str, str, str]] = []
    aplicacoes = 0
    # A ordem é a da leitura (a pasta de saídas e depois cada subpasta, por nome): no empate de data entre dois logs, o último lido vence.
    for arq, m in _listar_logs(saidas, avisos):
        try:
            quando = dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
        except ValueError:
            continue
        if quando > agora + FOLGA_RELOGIO:
            avisos.append(f"{arq.name}: o carimbo está no futuro e o log foi ignorado (relógio errado ou nome forjado?)")
            continue
        try:
            # Só arquivo regular, até o limite (ver `_ler_regular`: um FIFO nomeado como log não pode pendurar a leitura).
            bruto, motivo = _ler_regular(arq, limite_log)
        except OSError as erro:
            # `str(erro)` traz o caminho inteiro, e o nome das pastas de cima vem de quem montou a pasta de saídas: só o tipo e o texto do sistema.
            avisos.append(f"{arq.name}: ilegível ({type(erro).__name__}: {sanear(erro.strerror or erro, 80)})")
            continue
        if motivo:
            avisos.append(f"{arq.name}: {motivo}, ignorado")
            continue
        texto = bruto.decode("utf-8", errors="replace")
        if not _STATUS.search(texto):
            continue
        aplicacoes += 1
        descartados: list[str] = []
        for slug, versao in relatorio_email.versoes_finais(texto).items():
            if not versao:
                continue
            # O formato anterior ao #430 não tem versão validada pelo job: o texto da linha vem do log, que inclui a saída
            # de hooks de terceiros (ESC, "Warning:"). Só o que parece versão vira linha de base.
            if not SLUG.match(slug) or not VERSAO.match(versao):
                descartados.append(sanear(slug, 40))
                continue
            eventos.append((quando, 0, slug, versao, f"aplicação plugins-{m.group(1)}"))
        if descartados:
            avisos.append(f"{arq.name}: {len(descartados)} item(ns) descartado(s) por versão ou nome que não parece versão: "
                          f"{', '.join(descartados[:5])}")
    aceites = _ler_aceites(saidas, avisos, agora, limite_log)
    for slug, entrada in aceites.items():
        quando = _hora_do_aceite(entrada["aceito_em"])
        eventos.append((quando, 1, slug, entrada["versao"], f"aceite de {entrada['aceito_em'][:10]}"))
    itens: dict[str, dict] = {}
    for quando, _, slug, versao, origem in sorted(eventos, key=lambda e: (e[0], e[1])):
        itens[slug] = {"versao": versao, "origem": origem, "quando": quando}
    return {"itens": itens, "aplicacoes": aplicacoes, "aceites": len(aceites), "avisos": avisos}


def validar_inventario(inventario) -> None:
    """Recusa, com mensagem, o inventário que não tem o formato que o `ler_saida.py` grava. Um traceback sairia 1, fora do
    contrato 0/10/2, e "nenhuma deriva" seria uma resposta falsa para uma leitura que não foi entendida."""
    if not isinstance(inventario, dict):
        raise DerivaInvalida("inventário malformado: não é um objeto")
    for chave, _ in TIPOS:
        itens = inventario.get(chave, [])
        if not isinstance(itens, list):
            raise DerivaInvalida(f"inventário malformado: '{chave}' não é uma lista")
        for item in itens:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or not isinstance(item.get("status", ""), str):
                raise DerivaInvalida(f"inventário malformado: item de '{chave}' sem nome ou estado em texto")
            # O relatório do `inventario.py` compara `update` com um conjunto, passa `update_version` a uma expressão regular e
            # lê `auto_update`: com outro tipo, o Python levantava TypeError (traceback, saída 1). `update` pode ser verdadeiro
            # (booleano) e `auto_update` pode ser lógico ou texto; `version` que não é texto segue sendo leitura incompleta.
            if not isinstance(item.get("update", ""), (str, bool)) or not isinstance(item.get("update_version", ""), str) \
                    or not isinstance(item.get("auto_update", ""), (str, bool)):
                raise DerivaInvalida(f"inventário malformado: item de '{chave}' com update, update_version ou auto_update de tipo inesperado")


def _versao_lida(item: dict) -> str:
    """A versão do item, ou "" quando não é texto: leitura incompleta, que nunca vira deriva nem é adotada."""
    versao = item.get("version", "")
    return versao if isinstance(versao, str) else ""


def comparar_inventario(base: dict, inventario: dict, politica: dict) -> dict:
    """Compara o inventário lido por SSH (a prova) com a linha de base."""
    validar_inventario(inventario)
    derivas: list[dict] = []
    sem_base: set[str] = set()
    conferidos = 0
    for chave, tipo in TIPOS:
        classificados = politica.get(chave, {})
        for item in inventario.get(chave, []):
            nome, status, atual = item["name"], item.get("status", ""), _versao_lida(item)
            if status in IGNORADOS or not nome or not atual or not SLUG.match(nome):
                continue
            if classificados.get(nome, {}).get("camada") == "propria":
                continue
            esperado = base["itens"].get(nome)
            if esperado is None:
                sem_base.add(nome)
            elif esperado["versao"] == atual:
                conferidos += 1
            else:
                # `atual` vem do cabeçalho do plugin (terceiro) e entra no relatório e na bandeira: uma linha, sem controle.
                derivas.append({"slug": nome, "tipo": tipo, "esperado": esperado["versao"], "atual": sanear(atual, 60), "origem": esperado["origem"]})
    return {"derivas": sorted(derivas, key=lambda d: d["slug"]), "sem_base": sorted(sem_base), "conferidos": conferidos}


@contextlib.contextmanager
def _trava_dos_aceites(saidas: pathlib.Path):
    """flock exclusivo num arquivo ao lado dos aceites, do começo da leitura ao fim da gravação. Sem ele, duas execuções de
    `aceitar` ao mesmo tempo leem o mesmo arquivo, cada uma soma o seu item, e a que grava por último apaga o da outra.
    A trava é do kernel: se o processo morre, ela é solta junto, sem arquivo de trava velho para limpar."""
    saidas.mkdir(parents=True, exist_ok=True)
    fd = os.open(saidas / TRAVA, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)  # fechar o descritor solta a trava


def _gravar_aceites(saidas: pathlib.Path, aceites: dict[str, dict]) -> None:
    saidas.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".deriva-aceita-", suffix=".tmp", dir=saidas)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump({"aceites": aceites}, f, ensure_ascii=False, indent=1, sort_keys=True)
            f.write("\n")
        os.replace(tmp, saidas / ACEITES)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def aceitar(saidas: pathlib.Path, inventario: dict, politica: dict, slugs: list[str], agora: dt.datetime) -> list[str]:
    """Move a linha de base de cada item para a versão que o inventário de produção mostra agora.

    Tudo ou nada: se um item não vale, nada é gravado. Devolve uma linha por item, para o relatório. Os avisos da leitura da
    base e dos aceites (um deriva-aceita.json que não se leu e vai ser substituído, um log que não valeu) vêm no fim.

    As recusas dependem só do pedido, do inventário e da política: saem ANTES da trava, e um pedido recusado não cria arquivo
    nenhum (nem o da trava). A trava cobre da leitura da base até a gravação, que é o que não pode ser feito por dois ao mesmo tempo."""
    saidas = pathlib.Path(saidas)
    validar_inventario(inventario)
    atuais, slugs, adotar_sem_base = _conferir_pedido(inventario, politica, slugs)
    with _trava_dos_aceites(saidas):
        return _aceitar_sob_trava(saidas, politica, atuais, slugs, adotar_sem_base, agora)


def _conferir_pedido(inventario: dict, politica: dict, slugs: list[str]) -> tuple[dict[str, tuple[str, str, str]], list[str], bool]:
    """Recusa, com mensagem, o pedido que não vale. Devolve (itens de produção por nome, itens pedidos sem o @sem-base, adotar?)."""
    atuais: dict[str, tuple[str, str, str]] = {}
    for chave, tipo in TIPOS:
        for item in inventario.get(chave, []):
            if item.get("status") not in IGNORADOS and item["name"]:
                atuais[item["name"]] = (chave, tipo, _versao_lida(item))
    adotar_sem_base = SEM_BASE in slugs
    slugs = [s for s in slugs if s != SEM_BASE]
    if not slugs and not adotar_sem_base:
        raise DerivaInvalida("informe ao menos um item em --aceitar-deriva")
    for slug in slugs:
        if not SLUG.match(slug or ""):
            raise DerivaInvalida(f"nome de item inválido: {slug!r}")
        if slug not in atuais:
            raise DerivaInvalida(f"{slug}: não está no inventário de produção (ou é must-use ou drop-in)")
        chave, _, versao = atuais[slug]
        if politica.get(chave, {}).get(slug, {}).get("camada") == "propria":
            raise DerivaInvalida(f"{slug}: é código próprio (camada propria); o deploy o publica, a esteira não o aplica e ele não tem linha de base")
        if not VERSAO.match(versao or ""):
            raise DerivaInvalida(f"{slug}: a versão lida ({versao!r}) não parece uma versão")
    return atuais, slugs, adotar_sem_base


def _aceitar_sob_trava(saidas: pathlib.Path, politica: dict, atuais: dict[str, tuple[str, str, str]], slugs: list[str],
                       adotar_sem_base: bool, agora: dt.datetime) -> list[str]:
    base = carregar_base(saidas, agora=agora)
    # Os avisos da leitura dos aceites já estão em base["avisos"]: a base lê o mesmo arquivo, com o mesmo `agora`, sob esta trava.
    # Esta segunda leitura guarda os seus, para saber quais deles são do arquivo de aceites (o texto é o mesmo nas duas leituras).
    avisos_do_arquivo: list[str] = []
    gravados = _ler_aceites(saidas, avisos_do_arquivo, agora)
    mensagens: list[str] = []
    mudou = False
    pulados: list[str] = []
    if adotar_sem_base:
        # Só quem NÃO tem linha de base e é aplicável pela esteira: um item com base e derivado nunca é aceito
        # por tabela. Versão ilegível é pulada e dita, sem derrubar os demais.
        for slug in sorted(atuais):
            chave, _, versao = atuais[slug]
            if slug in base["itens"] or politica.get(chave, {}).get(slug, {}).get("camada") == "propria":
                continue
            if not SLUG.match(slug):
                # O nome vem do WP-CLI de produção: não é adotado, não vai para o arquivo e não é impresso cru.
                pulados.append(f"{sanear(slug, 60)}: nome inválido; pulado")
            elif VERSAO.match(versao or ""):
                slugs.append(slug)
            else:
                pulados.append(f"{slug}: versão lida ilegível ({sanear(versao, 60)}); pulado")
        if not [s for s in slugs if s not in base["itens"]] and not pulados:
            mensagens.append("nenhum item sem linha de base")
    mensagens.extend(pulados)
    for slug in dict.fromkeys(slugs):
        _, tipo, versao = atuais[slug]
        esperado = base["itens"].get(slug)
        if esperado is not None and esperado["versao"] == versao:
            mensagens.append(f"{slug} ({tipo}): já confere com a linha de base ({versao})")
            continue
        gravados[slug] = {"tipo": tipo, "versao": versao, "antes": esperado["versao"] if esperado else None,
                          "aceito_em": agora.strftime(_FORMATO_HORA)}
        mudou = True
        if esperado is None:
            mensagens.append(f"{slug} ({tipo}): adotado em {versao} (não havia linha de base)")
        else:
            mensagens.append(f"{slug} ({tipo}): esperado {esperado['versao']} → aceito {versao}")
    if mudou:
        _gravar_aceites(saidas, gravados)
        # O arquivo é regravado só com as entradas válidas: o que a leitura ignorou (um aceite com data no futuro, uma entrada inválida, o
        # arquivo inteiro que não se leu) SAI do arquivo agora. O aviso da leitura diz "ignorado", e o que o operador precisa saber aqui é que
        # deixou de existir: sem isso, o que ele tinha sumiria sem ninguém saber.
        mensagens.extend(f"AVISO: {a}{' — removido do arquivo ao regravá-lo' if a in avisos_do_arquivo else ''}" for a in base["avisos"])
    return mensagens


def _camada(politica: dict, tipo: str, slug: str) -> str | None:
    lista = {"plugin": "plugins", "tema": "temas", "nucleo": "nucleo"}[tipo]
    return politica.get(lista, {}).get(slug, {}).get("camada")


def comparar_publico(base: dict, publico: dict, politica: dict) -> dict:
    """Compara o que o site mostra ao público (versao_publica.versoes_publicas) com a linha de base.
    ALARME, e não prova: uma página em cache pode mostrar a versão anterior por algum tempo, e um item
    cujos ativos discordam entre si vira ambiguidade, nunca alarme."""
    alarmes: list[dict] = []
    sem_base: set[str] = set()
    conferidos = 0
    for chave, visivel in publico.get("versoes", {}).items():
        tipo, slug = chave.split(":", 1)
        if _camada(politica, tipo, slug) == "propria":
            continue
        esperado = base["itens"].get(slug)
        if esperado is None:
            sem_base.add(slug)
        elif esperado["versao"] == visivel:
            conferidos += 1
        else:
            alarmes.append({"slug": slug, "tipo": tipo, "esperado": esperado["versao"], "publica": visivel, "origem": esperado["origem"]})
    return {
        "alarmes": sorted(alarmes, key=lambda a: a["slug"]),
        "sem_base": sorted(sem_base),
        "conferidos": conferidos,
        "expostos": len(publico.get("versoes", {})),
        "ambiguos": {c.split(":", 1)[1]: v for c, v in publico.get("ambiguos", {}).items()},
    }


def linhas_publico(resultado: dict, base: dict) -> list[str]:
    linhas = ["## Versão pública × linha de base (sinal sem SSH: alarme, não prova)"]
    for a in resultado["alarmes"]:
        linhas.append(f"- ALARME: deriva: {a['tipo']} {a['slug']} esperado {a['esperado']}, o site mostra {a['publica']} (esperado desde {a['origem']})")
    if resultado["alarmes"]:
        nomes = ",".join(a["slug"] for a in resultado["alarmes"])
        linhas.append("  Confirme pelo WP-CLI (janela SSH aberta): atualizar.sh inventario")
        linhas.append(f"  Se esse é o estado que você quer em produção: atualizar.sh inventario --aceitar-deriva={nomes}")
    linhas.append(f"- {resultado['conferidos']} de {resultado['expostos']} item(ns) que o site expõe conferem com a linha de base")
    if resultado["sem_base"]:
        linhas.append(f"- sem linha de base (a esteira nunca os aplicou): {', '.join(resultado['sem_base'])}")
    for slug, versoes in resultado["ambiguos"].items():
        linhas.append(f"- {slug}: os ativos do site mostram versões diferentes ({', '.join(versoes)}); não é sinal")
    if not resultado["alarmes"] and not resultado["conferidos"]:
        # Silêncio não é verde: sem nenhum item comparado, "nenhum alarme" não quer dizer que não há deriva.
        linhas.append("- nada foi comparado: " + (
            "o site não mostrou nenhuma versão reconhecível (a leitura pode ter ficado cega: confira as páginas)"
            if not resultado["expostos"] else
            "nenhum item que o site expõe tem linha de base (rode a esteira ou adote: atualizar.sh inventario --aceitar-deriva=@sem-base)"))
    linhas.extend(f"- AVISO: {a}" for a in base["avisos"])
    return linhas


def linhas_inventario(resultado: dict, base: dict) -> list[str]:
    """O relatório da comparação com o inventário lido por SSH (a prova)."""
    linhas = [f"## Deriva de versão — {len(resultado['derivas'])}",
              f"_linha de base: {len(base['itens'])} item(ns), {base['aplicacoes']} aplicação(ões) e {base['aceites']} aceite(s) lidos; "
              f"{resultado['conferidos']} conferem_"]
    linhas.extend(f"- deriva: {d['tipo']} {d['slug']} esperado {d['esperado']}, atual {d['atual']} ({d['origem']})" for d in resultado["derivas"])
    if not resultado["derivas"]:
        linhas.append("- nenhuma")
    else:
        nomes = ",".join(d["slug"] for d in resultado["derivas"])
        linhas.append(f"  Se é o estado que você quer em produção: atualizar.sh inventario --aceitar-deriva={nomes}")
    if resultado["sem_base"]:
        linhas.append(f"- sem linha de base (a esteira nunca os aplicou): {', '.join(resultado['sem_base'])}")
        linhas.append(f"  Para adotar a versão de hoje como linha de base: atualizar.sh inventario --aceitar-deriva={SEM_BASE}")
    if not base["aplicacoes"] and not base["aceites"]:
        linhas.append("- AVISO: nenhuma aplicação nem aceite encontrado; nenhuma deriva pode ser acusada sem linha de base")
    elif not resultado["conferidos"] and not resultado["derivas"]:
        # Silêncio não é verde: com base, mas sem nenhum item que tenha versão legível e base ao mesmo tempo, "nenhuma" não é saúde.
        linhas.append("- AVISO: nada foi comparado: nenhum item do inventário tem versão legível e linha de base ao mesmo tempo "
                      "(inventário de outro lugar? leitura incompleta?)")
    linhas.extend(f"- AVISO: {a}" for a in base["avisos"])
    return linhas


def _ler_json(arquivo: pathlib.Path, o_que: str):
    try:
        return json.loads(arquivo.read_text())
    except (OSError, ValueError, RecursionError) as erro:
        raise DerivaInvalida(f"{o_que} ilegível ({arquivo}): {type(erro).__name__}: {sanear(erro, 120)}") from erro


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="comando", required=True)
    pub = sub.add_parser("publico", help="alarme pelo que o site mostra, sem SSH")
    pub.add_argument("--saidas", required=True, type=pathlib.Path)
    pub.add_argument("--site", default=versao_publica.SITE_PADRAO)
    pub.add_argument("--politica", type=pathlib.Path, default=POLITICA_PADRAO)
    pub.add_argument("--timeout", type=float, default=30.0)
    ace = sub.add_parser("aceitar", help="move a linha de base para a versão que produção tem agora")
    ace.add_argument("--saidas", required=True, type=pathlib.Path)
    ace.add_argument("--entrada", required=True, type=pathlib.Path, help="inventário de produção (JSON)")
    ace.add_argument("--slugs", required=True, help="itens separados por vírgula")
    ace.add_argument("--politica", type=pathlib.Path, default=POLITICA_PADRAO)
    args = parser.parse_args(argv)
    try:
        politica = _ler_json(args.politica, "política")
        if args.comando == "publico":
            try:
                paginas = versao_publica.buscar(args.site, timeout=args.timeout)
            except versao_publica.LeituraPublicaFalhou as erro:
                print(f"ERRO: {erro}")
                return 2
            base = carregar_base(args.saidas)
            resultado = comparar_publico(base, versao_publica.versoes_publicas(paginas), politica)
            print("\n".join(linhas_publico(resultado, base)))
            if resultado["alarmes"]:
                return 10
            # 2 e não 0: a comparação não aconteceu, e o chamador não pode ler isso como "sem deriva".
            return 0 if resultado["conferidos"] else 2
        inventario = _ler_json(args.entrada, "inventário")
        slugs = [s.strip() for s in args.slugs.split(",") if s.strip()]
        agora = dt.datetime.now(dt.timezone.utc).replace(tzinfo=None, microsecond=0)
        try:
            linhas = aceitar(args.saidas, inventario, politica, slugs, agora)
        except OSError as erro:
            # A pasta de saídas não dá para usar (disco só leitura, dono errado, pasta-mãe sem permissão, caminho que é um arquivo): erro
            # com mensagem e saída 2, e não traceback (saída 1, fora do contrato 0/10/2). A mensagem não diz "gravar": o erro pode ter
            # vindo da trava ou da leitura da base, e o texto não afirma o que não foi verificado. A função `aceitar` continua
            # propagando o OSError; a conversão é da linha de comando. O `print` fica fora do `try`: um pipe fechado não é falha da pasta.
            raise DerivaInvalida(f"a pasta de saídas não pôde ser usada ({sanear(args.saidas, 120)}): {type(erro).__name__}: {sanear(erro, 160)}") from erro
        print("\n".join(linhas))
        return 0
    except DerivaInvalida as erro:
        print(f"ERRO: {erro}")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
