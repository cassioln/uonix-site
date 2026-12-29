#!/usr/bin/env python3
"""Fidelidade entre o ensaio e produção (P0-2): o ensaio só vale para o que produção de fato roda.

Em 2026-11-25 o WooCommerce 11.3.1 só passou na jornada com o mu-plugin 34 do master, que ainda não
estava em produção. Nada na esteira comparava o código gerenciado nem o ambiente: a diferença só apareceu na
leitura manual do log. Aqui: o manifesto do código gerenciado de produção contra o que o contêiner do ensaio serve,
o ambiente (PHP, WP-CLI, MariaDB), o que o lock grava e o que `aplicar-producao` recusa.

Sem rede, sem Podman e sem SSH."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile

RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "scripts" / "plugins"))
falhas: list[str] = []


def checar(cond: bool, msg: str) -> None:
    if not cond:
        falhas.append(msg)


try:
    import fidelidade  # noqa: E402
except ModuleNotFoundError:
    print("FAIL:\n  - scripts/plugins/fidelidade.py ainda não existe (P0-2)")
    sys.exit(1)
import lock as lockmod  # noqa: E402
import ler_saida  # noqa: E402


def h(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


def linhas(arquivos: dict[str, str]) -> str:
    """Manifesto bruto como o servidor o imprime: `<sha256>  <caminho>`, uma linha por arquivo."""
    return "".join(f"{h(c)}  {p}\n" for p, c in arquivos.items())


# Árvore do que o deploy publica.
ARV = {
    "themes/kadence-child/functions.php": "<?php // tema",
    "themes/kadence-child/snippets/01.php": "<?php // 01",
    "mu-plugins/uonix-core.php": "<?php // core",
    "mu-plugins/uonix-woocommerce/module.php": "<?php // module",
    "mu-plugins/uonix-woocommerce/34-checkout-pais-oculto.php": "<?php // 34",
}
ENS = {p: h(c) for p, c in ARV.items()}
N34 = "mu-plugins/uonix-woocommerce/34-checkout-pais-oculto.php"
MODULE = "mu-plugins/uonix-woocommerce/module.php"
AMB = {"php": "8.5.12", "wp_cli": "3.0.1", "db": "10.11.19-MariaDB-ubu2204"}
AMB_PROD = {"php": "8.5.13", "wp_cli": "3.0.1", "db": "10.11.19-MariaDB-ubu2204"}

# --------------------------------------------------------------------------- #
# 1. escopo: o mesmo do prepare-deploy-bundle.sh
# --------------------------------------------------------------------------- #
for caminho, esperado in (
    ("themes/kadence-child/functions.php", True),
    ("themes/kadence-child/woocommerce/emails/x.php", True),
    ("themes/kadence-child/.DS_Store", False),
    ("themes/kadence-child/snippets/._x.php", False),
    ("mu-plugins/uonix-core.php", True),
    (MODULE, True),
    ("mu-plugins/uonix-local/mailpit.php", False),      # o módulo local nunca vai a produção
    ("mu-plugins/uonix-local/module.php", False),
    ("mu-plugins/.DS_Store", False),
    ("mu-plugins/solto.php", False),                    # arquivo solto fora de uonix-*/ não entra no bundle
    ("mu-plugins/uonix-solto.php", False),
    ("mu-plugins/outro-modulo/x.php", False),
    ("wp-content/themes/kadence-child/x.php", False),   # caminho relativo errado
):
    checar(fidelidade.gerenciado(caminho) is esperado, f"gerenciado({caminho!r}) deveria ser {esperado}")

# --------------------------------------------------------------------------- #
# 2. manifesto: lê a saída do servidor, recusa o que não é manifesto
# --------------------------------------------------------------------------- #
checar(fidelidade.ler_manifesto(linhas(ARV)) == ENS, "manifesto lido errado")
extra_local = f"{h('x')}  mu-plugins/uonix-local/x.php\n{h('y')}  themes/kadence-child/.DS_Store\n"
checar(fidelidade.ler_manifesto(linhas(ARV) + extra_local) == ENS, "arquivos fora do escopo gerenciado não entram no manifesto lido")
for ruim, motivo in (
    ("isto não é um manifesto\n", "linha sem hash"),
    (f"{'g' * 64}  themes/kadence-child/x.php\n", "hash que não é hexadecimal"),
    (f"{'a' * 63}  themes/kadence-child/x.php\n", "hash curto"),
    (f"{'a' * 64} themes/kadence-child/x.php\n", "um espaço só no lugar de dois"),
    (f"{'a' * 64}  themes/kadence-child/../../wp-config.php\n", "caminho com .."),
    (f"{'a' * 64}  /etc/passwd\n", "caminho absoluto"),
    (linhas(ARV) + linhas({"themes/kadence-child/functions.php": "outro"}), "caminho repetido com hash diferente"),
):
    try:
        fidelidade.ler_manifesto(ruim)
        falhas.append(f"manifesto ruim deveria ser recusado: {motivo}")
    except fidelidade.FidelidadeInvalida:
        pass
for vazio in ("", "\n\n", extra_local):
    try:
        fidelidade.ler_manifesto(vazio)
        falhas.append(f"manifesto sem nenhum arquivo gerenciado deveria ser recusado: {vazio[:30]!r}")
    except fidelidade.FidelidadeInvalida:
        pass

# O nome de um arquivo gerenciado vai cru para o lock selado, o relatório e o stderr: com caractere de controle (ESC,
# BEL), de formatação (U+202E inverte o texto, U+200B é invisível), espaço que não é o comum ou tamanho absurdo, a
# leitura é recusada, nomeando o arquivo já saneado. Nome estranho FORA do escopo gerenciado (um `uonix-local` do
# servidor) segue ignorado: não faz parte do que o deploy publica.
# A fronteira é escrita com números LITERAIS (200 cabe, 201 não), e não lida da constante: um teste que lê o limite do
# código muda junto com ele e não prova nada sobre o limite. O maior caminho real do repositório é conferido na seção 4.
PREFIXO = "themes/kadence-child/"
for rotulo, caminho in (("ESC", "themes/kadence-child/\x1b[31mvermelho.php"), ("BEL", "themes/kadence-child/a\x07.php"),
                        ("inversão U+202E", "themes/kadence-child/a\u202egpj.php"), ("invisível U+200B", "themes/kadence-child/a\u200b.php"),
                        ("NBSP", "themes/kadence-child/a\u00a0b.php"), ("tabulação", "themes/kadence-child/a\tb.php"),
                        ("201 caracteres", PREFIXO + "x" * (201 - len(PREFIXO))),
                        ("absurdo, 3525 caracteres", PREFIXO + "x" * (3525 - len(PREFIXO)))):
    try:
        fidelidade.ler_manifesto(f"{h('k')}  themes/kadence-child/ok.php\n{h(rotulo)}  {caminho}\n")
        falhas.append(f"nome de arquivo estranho ({rotulo}) deveria recusar a leitura")
    except fidelidade.FidelidadeInvalida as erro:
        mensagem = str(erro)
        checar(mensagem.isprintable() and len(mensagem) < 400 and "nome" in mensagem,
               f"a recusa de nome estranho ({rotulo}) deveria ser uma linha curta, sem controle, e falar do nome: {mensagem[:200]!r}")
for rotulo, caminho in (("acentuado", "themes/kadence-child/ação.php"), ("espaço comum", "themes/kadence-child/a b.php"),
                        ("150 caracteres", PREFIXO + "x" * (150 - len(PREFIXO))),
                        ("200 caracteres, no limite", PREFIXO + "x" * (200 - len(PREFIXO)))):
    m = fidelidade.ler_manifesto(f"{h(rotulo)}  {caminho}\n")
    checar(m == {caminho: h(rotulo)}, f"nome legítimo ({rotulo}) deveria ser aceito: {m}")
checar(fidelidade.ler_manifesto(f"{h('k')}  themes/kadence-child/ok.php\n{h('z')}  mu-plugins/uonix-local/\x1b[31m.php\n") == {"themes/kadence-child/ok.php": h("k")},
       "nome estranho fora do escopo gerenciado é ignorado, e não recusa a leitura")

# O servidor conta as linhas do manifesto pela quebra de linha (`awk NR`: só `\n` separa), e o Python as separava com `str.splitlines()`, que
# também parte em U+2028, U+2029, U+0085 (NEL), VT, FF, FS, GS e RS. Um arquivo com um deles no nome virava duas "linhas", a segunda
# não era de manifesto, e a leitura INTEIRA era recusada ("manifesto incompleto: 3 linhas lidas de 2"), mesmo com o nome FORA do escopo
# gerenciado (o `uonix-local` do servidor) e mesmo sem nomear o arquivo. A divisão é a do servidor, e quem decide é o filtro de escopo e a
# regra do nome. Cada separador tem o seu caso, no escopo e fora dele.
SEPARADORES = (("U+2028", "\u2028"), ("U+2029", "\u2029"), ("NEL U+0085", "\u0085"), ("VT", "\x0b"), ("FF", "\x0c"),
               ("FS", "\x1c"), ("GS", "\x1d"), ("RS", "\x1e"), ("CR solto", "\r"))
OK_LINHA = f"{h('k')}  themes/kadence-child/ok.php\n"
for rotulo, sep in SEPARADORES:
    fora = f"{OK_LINHA}{h('z')}  mu-plugins/uonix-local/a{sep}b.php\n"
    try:
        lido = fidelidade.ler_manifesto(fora)
        checar(lido == {"themes/kadence-child/ok.php": h("k")}, f"[{rotulo}] nome fora do escopo com o separador: o resto vale e o nome é ignorado: {lido}")
    except fidelidade.FidelidadeInvalida as erro:
        falhas.append(f"[{rotulo}] nome FORA do escopo gerenciado com o separador no meio não pode recusar a leitura inteira: {str(erro)[:160]}")
    dentro = f"{OK_LINHA}{h('z')}  themes/kadence-child/a{sep}b.php\n"
    try:
        fidelidade.ler_manifesto(dentro)
        falhas.append(f"[{rotulo}] nome DENTRO do escopo com o separador deveria ser recusado")
    except fidelidade.FidelidadeInvalida as erro:
        checar("nome" in str(erro) and "linha que não é de manifesto" not in str(erro),
               f"[{rotulo}] a recusa é a do NOME (e não a de 'linha que não é de manifesto', que manda procurar conexão cortada): {str(erro)[:200]}")
# controle: o CRLF de uma saída que passou por um terminal continua sendo uma quebra só, e a linha vazia no meio não conta
checar(fidelidade.ler_manifesto(f"{h('k')}  themes/kadence-child/ok.php\r\n\r\n{h('z')}  mu-plugins/uonix-core.php\r\n")
       == {"themes/kadence-child/ok.php": h("k"), "mu-plugins/uonix-core.php": h("z")}, "controle: CRLF continua sendo uma quebra de linha só")

# `linhas_do_servidor` direto: é a divisão que o servidor faz (só `\n` separa; a quebra do FIM não abre uma linha nova; o `\r` de CRLF não faz parte da
# linha). Os leitores filtram a linha em branco, então uma quebra final a mais não mudaria a leitura, e só um teste direto fixa o contrato.
for texto_l, esperado_l in (("", []), ("\n", [""]), ("a", ["a"]), ("a\n", ["a"]), ("a\n\n", ["a", ""]), ("a\nb\n", ["a", "b"]), ("a\r\nb\r\n", ["a", "b"]),
                            ("a\r", ["a"]), ("a\r\r\n", ["a\r"]), ("a\u2028b\n", ["a\u2028b"]), ("a\x0bb\x0cc\x1cd\n", ["a\x0bb\x0cc\x1cd"])):
    checar(fidelidade.linhas_do_servidor(texto_l) == esperado_l,
           f"linhas_do_servidor({texto_l!r}) deveria ser {esperado_l!r}: {fidelidade.linhas_do_servidor(texto_l)!r}")

# --------------------------------------------------------------------------- #
# 3. comparação: nomeia o que diverge, nos dois sentidos
# --------------------------------------------------------------------------- #
checar(fidelidade.comparar(ENS, dict(ENS)) == {"so_ensaio": [], "so_producao": [], "diferentes": []}, "iguais deveria dar vazio")

# o caso de 2026-11-25: o ensaio serve o 34 e o module.php novo, produção ainda não
prod_antigo = {p: s for p, s in ENS.items() if p != N34}
prod_antigo[MODULE] = h("<?php // module antigo")
d = fidelidade.comparar(ENS, prod_antigo)
checar(d["so_ensaio"] == [N34], f"faltou nomear o arquivo que produção não tem: {d}")
checar(d["diferentes"] == [MODULE], f"faltou nomear o arquivo com conteúdo diferente: {d}")
checar(d["so_producao"] == [], f"nada deveria sobrar só em produção: {d}")

# o inverso: produção tem arquivo que o ensaio não tem (o próximo deploy o apagaria com rsync --delete)
prod_extra = dict(ENS)
prod_extra["mu-plugins/uonix-woocommerce/99-so-em-producao.php"] = h("x")
checar(fidelidade.comparar(ENS, prod_extra)["so_producao"] == ["mu-plugins/uonix-woocommerce/99-so-em-producao.php"],
       "arquivo só em produção não nomeado")
checar(fidelidade.comparar(ENS, {})["so_ensaio"] == sorted(ARV), "lista deveria vir ordenada")

# --------------------------------------------------------------------------- #
# 4. o escopo do módulo é o MESMO do bundle de deploy (o manifest que o deploy confere em produção)
# --------------------------------------------------------------------------- #
def arvore_repositorio(raiz: pathlib.Path) -> dict[str, str]:
    saida = {}
    for base in ("themes/kadence-child", "mu-plugins"):
        for arquivo in sorted((raiz / base).rglob("*")):
            caminho = arquivo.relative_to(raiz).as_posix()
            if arquivo.is_file() and not arquivo.is_symlink() and fidelidade.gerenciado(caminho):
                saida[caminho] = hashlib.sha256(arquivo.read_bytes()).hexdigest()
    return saida


with tempfile.TemporaryDirectory() as tmp:
    bundle = pathlib.Path(tmp) / "bundle"
    r = subprocess.run(["bash", str(RAIZ / "scripts/prepare-deploy-bundle.sh"), "--environment=production", f"--output={bundle}"],
                       capture_output=True, text=True)
    checar(r.returncode == 0, f"prepare-deploy-bundle.sh falhou: {r.stderr[-200:]}")
    if r.returncode == 0:
        do_bundle = {}
        for linha in (bundle / "manifest.sha256").read_text().splitlines():
            sha, caminho = linha.split("  ", 1)
            do_bundle[caminho.replace("theme/", "themes/kadence-child/", 1) if caminho.startswith("theme/") else caminho] = sha
        real = arvore_repositorio(RAIZ)
        checar(real == do_bundle, "o escopo do fidelidade.py divergiu do bundle de deploy: "
               f"só no bundle {sorted(set(do_bundle) - set(real))[:3]}, só no meu {sorted(set(real) - set(do_bundle))[:3]}")
        # O limite de tamanho do nome não pode recusar o código que já existe: o maior caminho real tem de caber nele.
        maior_real = max(real, key=len)
        checar(len(maior_real) <= fidelidade.LIMITE_CAMINHO and all(c.isprintable() for c in real),
               f"o maior caminho do código gerenciado ({len(maior_real)} caracteres: {maior_real}) tem de caber no limite ({fidelidade.LIMITE_CAMINHO}) e todos têm de ser imprimíveis")

# O mesmo vale com LIXO no meio da árvore, e não só uma árvore limpa: o `rsync --exclude='._*'` do bundle exclui
# a PASTA inteira (e tudo o que há dentro) quando o nome dela começa por `._` ou é `.DS_Store`; `gerenciado()` só
# olhava o nome do arquivo, e `themes/kadence-child/._dir/x.php` contava como gerenciado. O ensaio, que lê o que o
# contêiner serve, e a produção, que só recebe o bundle, discordariam do que "faz parte do código".
with tempfile.TemporaryDirectory() as tmp:
    raiz = pathlib.Path(tmp) / "raiz"
    (raiz / "scripts").mkdir(parents=True)
    shutil.copy(RAIZ / "scripts/prepare-deploy-bundle.sh", raiz / "scripts/prepare-deploy-bundle.sh")
    arquivos = {
        "themes/kadence-child/style.css": "/* tema */",
        "themes/kadence-child/snippets/01.php": "<?php // 01",
        "themes/kadence-child/._pasta-do-mac/x.php": "<?php // some com a pasta",
        "themes/kadence-child/.DS_Store/dentro.php": "<?php // some com a pasta",
        "themes/kadence-child/snippets/._outra/fundo/y.php": "<?php // some com a pasta",
        "themes/kadence-child/._arquivo.php": "<?php // ._ solto",
        "themes/kadence-child/nome._com-ponto.php": "<?php // fica: o ._ não está no começo",
        "mu-plugins/uonix-core.php": "<?php // core",
        "mu-plugins/uonix-modulo/module.php": "<?php // modulo",
        "mu-plugins/uonix-modulo/._lixo/z.php": "<?php // some com a pasta",
        "mu-plugins/uonix-modulo/.DS_Store": "x",
        "mu-plugins/uonix-local/mailpit.php": "<?php // nunca vai",
    }
    for caminho, conteudo in arquivos.items():
        (raiz / caminho).parent.mkdir(parents=True, exist_ok=True)
        (raiz / caminho).write_text(conteudo)
    bundle = pathlib.Path(tmp) / "bundle-sujo"
    r = subprocess.run(["bash", str(raiz / "scripts/prepare-deploy-bundle.sh"), "--environment=production", f"--output={bundle}"],
                       capture_output=True, text=True)
    checar(r.returncode == 0, f"prepare-deploy-bundle.sh falhou na árvore com lixo: {r.stderr[-200:]}")
    if r.returncode == 0:
        do_bundle = {}
        for linha in (bundle / "manifest.sha256").read_text().splitlines():
            sha, caminho = linha.split("  ", 1)
            do_bundle[caminho.replace("theme/", "themes/kadence-child/", 1) if caminho.startswith("theme/") else caminho] = sha
        real = arvore_repositorio(raiz)
        checar(real == do_bundle, "com pastas ._*/.DS_Store no meio da árvore o escopo do fidelidade.py divergiu do bundle: "
               f"só no bundle {sorted(set(do_bundle) - set(real))[:3]}, só no meu {sorted(set(real) - set(do_bundle))[:3]}")
        checar("themes/kadence-child/nome._com-ponto.php" in real, "um nome que só CONTÉM `._` (não começa por ele) continua gerenciado")
for caminho in ("themes/kadence-child/._dir/x.php", "themes/kadence-child/a/._b/c.php", "themes/kadence-child/.DS_Store/x.php",
                "mu-plugins/uonix-woocommerce/._lixo/x.php", "mu-plugins/uonix-woocommerce/sub/.DS_Store/x.php"):
    checar(fidelidade.gerenciado(caminho) is False, f"gerenciado({caminho!r}) deveria ser False: o rsync exclui a pasta inteira")
for caminho in ("themes/kadence-child/nome._com-ponto.php", "themes/kadence-child/a/b._c/d.php", "themes/kadence-child/.DS_Store.bak"):
    checar(fidelidade.gerenciado(caminho) is True, f"gerenciado({caminho!r}) deveria ser True: o nome não começa por `._` nem é `.DS_Store`")

# --------------------------------------------------------------------------- #
# 5. ambiente de produção
# --------------------------------------------------------------------------- #
checar(fidelidade.ler_ambiente(json.dumps(AMB_PROD)) == AMB_PROD, "ambiente lido errado")
for ruim in ("", "nao-json", '{"php":"8.5.13"}', '{"php":"","wp_cli":"3.0.1","db":"x"}', '{"php":"8.5; rm","wp_cli":"3.0.1","db":"x"}',
             '{"php":"8.5.13","wp_cli":"3.0.1","db":"x\\ny"}', '["php"]'):
    try:
        fidelidade.ler_ambiente(ruim)
        falhas.append(f"ambiente ruim deveria ser recusado: {ruim!r}")
    except fidelidade.FidelidadeInvalida:
        pass
# `$` casa antes de um \n no fim: o comentário do código promete "sem quebra de linha", e o texto do banco entra no lock selado
for campo, ruim in (("db", "x\n"), ("db", "10.6.1-MariaDB\n"), ("php", "8.5.13\n"), ("wp_cli", "3.0.1\n")):
    amb = dict(AMB_PROD, **{campo: ruim})
    try:
        fidelidade.ler_ambiente(json.dumps(amb))
        falhas.append(f"ambiente com \\n no fim de {campo} deveria ser recusado: {amb}")
    except fidelidade.FidelidadeInvalida:
        pass
SHA_OK = "a" * 64
checar(fidelidade.formato_invalido({"codigo_confere": True, "manifesto_sha256": SHA_OK}) is None, "fidelidade bem formada deveria passar")
checar(fidelidade.formato_invalido({"codigo_confere": True, "manifesto_sha256": SHA_OK + "\n"}) is not None,
       "manifesto_sha256 com \\n no fim não é um sha256 e o lock malformado tem de ser recusado")
checar(fidelidade.comparar_ambiente(AMB, AMB_PROD) == [], "só o patch (8.5.12 x 8.5.13) não é divergência")
dif = fidelidade.comparar_ambiente({"php": "8.4.1", "wp_cli": "2.12.0", "db": "10.6.1-MariaDB"}, AMB_PROD)
checar([x["item"] for x in dif] == ["php", "wp_cli", "db"], f"série diferente deveria divergir nos três: {dif}")

# --------------------------------------------------------------------------- #
# 6. agregado: um hash do manifesto inteiro, determinístico
# --------------------------------------------------------------------------- #
a1 = fidelidade.agregado(ENS)
checar(a1 == h("".join(f"{s}  {p}\n" for p, s in sorted(ENS.items()))), "agregado deveria ser o sha256 das linhas ordenadas por caminho")
checar(a1 == fidelidade.agregado(dict(reversed(list(ENS.items())))), "agregado não pode depender da ordem de inserção")
mudado = dict(ENS)
mudado[MODULE] = h("<?php // outro")
checar(fidelidade.agregado(mudado) != a1, "mudar um arquivo deveria mudar o agregado")
checar(fidelidade.agregado({k: v for k, v in ENS.items() if k != N34}) != a1, "tirar um arquivo deveria mudar o agregado")

# --------------------------------------------------------------------------- #
# 7. avaliar(): o que o lock grava (JSON puro)
# --------------------------------------------------------------------------- #
PROD_OK = {"manifesto": dict(ENS), "ambiente": AMB_PROD}
ok = fidelidade.avaliar(ENS, AMB, PROD_OK)
checar(ok["codigo_confere"] is True and ok["arquivos"] == len(ENS) and ok["manifesto_sha256"] == a1 and ok["divergencias_ambiente"] == [],
       f"avaliação verde errada: {ok}")
ruim = fidelidade.avaliar(ENS, AMB, {"manifesto": prod_antigo, "ambiente": AMB_PROD})
checar(ruim["codigo_confere"] is False and ruim["so_ensaio"] == [N34] and ruim["diferentes"] == [MODULE], f"avaliação vermelha errada: {ruim}")
checar(json.loads(json.dumps(ruim)) == ruim and json.loads(json.dumps(ok)) == ok, "o resultado precisa ser JSON puro (vai dentro do lock selado)")
sem_leitura = fidelidade.avaliar(ENS, AMB, None)
checar(sem_leitura["codigo_confere"] is False and "inventário" in sem_leitura["motivo"], f"sem a leitura de produção deveria ser vermelho com motivo: {sem_leitura}")
com_erro = fidelidade.avaliar(ENS, AMB, {"erro": "manifesto incompleto"})
checar(com_erro["codigo_confere"] is False and "manifesto incompleto" in com_erro["motivo"], f"erro de leitura deveria virar motivo: {com_erro}")
amb_dif = fidelidade.avaliar(ENS, {"php": "8.4.1", "wp_cli": "3.0.1", "db": AMB["db"]}, PROD_OK)
checar(amb_dif["codigo_confere"] is True and [x["item"] for x in amb_dif["divergencias_ambiente"]] == ["php"],
       f"série de PHP diferente é aviso e não bloqueia o código: {amb_dif}")
grande = {f"themes/kadence-child/{n}.php": h(str(n)) for n in range(60)}
vermelho = fidelidade.avaliar(grande, AMB, {"manifesto": {}, "ambiente": AMB_PROD})
checar(len(vermelho["so_ensaio"]) == 20 and vermelho["total_so_ensaio"] == 60, f"a lista deveria ser cortada em 20 com o total: {len(vermelho['so_ensaio'])}")

# --------------------------------------------------------------------------- #
# 8. formato_invalido: o lock só é recusado por estar MALFORMADO. Divergência de código registrada no
#    ensaio é informação: quem decide é a leitura de produção na hora de aplicar, porque o deploy
#    pendente pode ter saído depois do ensaio (e refazer 20 minutos de ensaio por isso seria à toa).
# --------------------------------------------------------------------------- #
# O lock anterior ao P0-2 é o que NÃO TEM o campo (seção 9). O campo presente e nulo não é lock antigo: o ensaio
# de hoje sempre grava um objeto, e `null` é um lock mexido ou gravado por um código que não é este.
checar(fidelidade.formato_invalido(None) is not None and "nul" in fidelidade.formato_invalido(None),
       f"fidelidade presente e nula é malformada, e a recusa diz que é nula: {fidelidade.formato_invalido(None)!r}")
for rotulo, valor in (("verde", ok), ("com divergência", ruim), ("sem a leitura de produção", sem_leitura), ("com erro de leitura", com_erro)):
    checar(fidelidade.formato_invalido(valor) is None, f"fidelidade {rotulo} e bem formada: não pode ser recusada pelo lock ({fidelidade.formato_invalido(valor)})")
for estranho in ({"codigo_confere": "sim", "manifesto_sha256": "a" * 64}, {}, {"codigo_confere": True},
                 {"codigo_confere": True, "manifesto_sha256": "curto"}, {"manifesto_sha256": "a" * 64}, "texto", [], 7):
    checar(fidelidade.formato_invalido(estranho) is not None, f"fidelidade malformada não pode passar: {estranho!r}")

# --------------------------------------------------------------------------- #
# 8b. o que o ensaio grava quando não consegue medir, o ambiente que não foi lido e o texto do relatório
# --------------------------------------------------------------------------- #
sujo = fidelidade.avaliar(ENS, AMB, {"erro": "linha ruim\n\x1b[31m: " + "x" * 500})
checar(all(32 <= ord(c) < 127 or ord(c) > 160 for c in sujo["motivo"]) and len(sujo["motivo"]) < 330,
       f"o erro lido de produção entra no lock sem controles e com tamanho limitado ({len(sujo['motivo'])}): {sujo['motivo'][:80]!r}")

prod_sem_amb = fidelidade.avaliar(ENS, AMB, {"manifesto": dict(ENS), "erro_ambiente": "ambiente de produção ilegível: x"})
checar(prod_sem_amb["codigo_confere"] is True and prod_sem_amb["divergencias_ambiente"] == [] and "produção" in prod_sem_amb.get("motivo_ambiente", ""),
       f"ambiente de PRODUÇÃO ilegível: o código ainda é comparado, o motivo do ambiente fica: {prod_sem_amb}")
sem_amb = fidelidade.avaliar(ENS, {}, PROD_OK)
checar(sem_amb["codigo_confere"] is True and sem_amb["divergencias_ambiente"] == [] and sem_amb.get("motivo_ambiente"),
       f"ambiente do ensaio não lido: o código ainda é comparado, o ambiente não vira divergência falsa, e o motivo fica: {sem_amb}")

texto_ok = "\n".join(fidelidade.descrever(ok))
checar("igual" in texto_ok and f"{len(ENS)} arquivos" in texto_ok, f"relatório verde: {texto_ok!r}")
texto_ruim = "\n".join(fidelidade.descrever(ruim))
checar("DIVERGE" in texto_ruim and N34 in texto_ruim and MODULE in texto_ruim and "deploy" in texto_ruim.lower(),
       f"relatório com divergência deveria nomear os arquivos e mandar publicar: {texto_ruim!r}")
checar("NÃO CONFERIDA" in "\n".join(fidelidade.descrever(sem_leitura)) and sem_leitura["motivo"] in "\n".join(fidelidade.descrever(sem_leitura)),
       "relatório sem leitura de produção deveria dizer NÃO CONFERIDA com o motivo")
texto_amb = "\n".join(fidelidade.descrever(amb_dif))
checar("php" in texto_amb and "8.4.1" in texto_amb and "8.5.13" in texto_amb, f"relatório deveria mostrar a divergência de ambiente: {texto_amb!r}")
checar("ambiente" in "\n".join(fidelidade.descrever(sem_amb)).lower() and "não" in "\n".join(fidelidade.descrever(sem_amb)).lower(),
       "relatório deveria dizer que o ambiente do ensaio não foi lido")

# O mesmo `wp eval` roda no ensaio e em produção; como o texto vive em duas linguagens, o teste amarra os dois
checar("WP_CLI_VERSION" in fidelidade.EVAL_AMBIENTE and "'" not in fidelidade.EVAL_AMBIENTE,
       "EVAL_AMBIENTE tem de ser PHP sem aspas simples (vai entre aspas simples no comando remoto)")

# --------------------------------------------------------------------------- #
# 9. lock.py: aceita o lock bem formado (com ou sem divergência registrada) e o antigo; recusa o malformado;
#    o sha continua cobrindo o campo
# --------------------------------------------------------------------------- #
AGORA = dt.datetime(2026, 12, 12, 20, 0, 0)


def lock_com(fid, gerado="2026-12-12T19:00:00"):
    corpo = {"gerado_em": gerado, "php_local": "8.5.12", "wpcli_local": "WP-CLI 3.0.1", "resultado": "verde", "fora": [],
             "itens": [{"slug": "google-site-kit", "tipo": "plugin", "de": "1.0", "para": "1.1", "camada": "acoplada", "aplicacao": "lote"}]}
    if fid is not ...:
        corpo["fidelidade"] = fid
    corpo["sha256"] = hashlib.sha256(json.dumps(corpo, ensure_ascii=False, indent=1).encode()).hexdigest()
    return corpo


for rotulo, valor in (("verde", ok), ("com divergência", ruim), ("antigo, sem o campo", ...)):
    checar(len(lockmod.validar(lock_com(valor), AGORA, 72)[0]) == 12, f"lock {rotulo} deveria ser aceito pelo validador")
try:
    lockmod.validar(lock_com({"codigo_confere": True}), AGORA, 72)
    falhas.append("lock com fidelidade malformada deveria ser recusado")
except lockmod.LockInvalido as erro:
    checar("fidelidade" in str(erro), f"a recusa deveria dizer que é a fidelidade: {erro}")
try:
    lockmod.validar(lock_com(None), AGORA, 72)
    falhas.append("lock com \"fidelidade\": null deveria ser recusado: lock anterior ao P0-2 é o que não tem o campo")
except lockmod.LockInvalido as erro:
    checar("fidelidade" in str(erro), f"a recusa do campo nulo deveria dizer que é a fidelidade: {erro}")
adulterado = lock_com(ruim)
adulterado["fidelidade"] = ok
try:
    lockmod.validar(adulterado, AGORA, 72)
    falhas.append("trocar a fidelidade de vermelha para verde depois do ensaio deveria quebrar o sha256")
except lockmod.LockInvalido as erro:
    checar("sha256" in str(erro), f"adulteração do campo deveria cair no sha256: {erro}")

# --------------------------------------------------------------------------- #
# 10. conferir_producao: na hora de aplicar, o manifesto lido AGORA de produção tem de ser o que o ensaio exercitou
# --------------------------------------------------------------------------- #
bruto_igual = linhas(ARV) + extra_local


def ssh_ok(manifesto=bruto_igual, total=None):
    n = len([l for l in manifesto.splitlines() if l.strip()]) if total is None else total
    return f"JANELA-ABERTA\n\n@@MANIFESTO\n{manifesto}@@MANIFESTO_TOTAL\n{n}\n"

okc, msg = fidelidade.conferir_producao(bruto_igual, ok)
checar(okc is True and "igual ao do ensaio" in msg, f"produção igual ao ensaio deveria passar: {msg}")

# o ensaio já tinha achado diferença (deploy pendente), e o deploy saiu depois: o lock segue valendo
okc, msg = fidelidade.conferir_producao(bruto_igual, ruim)
checar(okc is True and "já foi feito" in msg, f"depois do deploy, produção igual ao ensaio deveria passar e dizer isso: {msg}")

# o ensaio achou diferença e produção AINDA não a tem: nomeia o arquivo e manda publicar
okc, msg = fidelidade.conferir_producao(linhas({p: c for p, c in ARV.items() if p != N34}), ruim)
checar(okc is False and "34-checkout-pais-oculto.php" in msg and "deploy" in msg.lower() and "continua válido" in msg,
       f"deploy pendente deveria nomear o arquivo, mandar publicar e dizer que o lock continua válido: {msg}")

# o ensaio estava igual e produção mudou depois (um deploy no meio do ciclo, uma edição direta)
mudou = linhas({**ARV, MODULE: "<?php // deploy novo no meio"})
okc, msg = fidelidade.conferir_producao(mudou, ok)
checar(okc is False and "mudou desde o ensaio" in msg and "refaça o ensaio" in msg, f"produção que mudou deveria recusar com o motivo: {msg}")

# sem a leitura de produção no ensaio (inventário antigo), o motivo é genérico, mas a conferência vale do mesmo jeito
okc, msg = fidelidade.conferir_producao(mudou, sem_leitura)
checar(okc is False and "não é o que o ensaio exercitou" in msg, f"sem lista de arquivos, a recusa deveria ser genérica: {msg}")
okc, msg = fidelidade.conferir_producao(bruto_igual, sem_leitura)
checar(okc is True and "já foi feito" not in msg,
       f"inventário antigo no ensaio, mas produção igual ao ensaio agora: passa, sem afirmar um deploy que ninguém registrou: {msg}")

for ruim_bruto, rotulo in (("", "leitura vazia"), ("lixo\n", "leitura ilegível"), (extra_local, "só arquivos fora do escopo")):
    okc, msg = fidelidade.conferir_producao(ruim_bruto, ok)
    checar(okc is False and "manifesto" in msg, f"{rotulo} deveria recusar (fail-closed): {msg}")
okc, msg = fidelidade.conferir_producao("", None)
checar(okc is True and "AVISO" in msg, f"lock antigo segue, com aviso de que o código não foi conferido: {msg}")

with tempfile.TemporaryDirectory() as tmp:
    arq = pathlib.Path(tmp) / "lock.json"
    arq.write_text(json.dumps(lock_com(ok), ensure_ascii=False, indent=1))
    script = str(RAIZ / "scripts/plugins/fidelidade.py")
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(arq)], input=bruto_igual, capture_output=True, text=True)
    checar(r.returncode == 0, f"CLI com produção igual deveria sair 0 (saiu {r.returncode}): {r.stderr}")
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(arq)], input=mudou, capture_output=True, text=True)
    checar(r.returncode == 2 and "mudou desde o ensaio" in r.stderr, f"CLI com produção diferente deveria sair 2 (saiu {r.returncode}): {r.stderr}")
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(pathlib.Path(tmp) / "nao-existe.json")], input="", capture_output=True, text=True)
    checar(r.returncode == 2, "lock ilegível deveria sair 2")
    # --resposta-bruta: o stdin é a resposta da conexão (JANELA-ABERTA + manifesto marcado), como o aplicar-producao a recebe
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(arq), "--resposta-bruta"], input=ssh_ok(), capture_output=True, text=True)
    checar(r.returncode == 0 and "igual ao do ensaio" in r.stdout, f"resposta bruta igual ao ensaio deveria sair 0 (saiu {r.returncode}): {r.stdout} {r.stderr}")
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(arq), "--resposta-bruta"], input=ssh_ok(total=3), capture_output=True, text=True)
    checar(r.returncode == 2 and "incompleto" in r.stderr, f"resposta bruta cortada deveria sair 2 (saiu {r.returncode}): {r.stderr}")
    arq_antigo = pathlib.Path(tmp) / "antigo.json"
    arq_antigo.write_text(json.dumps(lock_com(...), ensure_ascii=False, indent=1))
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(arq_antigo), "--resposta-bruta"], input="JANELA-ABERTA\n", capture_output=True, text=True)
    checar(r.returncode == 0 and "AVISO" in r.stdout, f"lock antigo não precisa do manifesto na resposta (saiu {r.returncode}): {r.stdout} {r.stderr}")
    # O `conferir` decide "aplicar ou não" e não pode depender de o `lock.py validar` ter rodado antes: lock que não é
    # um objeto, ou com o campo presente e nulo ou malformado, sai 2 (e nunca 0 com aviso de "lock antigo").
    for rotulo, corpo in (("campo nulo", '{"fidelidade": null}'), ("lock que é uma lista", "[]"), ("lock que é um número", "7"),
                          ("lock que é texto", '"ok"'), ("lock nulo", "null"), ("campo em texto", '{"fidelidade": "ok"}'),
                          ("campo vazio", '{"fidelidade": {}}')):
        ruim_arq = pathlib.Path(tmp) / "malformado.json"
        ruim_arq.write_text(corpo)
        for extra in ([], ["--resposta-bruta"]):
            r = subprocess.run([sys.executable, script, "conferir", "--lock", str(ruim_arq), *extra], input=ssh_ok() if extra else bruto_igual,
                               capture_output=True, text=True)
            checar(r.returncode == 2 and r.stdout == "" and "Traceback" not in r.stderr,
                   f"CLI conferir com {rotulo} {extra} deveria sair 2, sem stdout nem traceback (saiu {r.returncode}): {r.stdout!r} {r.stderr[-160:]!r}")
    sem_campo = pathlib.Path(tmp) / "sem-campo.json"
    sem_campo.write_text("{}")
    r = subprocess.run([sys.executable, script, "conferir", "--lock", str(sem_campo), "--resposta-bruta"], input="JANELA-ABERTA\n", capture_output=True, text=True)
    checar(r.returncode == 0 and "AVISO" in r.stdout, f"o lock SEM o campo continua sendo o lock anterior ao P0-2 (saiu {r.returncode}): {r.stdout} {r.stderr}")

# --------------------------------------------------------------------------- #
# 10b. extrair_manifesto: o que a conexão do aplicar-producao devolve depois de JANELA-ABERTA
#      (manifesto marcado, com o total impresso depois da última linha)
# --------------------------------------------------------------------------- #
checar(fidelidade.extrair_manifesto(ssh_ok()) == bruto_igual.rstrip("\n"), "extrair deveria devolver as linhas do manifesto, sem os marcadores")
checar(fidelidade.ler_manifesto(fidelidade.extrair_manifesto(ssh_ok())) == ENS, "o texto extraído deveria passar pelo ler_manifesto")
for rotulo, texto in (
    ("sem o total (conexão cortada)", f"JANELA-ABERTA\n@@MANIFESTO\n{bruto_igual}"),
    ("total diferente das linhas", ssh_ok(total=3)),
    ("total que não é número", ssh_ok(total="muitos")),
    ("sem o marcador do manifesto", "JANELA-ABERTA\nlixo\n"),
    ("manifesto com zero linhas", ssh_ok(manifesto="", total=0)),
    ("saída vazia", ""),
):
    try:
        fidelidade.extrair_manifesto(texto)
        falhas.append(f"extrair [{rotulo}] deveria ser recusado")
    except fidelidade.FidelidadeInvalida:
        pass
r = subprocess.run([sys.executable, str(RAIZ / "scripts/plugins/fidelidade.py"), "extrair"], input=ssh_ok(), capture_output=True, text=True)
checar(r.returncode == 0 and r.stdout.strip() == bruto_igual.strip(), f"CLI extrair deveria imprimir só as linhas do manifesto (rc={r.returncode}): {r.stderr}")
r = subprocess.run([sys.executable, str(RAIZ / "scripts/plugins/fidelidade.py"), "extrair"], input=ssh_ok(total=3), capture_output=True, text=True)
checar(r.returncode == 2 and r.stdout == "" and "incompleto" in r.stderr, f"CLI extrair com total errado deveria sair 2 sem imprimir nada (rc={r.returncode}): {r.stdout!r} {r.stderr}")

# 10c. As quebras de linha da resposta são as do servidor (só `\n`, ou `\r\n`): um separador de `str.splitlines()` dentro de um nome não
#      parte a linha, e o total (contado pelo `awk NR`) bate com as linhas lidas.
for rotulo, sep in SEPARADORES:
    dois = f"{OK_LINHA}{h('z')}  mu-plugins/uonix-local/a{sep}b.php\n"
    try:
        util = fidelidade.extrair_manifesto(ssh_ok(manifesto=dois, total=2))
        checar(util == dois.rstrip("\n"), f"[{rotulo}] extrair deveria devolver as DUAS linhas do servidor, sem partir a do nome: {util!r}")
    except fidelidade.FidelidadeInvalida as erro:
        falhas.append(f"[{rotulo}] extrair: o total 2 do servidor bate com as 2 linhas; separador dentro do nome não pode virar 'incompleto': {str(erro)[:160]}")
# controle: a resposta com `\r\n` no lugar de `\n` (passou por um terminal) continua sendo lida inteira
crlf = ssh_ok().replace("\n", "\r\n")
checar(fidelidade.ler_manifesto(fidelidade.extrair_manifesto(crlf)) == ENS, "controle: a resposta com CRLF é lida igual à com LF")

# 10d. `@@MANIFESTO` repetido ou fora de ordem, em `extrair_manifesto` (a leitura do `aplicar-producao`). Vale o ÚLTIMO marcador e o primeiro
#      total DEPOIS dele; um total que só aparece antes do marcador não vale. Uma saída com um bloco falso antes do real, ou dois blocos
#      completos, não mistura os dois nem lê o primeiro: o servidor imprime um bloco só, e o que vier depois do último marcador é o que ele
#      mediu por último. A escolha é fixada aqui para que uma troca por "o primeiro marcador" reprove. O `ler_saida.separar` é OUTRO leitor, com
#      regras um pouco mais frouxas (aceita o total antes do manifesto e dois blocos): a diferença entre os dois é a issue #499, e este teste
#      não afirma que eles concordam.
FALSA = f"{h('f')}  themes/kadence-child/falso.php\n"
N_BRUTO = len([l for l in bruto_igual.splitlines() if l.strip()])   # as 5 do escopo e as 2 de fora dele
duplo = f"JANELA-ABERTA\n@@MANIFESTO\n{FALSA}@@MANIFESTO_TOTAL\n1\n@@MANIFESTO\n{bruto_igual}@@MANIFESTO_TOTAL\n{N_BRUTO}\n"
checar(fidelidade.extrair_manifesto(duplo) == bruto_igual.rstrip("\n"),
       f"com dois blocos, vale o último marcador e o seu total (o bloco falso antes do real não entra): {fidelidade.extrair_manifesto(duplo)[:120]!r}")
duplo_inverso = f"JANELA-ABERTA\n@@MANIFESTO\n{bruto_igual}@@MANIFESTO_TOTAL\n{N_BRUTO}\n@@MANIFESTO\n{FALSA}@@MANIFESTO_TOTAL\n1\n"
checar(fidelidade.extrair_manifesto(duplo_inverso) == FALSA.rstrip("\n"),
       f"o ÚLTIMO bloco vale mesmo quando é o falso: a escolha é fixa e não depende de qual parece certo: {fidelidade.extrair_manifesto(duplo_inverso)[:120]!r}")
for rotulo, texto in (
    ("total ANTES do marcador, nenhum depois", f"JANELA-ABERTA\n@@MANIFESTO_TOTAL\n{N_BRUTO}\n@@MANIFESTO\n{bruto_igual}"),
    ("total negativo", ssh_ok(total="-1")),
    ("total com sinal de mais", ssh_ok(total=f"+{N_BRUTO}")),
    ("marcador do total sem linha seguinte", f"JANELA-ABERTA\n@@MANIFESTO\n{bruto_igual}@@MANIFESTO_TOTAL\n"),
    ("marcador do total sem NENHUMA linha depois", f"JANELA-ABERTA\n@@MANIFESTO\n{bruto_igual}@@MANIFESTO_TOTAL"),
    ("marcador do manifesto colado em outra palavra", f"JANELA-ABERTA\n@@MANIFESTOS\n{bruto_igual}@@MANIFESTO_TOTAL\n{N_BRUTO}\n"),
):
    try:
        fidelidade.extrair_manifesto(texto)
        falhas.append(f"extrair [{rotulo}] deveria ser recusado")
    except fidelidade.FidelidadeInvalida:
        pass

# --------------------------------------------------------------------------- #
# 11. ler_saida.py: a leitura de produção traz o ambiente e o manifesto, sem nunca derrubar o inventário
# --------------------------------------------------------------------------- #
PLUG = '[{"name":"bnfw","status":"active","version":"1.9","update":"none","update_version":"","auto_update":"off"}]'
TEMA = '[{"name":"kadence","status":"parent","version":"1.5.2","update":"none","update_version":"","auto_update":"off"}]'
BASE = f"@@PLUGINS\n{PLUG}\n@@TEMAS\n{TEMA}\n"
MAN = linhas(ARV) + extra_local
FIM = "@@FIM\n"


def com(ambiente=json.dumps(AMB_PROD), manifesto=MAN, total=None):
    t = f"{len(MAN.splitlines())}" if total is None else total
    partes = BASE
    if ambiente is not None:
        partes += f"@@AMBIENTE\n{ambiente}\n"
    if manifesto is not None:
        partes += f"@@MANIFESTO\n{manifesto}"
        if t != "":
            partes += f"@@MANIFESTO_TOTAL\n{t}\n"
    return partes + FIM


dados = ler_saida.separar(com())
checar(dados.get("producao", {}).get("manifesto") == ENS and dados["producao"].get("ambiente") == AMB_PROD,
       f"leitura completa deveria trazer o manifesto filtrado e o ambiente: {dados.get('producao')}")
checar("producao" not in ler_saida.separar(BASE + FIM), "sem os marcadores, o inventário não tem 'producao' (compatível com o formato anterior)")
# O ambiente (PHP, WP-CLI, banco) é só aviso; o manifesto do código é o que decide. Um `wp eval` que falha em
# produção (eval desligado, aviso do PHP no meio da saída) não pode levar junto a comparação do código.
for rotulo, texto in (
    ("ambiente com aviso de PHP antes do JSON", com(ambiente="Warning: algo\n" + json.dumps(AMB_PROD))),
    ("ambiente incompleto", com(ambiente='{"php":"8.5.13"}')),
    ("ambiente vazio (o eval falhou)", com(ambiente="")),
    ("sem o marcador do ambiente", com(ambiente=None)),
):
    try:
        d = ler_saida.separar(texto)
    except ler_saida.SaidaInvalida as erro:
        falhas.append(f"ler_saida [{rotulo}]: não pode derrubar o inventário ({erro})")
        continue
    prod = d.get("producao") or {}
    checar(prod.get("manifesto") == ENS and "erro" not in prod,
           f"ler_saida [{rotulo}]: o manifesto vale sem o ambiente: {prod}")
    checar(isinstance(prod.get("erro_ambiente"), str) and prod["erro_ambiente"] and "ambiente" not in prod,
           f"ler_saida [{rotulo}]: o ambiente ilegível vira erro_ambiente, sem ambiente parcial: {prod}")

for rotulo, texto in (
    ("sem o total do manifesto", com(total="")),
    ("total diferente das linhas (conexão cortada)", com(total="3")),
    ("total que não é número", com(total="muitos")),
    ("manifesto com linha podre", com(manifesto=MAN + "isto não é manifesto\n", total=str(len(MAN.splitlines()) + 1))),
    ("manifesto vazio", com(manifesto="", total="0")),
    ("só o ambiente, sem manifesto", com(manifesto=None)),
):
    try:
        d = ler_saida.separar(texto)
    except ler_saida.SaidaInvalida as erro:
        falhas.append(f"ler_saida [{rotulo}]: não pode derrubar o inventário ({erro})")
        continue
    checar([p["name"] for p in d["plugins"]] == ["bnfw"], f"ler_saida [{rotulo}]: o inventário de plugins sumiu")
    prod = d.get("producao")
    checar(isinstance(prod, dict) and isinstance(prod.get("erro"), str) and prod["erro"],
           f"ler_saida [{rotulo}]: deveria guardar o motivo em producao.erro: {prod}")
    checar(not (isinstance(prod, dict) and "manifesto" in prod), f"ler_saida [{rotulo}]: não pode guardar manifesto parcial")

# --------------------------------------------------------------------------- #
# 11b. saída de produção hostil ou quebrada: o texto que vem de fora não derruba a leitura com traceback.
#      `ler_saida.py` sai 1 com a saída bruta guardada e `fidelidade.py` sai 2; nunca o traceback do Python
#      (que sai 1 e, no `conferir`, estaria fora do contrato 0/2). Três defeitos medidos antes da correção:
#      um byte que não é UTF-8 no caminho de um arquivo (UnicodeDecodeError no stdin, ou UnicodeEncodeError ao
#      guardar o `.bruto.txt` em outro locale), um JSON do ambiente aninhado fundo demais (RecursionError no
#      Python 3.9 a 3.12; o 3.14 não estoura) e o total do manifesto com dígito sobrescrito ("²"), que
#      `str.isdigit()` aceita e `int()` recusa (ValueError).
# --------------------------------------------------------------------------- #
LINHA_A = f"{h('a')}  themes/kadence-child/a.php"
FUNDO = "[" * 100000 + "]" * 100000
LEITURA_BYTE_RUIM = (BASE + f"@@AMBIENTE\n{json.dumps(AMB_PROD)}\n@@MANIFESTO\n{LINHA_A}\n").encode() \
    + f"{h('b')}  themes/kadence-child/b".encode() + b"\xff.php\n@@MANIFESTO_TOTAL\n2\n@@FIM\n"
RESPOSTA_BYTE_RUIM = f"JANELA-ABERTA\n@@MANIFESTO\n{LINHA_A}\n{h('b')}  themes/kadence-child/b".encode() \
    + b"\xff.php\n@@MANIFESTO_TOTAL\n2\n"


def sem_traceback(r, rotulo, aceitos):
    checar(b"Traceback" not in r.stderr, f"{rotulo}: não pode sair com traceback: {r.stderr[-240:]!r}")
    checar(r.returncode in aceitos, f"{rotulo}: saída {r.returncode} fora do contrato {aceitos}: {r.stderr[-240:]!r}")


# a) o ambiente aninhado fundo é só aviso (erro_ambiente) e o manifesto vale, no 3.9 e no 3.14 (as versões em que o teste rodou)
d_fundo = ler_saida.separar(com(ambiente=FUNDO))
checar(d_fundo["producao"].get("manifesto") == ENS and "ambiente" not in d_fundo["producao"]
       and d_fundo["producao"].get("erro_ambiente"),
       f"ambiente aninhado fundo deveria virar erro_ambiente e deixar o manifesto valer: {d_fundo.get('producao')}")
try:
    fidelidade.ler_ambiente(FUNDO)
    falhas.append("ler_ambiente deveria recusar um JSON aninhado fundo demais")
except fidelidade.FidelidadeInvalida:
    pass

# b) o total do manifesto só vale com dígitos ASCII e de tamanho razoável, nos dois leitores. Um número de dez
#    dígitos ou mais (ou de milhares, que o `int()` recusa com ValueError acima de 4300 dígitos: medido no 3.9.20, 3.11.11, 3.12.8
#    e 3.14.5) é recusado
#    como total inválido, com mensagem curta: nunca "manifesto incompleto: 1 linha lida de 99999...", que
#    carregaria o número inteiro para o inventário e para o relatório.
for total in ("²", "①", "٣", "１", "9" * 10, "9" * 5000):
    rotulo = total if len(total) < 20 else f"{total[0]}x{len(total)}"
    try:
        fidelidade.extrair_manifesto(f"JANELA-ABERTA\n@@MANIFESTO\n{LINHA_A}\n@@MANIFESTO_TOTAL\n{total}\n")
        falhas.append(f"extrair_manifesto aceitou o total {rotulo!r}")
    except fidelidade.FidelidadeInvalida as erro:
        checar(len(str(erro)) < 300 and "total" in str(erro), f"extrair_manifesto, total {rotulo!r}: a mensagem deveria ser curta e falar do total: {str(erro)[:200]!r}")
    prod = ler_saida.separar(com(total=total))["producao"]
    checar(prod.get("erro") and "manifesto" not in prod, f"ler_saida com o total {rotulo!r} deveria guardar o erro, sem manifesto: {str(prod)[:200]}")
    checar(len(str(prod.get("erro", ""))) < 300 and "total" in str(prod.get("erro", "")),
           f"ler_saida, total {rotulo!r}: o erro guardado deveria ser curto e falar do total: {str(prod.get('erro'))[:200]!r}")

# b2) o total com MAIS DE UM dígito vale como número inteiro: 12 linhas com total `12` valem, e `13` ou `2` (o último algarismo de `12`) não. Todos os
#     outros totais destes testes têm um dígito só (ou são recusados antes), e uma leitura que olhasse só o último algarismo passava em todos.
DOZE = "".join(f"{h(f'arquivo {i}')}  themes/kadence-child/arquivo-{i:02d}.php\n" for i in range(12))
DUAS = DOZE.splitlines(keepends=True)[:2]
for total, linhas_em, vale in (("12", DOZE, True), ("13", DOZE, False), ("2", DOZE, False), ("012", DOZE, True), ("12", "".join(DUAS), False), ("22", DOZE, False)):
    rotulo = f"total {total} com {len(linhas_em.splitlines())} linhas"
    try:
        lido = fidelidade.ler_manifesto(fidelidade.extrair_manifesto(ssh_ok(manifesto=linhas_em, total=total)))
        checar(vale and len(lido) == len(linhas_em.splitlines()), f"extrair_manifesto, {rotulo}: {'vale' if vale else 'deveria ser recusado'}: {len(lido)} arquivos")
    except fidelidade.FidelidadeInvalida:
        checar(not vale, f"extrair_manifesto, {rotulo}: deveria valer e foi recusado")
    prod = ler_saida.separar(com(manifesto=linhas_em, total=total))["producao"]
    checar(("manifesto" in prod) is vale and (vale or "erro" in prod) and (not vale or len(prod["manifesto"]) == 12),
           f"ler_saida, {rotulo}: {'vale' if vale else 'guarda o erro e nenhum manifesto'}: {str(prod)[:160]}")

with tempfile.TemporaryDirectory() as tmp:
    t = pathlib.Path(tmp)
    lock_arq = t / "lock.json"
    lock_arq.write_text(json.dumps(lock_com(ok), ensure_ascii=False, indent=1))
    fid_py = str(RAIZ / "scripts/plugins/fidelidade.py")
    ler_py = str(RAIZ / "scripts/plugins/ler_saida.py")

    # c) um byte que não é UTF-8 na resposta: o `conferir` e o `extrair` saem 2 com mensagem, sem traceback
    for comando in (["conferir", "--lock", str(lock_arq), "--resposta-bruta"], ["extrair"]):
        r = subprocess.run([sys.executable, fid_py, *comando], input=RESPOSTA_BYTE_RUIM, capture_output=True)
        sem_traceback(r, f"fidelidade.py {comando[0]} com byte não-UTF-8", (2,))
        checar(r.stdout == b"", f"fidelidade.py {comando[0]} não pode imprimir manifesto de uma resposta ilegível: {r.stdout!r}")

    # d) o mesmo byte no `ler_saida.py`: sai 1 com mensagem e guarda a saída bruta, nos dois locales do laço abaixo (UTF-8 e C)
    for locale in ("en_US.UTF-8", "C"):
        destino = t / f"inv-{locale}.json"
        r = subprocess.run([sys.executable, ler_py, str(destino)], input=LEITURA_BYTE_RUIM, capture_output=True,
                           env={**os.environ, "LC_ALL": locale, "LANG": locale})
        sem_traceback(r, f"ler_saida.py [{locale}] com byte não-UTF-8", (1,))
        checar(not destino.exists() and destino.with_name(destino.name + ".bruto.txt").exists(),
               f"ler_saida.py [{locale}]: sem inventário gravado e com a saída bruta guardada: {sorted(p.name for p in t.iterdir())}")
        checar(b"UTF-8" in r.stderr or b"utf-8" in r.stderr, f"ler_saida.py [{locale}]: a mensagem deveria dizer que a saída não é texto UTF-8: {r.stderr[-240:]!r}")
        checar(destino.with_name(destino.name + ".bruto.txt").read_bytes() == LEITURA_BYTE_RUIM,
               f"ler_saida.py [{locale}]: a saída bruta guardada tem de ser byte a byte a que chegou (o `\\xff` não pode virar U+FFFD nem sumir)")

    # e) UTF-8 VÁLIDO que o locale não representa. O `destino.write_text(...)` gravava com a codificação do locale: com um nome como
    #    `日本.php` (imprimível, abaixo de 200 caracteres, aceito pelo manifesto) e um locale ASCII ou latin-1, o `ensure_ascii=False` levantava
    #    UnicodeEncodeError (traceback, saída 1, e nem o `.bruto.txt`). O inventário que a esteira lê de volta é JSON, e JSON é UTF-8: gravar e ler
    #    em UTF-8, qualquer que seja o locale. O par substituto solitário (`"\ud800"`, que o `json.loads` aceita) não é UTF-8 e também não pode
    #    derrubar a gravação: sai escapado. Locales medidos: o normal, o ASCII forçado (sem coerção de locale e sem modo UTF-8) e o ISO8859-1,
    #    em quem estiver rodando o teste (3.9 e 3.14 localmente).
    JAPONES = f"{h('a')}  themes/kadence-child/日本.php\n"
    PLUG_PAR = PLUG.replace("bnfw", "\\ud800x")
    saida_japonesa = (BASE + f"@@MANIFESTO\n{JAPONES}@@MANIFESTO_TOTAL\n1\n@@FIM\n").encode("utf-8")
    saida_par = (f"@@PLUGINS\n{PLUG_PAR}\n@@TEMAS\n{TEMA}\n@@FIM\n").encode("utf-8")
    ambientes = (("locale normal", {}),
                 ("ASCII forçado", {"LC_ALL": "C", "LANG": "C", "PYTHONCOERCECLOCALE": "0", "PYTHONUTF8": "0"}),
                 ("ISO8859-1", {"LC_ALL": "en_US.ISO8859-1", "LANG": "en_US.ISO8859-1", "PYTHONUTF8": "0"}))
    base_env = {k: v for k, v in os.environ.items() if not k.startswith(("LC_", "LANG", "PYTHON"))}
    for rotulo_loc, extra_loc in ambientes:
        for rotulo_ent, entrada_e in (("nome japonês no manifesto", saida_japonesa), ("par substituto no nome do plugin", saida_par)):
            destino = t / f"inv-e-{rotulo_loc.split()[0]}-{rotulo_ent.split()[0]}.json"
            r = subprocess.run([sys.executable, ler_py, str(destino)], input=entrada_e, capture_output=True, env={**base_env, **extra_loc})
            sem_traceback(r, f"ler_saida.py [{rotulo_loc}] com {rotulo_ent}", (0,))
            if r.returncode == 0 and destino.exists():
                gravado = json.loads(destino.read_text(encoding="utf-8"))
                if "japonês" in rotulo_ent:
                    checar(gravado.get("producao", {}).get("manifesto") == {"themes/kadence-child/日本.php": h("a")},
                           f"[{rotulo_loc}] o nome japonês chega ao inventário íntegro: {gravado.get('producao')}")
                else:
                    checar(len(gravado["plugins"]) == 1 and gravado["plugins"][0]["name"].startswith("\ud800")
                           or len(gravado["plugins"]) == 1 and "\\ud800" in destino.read_text(encoding="utf-8"),
                           f"[{rotulo_loc}] o plugin de nome com par substituto chega ao inventário (escapado, não perdido): {destino.read_text(encoding='utf-8')[:160]!r}")
            else:
                checar(False, f"ler_saida.py [{rotulo_loc}] com {rotulo_ent}: deveria gravar o inventário (rc={r.returncode}, existe={destino.exists()}): {r.stderr[-200:]!r}")

    # f) a divisão em linhas é a do servidor (`\n`): um separador do `str.splitlines()` dentro de um nome não parte a linha e não faz o total
    #    bater errado. Fora do escopo gerenciado o nome é ignorado, e a leitura vale; dentro dele, a recusa nomeia o NOME.
    for rotulo_sep, sep in SEPARADORES:
        destino = t / f"inv-f-{rotulo_sep.split()[0].replace('+', '')}.json"
        fora = f"{h('a')}  themes/kadence-child/a.php\n{h('b')}  mu-plugins/uonix-local/a{sep}b.php\n"
        r = subprocess.run([sys.executable, ler_py, str(destino)], input=(BASE + f"@@MANIFESTO\n{fora}@@MANIFESTO_TOTAL\n2\n@@FIM\n").encode(),
                           capture_output=True, env=base_env)
        gravado = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
        checar(r.returncode == 0 and gravado.get("producao", {}).get("manifesto") == {"themes/kadence-child/a.php": h("a")},
               f"ler_saida [{rotulo_sep}] nome fora do escopo: a leitura vale e o nome é ignorado: {gravado.get('producao')} rc={r.returncode}")
        destino.unlink(missing_ok=True)
        dentro = f"{h('a')}  themes/kadence-child/a.php\n{h('b')}  themes/kadence-child/a{sep}b.php\n"
        r = subprocess.run([sys.executable, ler_py, str(destino)], input=(BASE + f"@@MANIFESTO\n{dentro}@@MANIFESTO_TOTAL\n2\n@@FIM\n").encode(),
                           capture_output=True, env=base_env)
        gravado = json.loads(destino.read_text(encoding="utf-8")) if destino.exists() else {}
        erro_g = str(gravado.get("producao", {}).get("erro", ""))
        checar(r.returncode == 0 and "manifesto" not in gravado.get("producao", {}) and "nome" in erro_g and "incompleto" not in erro_g,
               f"ler_saida [{rotulo_sep}] nome DENTRO do escopo: o motivo guardado é o do nome, e não 'incompleto': {gravado.get('producao')}")

# --------------------------------------------------------------------------- #
# 12. o comando remoto da leitura de produção, executado de verdade (bash, find e sha256sum reais), com
#     um `php` falso: prova as aspas, os marcadores, a contagem e que o resultado passa pelo ler_saida
# --------------------------------------------------------------------------- #
ATUALIZAR = str(RAIZ / "scripts/plugins/atualizar.sh")
SHA = "sha256sum" if subprocess.run(["bash", "-c", "command -v sha256sum"], capture_output=True).returncode == 0 else None

with tempfile.TemporaryDirectory() as tmp:
    t = pathlib.Path(tmp)
    doc = t / "doc com espaco"            # espaço de propósito: o printf %q do comando tem de dar conta (produção é ASCII)
    for caminho, conteudo in {**ARV, "mu-plugins/uonix-local/mailpit.php": "local", "themes/kadence-child/.DS_Store": "x"}.items():
        (doc / "wp-content" / caminho).parent.mkdir(parents=True, exist_ok=True)
        (doc / "wp-content" / caminho).write_text(conteudo)
    shim = t / "bin"
    shim.mkdir()
    if SHA is None:
        (shim / "sha256sum").write_text('#!/bin/sh\nexec shasum -a 256 "$@"\n')
        (shim / "sha256sum").chmod(0o755)
    php = t / "php"
    php.write_text(f"""#!/usr/bin/env bash
