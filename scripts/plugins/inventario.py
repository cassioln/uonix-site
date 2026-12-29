#!/usr/bin/env python3
"""Classifica o inventário de plugins e temas de produção pela política de
ops/plugins/politica.json e imprime o que há para atualizar, por camada.

Entrada: JSON com {"plugins": [...], "temas": [...], "nucleo": [...]}, cada lista no
formato de `wp plugin list --format=json` / `wp theme list --format=json` com os
campos name, status, version, update, update_version e auto_update. O "nucleo" é
opcional e traz um item só, "wordpress" (#448).

Bandeiras, que levam a saída 10:
- versão major pendente em plugin da camada crítica (a política bloqueia);
- plugin ou tema instalado sem classificação na política;
- atualização automática ligada (a esteira deve ser a única via de mudança);
- versão nova indisponível por requisito de PHP ou WordPress (`update` igual a
  "unavailable" no WP-CLI);
- deriva (P0-1): a versão instalada é outra que a última aplicação deixou (ou que o Cassio
  aceitou depois). Foi assim que o WooCommerce 11.3.1 → 11.3.2 entrou em produção sem ensaio,
  em 2026-12-10. Só com --saidas, a pasta que guarda os logs de aplicação (deriva.py).

Plugin presente na política e ausente de produção é listado, sem bandeira.

Uso: inventario.py --entrada ARQ [--politica ARQ] [--saidas DIR]
Saída: 0 sem bandeira, 10 com bandeira, 2 em erro de entrada.
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import deriva  # noqa: E402

RAIZ = pathlib.Path(__file__).resolve().parents[2]
POLITICA_PADRAO = RAIZ / "ops" / "plugins" / "politica.json"
IGNORADOS = {"must-use", "dropin"}
ORDEM = ["critica", "acoplada", "comum", "decisao_pendente", "propria", "nucleo"]


def maior(versao: str, tipo: str = "plugin") -> int | tuple[int, int] | None:
    """Major da política: o primeiro número; no núcleo, a série x.y (7.1 -> 7.2) (#448). Versão que não é texto (o WP-CLI
    devolveu outra coisa) não tem major: é leitura incompleta, e o relatório segue sem a nota de MAJOR."""
    if not isinstance(versao, str):
        return None
    if tipo == "nucleo":
        m = re.match(r"\s*v?(\d+)(?:\.(\d+))?", versao or "")
        return (int(m.group(1)), int(m.group(2) or 0)) if m else None
    m = re.match(r"\s*v?(\d+)", versao or "")
    return int(m.group(1)) if m else None


def relatorio(inventario: dict, politica: dict, saidas: pathlib.Path | None = None) -> tuple[list[str], int]:
    linhas: list[str] = []
    bandeiras: list[str] = []
    camadas = politica["camadas"]
    por_camada: dict[str, list[str]] = {c: [] for c in ORDEM}
    instalados: set[tuple[str, str]] = set()

    for tipo, chave in (("plugin", "plugins"), ("tema", "temas"), ("nucleo", "nucleo")):
        classificados = politica.get(chave, {})
        for item in inventario.get(chave, []):
            nome, status = item.get("name", ""), item.get("status", "")
            if status in IGNORADOS:
                continue
            instalados.add((chave, nome))
            regra = classificados.get(nome)
            if str(item.get("auto_update", "off")).lower() in {"on", "enabled", "true", "1"}:
                bandeiras.append(f"atualização automática LIGADA: {tipo} {nome}")
            if regra is None:
                bandeiras.append(f"sem classificação na política: {tipo} {nome} ({status} {item.get('version', '')})")
                continue
            de, para = item.get("version", ""), item.get("update_version", "")
            camada = regra["camada"]
            if item.get("update") == "unavailable":
                # Há versão nova, mas ela exige PHP ou WordPress acima do site.
                por_camada[camada].append(f"- {tipo} `{nome}` {de} → {para or '?'} **INDISPONÍVEL** (requisito de PHP/WP)")
                bandeiras.append(f"atualização indisponível por requisito: {tipo} {nome} {de} -> {para or '?'}")
                continue
            if item.get("update") not in {"available", "true", True}:
                continue
            nota = ""
            if maior(de, tipo) is not None and maior(para, tipo) is not None and maior(para, tipo) > maior(de, tipo):
                nota = " **MAJOR**"
                if camadas[camada]["major"] == "bloqueia":
                    bandeiras.append(f"major em camada {camada}: {nome} {de} -> {para} (exige decisão)")
            if camadas[camada]["aplicacao"] == "nunca":
                nota += " (não atualizar pela esteira)"
            por_camada[camada].append(f"- {tipo} `{nome}` {de} → {para}{nota}")

    for camada in ORDEM:
        regra = camadas[camada]
        itens = por_camada[camada]
        linhas.append(f"## {camada} — {len(itens)} pendente(s)")
        linhas.append(f"_aplicação: {regra['aplicacao']}; quarentena: {regra['quarentena_dias']} dia(s); major: {regra['major']}_")
        linhas.extend(itens or ["- nada pendente"])
        linhas.append("")

    rotulo = {"plugins": "plugin", "temas": "tema", "nucleo": "nucleo"}
    ausentes = [f"{rotulo[chave]} {nome}" for chave in ("plugins", "temas", "nucleo")
                for nome in politica.get(chave, {}) if (chave, nome) not in instalados]
    if ausentes:
        linhas.append("## Na política e ausentes da produção")
        linhas.extend(f"- {a}" for a in sorted(ausentes))
        linhas.append("")

    if saidas is not None:
        base = deriva.carregar_base(saidas)
        cmp = deriva.comparar_inventario(base, inventario, politica)
        linhas.extend(deriva.linhas_inventario(cmp, base))
        linhas.append("")
        # A instrução de como aceitar fica na seção da deriva; aqui só entra o que é bandeira.
        bandeiras.extend(f"deriva: {d['tipo']} {d['slug']} esperado {d['esperado']}, atual {d['atual']}" for d in cmp["derivas"])

    linhas.append(f"## Bandeiras — {len(bandeiras)}")
    linhas.extend(f"- {b}" for b in bandeiras)
    if not bandeiras:
        linhas.append("- nenhuma")
    return linhas, (10 if bandeiras else 0)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--entrada", required=True, type=pathlib.Path)
    parser.add_argument("--politica", type=pathlib.Path, default=POLITICA_PADRAO)
    parser.add_argument("--saidas", type=pathlib.Path, default=None, help="pasta com os logs de aplicação, para comparar a deriva")
    args = parser.parse_args(argv)
    try:
        inventario = json.loads(args.entrada.read_text())
        politica = json.loads(args.politica.read_text())
    except (OSError, ValueError, RecursionError) as erro:
        # RecursionError: um JSON aninhado fundo demais estoura a pilha do Python 3.9 a 3.12 (medido); o 3.14 devolve o valor.
        print(f"ERRO: entrada ou política ilegível: {erro}")
        return 2
    try:
        deriva.validar_inventario(inventario)
    except deriva.DerivaInvalida as erro:
        print(f"ERRO: {erro}")
        return 2
    if not isinstance(inventario.get("plugins"), list) or not inventario["plugins"]:
        print("ERRO: inventário sem lista de plugins; a leitura de produção falhou?")
        return 2
    linhas, codigo = relatorio(inventario, politica, args.saidas)
    print("\n".join(linhas))
    return codigo


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
