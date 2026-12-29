#!/usr/bin/env python3
"""Separa a saída da leitura de produção do atualizar.sh em JSON de plugins e
temas, pelos marcadores @@PLUGINS, @@TEMAS e @@FIM (#393, #413). O núcleo do WordPress
vem em @@NUCLEO_VERSAO (a versão) e @@NUCLEO_ATUALIZACOES (o JSON de `wp core
check-update`), ambos opcionais (#448): sem a versão, o inventário não tem "nucleo".

O shell remoto pode imprimir ruído antes e depois dos marcadores (banner,
avisos do profile); só o que está entre eles conta. Qualquer falha (marcador
ausente, JSON inválido, lista de plugins vazia) grava a saída bruta em
<destino>.bruto.txt para diagnóstico e sai com 1. Nunca produz um inventário
vazio com sucesso.

O manifesto do código gerenciado (@@MANIFESTO, mais o total @@MANIFESTO_TOTAL impresso depois da
última linha) e o ambiente (@@AMBIENTE, um JSON com php, wp_cli e db) são opcionais (P0-2) e ficam
em "producao". Manifesto ilegível vira "producao": {"erro": ...}; ambiente ilegível vira
"erro_ambiente" ao lado do manifesto. Nenhum dos dois derruba o inventário, que continua valendo
para o resto da esteira.

Uso: ler_saida.py DESTINO.json < saida-bruta
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
from fidelidade import FidelidadeInvalida, ler_ambiente, ler_manifesto, ler_total, linhas_do_servidor  # noqa: E402


class SaidaInvalida(ValueError):
    pass


def separar(texto: str) -> dict:
    partes: dict[str, list[str]] = {}
    atual = None
    # As linhas são as do servidor (só `\n`): um separador do `str.splitlines()` dentro de um nome (U+2028, NEL, VT...) não parte a linha.
    for linha in linhas_do_servidor(texto):
        if linha.startswith("@@"):
            atual = linha[2:].strip()
            partes[atual] = []
        elif atual:
            partes[atual].append(linha)
    for marcador in ("PLUGINS", "TEMAS", "FIM"):
        if marcador not in partes:
            raise SaidaInvalida(f"marcador @@{marcador} ausente")
    try:
        dados = {"plugins": json.loads("\n".join(partes["PLUGINS"])),
                 "temas": json.loads("\n".join(partes["TEMAS"]))}
    except ValueError as erro:
        raise SaidaInvalida(f"JSON inválido: {erro}") from erro
    if not isinstance(dados["plugins"], list) or not dados["plugins"]:
        raise SaidaInvalida("lista de plugins vazia")
    if not isinstance(dados["temas"], list):
        raise SaidaInvalida("lista de temas inválida")
    nucleo = _nucleo(partes)
    if nucleo:
        dados["nucleo"] = [nucleo]
    producao = _producao(partes)
    if producao is not None:
        dados["producao"] = producao
    return dados


def _producao(partes: dict[str, list[str]]) -> dict | None:
    """Manifesto do código gerenciado e ambiente (PHP, WP-CLI, banco) de produção (P0-2), ou None se a
    leitura não os pediu (formato anterior). Um manifesto ou ambiente ilegível não derruba o inventário: o motivo
    vira dado (`erro`, `erro_ambiente`). O que decide é o manifesto: parcial ele não é guardado (o total que o servidor imprime depois da última linha precisa
    bater com as linhas lidas, senão uma conexão cortada viraria "só estes arquivos existem") e vira
    {"erro": motivo}. O ambiente é só aviso: se não puder ser lido, o manifesto vale mesmo assim e o motivo
    fica em "erro_ambiente" (um `wp eval` desligado em produção não pode apagar a comparação do código)."""
    if "AMBIENTE" not in partes and "MANIFESTO" not in partes:
        return None
    if "MANIFESTO" not in partes:
        return {"erro": "a leitura trouxe o ambiente mas não o manifesto do código gerenciado"}
    try:
        total = "\n".join(partes.get("MANIFESTO_TOTAL", [])).strip()
        esperado = ler_total(total)
        linhas = [l for l in partes["MANIFESTO"] if l.strip()]
        if len(linhas) != esperado:
            raise FidelidadeInvalida(f"manifesto incompleto: {len(linhas)} linhas lidas de {total}")
        producao: dict = {"manifesto": ler_manifesto("\n".join(linhas))}
    except FidelidadeInvalida as erro:
        return {"erro": str(erro)}
    try:
        if "AMBIENTE" not in partes:
            raise FidelidadeInvalida("a leitura não trouxe o ambiente")
        producao["ambiente"] = ler_ambiente("\n".join(partes["AMBIENTE"]).strip())
    except FidelidadeInvalida as erro:
        producao["erro_ambiente"] = str(erro)
    return producao


def _nucleo(partes: dict[str, list[str]]) -> dict | None:
    """Item do núcleo no mesmo formato de `wp plugin list`, ou None se a leitura não o trouxe.

    Das ofertas, vale a mais nova da MESMA série x.y da instalada (7.1.3 -> 7.1.5); só se não
    houver nenhuma, a mais nova de todas (7.2), que a política bloqueia. A série é calculada
    aqui, e não lida do `update_type` do WP-CLI, cujo vocabulário não foi medido."""
    versao = "\n".join(partes.get("NUCLEO_VERSAO", [])).strip()
    if not versao:
        return None
    if not re.fullmatch(r"\d+(?:\.\d+){1,3}", versao):
        raise SaidaInvalida(f"versão do núcleo inválida: {versao!r}")
    texto = "\n".join(partes.get("NUCLEO_ATUALIZACOES", [])).strip()
    try:
        ofertas = json.loads(texto) if texto else []
    except ValueError as erro:
        raise SaidaInvalida(f"JSON das atualizações do núcleo inválido: {erro}") from erro
    if not isinstance(ofertas, list):
        raise SaidaInvalida("atualizações do núcleo inválidas")

    def chave(o: dict) -> tuple[int, ...]:
        return tuple(int(x) for x in re.findall(r"\d+", str(o.get("version", ""))))

    validas = [o for o in ofertas if isinstance(o, dict) and re.fullmatch(r"\d+(?:\.\d+){1,3}", str(o.get("version", "")))
               and chave(o) > chave({"version": versao})]
    serie = chave({"version": versao})[:2]
    da_serie = [o for o in validas if chave(o)[:2] == serie]
    escolhida = max(da_serie or validas, key=chave, default=None)
    return {"name": "wordpress", "status": "active", "version": versao,
            "update": "available" if escolhida else "none",
            "update_version": str(escolhida["version"]) if escolhida else "", "auto_update": "off"}


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    destino = pathlib.Path(argv[0])
    # Bytes, e não `sys.stdin.read()`: um byte que não é UTF-8 (o nome de um arquivo de produção) vira
    # UnicodeDecodeError, ou, no locale C, um caractere de escape que quebra ao gravar o `.bruto.txt`. A saída
    # bruta é guardada como veio, para diagnóstico, seja qual for o locale.
    entrada = sys.stdin.buffer.read()
    bruto = destino.with_name(destino.name + ".bruto.txt")
    try:
        try:
            texto = entrada.decode("utf-8")
        except UnicodeDecodeError as erro:
            raise SaidaInvalida(f"a saída não é texto UTF-8 ({erro.reason}, no byte {erro.start})") from erro
        dados = separar(texto)
    except SaidaInvalida as erro:
        bruto.write_bytes(entrada)
        print(f"Erro: saída de produção inválida ({erro}). Saída bruta em {bruto}", file=sys.stderr)
        return 1
    # ASCII (`ensure_ascii=True`): o inventário é lido de volta por vários programas, cada um com o `read_text()` do locale de quem os roda.
    # Com `ensure_ascii=False` + `write_text()`, um nome UTF-8 válido que o locale não representa (`日本.php` em locale ASCII ou latin-1)
    # derrubava a gravação com UnicodeEncodeError (traceback, saída 1, sem `.bruto.txt`), e o par substituto solitário que o `json.loads`
    # aceita (`"\ud800"`) derrubava até em UTF-8. Em ASCII, o arquivo é o mesmo bytes em qualquer locale, o par volta idêntico (`\ud800`) e
    # nenhum leitor precisa mudar. Os nomes reais são ASCII; o que não for sai escapado (`\u65e5`), e o `json.loads` o devolve igual.
    destino.write_text(json.dumps(dados, ensure_ascii=True, indent=1) + "\n", encoding="ascii")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