shift 3
shift   # --path=...
case "$1 $2" in
  "plugin list") printf '%s' '{PLUG}' ;;
  "theme list") printf '%s' '{TEMA}' ;;
  "core version") printf '7.1.5' ;;
  "core check-update") printf '[]' ;;
  eval*) [ -n "${{FAKE_AMBIENTE_QUEBRA:-}}" ] && exit 1; printf '%s' '{json.dumps(AMB_PROD)}' ;;
  *) exit 1 ;;
esac
""")
    php.chmod(0o755)
    env = {**os.environ, "PATH": f"{shim}:{os.environ['PATH']}", "UONIX_CHECKOUT_PRINCIPAL": tmp,
           "LOCAWEB_DOCUMENT_ROOT": str(doc), "LOCAWEB_PHP_BIN": str(php), "LOCAWEB_WP_BIN": "/x/wp-cli.phar",
           "LOCAWEB_ACCOUNT_ROOT": str(t / "conta")}

    def comando_remoto(extra=None):
        r = subprocess.run(["bash", "-c", f'UONIX_ATUALIZAR_BIBLIOTECA=1 source "{ATUALIZAR}"; montar_comando_leitura'],
                           capture_output=True, text=True, env={**env, **(extra or {})})
        checar(r.returncode == 0 and r.stdout.strip(), f"montar_comando_leitura deveria existir e imprimir o comando: {r.stderr[-200:]}")
        return r.stdout

    def foto(raiz: pathlib.Path) -> dict:
        """Tudo o que existe sob `raiz` (pastas inclusive): tamanho, mtime e hash. Criar, apagar ou alterar
        qualquer coisa muda a foto; a mtime de uma pasta muda quando entra ou sai um arquivo."""
        saida = {}
        for caminho in sorted(raiz.rglob("*")):
            rel = caminho.relative_to(raiz).as_posix()
            st = caminho.stat()
            saida[rel] = ("pasta", st.st_mtime_ns) if caminho.is_dir() else (st.st_size, st.st_mtime_ns, h(caminho.read_text(errors="ignore")))
        return saida

    def comando_sonda_de(docroot):
        r = subprocess.run(["bash", "-c", f'UONIX_ATUALIZAR_BIBLIOTECA=1 source "{ATUALIZAR}"; montar_comando_sonda'],
                           capture_output=True, text=True, env={**env, "LOCAWEB_DOCUMENT_ROOT": str(docroot)})
        checar(r.returncode == 0 and r.stdout.strip(), f"montar_comando_sonda deveria existir e imprimir o comando: {r.stderr[-200:]}")
        return r.stdout

    def comando_sonda():
        return comando_sonda_de(doc)

    cmd = comando_remoto()
    checar(fidelidade.EVAL_AMBIENTE in cmd, "o comando remoto deveria usar o mesmo EVAL_AMBIENTE do ensaio (a comparação precisa medir a mesma coisa)")
    checar(fidelidade.LISTAGEM in cmd, "o comando remoto deveria usar a mesma LISTAGEM do ensaio (find | sha256sum | sort | awk): "
           "o manifesto de produção e o do ensaio precisam ser medidos do mesmo jeito")
    if cmd.strip():
        # Em `sh`, e não só em bash: não sei qual shell de login a hospedagem usa para `ssh host 'comando'`
        # (no CI, `sh` é o dash; no macOS, o bash em modo POSIX, que recusa `<(...)`).
        antes = foto(t)
        r = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True, env=env)
        checar(r.returncode == 0, f"o comando remoto deveria rodar em sh POSIX e sair 0 (saiu {r.returncode}): {r.stderr[-300:]}")
        r_bash = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env=env)
        checar(r_bash.stdout == r.stdout, "bash e sh deveriam produzir a mesma saída")
        depois = foto(t)
        mudou_algo = sorted(k for k in set(antes) | set(depois) if antes.get(k) != depois.get(k))
        checar(not mudou_algo, f"a leitura de produção é SOMENTE LEITURA: nada pode ser criado, apagado ou alterado ({mudou_algo[:5]})")
        try:
            d = ler_saida.separar(r.stdout)
            checar([p["name"] for p in d["plugins"]] == ["bnfw"] and d["nucleo"][0]["version"] == "7.1.5", "inventário de plugins e núcleo preservado")
            prod = d.get("producao", {})
            checar(prod.get("manifesto") == ENS, f"o manifesto lido pelo comando remoto deveria ser o da árvore (sem uonix-local nem .DS_Store): {prod}")
            checar(prod.get("ambiente") == AMB_PROD, f"ambiente lido errado: {prod}")
        except ler_saida.SaidaInvalida as erro:
            falhas.append(f"a saída do comando remoto não passou pelo ler_saida: {erro}\n{r.stdout[-400:]}")
        # falha do eval do ambiente: o inventário e o manifesto seguem, e erro_ambiente diz por quê
        r = subprocess.run(["bash", "-c", cmd], capture_output=True, text=True, env={**env, "FAKE_AMBIENTE_QUEBRA": "1"})
        try:
            d = ler_saida.separar(r.stdout)
            prod = d.get("producao", {})
            checar([p["name"] for p in d["plugins"]] == ["bnfw"] and prod.get("manifesto") == ENS and "erro" not in prod
                   and prod.get("erro_ambiente"),
                   f"falha do ambiente não pode derrubar o inventário nem o manifesto: {prod}")
        except ler_saida.SaidaInvalida as erro:
            falhas.append(f"falha do eval do ambiente derrubou o inventário: {erro}")
        # A sonda do aplicar-producao (JANELA-ABERTA + o mesmo manifesto) também roda de verdade, em sh e em bash,
        # e também é só leitura: o teste do gate abaixo troca a função inteira por um arquivo pronto, então
        # sem esta parte o texto que vai a produção na aplicação não seria executado por ninguém.
        sonda = comando_sonda()
        if sonda.strip():
            antes = foto(t)
            saidas = []
            for shell in ("sh", "bash"):
                r = subprocess.run([shell, "-c", sonda], capture_output=True, text=True, env=env)
                saidas.append(r.stdout)
                checar(r.returncode == 0 and r.stdout.startswith("JANELA-ABERTA\n"),
                       f"a sonda ({shell}) deveria sair 0 e começar com JANELA-ABERTA (rc={r.returncode}): {r.stdout[:80]!r} {r.stderr[-200:]}")
                try:
                    checar(fidelidade.ler_manifesto(fidelidade.extrair_manifesto(r.stdout)) == ENS,
                           f"o manifesto da sonda ({shell}) deveria ser o da árvore, sem uonix-local nem .DS_Store")
                except fidelidade.FidelidadeInvalida as erro:
                    falhas.append(f"a saída da sonda ({shell}) não passou pelo extrair_manifesto: {erro}")
            checar(saidas[0] == saidas[1], "a sonda deveria produzir a mesma saída em sh e em bash")
            mudou_algo = sorted(k for k in set(antes) | set(foto(t)) if antes.get(k) != foto(t).get(k))
            checar(not mudou_algo, f"a sonda do aplicar é SOMENTE LEITURA ({mudou_algo[:5]})")
        # docroot que existe mas não tem wp-content: sem manifesto, e a contagem não pode inventar linhas.
        # O comando é montado de novo com o outro docroot: o printf %q escapa o espaço do caminho de cima,
        # então trocar o texto no comando pronto não acharia nada.
        vazio = t / "docroot-sem-wp-content"
        vazio.mkdir()
        cmd_vazio = comando_remoto({"LOCAWEB_DOCUMENT_ROOT": str(vazio)})
        checar(str(vazio) in cmd_vazio and str(doc).replace(" ", "\\ ") not in cmd_vazio,
               "o comando sem wp-content deveria apontar para o docroot vazio (a troca do ambiente não pegou)")
        r = subprocess.run(["bash", "-c", cmd_vazio], capture_output=True, text=True, env={**env, "LOCAWEB_DOCUMENT_ROOT": str(vazio)})
        try:
            d = ler_saida.separar(r.stdout)
            checar([p["name"] for p in d["plugins"]] == ["bnfw"], "sem wp-content o inventário de plugins precisa continuar")
            checar("erro" in d.get("producao", {}) and "manifesto" not in d.get("producao", {}),
                   f"sem wp-content deveria virar producao.erro, sem manifesto: {d.get('producao')}")
        except ler_saida.SaidaInvalida as erro:
            falhas.append(f"sem wp-content o inventário não podia ser derrubado: {erro}\n{r.stdout[-300:]}")

        # Arquivo gerenciado que o usuário do SSH não consegue ler: o `sha256sum` reclama no stderr e o resto da
        # lista sai igual. Com o stderr engolido (`2>/dev/null`) e o total contado só nas linhas lidas (NR), o
        # manifesto saía "completo" sem aquele arquivo: de dentro, produção parecia não tê-lo (um falso "falta em
        # produção" e, pior, a leitura "valia" mesmo sem ele). A reclamação entra na lista e a lista deixa de ser
        # manifesto: a leitura é recusada e nomeia o arquivo. O arquivo é ilegível DE VERDADE (chmod 000), e não um
        # `sha256sum` de mentira; root lê tudo, então ali o caso não se aplica e o teste diz que o pulou.
        if os.geteuid() == 0:
            print("SKIP: arquivo ilegível não se aplica a root (lê tudo); o caso fica para o CI e para o terminal", file=sys.stderr)
        else:
            # Nome comprido de propósito (o caminho passa de 80 caracteres): a mensagem tem de nomear o arquivo e dizer
            # o motivo inteiros, e não cortar no meio do caminho.
            nome_longo = "ilegivel-" + "x" * 60 + ".php"
            casos = {
                "arquivo": (f"wp-content/themes/kadence-child/snippets/{nome_longo}", nome_longo, False),
                "pasta": ("wp-content/themes/kadence-child/pasta-ilegivel/dentro.php", "pasta-ilegivel", True),
            }
            for rotulo, (relativo, nomeado, trava_pasta) in casos.items():
                doc_ileg = t / f"doc ilegivel {rotulo}"
                shutil.copytree(doc, doc_ileg)
                alvo = doc_ileg / relativo
                alvo.parent.mkdir(parents=True, exist_ok=True)
                alvo.write_text("<?php // ilegível")
                trancado = alvo.parent if trava_pasta else alvo
                trancado.chmod(0)
                try:
                    checar(not os.access(trancado, os.R_OK), f"[{rotulo}] o alvo do teste deveria estar ilegível para este usuário (chmod 000)")
                    cmd_ileg = comando_remoto({"LOCAWEB_DOCUMENT_ROOT": str(doc_ileg)})
                    env_ileg = {**env, "LOCAWEB_DOCUMENT_ROOT": str(doc_ileg)}
                    for shell in ("sh", "bash"):
                        r = subprocess.run([shell, "-c", cmd_ileg], capture_output=True, text=True, env=env_ileg)
                        try:
                            d = ler_saida.separar(r.stdout)
                            prod = d.get("producao", {})
                            checar([p["name"] for p in d["plugins"]] == ["bnfw"], f"[{rotulo}/{shell}] com leitura ilegível o inventário de plugins precisa continuar")
                            checar("manifesto" not in prod and nomeado in prod.get("erro", "") and "denied" in prod.get("erro", "").lower(),
                                   f"[{rotulo}/{shell}] deveria virar producao.erro, sem manifesto, nomeando o alvo e o motivo por inteiro: {prod}")
                        except ler_saida.SaidaInvalida as erro:
                            falhas.append(f"[{rotulo}/{shell}] leitura ilegível não podia derrubar o inventário: {erro}\n{r.stdout[-300:]}")
                    # a sonda do aplicar-producao lê pelo mesmo texto: o código de produção não pode ser "conferido" sem o arquivo
                    r = subprocess.run(["bash", "-c", comando_sonda_de(doc_ileg)], capture_output=True, text=True, env=env_ileg)
                    try:
                        lido = fidelidade.ler_manifesto(fidelidade.extrair_manifesto(r.stdout))
                        falhas.append(f"[{rotulo}] a sonda deveria ser recusada, e leu {len(lido)} arquivos sem o ilegível")
                    except fidelidade.FidelidadeInvalida as erro:
                        checar(nomeado in str(erro) and "denied" in str(erro).lower(), f"[{rotulo}] a recusa da sonda deveria nomear o alvo e o motivo: {erro}")
                finally:
                    trancado.chmod(0o755 if trava_pasta else 0o644)

# --------------------------------------------------------------------------- #
# 13. aplicar-producao: a conferência vem DEPOIS da sonda e ANTES do backup; a sonda e a leitura são uma conexão só
# --------------------------------------------------------------------------- #
with tempfile.TemporaryDirectory() as tmp:
    arq = pathlib.Path(tmp) / "lock.json"
    agora = dt.datetime.now().isoformat(timespec="seconds")
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOCAWEB_")}
    env.update({"UONIX_CHECKOUT_PRINCIPAL": tmp, "LOCAWEB_ACCOUNT_ROOT": f"{tmp}/conta", "LOCAWEB_DOCUMENT_ROOT": f"{tmp}/doc",
                "LOCAWEB_PHP_BIN": "/usr/bin/php", "LOCAWEB_WP_BIN": "/x/wp-cli.phar"})
    saida_sonda = pathlib.Path(tmp) / "sonda.txt"

    def aplicar(lock_corpo: dict, producao_bruto: str, janela: bool = True, resposta: str | None = None):
        arq.write_text(json.dumps(lock_corpo, ensure_ascii=False, indent=1))
        saida_sonda.write_text(resposta if resposta is not None else ssh_ok(producao_bruto))
        corpo_fn = f'cat "{saida_sonda}"' if janela else "return 1"
        roteiro = (f'UONIX_ATUALIZAR_BIBLIOTECA=1 source "{ATUALIZAR}"; '
                   f'sondar_janela_e_ler_codigo() {{ {corpo_fn}; }}; '
                   f'cmd_aplicar_producao --lock="{arq}" --confirmacao="ATUALIZAR PROD {lock_corpo["sha256"][:12]}"')
        return subprocess.run(["bash", "-c", roteiro], capture_output=True, text=True, env=env)

    # a) deploy ainda pendente: o ensaio exercitou o 34 e produção não o tem
    r = aplicar(lock_com(ruim, gerado=agora), linhas({p: c for p, c in ARV.items() if p != N34}))
    checar(r.returncode == 30 and "34-checkout-pais-oculto.php" in r.stderr and "deploy" in r.stderr.lower(),
           f"deploy pendente deveria sair 30 nomeando o arquivo (rc={r.returncode}): {r.stderr[-300:]}")
    checar("backup do banco" not in r.stdout, "a conferência do código precisa vir antes do backup do banco")

    # b) produção mudou depois do ensaio
    r = aplicar(lock_com(ok, gerado=agora), mudou)
    checar(r.returncode == 30 and "mudou desde o ensaio" in r.stderr, f"produção que mudou deveria sair 30 (rc={r.returncode}): {r.stderr[-300:]}")
    checar("backup do banco" not in r.stdout, "produção que mudou não pode chegar ao backup")

    # b2) a janela abriu, mas a conexão cortou o manifesto: não é "janela fechada", e não chega ao backup
    r = aplicar(lock_com(ok, gerado=agora), "", resposta=f"JANELA-ABERTA\n@@MANIFESTO\n{bruto_igual}")
    checar(r.returncode == 30 and "manifesto" in r.stderr and "janela SSH" not in r.stderr,
           f"manifesto cortado deveria sair 30 dizendo que é o manifesto (rc={r.returncode}): {r.stderr[-300:]}")
    checar("backup do banco" not in r.stdout, "manifesto cortado não pode chegar ao backup")
    r = aplicar(lock_com(ok, gerado=agora), "", resposta="JANELA-ABERTA\n")
    checar(r.returncode == 30 and "manifesto" in r.stderr, f"resposta sem manifesto deveria sair 30 (rc={r.returncode}): {r.stderr[-300:]}")

    # c) janela fechada
    r = aplicar(lock_com(ok, gerado=agora), "", janela=False)
    checar(r.returncode == 30 and "janela SSH" in r.stderr, f"janela fechada deveria sair 30 (rc={r.returncode}): {r.stderr[-300:]}")

    # d) o deploy pendente já saiu: produção igual ao ensaio, o lock vale e chega ao backup
    r = aplicar(lock_com(ruim, gerado=agora), bruto_igual)
    checar("backup do banco" in r.stdout and "já foi feito" in r.stdout, f"depois do deploy, o mesmo lock deveria chegar ao backup: {r.stdout[-300:]} {r.stderr[-200:]}")

    # e) tudo igual
    r = aplicar(lock_com(ok, gerado=agora), bruto_igual)
    checar("backup do banco" in r.stdout and "igual ao do ensaio" in r.stdout, f"produção igual deveria chegar ao backup: {r.stdout[-300:]} {r.stderr[-200:]}")

    # f) lock anterior ao P0-2: segue, com aviso, mesmo que a resposta não traga o manifesto
    r = aplicar(lock_com(..., gerado=agora), "", resposta="JANELA-ABERTA\n")
    checar("backup do banco" in r.stdout and "AVISO" in r.stdout, f"lock antigo sem manifesto na resposta deveria seguir com aviso: {r.stdout[-300:]} {r.stderr[-200:]}")
    r = aplicar(lock_com(..., gerado=agora), bruto_igual)
    checar("backup do banco" in r.stdout and "AVISO" in r.stdout, f"lock antigo deveria chegar ao backup com aviso: {r.stdout[-300:]}")

    # h) a função REAL `sondar_janela_e_ler_codigo`, sem substituí-la: `ssh` e `sshpass` falsos no PATH registram cada conexão e devolvem a resposta
    #    pronta. Todos os casos acima trocam a função por um `cat`, então nada executava a função de verdade: tirar a leitura do manifesto da conexão
    #    (só `echo JANELA-ABERTA`), esquecer de imprimir a resposta ou abrir uma SEGUNDA conexão (a Locaweb conta conexões) ficava verde. Aqui o `ssh`
    #    falso grava um arquivo por chamada: a sonda tem de fazer UMA, com o comando que leva JANELA-ABERTA e o manifesto, e a resposta dele chega ao
    #    `fidelidade.py` e ao backup. `backup-remote-database.sh` e o job também são falsos (o backup só prova que foi alcançado).
    falso = pathlib.Path(tmp) / "falso"
    falso.mkdir()
    (falso / "ssh").write_text(f"""#!/usr/bin/env bash
