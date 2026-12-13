#!/usr/bin/env python3
"""Aplicação em produção (#393, entrega 3), lado do Mac: validação do lock,
smoke de produção com HTTP falso e guardas do `atualizar.sh aplicar-producao`
que precisam recusar sem abrir conexão. Sem rede e sem SSH."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import pathlib
import subprocess
import sys
import tempfile

RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "scripts" / "plugins"))
import lock as lockmod  # noqa: E402
import smoke_producao  # noqa: E402

AGORA = dt.datetime(2026, 10, 7, 22, 0, 0)
falhas: list[str] = []


def checar(cond: bool, msg: str) -> None:
    if not cond:
        falhas.append(msg)


def lock(itens=None, resultado="verde", gerado="2026-10-07T18:55:00", adulterar=False) -> dict:
    corpo = {"gerado_em": gerado, "php_local": "8.5.11", "resultado": resultado, "fora": [],
             "itens": itens if itens is not None else [
                 {"slug": "google-site-kit", "tipo": "plugin", "de": "1.188.0", "para": "1.189.0", "camada": "acoplada", "aplicacao": "lote"},
                 {"slug": "kadence-blocks", "tipo": "plugin", "de": "3.7.12", "para": "3.7.12.1", "camada": "critica", "aplicacao": "um_por_vez"}]}
    corpo["sha256"] = hashlib.sha256(json.dumps(corpo, ensure_ascii=False, indent=1).encode()).hexdigest()
    if adulterar:
        corpo["itens"][0]["para"] = "9.9.9"
    return corpo


def invalido(l: dict, trecho: str, horas: float = 72) -> None:
    try:
        lockmod.validar(l, AGORA, horas)
    except lockmod.LockInvalido as e:
        checar(trecho in str(e), f"lock recusado pelo motivo errado: {e} (esperado: {trecho})")
        return
    falhas.append(f"lock deveria ser recusado ({trecho})")


# 1. lock.py
sha, linhas = lockmod.validar(lock(), AGORA, 72)
checar(len(sha) == 12, "sha curto deveria ter 12 caracteres")
checar(linhas == ["google-site-kit 1.188.0 1.189.0 acoplada plugin", "kadence-blocks 3.7.12 3.7.12.1 critica plugin"], f"linhas erradas: {linhas}")
invalido(lock(adulterar=True), "sha256 não confere")
invalido(lock(resultado="regressao"), "não 'verde'")
invalido(lock(gerado="2026-10-03T10:00:00"), "refaça o ensaio")
invalido(lock(itens=[]), "sem itens")
invalido(lock(itens=[{"slug": "fluent-smtp", "tipo": "plugin", "de": "2.4.1", "para": "2.4.2", "camada": "critica", "aplicacao": "um_por_vez"}]), "não carrega")
invalido(lock(itens=[{"slug": "../wp-content", "tipo": "plugin", "de": "1", "para": "2", "camada": "comum", "aplicacao": "lote"}]), "slug inválido")
invalido(lock(itens=[{"slug": "", "tipo": "plugin", "de": "1", "para": "2", "camada": "comum", "aplicacao": "lote"}]), "slug inválido")
# `$` casa antes de um \n no fim: um slug ou uma versão com quebra de linha viraria duas linhas na LISTA do job remoto
# ("slug de para camada tipo", uma por linha), e a segunda linha seria lida como outro item.
for slug_ruim in ("kadence-blocks\n", "x\nfalso 1 2 critica plugin"):
    invalido(lock(itens=[{"slug": slug_ruim, "tipo": "plugin", "de": "1", "para": "2", "camada": "comum", "aplicacao": "lote"}]), "slug inválido")
for de, para in (("1.0\n", "2.0"), ("1.0", "2.0\n"), ("1.0", "2.0\nfalso 1 2 critica plugin")):
    invalido(lock(itens=[{"slug": "pods", "tipo": "plugin", "de": de, "para": para, "camada": "comum", "aplicacao": "lote"}]), "versão de origem ou destino")
_, linhas_tema = lockmod.validar(lock(itens=[{"slug": "kadence", "tipo": "tema", "de": "1.5.2", "para": "1.5.3", "camada": "critica", "aplicacao": "um_por_vez"}]), AGORA, 72)
checar(linhas_tema == ["kadence 1.5.2 1.5.3 critica tema"], f"linha de tema errada: {linhas_tema}")
invalido(lock(itens=[{"slug": "kadence", "tipo": "pacote", "de": "1", "para": "2", "camada": "critica", "aplicacao": "um_por_vez"}]), "só plugins e temas")
invalido(lock(itens=[{"slug": "../themes", "tipo": "tema", "de": "1", "para": "2", "camada": "critica", "aplicacao": "um_por_vez"}]), "slug inválido")
# Núcleo (#448): tipo "nucleo" só com o slug "wordpress"
_, linhas_n = lockmod.validar(lock(itens=[{"slug": "wordpress", "tipo": "nucleo", "de": "7.1.3", "para": "7.1.4", "camada": "nucleo", "aplicacao": "um_por_vez"}]), AGORA, 72)
checar(linhas_n == ["wordpress 7.1.3 7.1.4 critica nucleo"], f"linha do núcleo errada: {linhas_n}")
invalido(lock(itens=[{"slug": "outra-coisa", "tipo": "nucleo", "de": "7.1.3", "para": "7.1.4", "camada": "nucleo", "aplicacao": "um_por_vez"}]), "só pode ter o slug 'wordpress'")
# Slug repetido (plugin e tema homônimos) é recusado: o job remoto os confundiria.
invalido(lock(itens=[{"slug": "kadence", "tipo": "plugin", "de": "9.0", "para": "9.1", "camada": "comum", "aplicacao": "lote"},
                     {"slug": "kadence", "tipo": "tema", "de": "1.5.1", "para": "1.5.2", "camada": "critica", "aplicacao": "um_por_vez"}]), "slug repetido")
# O slug do tema não herda a exceção de ativação do plugin homônimo.
_, linhas_hom = lockmod.validar(lock(itens=[{"slug": "fluent-smtp", "tipo": "tema", "de": "1", "para": "2", "camada": "comum", "aplicacao": "lote"}]), AGORA, 72)
checar(linhas_hom == ["fluent-smtp 1 2 comum tema"], f"tema homônimo de exceção recusado: {linhas_hom}")
invalido(lock(itens=[{"slug": "x", "tipo": "plugin", "de": "", "para": "2", "camada": "comum", "aplicacao": "lote"}]), "ausente")
invalido(lock(itens=[{"slug": "x", "tipo": "plugin", "de": "1.0", "para": "2.0 critica", "camada": "comum", "aplicacao": "lote"}]), "inválida")
invalido(lock(itens=[{"slug": "x", "tipo": "plugin", "de": "1.0", "para": "2.0\nwoocommerce 1 2 comum", "camada": "comum", "aplicacao": "lote"}]), "inválida")
invalido(lock(itens=[{"slug": "x", "tipo": "plugin", "de": "1.0", "para": "2.0", "camada": "comum", "aplicacao": "tudo"}]), "desconhecida")
invalido(lock(gerado="2026-10-09T10:00:00"), "no futuro")
invalido(lock(gerado="2026-10-07T18:55:00+00:00"), "fuso")


# 2. smoke_producao.py com HTTP falso
HOME_OK = ('<meta name="description" content="x"><script type="application/ld+json">{}</script>'
           '<li class="mega-menu-item mega-menu-item-type-widget">a</li>'
           '<link rel="stylesheet" href="/wp-content/themes/kadence/assets/css/global.min.css?ver=1">'
           '<body class="wp-theme-kadence wp-child-theme-kadence-child">'
           '<footer id="colophon" class="site-footer" role="contentinfo"></footer>')


def fake(home=HOME_OK, status_pagina=200):
    def get(url):
        if "/wp-json/wc/store/v1/products" in url:
            return 200, '[{"id": 1}]'
        if "sitemap_index.xml" in url:
            return 200, "<sitemap></sitemap><sitemap></sitemap>"
        if url.split("?")[0].endswith(".br/"):
            return status_pagina, home
        return status_pagina, "<html>ok</html>"
    return get


r = smoke_producao.smoke("https://x.com.br", fake(), extras=("/servico/a/",))
checar(all(v["ok"] for v in r.values()), f"smoke verde com tudo certo: {[k for k, v in r.items() if not v['ok']]}")
checar("pagina /servico/a/" in r, "caminho extra não conferido")
r = smoke_producao.smoke("https://x.com.br", fake(home='<meta name="description"><style>.mega-menu-item{}</style>'))
checar(not r["home megamenu: itens"]["ok"], "megamenu só no CSS deveria ficar vermelho")
checar(not r["home ld+json"]["ok"], "ld+json ausente deveria ficar vermelho")
# Tema (#445): cada marcador, tirado sozinho da home, deixa o smoke vermelho; o CSS do
# pai só citado no texto (script inline, por exemplo) não conta como carregado.
for nome, trecho in (("tema: pai carregado", "themes/kadence/assets/css/global"),
                     ("tema: classe do pai no body", "wp-theme-kadence "),
                     ("tema: filho carregado", "wp-child-theme-kadence-child"),
                     ("tema: rodapé", 'id="colophon" class="site-footer"')):
    sem = HOME_OK.replace(trecho, "x")
    r = smoke_producao.smoke("https://x.com.br", fake(home=sem))
    checar(not r[f"home {nome}"]["ok"], f"sem {nome!r} o smoke deveria ficar vermelho")
r = smoke_producao.smoke("https://x.com.br", fake(home=HOME_OK.replace('<link rel="stylesheet" href="/wp-content/themes/kadence/assets/css/global.min.css?ver=1">', '<script>var u="themes/kadence/assets/css/global";</script>')))
checar(not r["home tema: pai carregado"]["ok"], "CSS do pai só citado em script não deveria contar")
r = smoke_producao.smoke("https://x.com.br", lambda url: (0, "connection refused"))
checar(not any(v["ok"] for v in r.values()), "site fora do ar deveria deixar todos vermelhos")


# 3. guardas do atualizar.sh: recusam sem abrir conexão (sem .env, sem SSH)
with tempfile.TemporaryDirectory() as tmp:
    arq = pathlib.Path(tmp) / "lock.json"
    l = lock(gerado=dt.datetime.now().isoformat(timespec="seconds"))
    arq.write_text(json.dumps(l, ensure_ascii=False, indent=1))
    env = {k: v for k, v in os.environ.items() if not k.startswith("LOCAWEB_")}
    env["UONIX_CHECKOUT_PRINCIPAL"] = tmp  # sem .env: qualquer tentativa de conexão falharia
    script = str(RAIZ / "scripts/plugins/atualizar.sh")
    r = subprocess.run(["bash", script, "aplicar-producao", f"--lock={arq}", "--confirmacao=ATUALIZAR PROD errado"],
                       capture_output=True, text=True, env=env)
    checar(r.returncode == 30 and f"ATUALIZAR PROD {l['sha256'][:12]}" in r.stderr,
           f"confirmação errada deveria sair 30 indicando a frase certa (rc={r.returncode}): {r.stderr}")
    checar("sonda" not in r.stdout, "confirmação errada não pode chegar à sonda SSH")
    r = subprocess.run(["bash", script, "aplicar-producao", f"--lock={tmp}/nao-existe.json"],
                       capture_output=True, text=True, env=env)
    checar(r.returncode == 30, f"lock ausente deveria sair 30 (rc={r.returncode})")
    arq.write_text(json.dumps(lock(adulterar=True), ensure_ascii=False, indent=1))
    r = subprocess.run(["bash", script, "aplicar-producao", f"--lock={arq}", "--confirmacao=x"],
                       capture_output=True, text=True, env=env)
    checar(r.returncode == 30 and "sha256 não confere" in r.stderr, f"lock adulterado deveria sair 30 (rc={r.returncode})")

# 4. saida_final(): o smoke do Mac é a segunda opinião
def saida_final(status, smoke):
    r = subprocess.run(["bash", "-c", f'UONIX_ATUALIZAR_BIBLIOTECA=1 source "$0"; saida_final {status} {smoke}',
                        str(RAIZ / "scripts/plugins/atualizar.sh")], capture_output=True, text=True)
    return r.stdout.strip()


for status, smoke, esperado in (("0", "0", "0"), ("0", "20", "50"), ("20", "0", "20"), ("20", "20", "50"),
                                ("50", "0", "50"), ("30", "", "30"), ("143", "", "40"), ("", "", "40"), ("ausente", "", "40")):
    obtido = saida_final(status or "''", smoke or "''")
    checar(obtido == esperado, f"saida_final({status!r}, {smoke!r}) = {obtido!r}, esperado {esperado!r}")

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: lock, smoke de produção e guardas do aplicar-producao")
