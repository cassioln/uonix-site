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

Código próprio (camada `propria`: o tema filho) nunca entra: a versão dele muda a cada deploy.
Item que a esteira nunca aplicou não tem linha de base e não pode derivar; `--aceitar-deriva` o adota."""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import sys
import tempfile

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import relatorio_email  # noqa: E402
import versao_publica  # noqa: E402
from fidelidade import sanear  # noqa: E402

RAIZ = pathlib.Path(__file__).resolve().parents[2]
POLITICA_PADRAO = RAIZ / "ops" / "plugins" / "politica.json"

ACEITES = "deriva-aceita.json"
LIMITE_LOG = 2_000_000
IGNORADOS = {"must-use", "dropin"}
# `\Z` e não `$`: o `$` casa antes de um `\n` no fim, e o nome e a versão vêm de produção (terceiro) e vão para um arquivo.
SLUG = re.compile(r"^[a-z0-9][a-z0-9._-]*\Z")
SEM_BASE = "@sem-base"
VERSAO = re.compile(r"^[0-9][0-9A-Za-z.+_-]*\Z")
_LOG = re.compile(r"^aplicar-plugins-(\d{8}-\d{6})\.log$")
_STATUS = re.compile(r"^@@STATUS=\d+$", re.M)
_FORMATO_HORA = "%Y-%m-%dT%H:%M:%SZ"
# (chave no inventário, tipo no lock)
TIPOS = (("plugins", "plugin"), ("temas", "tema"), ("nucleo", "nucleo"))


class DerivaInvalida(Exception):
    pass


def _ler_aceites(saidas: pathlib.Path, avisos: list[str]) -> dict[str, dict]:
    """As entradas válidas de deriva-aceita.json. O que não vale vira aviso e é ignorado: sem o aceite,
    a deriva aparece de novo, ou seja, o erro é sempre para o lado de acusar."""
    arq = saidas / ACEITES
    if not arq.exists():
        return {}
    try:
        dados = json.loads(arq.read_text())
    except (OSError, ValueError) as erro:
        avisos.append(f"{ACEITES}: ilegível ({erro}); só valem as aplicações")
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
            dt.datetime.strptime(entrada["aceito_em"], _FORMATO_HORA)
        except (ValueError, KeyError, TypeError):
            avisos.append(f"{ACEITES}: a entrada de {slug!r} é inválida e foi ignorada")
            continue
        validos[slug] = entrada
    return validos


def carregar_base(saidas: pathlib.Path, limite_log: int = LIMITE_LOG) -> dict:
    """{"itens": {slug: {"versao", "origem", "quando"}}, "aplicacoes": N, "aceites": N, "avisos": [...]}."""
    saidas = pathlib.Path(saidas)
    avisos: list[str] = []
    eventos: list[tuple[dt.datetime, int, str, str, str]] = []
    aplicacoes = 0
    # O log fica ao lado do lock aplicado (`aplicar-plugins-<carimbo>.log`). O lock normalmente está em
    # `ensaio-<carimbo>/`, mas a esteira aceita qualquer caminho: vale a pasta de saídas e cada subpasta direta.
    pastas = [saidas] + sorted(p for p in saidas.glob("*") if p.is_dir()) if saidas.is_dir() else []
    for pasta in pastas:
        for arq in sorted(pasta.glob("aplicar-plugins-*.log")):
            m = _LOG.match(arq.name)
            if not m:
                continue
            try:
                quando = dt.datetime.strptime(m.group(1), "%Y%m%d-%H%M%S")
            except ValueError:
                continue
            try:
                if arq.stat().st_size > limite_log:
                    avisos.append(f"{arq.name}: acima do limite de {limite_log} bytes, ignorado")
                    continue
                texto = arq.read_text(errors="replace")
            except OSError as erro:
                avisos.append(f"{arq.name}: ilegível ({erro})")
                continue
            if not _STATUS.search(texto):
                continue
            aplicacoes += 1
            for slug, versao in relatorio_email.versoes_finais(texto).items():
                if versao:
                    eventos.append((quando, 0, slug, versao, f"aplicação plugins-{m.group(1)}"))
    aceites = _ler_aceites(saidas, avisos)
    for slug, entrada in aceites.items():
        quando = dt.datetime.strptime(entrada["aceito_em"], _FORMATO_HORA)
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

    Tudo ou nada: se um item não vale, nada é gravado. Devolve uma linha por item, para o relatório."""
    saidas = pathlib.Path(saidas)
    validar_inventario(inventario)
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
            raise DerivaInvalida(f"{slug}: é código próprio (camada propria); a versão dele muda a cada deploy e não tem linha de base")
        if not VERSAO.match(versao or ""):
            raise DerivaInvalida(f"{slug}: a versão lida ({versao!r}) não parece uma versão")
    base = carregar_base(saidas)
    avisos: list[str] = []
    gravados = _ler_aceites(saidas, avisos)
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
    except (OSError, ValueError) as erro:
        raise DerivaInvalida(f"{o_que} ilegível ({arquivo}): {erro}") from erro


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
        print("\n".join(aceitar(args.saidas, inventario, politica, slugs, agora)))
        return 0
    except DerivaInvalida as erro:
        print(f"ERRO: {erro}")
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