n=$(ls "{falso}"/conexao-* 2>/dev/null | wc -l | tr -d ' ')
printf '%s\\0' "$@" > "{falso}/conexao-$((n + 1))"
case "${{FALSO_MODO:-ok}}" in
  ok) cat "{falso}/resposta" ;;
  mudo) exit 255 ;;
esac
""")
    (falso / "sshpass").write_text('#!/usr/bin/env bash\n[ "${1:-}" = "-e" ] && shift\nexec "$@"\n')
    for nome_fake in ("ssh", "sshpass"):
        (falso / nome_fake).chmod(0o755)
    senha_h, hosts_h = pathlib.Path(tmp) / "senha", pathlib.Path(tmp) / "known-hosts"
    senha_h.write_text("senha-de-teste\n")
    hosts_h.write_text("host-de-teste ssh-ed25519 AAAA\n")
    senha_h.chmod(0o600)
    hosts_h.chmod(0o600)
    # O diretório dos sockets do ssh fica em /tmp com nome curto: o transporte recusa um ControlPath com mais de 100 bytes, e o TMPDIR do macOS
    # é comprido. Não é o `tmp` do teste (que some ao fim), e sim uma pasta própria, apagada no `finally` abaixo.
    ctl = pathlib.Path(tempfile.mkdtemp(prefix="uxf-", dir="/tmp"))
    fake_backup = pathlib.Path(tmp) / "raiz-falsa"
    (fake_backup / "scripts").mkdir(parents=True)
    # O backup falso só registra que foi chamado: o teste para ali. O resto de cmd_aplicar_producao não roda.
    env_real = {**env, "PATH": f"{falso}:{os.environ['PATH']}", "LOCAWEB_SSH_HOST": "host-de-teste", "LOCAWEB_SSH_PORT": "22",
                "LOCAWEB_SSH_USER": "usuario", "LOCAWEB_SSH_PASSWORD_FILE": str(senha_h), "LOCAWEB_SSH_KNOWN_HOSTS_FILE": str(hosts_h),
                "UONIX_SSH_CONTROL_DIR": str(ctl), "UONIX_TRANSPORT_RETRY_DELAY": "0", "UONIX_PLUGINS_LIMITE_SONDA": "20"}
    backup_chamado = pathlib.Path(tmp) / "backup-chamado"

    def aplicar_real(lock_corpo: dict, resposta: str, modo: str = "ok"):
        for velho in falso.glob("conexao-*"):
            velho.unlink()
        backup_chamado.unlink(missing_ok=True)
        (falso / "resposta").write_text(resposta)
        arq.write_text(json.dumps(lock_corpo, ensure_ascii=False, indent=1))
        # `com_vigia` mata `ssh` por padrão de nome; o `cmd_aplicar_producao` real chama `backup-remote-database.sh`, que aqui é uma função
        # que registra e falha logo (a conferência já passou ou recusou antes dele: é o que o teste quer ver).
        roteiro = (f'UONIX_ATUALIZAR_BIBLIOTECA=1 source "{ATUALIZAR}"; '
                   f'com_vigia() {{ shift; "$@"; }}; '
                   f'bash() {{ if [ "$1" = "{RAIZ}/scripts/backup-remote-database.sh" ]; then touch "{backup_chamado}"; return 1; fi; command bash "$@"; }}; '
                   f'cmd_aplicar_producao --lock="{arq}" --confirmacao="ATUALIZAR PROD {lock_corpo["sha256"][:12]}"')
        r = subprocess.run(["bash", "-c", roteiro], capture_output=True, text=True, env={**env_real, "FALSO_MODO": modo}, timeout=120)
        todas = [c.read_bytes().split(b"\0")[:-1] for c in sorted(falso.glob("conexao-*"))]
        # `uonix_transport_close_master` roda `ssh -O exit`, que só fala com o socket LOCAL do master e não abre conexão no servidor: não é
        # uma conexão de dados. O que a Locaweb conta (e o que a afirmação limita a UMA) são as chamadas SEM `-O`.
        dados = [a for a in todas if b"-O" not in a]
        controle = [a for a in todas if b"-O" in a]
        checar(len(controle) <= 1 and all(b"exit" in a for a in controle), f"o único ssh de controle é o `-O exit` que fecha o master: {controle}")
        return r, dados

    try:
        r, conexoes = aplicar_real(lock_com(ok, gerado=agora), bruto_ssh := ssh_ok(bruto_igual))
        checar(len(conexoes) == 1, f"a sonda da janela e a leitura do código são UMA conexão (a Locaweb conta conexões): {len(conexoes)} chamadas de ssh")
        if conexoes:
            comando_enviado = conexoes[0][-1].decode(errors="replace")
            checar(comando_enviado.startswith("echo JANELA-ABERTA;") and "@@MANIFESTO" in comando_enviado and "find themes/kadence-child mu-plugins" in comando_enviado
                   and "sha256sum" in comando_enviado, f"a conexão leva a sonda E a leitura do manifesto no mesmo comando: {comando_enviado[:200]!r}")
            checar(any(a.endswith(b"@host-de-teste") for a in conexoes[0]) and b"usuario@host-de-teste" in conexoes[0],
                   f"a conexão é a de produção (usuário e host do ambiente): {[a[:40] for a in conexoes[0]]}")
        checar("janela aberta" in r.stdout and "igual ao do ensaio" in r.stdout and backup_chamado.exists(),
               f"a resposta da conexão chega à conferência e, passando, ao backup (rc={r.returncode}): {r.stdout[-300:]!r} {r.stderr[-200:]!r}")
        # a resposta que NÃO traz o manifesto (conexão que cortou) para na conferência, e o backup não é alcançado
        r, conexoes = aplicar_real(lock_com(ok, gerado=agora), f"JANELA-ABERTA\n@@MANIFESTO\n{bruto_igual}")
        checar(r.returncode == 30 and "manifesto" in r.stderr and not backup_chamado.exists() and len(conexoes) == 1,
               f"manifesto cortado: saída 30, sem backup, uma conexão só (rc={r.returncode}): {r.stderr[-200:]!r}")
        # produção que mudou: 30, com o motivo, sem backup
        r, conexoes = aplicar_real(lock_com(ok, gerado=agora), ssh_ok(mudou))
        checar(r.returncode == 30 and "mudou desde o ensaio" in r.stderr and not backup_chamado.exists(), f"produção mudou: 30, sem backup (rc={r.returncode}): {r.stderr[-200:]!r}")
        # janela fechada de verdade: o `ssh` sai com erro e não imprime nada. Não é "manifesto cortado": é a janela
        r, conexoes = aplicar_real(lock_com(ok, gerado=agora), "", modo="mudo")
        checar(r.returncode == 30 and "janela SSH" in r.stderr and not backup_chamado.exists() and len(conexoes) >= 1,
               f"janela fechada: 30 com a mensagem da janela, sem backup (rc={r.returncode}): {r.stderr[-200:]!r}")
    finally:
        shutil.rmtree(ctl, ignore_errors=True)

    # g) a sonda é UMA conexão: o aplicar não chama mais a sonda sozinha (sondar_janela) antes da leitura
    fonte = pathlib.Path(ATUALIZAR).read_text()
    corpo_aplicar = fonte[fonte.index("cmd_aplicar_producao() {"):fonte.index("registrar_aplicacao() {")] if "registrar_aplicacao() {" in fonte else ""
    checar("sondar_janela_e_ler_codigo" in corpo_aplicar and "sondar_janela || " not in corpo_aplicar,
           "cmd_aplicar_producao deveria usar a sonda com leitura (uma conexão), e não a sonda simples")

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: fidelidade entre o ensaio e produção")
