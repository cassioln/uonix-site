#!/usr/bin/env python3
"""Ensaio local de plugins (#393, entrega 2): plano, comparação de smoke e o
fluxo de executar() com um ambiente local falso. Sem rede e sem Podman."""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile

RAIZ = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(RAIZ / "scripts" / "plugins"))
import ensaio  # noqa: E402
import fidelidade  # noqa: E402
import lock as lockmod  # noqa: E402
import plano  # noqa: E402

POLITICA = json.loads((RAIZ / "ops/plugins/politica.json").read_text())
HOJE = dt.date(2026, 10, 7)
falhas: list[str] = []


def checar(cond: bool, msg: str) -> None:
    if not cond:
        falhas.append(msg)


def item(nome, de, para, status="active", update="available"):
    return {"name": nome, "status": status, "version": de, "update": update, "update_version": para, "auto_update": "off"}


def api(versao, lancado, changelog=""):
    return {"version": versao, "last_updated": f"{lancado} 2:40pm GMT", "sections": {"changelog": changelog}}


CL_SEG = "<h4>3.7.12.1</h4><ul><li>Security: Improved output escaping.</li></ul><h4>3.7.12</h4><ul><li>Fix: x</li></ul>"
CL_NORMAL = "<h4>11.2.0</h4><ul><li>Fix: carrinho</li></ul><h4>11.1.2</h4><ul><li>Fix: y</li></ul>"

# --------------------------------------------------------------------------- #
# 1. plano.py
# --------------------------------------------------------------------------- #
inv = {"plugins": [
    item("kadence-blocks", "3.7.12", "3.7.12.1"),        # crítica, lançada ontem, segurança -> entra
    item("woocommerce", "11.1.2", "11.2.0"),             # crítica, lançada hoje, sem segurança -> quarentena
    item("seo-by-rank-math", "1.0.279", "1.0.280"),      # crítica, sem API -> não verificável
    item("megamenu", "3.10.8", "4.0.0"),                 # crítica, major -> bloqueia
    item("fluentform", "6.2.15", "6.2.16"),              # crítica, lançada há 10 dias -> cumprida
    item("google-site-kit", "1.188.0", "1.189.0"),       # acoplada -> entra sem quarentena
    item("loco-translate", "2.8.9", "2.9.0"),            # comum -> entra
    item("seo-by-rank-math-pro", "3.0.99", "3.0.100"),   # decisao_pendente -> fora
    item("user-role-editor", "4.66.2", "4.67", update="unavailable"),  # requisito -> fora
    item("plugin-novo", "1.0", "1.1"),                   # sem classificação -> fora
    item("bnfw", "1.9.9.2", "", update="none"),          # sem pendência -> ignorado
], "temas": [item("kadence-child", "1.4", "1.5")]}       # propria -> fora
cache = {
    "kadence-blocks": api("3.7.12.1", "2026-10-06", CL_SEG),
    "woocommerce": api("11.2.0", "2026-10-07", CL_NORMAL),
    "seo-by-rank-math": None,
    "megamenu": api("4.0.0", "2026-09-01"),
    "fluentform": api("6.2.16", "2026-09-27"),
    "google-site-kit": api("1.189.0", "2026-10-07"),
    "loco-translate": api("2.9.0", "2026-10-07"),
}
pl = plano.planejar(inv, POLITICA, cache, HOJE, set(), set())
entram = [i["slug"] for i in pl["itens"]]
fora = {f["slug"]: f["motivo"] for f in pl["fora"]}
checar(entram == ["google-site-kit", "loco-translate", "fluentform", "kadence-blocks"],
       f"ordem/seleção do plano inesperada: {entram}")
checar("quarentena: lançada há 0 de 7" in fora.get("woocommerce", ""), f"woocommerce deveria cumprir quarentena: {fora.get('woocommerce')}")
checar("não verificável" in fora.get("seo-by-rank-math", ""), "sem API, a quarentena deveria ser não verificável")
checar("--aceitar-major=megamenu" in fora.get("megamenu", ""), "major na crítica deveria bloquear")
checar("não é atualizada" in fora.get("seo-by-rank-math-pro", ""), "decisao_pendente deveria ficar fora")
checar("não é atualizada" in fora.get("kadence-child", ""), "camada propria deveria ficar fora")
checar("exige PHP" in fora.get("user-role-editor", ""), "unavailable deveria ficar fora")
checar("sem classificação" in fora.get("plugin-novo", ""), "plugin sem classificação deveria ficar fora")
checar("bnfw" not in entram and "bnfw" not in fora, "plugin sem pendência não deveria aparecer")
kb = next(i for i in pl["itens"] if i["slug"] == "kadence-blocks")
checar(kb["seguranca"] is True and kb["quarentena"] == "dispensada (segurança)", f"segurança deveria dispensar a quarentena: {kb}")
ff = next(i for i in pl["itens"] if i["slug"] == "fluentform")
checar(ff["quarentena"] == "cumprida", "fluentform lançado há 10 dias deveria ter quarentena cumprida")

pl2 = plano.planejar(inv, POLITICA, cache, HOJE, {"megamenu"}, {"woocommerce", "seo-by-rank-math"})
entram2 = [i["slug"] for i in pl2["itens"]]
checar("megamenu" in entram2 and entram2[-1] == "woocommerce",
       f"--aceitar-major e --dispensar-quarentena deveriam liberar; woocommerce por último: {entram2}")

# Núcleo (#448): sem API, sem quarentena; entra no plano na frente de nada e por último; major bloqueia.
def plano_nucleo(de, para, extra=None, aceitar=frozenset()):
    inv_n = {"plugins": extra or [], "temas": [], "nucleo": [item("wordpress", de, para)]}
    return plano.planejar(inv_n, POLITICA, {}, HOJE, set(aceitar), set())


checar(plano._subiu_major("", "2.0", "plugin") and not plano._subiu_major("", "2.0", "nucleo"),
       "plugin com origem ilegível mantém o major (regra anterior); o núcleo não")
checar(plano._subiu_major("7.1.3", "7.2", "nucleo") and not plano._subiu_major("7.1.3", "7.1.9", "nucleo")
       and plano._subiu_major("1.9", "2.0", "plugin") and not plano._subiu_major("1.9", "1.10", "plugin"), "major por série x por número")
pn = plano_nucleo("7.1.3", "7.1.4", extra=[item("loco-translate", "2.8.9", "2.9.0")])
checar(pn["itens"][-1]["slug"] == "wordpress" and pn["itens"][-1]["tipo"] == "nucleo" and pn["itens"][-1]["camada"] == "nucleo",
       f"o núcleo deveria entrar por último: {pn['itens']}")
checar(pn["itens"][-1]["quarentena"] == "não se aplica" and pn["itens"][-1]["aplicacao"] == "um_por_vez", f"núcleo sem quarentena e um por vez: {pn['itens'][-1]}")
pn = plano_nucleo("7.1.3", "7.2")
checar(not pn["itens"] and "--aceitar-major=wordpress" in pn["fora"][0]["motivo"], f"major do núcleo deveria bloquear: {pn}")
pn = plano_nucleo("7.1.3", "7.2", aceitar={"wordpress"})
checar([i["slug"] for i in pn["itens"]] == ["wordpress"], f"--aceitar-major=wordpress deveria liberar: {pn}")
checar(plano.chave_api("nucleo", "wordpress") == "nucleo:wordpress" and plano.buscar_api("wordpress", "nucleo") is None,
       "o núcleo nunca consulta a API (o slug 'wordpress' dos plugins é outro projeto)")

# Tema (#445): a chave da API leva o prefixo "tema:", a data vem da API de temas e não há changelog.
def api_tema(versao, lancado):
    return {"version": versao, "last_updated": lancado, "sections": {"description": "Tema."}}


def plano_tema(de, para, cache_tema, extra_plugins=None, extra_cache=None):
    inv_t = {"plugins": extra_plugins or [], "temas": [item("kadence", de, para)]}
    return plano.planejar(inv_t, POLITICA, {**(extra_cache or {}), **cache_tema}, HOJE, set(), set())


pt = plano_tema("1.5.2", "1.5.3", {"tema:kadence": api_tema("1.5.3", "2026-09-27")})
checar([(i["slug"], i["tipo"], i["camada"], i["quarentena"]) for i in pt["itens"]] == [("kadence", "tema", "critica", "cumprida")],
       f"tema crítico lançado há mais de 7 dias deveria entrar: {pt}")
checar(pt["itens"][0]["novidades"] is None and pt["itens"][0]["changelog"] == "sem as versões do intervalo",
       f"tema não tem changelog na API: {pt['itens'][0]}")
pt = plano_tema("1.5.2", "1.5.3", {"tema:kadence": api_tema("1.5.3", "2026-10-07")})
checar(not pt["itens"] and "quarentena: lançada há 0 de 7" in pt["fora"][0]["motivo"], f"tema novo deveria cumprir quarentena: {pt}")
pt = plano_tema("1.5.2", "1.5.3", {})
checar(not pt["itens"] and "não verificável" in pt["fora"][0]["motivo"], f"tema sem API deveria ficar em quarentena não verificável: {pt}")
pt = plano_tema("1.5.2", "2.0.0", {"tema:kadence": api_tema("2.0.0", "2026-09-01")})
checar(not pt["itens"] and "--aceitar-major=kadence" in pt["fora"][0]["motivo"], f"major do tema deveria bloquear: {pt}")
# Plugin e tema de mesmo slug não trocam de resposta da API.
pt = plano_tema("1.5.2", "1.5.3", {"tema:kadence": api_tema("1.5.3", "2026-09-27")},
                extra_plugins=[item("kadence", "9.0", "9.1")], extra_cache={"kadence": api("9.1", "2026-10-07")})
checar(sorted((i["tipo"], i["quarentena"]) for i in pt["itens"]) == [("tema", "cumprida")]
       and any(f["tipo"] == "plugin" for f in pt["fora"]),
       f"plugin e tema homônimos não podem compartilhar a resposta da API: {pt}")
checar(plano.chave_api("tema", "kadence") == "tema:kadence" and plano.chave_api("plugin", "kadence") == "kadence",
       "chave_api errada")

checar(plano.trecho_changelog(api("2", "x", "<p>sem versões</p>"), "1", "2") is None,
       "changelog sem as versões do intervalo deveria dar None, não lista vazia")
checar(plano.data_lancamento(api("11.2.1", "2026-10-07"), "11.2.0") is None,
       "a data da API só vale quando a versão da API é a versão-alvo")

# --------------------------------------------------------------------------- #
# 2. comparar()
# --------------------------------------------------------------------------- #
base = {"a": {"ok": True, "detalhe": ""}, "b": {"ok": False, "detalhe": "já ruim"}}
reg, pre = ensaio.comparar(base, {"a": {"ok": False, "detalhe": "quebrou"}, "b": {"ok": False, "detalhe": "já ruim"},
                                  "c": {"ok": False, "detalhe": "novo"}})
checar(reg == ["a: quebrou", "c: novo"] and pre == ["b: já ruim"], f"comparar() errado: {reg} {pre}")
reg, _ = ensaio.comparar({"banco do WooCommerce migrado": {"ok": True, "detalhe": ""}}, {})
checar(reg == ["banco do WooCommerce migrado: check sumiu da execução atual"], f"check sumido não virou regressão: {reg}")

# M3: falsos positivos de segurança e cabeçalhos que não fecham a seção.
def cl(t):
    return {"version": "1.2.5", "last_updated": "2026-10-01", "sections": {"changelog": t}}
casos_cl = {
    "v.1.2.3 fecha a seção": ("<p>v.1.2.5</p><p>Fix a</p><p>v.1.2.3</p><p>CSRF old</p>", False),
    "Release fecha a seção": ("<p>Release 1.2.5</p><p>Fix a</p><p>Release 1.2.3</p><p>CSRF old</p>", False),
    "cabeçalho longo fecha": ("<h4>= 1.2.5 - 2026-10-01 - uma descrição bem longa do lançamento aqui =</h4><p>Fix</p>"
                              "<h4>= 1.2.3 - 2026-01-01 - outra descrição bem longa do lançamento aqui =</h4><p>xss old</p>", False),
    "Version: com dois-pontos": ("<p>Version: 1.2.5</p><p>Security: fix</p><p>Version: 1.2.3</p>", True),
    "data solta não fecha": ("<p>[1.2.5] 25.09.2026</p><p>25.09.2026</p><p>Security fix</p><p>[1.2.3]</p>", True),
    "palavras ambíguas": ("<p>= 1.2.5 =</p><p>Escape key closes modal</p><p>Secure cookie option added</p>"
                          "<p>Sanitize filename</p><p>= 1.2.3 =</p>", False),
}
for nome, (texto, esperado) in casos_cl.items():
    trecho = plano.trecho_changelog(cl(texto), "1.2.3", "1.2.5")
    seg = None if trecho is None else any(plano.SEGURANCA.search(l) for l in trecho)
    checar(seg == esperado, f"changelog [{nome}]: segurança={seg}, esperado {esperado} ({trecho})")
# Corte por item (relatório): tags de bloco separam itens; <code>, <a> e <strong> ficam dentro da
# frase. O corte por tag, usado na decisão de segurança, não muda.
html_gsk = ("<h4>= 1.190.0 =</h4><p><strong>Enhanced</strong></p><ul>"
            "<li>Add the <code>rrmSurveyCTA</code> feature flag. See <a href=\"https://x/1\">#13716</a>.</li>"
            "<li>Add a dashboard callout introducing the <em>Add features</em> button. See <a href=\"https://x/2\">#13360</a>.</li>"
            "<li>Fix cut-off axis labels. Props someone. See <a>#13218</a>, <a>#13219</a>.</li></ul>"
            "<p>See changelog for all versions.</p><h4>= 1.189.0 =</h4><ul><li>Velho</li></ul>")
info_gsk = {"version": "1.190.0", "last_updated": "2026-10-19", "sections": {"changelog": html_gsk}}
por_item = plano.trecho_changelog(info_gsk, "1.189.0", "1.190.0", so_para=True, por_item=True)
checar(por_item == ["Enhanced",
                    "Add the rrmSurveyCTA feature flag. See #13716.",
                    "Add a dashboard callout introducing the Add features button. See #13360.",
                    "Fix cut-off axis labels. Props someone. See #13218, #13219.",
                    "See changelog for all versions."], f"corte por item: {por_item}")
por_tag = plano.trecho_changelog(info_gsk, "1.189.0", "1.190.0", so_para=True)
checar("Add the" in por_tag and "rrmSurveyCTA" in por_tag, f"o corte por tag deveria continuar fragmentando: {por_tag}")
checar(plano.trecho_changelog(info_gsk, "1.189.0", "1.190.0") == plano.trecho_changelog(info_gsk, "1.189.0", "1.190.0", por_item=False),
       "o padrão (sem por_item) não pode mudar")
# O caminho padrão (decisão de segurança) não normaliza espaços: o corte por item é quem normaliza.
info_esp = {"version": "2", "last_updated": "2026-10-20", "sections": {"changelog":
            "<h4>= 2.0 =</h4><p>Cross  site scripting hole</p><p>SQL\xa0 injection</p><h4>= 1.9 =</h4>"}}
cru = plano.trecho_changelog(info_esp, "1.9", "2.0")
checar(cru == ["Cross  site scripting hole", "SQL\xa0 injection"], f"o padrão não pode normalizar espaços: {cru}")
checar(not any(plano.SEGURANCA.search(l) for l in cru), "a decisão de segurança não pode mudar com espaço duplo")
checar(plano.trecho_changelog(info_esp, "1.9", "2.0", por_item=True) == ["Cross site scripting hole", "SQL injection"],
       "o corte por item normaliza espaços")
# cabeçalho com tag inline e texto longo continua sendo cabeçalho no corte por item (revisão do #441)
cab_inline = {"version": "2", "last_updated": "2026-10-20", "sections": {"changelog":
              "<h4>= 2.0 =</h4><p>Item novo</p><h4>= 1.9 =</h4><p><strong>1.9</strong> <em>Released January 1st 2026 as a maintenance update for everyone</em></p><p>Item velho</p>"}}
checar(plano.trecho_changelog(cab_inline, "1.9", "2.0", so_para=True, por_item=True) == ["Item novo"],
       f"item velho não pode vazar nas novidades: {plano.trecho_changelog(cab_inline, '1.9', '2.0', so_para=True, por_item=True)}")
sec_a = {"version": "2", "last_updated": "2026-10-20", "sections": {"changelog": "<h4>= 2.0 =</h4><p>Security: Escape output.</p><p>New tab.</p><h4>= 1.9 =</h4>"}}
checar(any(plano.SEGURANCA.search(l) for l in plano.trecho_changelog(sec_a, "1.9", "2.0")), "a decisão de segurança segue com o corte por tag")

# regravar_novidades.py: refaz só o campo "novidades" de um plano antigo (rede simulada).
import io as _io, tempfile as _tf, urllib.request as _ur
sys.path.insert(0, str(pathlib.Path(plano.__file__).resolve().parent))
import regravar_novidades as _rg
_html = "<h4>= 2.0 =</h4><ul><li>Add the <code>x</code> flag. See <a>#1</a>.</li></ul><h4>= 1.9 =</h4><ul><li>Velho</li></ul>"
class _Resp(_io.BytesIO):
    def __enter__(self): return self
    def __exit__(self, *a): return False
_original = _ur.urlopen
_ur.urlopen = lambda url, timeout=0: _Resp(json.dumps({"version": "2.0", "last_updated": "2026-10-20", "sections": {"changelog": _html}}).encode())
with _tf.TemporaryDirectory() as _d:
    _pasta = pathlib.Path(_d)
    _antigo = {"gerado_em": "x", "itens": [{"slug": "p", "de": "1.9", "para": "2.0", "seguranca": True,
               "changelog": ["Security fix"], "novidades": ["Add the", "x", "flag. See", "#1", "."]}], "fora": []}
    (_pasta / "plano.json").write_text(json.dumps(_antigo))
    with contextlib.redirect_stdout(io.StringIO()):
        _rc = _rg.main([str(_pasta)])
    _novo = json.loads((_pasta / "plano.json").read_text())
    checar(_rc == 0 and _novo["itens"][0]["novidades"] == ["Add the x flag. See #1."], f"regravar: {_novo['itens'][0]['novidades']}")
    checar(_novo["itens"][0]["changelog"] == ["Security fix"] and _novo["itens"][0]["seguranca"] is True,
           "regravar não pode mexer na decisão de segurança")
    checar(json.loads((_pasta / "plano.antes-por-item.json").read_text())["itens"][0]["novidades"][0] == "Add the", "o original fica guardado")
_ur.urlopen = _original

# Novidades para o relatório do cliente: o trecho inteiro, só da versão nova.
texto = "<h4>= 1.2.5 =</h4><p>New: dark mode</p><p>Removed: old API</p><h4>= 1.2.4 =</h4><p>Fix b</p><h4>= 1.2.3 =</h4><p>Fix a</p>"
checar(plano.trecho_changelog(cl(texto), "1.2.3", "1.2.5", so_para=True) == ["New: dark mode", "Removed: old API"],
       f"novidades deveriam ser só da 1.2.5: {plano.trecho_changelog(cl(texto), '1.2.3', '1.2.5', so_para=True)}")
checar(plano.trecho_changelog(cl(texto), "1.2.3", "1.2.5") == ["New: dark mode", "Removed: old API", "Fix b"],
       "o intervalo continua com as duas versões")
checar(plano.trecho_changelog(cl("<h4>= 1.2.4 =</h4><p>Fix b</p>"), "1.2.3", "1.2.5", so_para=True) is None,
       "sem a seção da versão nova, as novidades ficam indisponíveis")
for real in ("* Security: Improved output escaping for block attributes.",
             "Improved plugin security with additional input validation and output escaping hardening.",
             "Hardens input sanitization and permission checks across field settings, blocks, and entries",
             "Fixed unescaped HTML loophole in the file path placeholder UI", "Security fix: Thanks to crow and Wordfence."):
    checar(bool(plano.SEGURANCA.search(real)), f"correção de segurança real não reconhecida: {real}")

# #418: a palavra solta não basta; exige contexto de correção.
for falso in ("Compatibility with Wordfence Security 8.0", "Compatibility with Solid Security and All In One WP Security",
              "Added Security headers settings page", "Fixed unauthorized error message text",
              "New permission checks screen", "Escape key closes the modal", "Secure cookie option added",
              "Hardened Mode toggle added", "Tweak - Hardening guide link", "Added hardening options page",
              "Added unauthenticated access option for public forms", "New: unauthenticated form view setting"):
    checar(not plano.SEGURANCA.search(falso), f"falso positivo de segurança (dispensaria a quarentena): {falso}")
for verdadeiro in ("Security Fix: administrator-role protection only excluded the administrator role",
                   "Fixed a Broken Access Control vulnerability in the REST endpoint",
                   "Added missing authorization check on the export action", "Fixed missing capability check",
                   "Fixed a Cross-Site Scripting issue in the widget", "Patched CVE-2026-12345",
                   "Fixed PHP Object Injection in the importer", "Fixed arbitrary file upload in the form",
                   "Fixed an SSRF in the URL preview", "Fixed an issue that allowed unauthenticated users to read entries",
                   "Hardened nonce verification", "Security update for the shortcode handler",
                   "Hardens input sanitization and permission checks across field settings",
                   "Fixed an issue that allowed unauthenticated REST requests to export entries",
                   "Unauthenticated attackers could read private posts"):
    checar(bool(plano.SEGURANCA.search(verdadeiro)), f"correção de segurança não reconhecida: {verdadeiro}")

# #425: "security" diante de recurso e classe de vulnerabilidade como nome de recurso.
for falso in ("Security: new settings tab", "Security Headers: new page", "Security Hardening: new checklist UI",
              "Improved security settings page layout", "Enhanced security dashboard widget",
              "Improved security scan performance", "Security update notifications in dashboard",
              "Added Security Release notices", "Tweak: Security update checker UI",
              "Added XSS filter toggle", "New CSRF token settings", "SSRF protection setting",
              "New: open redirect setting", "Vulnerability scanner integration added",
              "Added XSS protection for the IP address field", "New IP address field for the open redirect allowlist"):
    checar(not plano.SEGURANCA.search(falso), f"falso positivo de segurança (#425): {falso}")
# As linhas reais de 2026-10 (HUSKY 1.4.6, BNFW 1.10, WP Crontrol 1.22.0, Kadence 3.8.0) seguem reconhecidas,
# e também classe com verbo de correção, mesmo que a linha cite um recurso.
for verdadeiro in ("Security fix. Thanks to Sawyer for the responsible disclosure and to Wordfence for coordinating it",
                   "Fixed: Various security issues to better harden the plugin.",
                   "Security: Hardens several permission and integrity checks for cron events.",
                   "* Security: Improved SVG sanitization and reject vector imports that can’t be safely cleaned.",
                   "Prevented XSS in the shortcode output", "XSS vulnerability in the widget title",
                   "Fixed XSS in the security settings page", "Resolved a CSRF issue on the export action",
                   "Addressed an open redirect in the login form", "Security: Added nonce verification to the AJAX handler",
                   "Added missing capability check to the security settings page"):
    checar(bool(plano.SEGURANCA.search(verdadeiro)), f"correção de segurança não reconhecida (#425): {verdadeiro}")
# Revisão do #436: a primeira versão do #425 perdia avisos reais (formato Wordfence/Patchstack,
# classe forte sem verbo, recurso suprimindo a linha inteira, "Security: new <correção>").
for verdadeiro in ("Authenticated (Contributor+) Stored Cross-Site Scripting",
                   "Stored XSS in the admin area (reported by Wordfence)", "SQL injection in REST endpoint",
                   "Potential XSS", "Sanitize input to avoid XSS", "Escape output to protect against CSRF",
                   "Block SQL injection in search", "Hardened security settings page against CSRF",
                   "Fixed security issue in the security settings page",
                   "Security fix: security log readable by subscribers",
                   "Security update: patched the security headers module",
                   "Security: Escape output on the security settings page",
                   "Security: new nonce check on import", "Security: New sanitization for user input",
                   "Fixed CSRF token validation bypass", "Reflected XSS reported by Patchstack"):
    checar(bool(plano.SEGURANCA.search(verdadeiro)), f"aviso de segurança real não reconhecido (revisão #436): {verdadeiro}")
# ... e os falsos positivos que já existiam antes do #425: classe fraca diante de nome de recurso.
for falso in ("Fixed layout of the XSS filter toggle", "Fix: typo in CSRF protection setting label",
              "Fixed SSRF protection setting not saving", "Fixed vulnerability scanner integration",
              "Fixed issue with vulnerability report export", "Fixed a crash in the CSRF token refresh",
              "Prevent duplicate XSS filter rules", "Integrated with Patchstack for vulnerability data"):
    checar(not plano.SEGURANCA.search(falso), f"falso positivo de segurança (revisão #436): {falso}")

# #437: residuais da v2. O erro caro é o falso POSITIVO (dispensa a quarentena de um crítico); o falso negativo só a
# mantém. Por isso esta rodada corrige os falsos positivos e a classe fora do nome do recurso, e NÃO libera "Fixed
# CSRF token validation" e afins: a falha do token e o conserto de interface se escrevem igual ("Fixed missing CSRF
# token field"), e distingui-los por palavra-chave abriria mais falsos positivos que a issue fecha (revisão do #453).
for falso in ("SQL injection protection setting", "Added SQL injection firewall rules", "Cross-site scripting filter toggle",
              "New privilege escalation detection module", "Arbitrary file upload extension list setting",
              "Unauthenticated visitors now see the vulnerability notice", "Avoid duplicate CSRF notices",
              "Added escaping toggle for XSS", "Blocked IPs list now shows XSS attempts",
              # vizinhos que a regra nova não pode liberar
              "Added object injection scanner", "New SQL injection detection rules screen", "Setting for CSRF",
              "Added a toggle for the XSS filter", "Option to enable the privilege escalation module",
              # revisão do #453: lista de classes e "vulnerability" dentro do nome do recurso
              "Fixed layout of the XSS and CSRF filter settings", "Fixed XSS and CSRF filter settings page",
              "Fixed the XSS or CSRF token field", "Fixed XSS, CSRF and SSRF protection setting",
              "Fixed typo in XSS CSRF token label", "Fixed CSRF and XSS protection toggles",
              "Fixed XSS vulnerability scanner icon", "Fixed XSS vulnerability report layout",
              # revisão do #453: conserto de interface com "missing", "check" e "validation" não é correção de segurança
              "Fixed missing CSRF token field in the template", "Fixed missing CSRF token field in settings page",
              "Fixed CSRF token validation error message typo", "Fixed missing CSRF token validation message translation",
              "Fixed the CSRF token check notice showing twice", "Fixed bug where CSRF token validation is missing a label",
              "Fixed XSS protection toggle missing in the admin bar", "Fixed missing XSS protection setting label",
              "Fixed the CSRF protection option not being checked by default",
              "Fixed XSS protection not being verified in the health check", "Fixed the CSRF protection check in the setup wizard",
              "Fix: Added CSRF protection check in the setup wizard", "Fix: SSRF protection check missing from system status",
              "Fixed open redirect protection check", "Fixed open redirect protection missing in the settings page",
              "Fixed missing XSS and CSRF token validation notice", "Fixed XSS filter and CSRF token missing from the report",
              "Fixed the CSRF token not being verified in the debug log", "Fixed missing CSRF token in the AJAX request (compat)",
              "Fixed the CSRF token field being missing in the checkout form",
              # a classe forte só dentro do nome do recurso, com "Fixed": conserto do recurso, não da falha
              "Fixed SQL injection protection module not loading", "Fixed crash in the privilege escalation detection screen",
              "Fixed layout of the SQL injection firewall rules table", "Fixed object injection scanner missing from the scan list",
              "Fixed the arbitrary file upload filter settings page layout"):
    checar(not plano.SEGURANCA.search(falso), f"falso positivo de segurança (#437): {falso}")
for verdadeiro in (# a classe aparece FORA do nome do recurso: a falha corrigida
                   "Fixed XSS in the XSS filter settings", "Fixed vulnerability report: XSS in widget",
                   "Fixed SQL injection in the firewall rules importer", "Patched privilege escalation in the settings page",
                   "Fixed arbitrary file upload via the extension list", "Fixed XSS in the widget title and in the XSS filter settings",
                   # bypass, exploit ou attack: a falha é do próprio recurso
                   "Fixed CSRF token validation bypass", "Fixed an XSS filter bypass", "Fixed CSRF protection bypass on settings save",
                   "Fixed SQL injection firewall rules bypass", "Fixed an exploit in the privilege escalation detection module",
                   # a classe fraca, sem recurso nenhum
                   "Fixed open redirect in the login form"):
    checar(bool(plano.SEGURANCA.search(verdadeiro)), f"aviso de segurança real não reconhecido (#437): {verdadeiro}")
# Segunda revisão do #453: a palavra genérica "vulnerable" e a linha que anuncia um recurso novo não provam uma falha.
for falso in ("Added XSS filter; fixed vulnerable plugin list", "Added XSS filter and fixed vulnerable code",
              "Added vulnerability scanner and fixed vulnerable plugin list", "Vulnerability scanner: fixed vulnerable list",
              "Added CSRF token option; fixed vulnerable plugins notice", "New XSS filter; Fixed vulnerabilities page",
              "Added CSRF token to prevent CSRF", "Added XSS filter to avoid vulnerabilities",
              "Added XSS protection setting to prevent vulnerabilities", "Added CSRF token field to mitigate vulnerabilities",
              "Added XSS filter module to protect against vulnerabilities", "Added CSRF protection to prevent vulnerabilities",
              "Added XSS filter setting to prevent vulnerability", "Prevent XSS filter vulnerability",
              "Introduced XSS protection to prevent vulnerabilities"):
    checar(not plano.SEGURANCA.search(falso), f"falso positivo composto (#453): {falso}")
# ... e a preposição separa a falha do recurso: "XSS vulnerability IN token handling" é a falha, não o recurso.
for verdadeiro in ("Fixed XSS vulnerability in token handling", "Fixed SQL injection vulnerability in options",
                   "Fixed XSS vulnerability in the settings page", "XSS vulnerability in the plugin title",
                   "Fixed XSS affecting settings pages", "Fixed XSS affecting list tables",
                   "Fixed SQL injection affecting report queries", "Fixed CSRF affecting settings save",
                   "Fixed XSS in the widget", "Fixed Cross-Site Scripting in the form", "Reflected XSS in the search box",
                   "Authenticated Stored XSS via shortcode"):
    checar(bool(plano.SEGURANCA.search(verdadeiro)), f"aviso de segurança real não reconhecido (#453): {verdadeiro}")
# Linha enorme: o custo não pode ser quadrático (era 0,5 s a 5 mil caracteres).
import time as _t
for gigante in ("Fixed " + "xss   " * 1000, "xss " * 1250 + "settingx"):
    _ini = _t.monotonic(); plano.SEGURANCA.search(gigante); _gasto = _t.monotonic() - _ini
    checar(_gasto < 0.2, f"linha de {len(gigante)} caracteres levou {_gasto:.2f}s (ReDoS)")
# Falsos negativos conhecidos e ACEITOS (mantêm a quarentena; ficam no changelog técnico): a falha é do próprio token ou
# da proteção, sem "bypass". Se um dia a detecção distinguir isso de conserto de interface, mova para a lista acima.
for aceito in ("Fixed CSRF token validation", "Fixed missing CSRF token check", "Fixed CSRF token not being verified",
               "Fixed CSRF protection missing on settings save", "Fixed open redirect protection"):
    checar(not plano.SEGURANCA.search(aceito), f"falso negativo aceito (#437) passou a casar; confira se não abriu falsos positivos: {aceito}")

# #425: pré-release colado abre seção e conta como a versão numérica; 1.2.1000 é versão, não data.
for nome, texto, para, esperado in (
    ("pré-release colado", "<p>= 1.2.5a =</p><p>Security: fix</p><p>= 1.2.3 =</p><p>old</p>", "1.2.5", ["Security: fix"]),
    ("beta colado", "<p>= 2.0.0beta =</p><p>New UI</p><p>= 1.9.0 =</p><p>old</p>", "2.0.0", ["New UI"]),
    ("versão 1.2.1000", "<p>= 1.2.1000 =</p><p>Fix</p><p>= 1.2.999 =</p><p>old</p>", "1.2.1000", ["Fix"]),
):
    obtido = plano.trecho_changelog(cl(texto), "1.0", para, so_para=True)
    checar(obtido == esperado, f"cabeçalho [{nome}]: {obtido}, esperado {esperado}")
checar(plano.DATA_COMO_VERSAO.match("25.09.2026") and not plano.DATA_COMO_VERSAO.match("1.2.1000"),
       "dd.mm.aaaa é data; 1.2.1000 é versão")
# o sufixo só vale em cabeçalho marcado: "* 2.0b improvements" não é versão (revisão do #436)
for linha in ("* 2.0b improvements", "* 1.2a tweaks", "* 3.0rc ready", "* 2.0beta testers welcome", "2.0b improvements"):
    checar(plano.trecho_changelog(cl(f"<p>= 1.2.5 =</p><p>{linha}</p><p>Security: fix</p><p>= 1.2.3 =</p>"),
                                  "1.2.3", "1.2.5") == [linha, "Security: fix"], f"linha comum virou cabeçalho: {linha}")
checar(plano.trecho_changelog(cl("<h4>## 1.2.5-rc1</h4><p>Fix</p><h4>## 1.2.3</h4><p>old</p>"), "1.2.3", "1.2.5",
                              so_para=True) == ["Fix"], "## 1.2.5-rc1 deveria abrir a seção")

# #418: cabeçalhos falsos não abrem nem fecham seção.
for nome, texto, esperado in (
    ("1.5x não é versão", "<p>= 1.2.5 =</p><p>* 1.5x faster loading</p><p>Security: fix</p><p>= 1.2.3 =</p>", True),
    ("data dd.mm.aaaa não é versão", "<p>= 1.2.5 =</p><p>25.09.2026 - Fixed XSS in widget</p><p>= 1.2.3 =</p>", True),
):
    trecho = plano.trecho_changelog(cl(texto), "1.2.3", "1.2.5")
    seg = None if trecho is None else any(plano.SEGURANCA.search(l) for l in trecho)
    checar(seg == esperado, f"changelog [{nome}]: segurança={seg}, esperado {esperado} ({trecho})")

# #506: um título de versão sozinho na linha ("3.10.11", "2.8.12") tem o formato de uma data solta ("25.09.26") e o DATA_SOLTA o descartava.
# A seção da versão anterior seguia aberta e engolia a seguinte: a linha de segurança de uma versão que o site já roda virava segurança da
# versão nova (e dispensava a quarentena), ou o título da versão nova sumia e o trecho dava None. Quem decide é a versão alvo: a linha é título
# quando a tupla dela não passa de `para`, e data quando passa. É uma heurística, e os quatro limites dela estão fixados mais abaixo (#531).
# Os dois recortes são o changelog público de 2026-12-31, sem edição.
FIXTURES_CL = RAIZ / "scripts" / "tests" / "fixtures" / "changelog-publico"
texto_mm = (FIXTURES_CL / "megamenu-3.11.html").read_text(encoding="utf-8")
texto_lc = (FIXTURES_CL / "loco-translate-2.8.12.html").read_text(encoding="utf-8")


def tem_seg(trecho):
    return None if trecho is None else any(plano.SEGURANCA.search(l) for l in trecho)


info_mm = api("3.11", "2026-10-06", texto_mm)
trecho_506 = plano.trecho_changelog(info_mm, "3.10.11", "3.11")
checar(trecho_506 is not None and len(trecho_506) == 9 and tem_seg(trecho_506) is False and "3.10.11" not in trecho_506,
       f"megamenu 3.10.11 -> 3.11: 9 linhas, todas da 3.11, sem o XSS da 3.10.11 (a que o site já roda): {trecho_506 and len(trecho_506)} linhas, segurança={tem_seg(trecho_506)}")
nov_506 = plano.trecho_changelog(info_mm, "3.10.11", "3.11", so_para=True, por_item=True)
checar(nov_506 is not None and len(nov_506) == 7 and nov_506[0].startswith("New: megamenu_enqueue_dashicons") and tem_seg(nov_506) is False,
       f"megamenu: as 7 novidades da 3.11, nenhuma da 3.10.11: {nov_506 and len(nov_506)} itens")
# o par oposto, no mesmo changelog: com a 3.10.10 em produção a 3.10.11 ENTRA no intervalo, e o XSS dela é segurança desta atualização
checar(tem_seg(plano.trecho_changelog(info_mm, "3.10.10", "3.11")) is True, "megamenu 3.10.10 -> 3.11: o XSS da 3.10.11 entra no intervalo")
trecho_506 = plano.trecho_changelog(info_mm, "3.10.8", "3.10.11")
checar(trecho_506 is not None and len(trecho_506) == 18 and tem_seg(trecho_506) is True and "3.10.10" not in trecho_506,
       f"megamenu 3.10.8 -> 3.10.11 (ciclo de 30/11): as 3 versões do intervalo, com o XSS: {trecho_506 and len(trecho_506)} linhas, segurança={tem_seg(trecho_506)}")
info_lc = api("2.8.12", "2026-10-06", texto_lc)
trecho_506 = plano.trecho_changelog(info_lc, "2.8.11", "2.8.12")
checar(trecho_506 is not None and len(trecho_506) == 5 and "2.8.12" not in trecho_506 and "2.8.11" not in trecho_506,
       f"loco-translate 2.8.11 -> 2.8.12: com os dois títulos soltos o trecho dava None: {trecho_506}")
nov_506 = plano.trecho_changelog(info_lc, "2.8.11", "2.8.12", so_para=True, por_item=True)
checar(nov_506 is not None and len(nov_506) == 3 and nov_506[0].startswith("Nonce refresh"), f"loco-translate: as 3 novidades da 2.8.12: {nov_506}")
trecho_506 = plano.trecho_changelog(info_lc, "2.8.10", "2.8.12")
checar(trecho_506 is not None and len(trecho_506) == 8, f"loco-translate 2.8.10 -> 2.8.12: as duas versões: {trecho_506 and len(trecho_506)} linhas")

for nome, texto, de, para, por_tag, so_nova in (
    ("título intermediário solto não vira texto",
     "<h4>= 1.2.15 =</h4><p>Security: fix</p><h4>1.2.14</h4><p>Fix a</p><h4>= 1.2.12 =</h4><p>old</p>", "1.2.12", "1.2.15",
     ["Security: fix", "Fix a"], ["Security: fix"]),
    ("a segurança da versão que o site já roda não é da nova",
     "<h4>= 1.2.15 =</h4><p>Fix a</p><h4>1.2.14</h4><p>Security: Fix XSS</p><h4>= 1.2.12 =</h4><p>old</p>", "1.2.14", "1.2.15",
     ["Fix a"], ["Fix a"]),
    ("`de` ausente do changelog: o título abaixo dele fecha a seção",
     "<h4>= 1.2.15 =</h4><p>Fix a</p><h4>1.2.14</h4><p>Fix b</p><h4>1.2.12</h4><p>old</p>", "1.2.13", "1.2.15",
     ["Fix a", "Fix b"], ["Fix a"]),
    ("data solta com ano de 2 dígitos continua data",
     "<h4>= 1.2.5 =</h4><p>25.09.26</p><p>Security: fix</p><h4>= 1.2.3 =</h4><p>old</p>", "1.2.3", "1.2.5",
     ["25.09.26", "Security: fix"], ["25.09.26", "Security: fix"]),
    # a comparação é por tupla de números, não por texto: "3.9.10" > "3.10.2" como texto, e 3.9.10 < 3.10.2 como versão
    ("a comparação é por tupla, não por texto: 3.9.10 vem antes de 3.10.2",
     "<h4>3.10.2</h4><p>Fix a</p><h4>3.9.10</h4><p>Security: fix XSS</p><h4>3.9.9</h4><p>old</p>", "3.9.10", "3.10.2",
     ["Fix a"], ["Fix a"]),
    # só o último componente passa de `para`: a linha é data (comparar só o 1º, ou só os 2 primeiros, a leria como título e fecharia a seção)
    ("data solta com o mesmo major de `para`: 1.2.26 acima de 1.2.5",
     "<h4>= 1.2.5 =</h4><p>1.2.26</p><p>Security: fix</p><h4>= 1.2.3 =</h4><p>old</p>", "1.2.3", "1.2.5",
     ["1.2.26", "Security: fix"], ["1.2.26", "Security: fix"]),
    # o título marcado não é "data solta", mesmo com a tupla acima de `para`: ele fecha a seção do alvo
    ("título marcado acima de `para` depois da seção do alvo fecha a seção",
     "<h4>= 1.2.5 =</h4><p>Fix a</p><h4>= 1.2.15 =</h4><p>Security: fix XSS</p>", "1.2.3", "1.2.5",
     ["Fix a"], ["Fix a"]),
):
    obtido = plano.trecho_changelog(cl(texto), de, para)
    checar(obtido == por_tag, f"#506 [{nome}]: pelo corte por tag deu {obtido}, esperado {por_tag}")
    for rotulo, kw in (("só a versão nova", dict(so_para=True)), ("por item", dict(so_para=True, por_item=True))):
        obtido = plano.trecho_changelog(cl(texto), de, para, **kw)
        checar(obtido == so_nova, f"#506 [{nome}]: {rotulo} deu {obtido}, esperado {so_nova}")

# Limites conhecidos da regra (#531). A heurística da tupla erra nestas quatro entradas sintéticas, que nenhum dos 29 changelogs reais tem
# (as 84 linhas só com D.D.DD deles são títulos). Este bloco fixa o que o código faz HOJE e a direção do erro, ao estilo do #437: se um caso
# mudar, a regra mudou, e quem a trocou confere os outros três. "correto" é o que um leitor humano concluiria.
for nome, texto, de, para, atual, correto, direcao in (
    ("data D.M.YY sob o título que o site já roda, com a tupla abaixo de `para`, abre uma seção falsa",
     "<h4>3.11</h4><p>Fix a</p><h4>3.10.8</h4><p>03.10.26</p><p>Security: Fix XSS</p><h4>3.10.7</h4><p>old</p>", "3.10.8", "3.11",
     ["Fix a", "Security: Fix XSS"], ["Fix a"], "falso positivo de segurança"),
    ("changelog em ordem crescente: o título solto acima de `para` depois da seção do alvo vira texto",
     "<h4>3.10.10</h4><p>Fix</p><h4>3.10.11</h4><p>Fix b</p><h4>3.10.12</h4><p>Security: XSS</p>", "3.10.10", "3.10.11",
     ["Fix b", "3.10.12", "Security: XSS"], ["Fix b"], "falso positivo de segurança"),
    ("data D.M.YY dentro da seção do alvo, com a tupla abaixo de `de`, fecha a seção",
     "<h4>= 1.2.5 =</h4><p>01.01.26</p><p>Security: fix</p><h4>= 1.2.3 =</h4><p>old</p>", "1.2.3", "1.2.5",
     [], ["01.01.26", "Security: fix"], "falso negativo, mantém a quarentena"),
    ("versão citada sozinha numa tag, dentro da seção do alvo, fecha a seção (só no corte por tag)",
     "<h4>3.11</h4><ul><li>Fix: regression introduced in <code>3.10.10</code> when saving</li><li>Security: Fix XSS</li></ul><h4>3.10.10</h4><p>old</p>",
     "3.10.10", "3.11", ["Fix: regression introduced in"], ["Fix: regression introduced in", "3.10.10", "when saving", "Security: Fix XSS"],
     "falso negativo, mantém a quarentena"),
):
    obtido = plano.trecho_changelog(cl(texto), de, para)
    checar(obtido == atual, f"limite conhecido (#531) [{nome}]: o corte por tag deu {obtido}, era {atual} ({direcao}; o correto seria {correto}). "
                            f"Se a regra mudou de propósito, atualize este caso e confira os outros três.")

# o efeito no plano: a 3.11 do megamenu (camada crítica, quarentena de 7 dias) não herda a segurança da 3.10.11; a 3.10.11, no ciclo em que
# o site estava na 3.10.8, traz o XSS e dispensa a quarentena (antes do conserto o falso rótulo ia para a 3.11, e a 3.10.11 ficava sem ele)
plano_mm = plano.planejar({"plugins": [item("megamenu", "3.10.11", "3.11")]}, POLITICA, {"megamenu": info_mm}, HOJE, set(), set())
checar(not plano_mm["itens"] and "quarentena: lançada há 1 de 7" in plano_mm["fora"][0]["motivo"],
       f"megamenu 3.11 não tem segurança própria e deveria cumprir a quarentena: {plano_mm}")
so_3_10_11 = "<h4>3.10.11</h4>" + texto_mm.split("<h4>3.10.11</h4>", 1)[1]
plano_mm = plano.planejar({"plugins": [item("megamenu", "3.10.8", "3.10.11")]}, POLITICA, {"megamenu": api("3.10.11", "2026-10-06", so_3_10_11)},
                      HOJE, set(), set())
checar([(i["slug"], i["seguranca"], i["quarentena"]) for i in plano_mm["itens"]] == [("megamenu", True, "dispensada (segurança)")],
       f"megamenu 3.10.8 -> 3.10.11 traz o XSS e deveria dispensar a quarentena: {plano_mm}")


# --------------------------------------------------------------------------- #
# 3. executar() com ambiente falso
# --------------------------------------------------------------------------- #
def _sha(texto: str) -> str:
    return hashlib.sha256(texto.encode()).hexdigest()


# O que o contêiner do ensaio serve (bind mount do checkout). Inclui o que o escopo gerenciado descarta:
# o módulo local e o lixo do macOS não podem entrar na fidelidade.
N34 = "mu-plugins/uonix-woocommerce/34-checkout-pais-oculto.php"
MODULE = "mu-plugins/uonix-woocommerce/module.php"
ARVORE_SERVIDA = {p: _sha(p) for p in (
    "themes/kadence-child/functions.php", "themes/kadence-child/snippets/01.php", "mu-plugins/uonix-core.php",
    MODULE, N34, "mu-plugins/uonix-local/mailpit.php", "themes/kadence-child/.DS_Store")}
GERENCIADO_SERVIDO = {p: s for p, s in ARVORE_SERVIDA.items() if fidelidade.gerenciado(p)}
AMBIENTE_LOCAL = {"php": "8.5.12", "wp_cli": "3.0.1", "db": "10.11.19-MariaDB-ubu2204"}


class FakeLocal:
    def __init__(self, quebra_em=None, falha_backup=False):
        self.servido = dict(ARVORE_SERVIDA)
        self.ambiente = dict(AMBIENTE_LOCAL)
        self.leituras_manifesto = 0
        self.muda_codigo_apos: int | None = None   # a partir da leitura N+1 o módulo muda (alguém editou o checkout)
        self.falha_manifesto: str | None = None    # "erro" (a leitura quebra), "erro_no_fim" (só a 2ª leitura) ou "vazio" (nada listado)
        self.falha_ambiente = False
        self.instalados = {"kadence-blocks": "3.7.12", "google-site-kit": "1.188.0", "fluent-smtp": "2.4.1"}
        self.ativos = {"kadence-blocks", "google-site-kit"}
        self.temas = {"kadence": "1.5.2", "kadence-child": "0.0-local"}
        self.tema_ativo = "kadence-child"
        self.chamadas: list[tuple] = []
        self.quebra_em, self.falha_backup = quebra_em, falha_backup
        self.nucleo, self.falha_update_db = "7.1.3", False
        self.falha_jornada: str | None = None
        self.mudar_notificacoes = False

    def locale(self):
        return "pt_BR"

    def preparar_wpcli(self):
        return "WP-CLI FAKE-WP-CLI-3.0.1"

    def manifesto_servido(self):
        self.leituras_manifesto += 1
        if self.falha_manifesto == "erro" or (self.falha_manifesto == "erro_no_fim" and self.leituras_manifesto > 1):
            raise RuntimeError("podman exec falhou ao listar o código servido")
        servido = {} if self.falha_manifesto == "vazio" else dict(self.servido)
        if self.muda_codigo_apos is not None and self.leituras_manifesto > self.muda_codigo_apos:
            servido[MODULE] = _sha("editado durante o ensaio")
        # O mesmo formato que o comando real imprime (fidelidade.COMANDO_SERVIDO): marcador, linhas e total no fim.
        return "@@MANIFESTO\n" + "".join(f"{s}  {p}\n" for p, s in servido.items()) + f"@@MANIFESTO_TOTAL\n{len(servido)}\n"

    def wp(self, *args, verificar=True, timeout=0):
        self.chamadas.append(args)
        if args[:2] == ("plugin", "list"):
            return json.dumps([{"name": n, "version": v, "status": "active" if n in self.ativos else "inactive"}
                               for n, v in self.instalados.items()])
        if args[:2] == ("theme", "list"):
            return json.dumps([{"name": n, "version": v, "status": "active" if n == self.tema_ativo else "inactive"}
                               for n, v in self.temas.items()])
        if args[0] == "core":
            if args[1] == "version":
                return self.nucleo + "\n"
            if args[1] in {"download", "update"}:
                self.nucleo = next(a.split("=", 1)[1] for a in args if a.startswith("--version="))
            elif args[1] == "update-db" and self.falha_update_db:
                raise RuntimeError("wp core update-db falhou (exit 1)")
            return ""
        if args[:2] == ("theme", "activate"):
            self.tema_ativo = args[2]
            return ""
        if args[1] in {"install", "update"}:
            versao = next(a.split("=", 1)[1] for a in args if a.startswith("--version="))
            (self.temas if args[0] == "theme" else self.instalados)[args[2]] = versao
        elif args[:2] == ("plugin", "activate"):
            self.ativos.add(args[2])
        elif args[:2] == ("plugin", "deactivate"):
            self.ativos.discard(args[2])
        elif args[0] == "eval":
            if "WP_CLI_VERSION" in args[1]:
                if self.falha_ambiente:
                    raise RuntimeError("wp eval falhou ao ler o ambiente")
                return json.dumps(self.ambiente)
            return "8.5.11"
        return ""

    def backup_banco(self, destino):
        if self.falha_backup:
            raise ensaio.Falha("backup inválido: 3 de 166 tabelas")
        destino.write_text("dump")
        return 166

    def eval_json(self, php):
        return {"paginas": [], "produto": None}


# #428: verificar_alinhamento com estado desalinhado (o FakeLocal sempre alinha).
class LocalFixo:
    """Só responde ao `list`, com o estado dado: a verificação nunca muda nada."""

    def __init__(self, plugins, temas):
        self.plugins, self.temas = plugins, temas

    def wp(self, *args, **kw):
        if args[:2] == ("plugin", "list"):
            return json.dumps(self.plugins)
        if args[:2] == ("theme", "list"):
            return json.dumps(self.temas)
        raise AssertionError(f"verificar_alinhamento não pode mutar o local: {args}")


inv_alinh = {"plugins": [{"name": "comum-a", "version": "2.0", "status": "active"},
                         {"name": "comum-b", "version": "1.0", "status": "inactive"},
                         {"name": "ignorado-velho", "version": "9.0", "status": "active"},
                         {"name": "ignorado-inativo", "version": "1.0", "status": "inactive"},
                         {"name": "fluent-smtp", "version": "2.4.1", "status": "active"},
                         {"name": "mu", "version": "1", "status": "must-use"}],
             "temas": [{"name": "pai", "version": "1.0", "status": "parent"},
                       {"name": "filho", "version": "1.4", "status": "active"}]}
ign_alinh = {"ignorado-velho", "ignorado-inativo", "filho"}
alinhado = LocalFixo([{"name": "comum-a", "version": "2.0", "status": "active"},
                      {"name": "comum-b", "version": "1.0", "status": "inactive"},
                      {"name": "ignorado-velho", "version": "1.0", "status": "active"},
                      {"name": "fluent-smtp", "version": "2.4.1", "status": "inactive"}],
                     [{"name": "pai", "version": "1.0", "status": "inactive"},
                      {"name": "filho", "version": "0.0-local", "status": "active"}])
checar(ensaio.verificar_alinhamento(alinhado, inv_alinh, ign_alinh) == [],
       f"alinhado (ignorado com outra versão, ignorado inativo ausente, fluent-smtp inativo por exceção, pai sem alvo) "
       f"deveria passar: {ensaio.verificar_alinhamento(alinhado, inv_alinh, ign_alinh)}")
desalinhado = LocalFixo([{"name": "comum-a", "version": "1.9", "status": "inactive"},
                         {"name": "ignorado-velho", "version": "1.0", "status": "inactive"},
                         {"name": "fluent-smtp", "version": "2.4.1", "status": "active"}],
                        [{"name": "pai", "version": "1.0", "status": "active"}])
div = ensaio.verificar_alinhamento(desalinhado, inv_alinh, ign_alinh)
for esperado in ("comum-a versão local 1.9 != produção 2.0", "comum-a status local inactive != esperado active",
                 "comum-b ausente no local", "ignorado-velho status local inactive != esperado active",
                 "fluent-smtp status local active != esperado inactive", "filho ativo em produção e ausente no local"):
    checar(esperado in div, f"verificar_alinhamento deveria apontar '{esperado}': {div}")
checar(not any("ignorado-inativo" in d or "ignorado-velho versão" in d or d.startswith("pai") or d.startswith("mu ")
               for d in div), f"ignorado não confere versão, ignorado inativo ausente e tema pai não divergem: {div}")

# #428: plugin ausente no local e ativo em produção: install cria e a ativação é alinhada.
inv_base = {"plugins": [{"name": "kadence-blocks", "version": "3.7.12", "status": "active"},
                        {"name": "google-site-kit", "version": "1.188.0", "status": "active"},
                        {"name": "fluent-smtp", "version": "2.4.1", "status": "active"}],
            "temas": [{"name": "kadence", "version": "1.5.2", "status": "parent"},
                      {"name": "kadence-child", "version": "1.4.3", "status": "active"}]}
fl = FakeLocal()
inv_ausente = {"plugins": inv_base["plugins"] + [{"name": "novo-ativo", "version": "3.0", "status": "active"}],
               "temas": inv_base["temas"]}
acoes = ensaio.alinhar(fl, inv_ausente, ignorar={"kadence-child"})
checar(fl.instalados.get("novo-ativo") == "3.0" and "novo-ativo" in fl.ativos,
       f"ausente no local deveria ser instalado e ativado: {fl.instalados} {fl.ativos}")
checar("plugin novo-ativo: ausente -> 3.0" in acoes and "plugin novo-ativo: ativado" in acoes, f"ações: {acoes}")
# ignorado inativo e ausente: sem aviso; ignorado ativo e ausente: aviso e reprovação
fl = FakeLocal()
inv_ign = {"plugins": inv_base["plugins"] + [{"name": "pago-inativo", "version": "1", "status": "inactive"}],
           "temas": inv_base["temas"]}
acoes = ensaio.alinhar(fl, inv_ign, ignorar={"kadence-child", "pago-inativo"})
checar(not any("pago-inativo" in a for a in acoes), f"ignorado inativo ausente não deveria gerar aviso: {acoes}")
fl = FakeLocal()
del fl.temas["kadence-child"]
fl.tema_ativo = "kadence"
try:
    ensaio.alinhar(fl, inv_base, ignorar={"kadence-child"})
    falhas.append("tema ativo em produção e ausente no local deveria reprovar o alinhamento")
except ensaio.Falha as erro:
    checar("kadence-child ativo em produção e ausente no local" in str(erro), f"motivo errado: {erro}")


def smoke_fake(local, alvo, contratos):
    local.smokes = getattr(local, "smokes", 0) + 1
    if getattr(local, "explode_no_smoke", None) == local.smokes:
        raise RuntimeError("wp eval falhou (exit 255): PHP Fatal")
    quebrado = local.quebra_em and local.instalados.get(local.quebra_em[0]) == local.quebra_em[1]
    return {"home megamenu": {"ok": not quebrado, "detalhe": "0" if quebrado else "66"},
            "pagina /x": {"ok": False, "detalhe": "http 404"}}  # pré-existente: não pode reprovar


def jornada_fake(local, alvo, saida, etapa):
    local.chamadas.append(("JORNADA", etapa))
    ok = getattr(local, "falha_jornada", None) != etapa
    resultado = {"versao": 1, "ok": ok, "checks": {"cotacao": ok, "lead": ok, "notificacoes": ok},
                 "limpeza": True, "run_id": "uonix-jornada-" + "a" * 32, "detalhe": "fixture da jornada"}
    resultado["notificacoes_habilitadas"] = (["new_rfq"] if local.mudar_notificacoes and etapa != "antes"
                                            else ["new_rfq", "customer_rfq"])
    (saida / f"jornada-{etapa}.json").write_text(json.dumps(resultado))
    return resultado


ensaio.smoke = smoke_fake
ensaio.jornada_cotacao = jornada_fake
_executar = ensaio.executar


def executar(*args, **kw):
    with contextlib.redirect_stdout(io.StringIO()):
        return _executar(*args, **kw)


ensaio.alvos = lambda local: {"paginas": [], "produto": None}
inv_prod = {"plugins": [{"name": "kadence-blocks", "version": "3.7.12", "status": "active"},
                        {"name": "google-site-kit", "version": "1.188.0", "status": "active"},
                        {"name": "fluent-smtp", "version": "2.4.1", "status": "active"}],
            "temas": [{"name": "kadence", "version": "1.5.2", "status": "parent"},
                      {"name": "kadence-child", "version": "1.4.3", "status": "active"}]}
plano_exec = {"itens": [
    {"slug": "google-site-kit", "tipo": "plugin", "de": "1.188.0", "para": "1.189.0", "camada": "acoplada", "aplicacao": "lote"},
    {"slug": "kadence-blocks", "tipo": "plugin", "de": "3.7.12", "para": "3.7.12.1", "camada": "critica", "aplicacao": "um_por_vez"},
], "fora": [{"slug": "woocommerce", "de": "11.1.2", "para": "11.2.0", "motivo": "quarentena"}]}
contratos_ok = lambda slugs: (True, "ok")  # noqa: E731

with tempfile.TemporaryDirectory() as tmp:
    saida = pathlib.Path(tmp)

    # 3a. verde: lock com as versões exatas; fluent-smtp segue inativo; tema próprio intocado;
    # o clone é invalidado antes da primeira atualização (A1).
    loc = FakeLocal()
    invalidar = lambda: loc.chamadas.append(("INVALIDAR-CLONE",))  # noqa: E731
    r = executar(loc, plano_exec, inv_prod, {"kadence-blocks": {}}, contratos_ok, saida, None, {"kadence-child"}, invalidar)
    pos_inv = loc.chamadas.index(("INVALIDAR-CLONE",)) if ("INVALIDAR-CLONE",) in loc.chamadas else 10**6
    pos_upd = next((n for n, c in enumerate(loc.chamadas) if len(c) > 1 and c[1] == "update"), -1)
    checar(0 <= pos_inv < pos_upd, f"clone deveria ser invalidado antes da 1ª atualização ({pos_inv} vs {pos_upd})")
    lock = json.loads((saida / "lock.json").read_text()) if (saida / "lock.json").exists() else {}
    checar(r == 0, f"caminho verde saiu {r}")
    checar([(i["slug"], i["para"]) for i in lock.get("itens", [])] == [("google-site-kit", "1.189.0"), ("kadence-blocks", "3.7.12.1")],
           f"lock sem as versões ensaiadas: {lock.get('itens')}")
    checar(lock.get("sha256") and len(lock["sha256"]) == 64, "lock sem sha256")
    checar("fluent-smtp" not in loc.ativos, "fluent-smtp não pode ser ativado no local (Mailpit)")
    checar(not any(c[:3] == ("theme", "install", "kadence-child") for c in loc.chamadas), "tema próprio não pode ser instalado do wordpress.org")
    checar(("plugin", "update", "kadence-blocks", "--version=3.7.12.1") in loc.chamadas, "update deveria usar --version exata")

    # 3a'. núcleo (#448): alinha o local à versão de produção (7.1.3 -> 7.1.4), atualiza para o lock
    # (7.1.5) por último, com --locale do site e update-db; o lock leva o núcleo na ordem do plano.
    inv_nuc = {**inv_prod, "nucleo": [{"name": "wordpress", "version": "7.1.4", "status": "active"}]}
    plano_nuc = {"itens": plano_exec["itens"] + [
        {"slug": "wordpress", "tipo": "nucleo", "de": "7.1.4", "para": "7.1.5", "camada": "nucleo", "aplicacao": "um_por_vez"}],
        "fora": []}
    (saida / "lock.json").unlink(missing_ok=True)
    loc = FakeLocal()
    r = executar(loc, plano_nuc, inv_nuc, {}, contratos_ok, saida, None, {"kadence-child"})
    lock = json.loads((saida / "lock.json").read_text()) if (saida / "lock.json").exists() else {}
    checar(r == 0 and loc.nucleo == "7.1.5", f"núcleo verde saiu {r}, núcleo={loc.nucleo}")
    checar(("core", "download", "--version=7.1.4", "--force", "--skip-content", "--locale=pt_BR") in loc.chamadas,
           f"alinhamento do núcleo sem --locale e --skip-content: {[c for c in loc.chamadas if c[0] == 'core']}")
    checar(("core", "update", "--version=7.1.5", "--locale=pt_BR", "--force") in loc.chamadas, "core update sem a versão exata do lock e o locale")
    chamadas_core = [c[1] for c in loc.chamadas if c[0] == "core"]
    checar(chamadas_core.index("update-db") > chamadas_core.index("update"), f"update-db deveria vir depois do core update: {chamadas_core}")
    checar([i["slug"] for i in lock.get("itens", [])][-1:] == ["wordpress"] and lock["itens"][-1]["tipo"] == "nucleo",
           f"o núcleo deveria ser o último item do lock: {[i['slug'] for i in lock.get('itens', [])]}")
    ordem = [c for c in loc.chamadas if len(c) > 1 and c[1] == "update"]
    checar(ordem[-1][0] == "core", f"o núcleo deveria ser a última atualização do ensaio: {ordem}")

    # 3a''. núcleo local já na versão de produção: nada a baixar. update-db que falha: saída 20, sem lock.
    loc = FakeLocal(); loc.nucleo = "7.1.4"
    executar(loc, plano_nuc, inv_nuc, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(not any(c[:2] == ("core", "download") for c in loc.chamadas), "núcleo já alinhado não deveria ser baixado de novo")
    (saida / "lock.json").unlink(missing_ok=True)
    loc = FakeLocal(); loc.falha_update_db = True
    r = executar(loc, plano_nuc, inv_nuc, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(r == 20 and not (saida / "lock.json").exists(), f"update-db que falha deveria sair 20 sem lock (saiu {r})")
    # sem o item "nucleo" no inventário (leitura antiga), o ensaio ignora o núcleo em vez de falhar
    loc = FakeLocal()
    checar(ensaio.alinhar_nucleo(loc, inv_prod) == [] and not any(c[0] == "core" for c in loc.chamadas), "sem núcleo no inventário, nada a alinhar")

    # 3b. regressão no crítico: para, saída 20, sem lock.
    (saida / "lock.json").unlink(missing_ok=True)
    loc = FakeLocal(quebra_em=("kadence-blocks", "3.7.12.1"))
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(r == 20 and not (saida / "lock.json").exists(), f"regressão deveria sair 20 sem lock (saiu {r})")
    checar("REGRESSÃO home megamenu" in (saida / "relatorio.md").read_text(), "relatório sem a regressão")

    # 3c. contrato quebrado: saída 20 antes do smoke.
    loc = FakeLocal()
    r = executar(loc, plano_exec, inv_prod, {"kadence-blocks": {}},
                        lambda s: (False, "FALHA kadence-blocks: marcadores ausentes"), saida, None, {"kadence-child"})
    checar(r == 20 and "contrato quebrado em kadence-blocks" in (saida / "relatorio.md").read_text(),
           f"contrato quebrado deveria sair 20 (saiu {r})")

    # 3d. backup inválido: saída 30, nada atualizado, clone segue reutilizável.
    loc = FakeLocal(falha_backup=True)
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"},
                 lambda: loc.chamadas.append(("INVALIDAR-CLONE",)))
    checar(("INVALIDAR-CLONE",) not in loc.chamadas, "falha de preparação não deveria invalidar o clone")
    checar(r == 30 and not any(c[1] == "update" for c in loc.chamadas if len(c) > 1),
           f"backup inválido deveria sair 30 sem atualizar nada (saiu {r})")

    # 3e. plano vazio: saída 0 sem tocar no local.
    loc = FakeLocal()
    r = executar(loc, {"itens": [], "fora": plano_exec["fora"]}, inv_prod, {}, contratos_ok, saida)
    checar(r == 0 and not loc.chamadas, "plano vazio não deveria tocar no local")

    # 3f. alinhamento que não converge: saída 30.
    class Teimoso(FakeLocal):
        def wp(self, *args, **kw):
            if len(args) > 1 and args[1] == "install":
                self.chamadas.append(args)
                return ""
            return super().wp(*args, **kw)
    loc = Teimoso()
    loc.instalados["kadence-blocks"] = "3.7.10"
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(r == 30 and "alinhamento incompleto" in (saida / "relatorio.md").read_text(),
           f"alinhamento que não converge deveria sair 30 (saiu {r})")

# --------------------------------------------------------------------------- #
# 4. ler_saida.py: leitura de produção (#413)
# --------------------------------------------------------------------------- #
import subprocess  # noqa: E402

LER = RAIZ / "scripts/plugins/ler_saida.py"
PLUG = '[{"name":"bnfw","status":"active","version":"1.9","update":"none","update_version":"","auto_update":"off"}]'
TEMA = '[{"name":"kadence","status":"parent","version":"1.5.2","update":"none","update_version":"","auto_update":"off"}]'
cenarios = {
    "ruído antes e depois": (f"Bem-vindo à Locaweb\n@@PLUGINS\n{PLUG}\n@@TEMAS\n{TEMA}\n@@FIM\nlogout\n", 0),
    "sem @@FIM": (f"@@PLUGINS\n{PLUG}\n@@TEMAS\n{TEMA}\n", 1),
    "aviso PHP no JSON": (f"@@PLUGINS\nPHP Deprecated: x\n{PLUG}\n@@TEMAS\n{TEMA}\n@@FIM\n", 1),
    "banner grudado no marcador": (f"banner@@PLUGINS\n{PLUG}\n@@TEMAS\n{TEMA}\n@@FIM\n", 1),
    "lista de plugins vazia": ("@@PLUGINS\n[]\n@@TEMAS\n[]\n@@FIM\n", 1),
    "saída vazia": ("", 1),
}
# Núcleo (#448): marcadores opcionais; a menor versão da série vence a major; saída ruim não vira inventário.
NUC = lambda v, o: f"@@PLUGINS\n{PLUG}\n@@TEMAS\n{TEMA}\n@@NUCLEO_VERSAO\n{v}\n@@NUCLEO_ATUALIZACOES\n{o}\n@@FIM\n"
sys.path.insert(0, str(RAIZ / "scripts/plugins"))
import ler_saida  # noqa: E402

# update_type propositalmente trocado: a série vem das versões, não do rótulo do WP-CLI
n = ler_saida.separar(NUC("7.1.3", '[{"version":"7.1.4","update_type":"major"},{"version":"7.2","update_type":"minor"},{"version":"7.1.5","update_type":"patch"}]'))["nucleo"][0]
checar((n["name"], n["version"], n["update"], n["update_version"]) == ("wordpress", "7.1.3", "available", "7.1.5"),
       f"deveria escolher a menor versão da série mais nova (7.1.5): {n}")
n = ler_saida.separar(NUC("7.1.3", '[{"version":"7.2","update_type":"major"}]'))["nucleo"][0]
checar(n["update"] == "available" and n["update_version"] == "7.2", f"sem menor, a major é a oferta (a política a bloqueia): {n}")
n = ler_saida.separar(NUC("7.1.3", '[{"version":"7.1.3"},{"version":"7.0.9"}]'))["nucleo"][0]
checar(n["update"] == "none", f"oferta igual ou mais antiga que a instalada não é atualização: {n}")
n = ler_saida.separar(NUC("7.1.3", ""))["nucleo"][0]
checar(n["update"] == "none" and n["update_version"] == "", f"sem oferta (saída vazia do check-update): {n}")
checar("nucleo" not in ler_saida.separar(f"@@PLUGINS\n{PLUG}\n@@TEMAS\n{TEMA}\n@@FIM\n"), "sem os marcadores do núcleo, o inventário não tem 'nucleo'")
checar("nucleo" not in ler_saida.separar(NUC("", "[]")), "versão do núcleo vazia (core version falhou): sem 'nucleo'")
for ruim, motivo in ((NUC("7.1.3; rm -rf /", "[]"), "versão com lixo"), (NUC("7.1.3", "{nao-json"), "JSON ruim"), (NUC("7.1.3", '{"a":1}'), "objeto no lugar de lista")):
    try:
        ler_saida.separar(ruim)
        falhas.append(f"ler_saida: {motivo} deveria ser recusado")
    except ler_saida.SaidaInvalida:
        pass

with tempfile.TemporaryDirectory() as tmp:
    for nome, (texto, esperado) in cenarios.items():
        destino = pathlib.Path(tmp) / f"{abs(hash(nome))}.json"
        r = subprocess.run([sys.executable, str(LER), str(destino)], input=texto, capture_output=True, text=True)
        bruto = destino.with_name(destino.name + ".bruto.txt")
        checar(r.returncode == esperado, f"ler_saida [{nome}]: saiu {r.returncode}, esperado {esperado}")
        if esperado == 0:
            dados = json.loads(destino.read_text()) if destino.exists() else {}
            checar([p["name"] for p in dados.get("plugins", [])] == ["bnfw"], f"ler_saida [{nome}]: plugins errados")
            checar(not bruto.exists(), f"ler_saida [{nome}]: não deveria gravar saída bruta no sucesso")
        else:
            checar(not destino.exists(), f"ler_saida [{nome}]: gravou inventário apesar da falha")
            checar(bruto.exists() and bruto.read_text() == texto, f"ler_saida [{nome}]: saída bruta não foi guardada")

with tempfile.TemporaryDirectory() as tmp:
    saida = pathlib.Path(tmp)

    # A2: fluent-smtp ativo em produção, inativo no local: fora do lock.
    plano_smtp = {"itens": plano_exec["itens"] + [
        {"slug": "fluent-smtp", "tipo": "plugin", "de": "2.4.1", "para": "2.4.2", "camada": "critica", "aplicacao": "um_por_vez"}],
        "fora": []}
    loc = FakeLocal()
    r = executar(loc, plano_smtp, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
    lock = json.loads((saida / "lock.json").read_text())
    checar(r == 0 and "fluent-smtp" not in [i["slug"] for i in lock["itens"]],
           "fluent-smtp (código não carregado) não pode entrar no lock")
    checar(any(f["slug"] == "fluent-smtp" and "não carrega" in f["motivo"] for f in lock["fora"]),
           "fluent-smtp deveria aparecer em fora com o motivo")
    checar(("plugin", "update", "fluent-smtp", "--version=2.4.2") not in loc.chamadas, "fluent-smtp não deveria ser atualizado")

    # M1: exceção no smoke depois da linha de base -> 20 com relatório, sem lock.
    (saida / "lock.json").unlink()
    loc = FakeLocal()
    loc.explode_no_smoke = 2
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(r == 20 and not (saida / "lock.json").exists() and "RuntimeError" in (saida / "relatorio.md").read_text(),
           f"exceção no smoke deveria sair 20 com relatório (saiu {r})")

    # B1: versão instalada diferente da do plano -> 20.
    class Desvia(FakeLocal):
        def wp(self, *args, **kw):
            saida_wp = super().wp(*args, **kw)
            if len(args) > 2 and args[1] == "update" and args[2] == "google-site-kit":
                self.instalados["google-site-kit"] = "1.189.1"
            return saida_wp
    loc = Desvia()
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(r == 20 and "instalado 1.189.1, esperado 1.189.0" in (saida / "relatorio.md").read_text(),
           f"versão divergente após o update deveria sair 20 (saiu {r})")

    # B2: decisao_pendente com versão divergente não é reinstalado.
    inv_pro = {**inv_prod, "plugins": inv_prod["plugins"] + [{"name": "seo-by-rank-math-pro", "version": "3.0.110", "status": "inactive"}]}
    loc = FakeLocal()
    loc.instalados["seo-by-rank-math-pro"] = "3.0.100"
    r = executar(loc, plano_exec, inv_pro, {}, contratos_ok, saida, None, {"kadence-child", "seo-by-rank-math-pro"})
    checar(r == 0 and not any(c[:3] == ("plugin", "install", "seo-by-rank-math-pro") for c in loc.chamadas),
           f"decisao_pendente não deveria ser reinstalado (saiu {r})")

# --------------------------------------------------------------------------- #
# 5. Alinhamento de ativação de itens ignorados e de temas (#419)
# --------------------------------------------------------------------------- #
with tempfile.TemporaryDirectory() as tmp:
    saida = pathlib.Path(tmp)
    inv_419 = {"plugins": inv_prod["plugins"] + [{"name": "seo-by-rank-math-pro", "version": "3.0.110", "status": "inactive"}],
               "temas": [{"name": "kadence", "version": "1.5.2", "status": "parent"},
                         {"name": "kadence-child", "version": "1.4.3", "status": "active"},
                         {"name": "twentytwentythree", "version": "1.7", "status": "inactive"}]}
    loc = FakeLocal()
    loc.instalados["seo-by-rank-math-pro"] = "3.0.100"     # versão diverge, e não deve ser reinstalado
    loc.ativos.add("seo-by-rank-math-pro")                 # ativo no local, inativo em produção
    loc.temas["twentytwentythree"] = "1.7"
    loc.tema_ativo = "twentytwentythree"                   # tema ativo diferente de produção
    r = executar(loc, plano_exec, inv_419, {}, contratos_ok, saida, None, {"kadence-child", "seo-by-rank-math-pro", "twentytwentythree"})
    checar(r == 0, f"alinhamento de ativação saiu {r}: {(saida / 'relatorio.md').read_text()[-400:]}")
    checar("seo-by-rank-math-pro" not in loc.ativos, "item ignorado ativo no local e inativo em produção deveria ser desativado")
    checar(not any(c[:3] == ("plugin", "install", "seo-by-rank-math-pro") for c in loc.chamadas),
           "item ignorado não pode ser reinstalado por versão")
    checar(loc.tema_ativo == "kadence-child", f"o tema ativo de produção deveria ser ativado no local (está {loc.tema_ativo})")
    checar(not any(c[:2] == ("theme", "install") for c in loc.chamadas), "tema ignorado não pode ser instalado")

# --------------------------------------------------------------------------- #
# 6. main() liga a invalidação ao marcador do clone (#419)
# --------------------------------------------------------------------------- #
with tempfile.TemporaryDirectory() as tmp:
    base = pathlib.Path(tmp)
    (base / "tmp" / "plugins").mkdir(parents=True)
    marcador = base / "tmp" / "plugins" / "ultimo-clone.json"
    marcador.write_text('{"concluido_em": "2026-10-08T10:00:00", "backup": "x"}')
    (base / "inv.json").write_text(json.dumps(inv_prod))
    (base / "plano.json").write_text(json.dumps(plano_exec))
    chamado = {}

    def executar_falso(local, plano_, inventario, contratos, verificar, saida, clonar, proprios, invalidar):
        chamado["proprios"] = proprios
        invalidar()
        return 0

    original = ensaio.executar
    ensaio.executar = executar_falso
    try:
        rc = ensaio.main(["--inventario", str(base / "inv.json"), "--plano", str(base / "plano.json"),
                          "--checkout", str(base), "--saida", str(base / "saida"), "--reusar-clone"])
    finally:
        ensaio.executar = original
    checar(rc == 0 and not marcador.exists(), "main() deveria passar a invalidação que apaga o marcador do clone")
    checar({"kadence-child", "seo-by-rank-math-pro", "twentytwentythree"} <= chamado.get("proprios", set()),
           f"main() deveria ignorar no alinhamento por versão as camadas com aplicacao 'nunca': {chamado.get('proprios')}")

# Jornada vital: vermelho na baseline bloqueia antes de qualquer atualização,
# mesmo quando o smoke HTTP é apenas um vermelho pré-existente tolerado.
with tempfile.TemporaryDirectory() as tmp:
    saida = pathlib.Path(tmp)
    loc = FakeLocal()
    loc.falha_jornada = "antes"
    invalidar = lambda: loc.chamadas.append(("INVALIDAR-CLONE",))
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"}, invalidar)
    checar(r == 20, f"jornada vital vermelha na baseline deveria sair 20, não {r}")
    checar(not (saida / "lock.json").exists(), "jornada vital vermelha na baseline não pode gerar lock")
    checar(not any(c[:2] == ("plugin", "update") for c in loc.chamadas),
           "jornada vital vermelha na baseline não pode atualizar plugins")
    if ("JORNADA", "antes") in loc.chamadas:
        checar(loc.chamadas.index(("INVALIDAR-CLONE",)) < loc.chamadas.index(("JORNADA", "antes")),
               "clone precisa ser invalidado antes da jornada que escreve no banco")

with tempfile.TemporaryDirectory() as tmp:
    saida = pathlib.Path(tmp)
    loc = FakeLocal()
    loc.mudar_notificacoes = True
    r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
    checar(r == 20 and not (saida / "lock.json").exists(),
           "desabilitar uma notificação depois da baseline precisa reprovar, não reduzir a exigência")

for fase in (None, "etapa-1", "etapa-2"):
    with tempfile.TemporaryDirectory() as tmp:
        saida = pathlib.Path(tmp)
        loc = FakeLocal()
        loc.falha_jornada = fase
        r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
        esperado = ["antes", "etapa-1"] if fase == "etapa-1" else ["antes", "etapa-1", "etapa-2"]
        checar([c[1] for c in loc.chamadas if c[0] == "JORNADA"] == esperado,
               f"ordem/cobertura da jornada por etapa incorreta, falha={fase}: {loc.chamadas}")
        checar(r == (0 if fase is None else 20), f"saída errada da jornada por etapa: {fase}, {r}")
        checar((saida / "lock.json").exists() == (fase is None), f"lock indevido depois da fase {fase}")
        if fase == "etapa-1":
            checar(not any(c[:3] == ("plugin", "update", "kadence-blocks") for c in loc.chamadas),
                   "falha vital no lote precisa parar antes da etapa crítica")

valido = {"versao": 1, "ok": True, "checks": {"cotacao": True, "lead": True, "notificacoes": True},
          "limpeza": True, "run_id": "uonix-jornada-" + "b" * 32,
          "notificacoes_habilitadas": ["new_rfq", "customer_rfq"], "detalhe": "fixture"}
original_jornada = ensaio.jornada_cotacao
try:
    for valor in (None, [], True, "verde", {"ok": True}, {**valido, "limpeza": False},
                  {**valido, "checks": {"cotacao": True, "lead": True}}, {**valido, "ok": "true"}):
        ensaio.jornada_cotacao = lambda *args, valor=valor: valor
        with tempfile.TemporaryDirectory() as tmp:
            saida = pathlib.Path(tmp)
            try:
                r = executar(FakeLocal(), plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
            except Exception as erro:
                r = f"exceção {type(erro).__name__}"
            checar(r == 20 and not (saida / "lock.json").exists(),
                   f"prova incompleta/malformada deveria encerrar em 20, não {r}: {valor}")
finally:
    ensaio.jornada_cotacao = original_jornada

try:
    with contextlib.ExitStack() as pilha:
        from unittest.mock import patch
        pilha.enter_context(patch.dict(os.environ, {"LOCAWEB_SSH_PASSWORD": "fixture-nao-real", "RELATORIO_SMTP_SENHA": "fixture-nao-real", "PATH": "/fixture/bin"}))
        env_jornada = ensaio.ambiente_jornada()
        checar("LOCAWEB_SSH_PASSWORD" not in env_jornada and "RELATORIO_SMTP_SENHA" not in env_jornada,
               "a jornada local não pode herdar credenciais carregadas pela esteira")
        checar(env_jornada.get("PATH") == "/fixture/bin", "jornada precisa preservar PATH para Node/Podman/Chrome")
except AttributeError:
    checar(False, "ambiente restrito da jornada ainda não implementado")

# --------------------------------------------------------------------------- #
# 7. WP-CLI do ensaio fixo numa release, com o sha512 no código (P0-3)
#    Em 2026-12-09 o ensaio passou a baixar o WP-CLI 3.0.1 (major) onde 25/11 e 30/11 tinham
#    usado o 2.12.0, porque a URL seguia a última build: o instrumento mudou sem aviso.
# --------------------------------------------------------------------------- #
class LocalPhar(ensaio.Local):
    """Local de verdade, só com o contêiner trocado por um diretório: _exec roda sh -c de verdade."""

    def __init__(self, pasta: pathlib.Path):
        super().__init__(pasta)
        self.chamadas_exec: list[list[str]] = []
        self.phar_atual = ""      # conteúdo do phar "já no contêiner" (vazio = ausente)
        self.baixado = b""        # o que o "curl" entrega
        self.baixou = False

    def _exec(self, args, timeout=600):
        self.chamadas_exec.append(list(args))
        cmd = " ".join(args)
        if "sha512sum" in cmd:
            if not self.phar_atual:
                return subprocess.CompletedProcess(args, 0, "", "")
            return subprocess.CompletedProcess(args, 0, hashlib.sha512(self.phar_atual.encode()).hexdigest() + "\n", "")
        if "curl" in cmd:
            self.baixou = True
            self.phar_atual = self.baixado.decode()
            return subprocess.CompletedProcess(args, 0, "", "")
        if "cli" in args and "version" in args:
            return subprocess.CompletedProcess(args, 0, f"WP-CLI {ensaio.WPCLI_VERSAO}\n", "")
        return subprocess.CompletedProcess(args, 0, "", "")


checar(hasattr(ensaio, "WPCLI_VERSAO") and hasattr(ensaio, "WPCLI_SHA512"),
       "o ensaio deveria declarar WPCLI_VERSAO e WPCLI_SHA512 no código (P0-3)")
if hasattr(ensaio, "WPCLI_VERSAO") and hasattr(ensaio, "WPCLI_SHA512"):
    checar(re.fullmatch(r"\d+\.\d+\.\d+", ensaio.WPCLI_VERSAO), f"WPCLI_VERSAO deveria ser x.y.z: {ensaio.WPCLI_VERSAO!r}")
    checar(re.fullmatch(r"[0-9a-f]{128}", ensaio.WPCLI_SHA512), "WPCLI_SHA512 deveria ter 128 hexadecimais minúsculos")
    checar(ensaio.WPCLI_VERSAO in ensaio.WPCLI_URL and "builds/gh-pages" not in ensaio.WPCLI_URL
           and "releases/download/v" + ensaio.WPCLI_VERSAO in ensaio.WPCLI_URL,
           f"a URL deveria ser a da release fixada, e não a última build: {ensaio.WPCLI_URL}")

    conteudo = "#!/usr/bin/env php\n<?php /* phar de teste */"
    with tempfile.TemporaryDirectory() as tmp:
        # Fixa o hash do conteúdo de teste só dentro deste bloco; o valor real volta no finally.
        sha_real, url_real = ensaio.WPCLI_SHA512, ensaio.WPCLI_URL
        try:
            ensaio.WPCLI_SHA512 = hashlib.sha512(conteudo.encode()).hexdigest()

            # a) phar ausente: baixa o fixado, confere e devolve a versão lida do próprio WP-CLI.
            loc = LocalPhar(pathlib.Path(tmp))
            loc.baixado = conteudo.encode()
            descricao = loc.preparar_wpcli()
            checar(loc.baixou, "phar ausente deveria ser baixado")
            checar(descricao == f"WP-CLI {ensaio.WPCLI_VERSAO}", f"preparar_wpcli deveria devolver a versão do WP-CLI: {descricao!r}")
            checar(not any("builds/gh-pages" in " ".join(c) or ".sha512" in " ".join(c) and "http" in " ".join(c) for c in loc.chamadas_exec),
                   "o ensaio não pode mais buscar hash nem phar da última build")

            # b) phar já presente e igual ao fixado: nenhum download.
            loc = LocalPhar(pathlib.Path(tmp))
            loc.phar_atual = conteudo
            loc.baixado = b"NAO-DEVERIA-BAIXAR"
            loc.preparar_wpcli()
            checar(not loc.baixou, "phar já conferido não deveria ser baixado de novo")

            # c) phar presente, mas diferente do fixado (ex.: o de uma rodada com outra build): troca.
            loc = LocalPhar(pathlib.Path(tmp))
            loc.phar_atual = "um phar de outra versao"
            loc.baixado = conteudo.encode()
            loc.preparar_wpcli()
            checar(loc.baixou and loc.phar_atual == conteudo, "phar diferente do fixado deveria ser substituído pelo fixado")

            # d) download adulterado: recusa e NÃO deixa o arquivo adulterado no lugar de uso.
            loc = LocalPhar(pathlib.Path(tmp))
            loc.baixado = b"phar adulterado"
            try:
                loc.preparar_wpcli()
                falhas.append("download com hash diferente do fixado deveria ser recusado")
            except ensaio.Falha as erro:
                checar("sha512" in str(erro), f"a recusa deveria citar o sha512: {erro}")
            comandos = [" ".join(c) for c in loc.chamadas_exec]
            checar(not any("mv " in c for c in comandos), "o phar adulterado não pode ser movido para o lugar de uso")
            checar(any("rm -f" in c and ".novo" in c for c in comandos),
                   "o arquivo baixado e recusado deveria ser apagado")
        finally:
            ensaio.WPCLI_SHA512, ensaio.WPCLI_URL = sha_real, url_real

        # e) o lock grava a versão do WP-CLI, como já grava a do PHP, e `ambiente` fica no lock selado.
        saida = pathlib.Path(tmp) / "lock"
        saida.mkdir()
        loc = FakeLocal()
        r = executar(loc, plano_exec, inv_prod, {}, contratos_ok, saida, None, {"kadence-child"})
        lock = json.loads((saida / "lock.json").read_text()) if (saida / "lock.json").exists() else {}
        checar(r == 0 and lock.get("wpcli_local") == "WP-CLI FAKE-WP-CLI-3.0.1",
               f"o lock deveria gravar a versão do WP-CLI usada no ensaio: {lock.get('wpcli_local')!r} (saída {r})")
        checar(lock.get("php_local") == "8.5.11", f"o lock deveria manter php_local: {lock.get('php_local')!r}")

# --------------------------------------------------------------------------- #
# 7b. o download do phar executado DE VERDADE: sh, sha512sum, mv e rm reais; só `curl` e `php` são falsos (shims
#     num PATH de teste), para o teste decidir o que o download entrega. O teste do bloco 7 só compara trechos
#     de texto dos comandos; aqui o que conta é o que sobra no disco depois de cada falha.
# --------------------------------------------------------------------------- #
class LocalReal(ensaio.Local):
    """`_exec` roda o comando no host, sem Podman. `estourar` simula o `podman exec` que passa do tempo no meio do curl."""

    def __init__(self, pasta: pathlib.Path, env: dict):
        super().__init__(pasta)
        self.env = env
        self.estourar = False

    def _exec(self, args, timeout=600):
        if self.estourar and "curl" in " ".join(args):
            pathlib.Path(ensaio.PHAR + ".novo").write_text("pedaco do download")
            raise subprocess.TimeoutExpired(args, timeout)
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout, env=self.env)


class LocalHostil(LocalReal):
    """`LocalReal` com falhas de infraestrutura sob encomenda. `interromper`: um Ctrl-C no meio do curl (deixa o pedaço do download no disco, como o de
    verdade, e levanta KeyboardInterrupt, que não é `Exception`). `rm_quebra`: o `rm -f` da limpeza levanta OSError (o `podman exec` que não responde)."""
    interromper = False
    rm_quebra = False

    def _exec(self, args, timeout=600):
        texto = " ".join(args)
        if self.interromper and "curl" in texto:
            pathlib.Path(ensaio.PHAR + ".novo").write_text("pedaco do download")
            raise KeyboardInterrupt()
        if self.rm_quebra and "rm -f" in texto:
            raise OSError("podman exec não respondeu (simulado)")
        return super()._exec(args, timeout)


CONTEUDO_PHAR = "#!/usr/bin/env php\n<?php /* phar de teste executado de verdade */"
with tempfile.TemporaryDirectory() as tmp7b:
    t7 = pathlib.Path(tmp7b)
    bin7 = t7 / "bin"
    bin7.mkdir()
    (bin7 / "curl").write_text("""#!/bin/sh
printf '%s\\n' "$*" >> "$CURL_LOG"
arq=""
while [ "$#" -gt 0 ]; do
  case "$1" in
    -o) arq="$2"; shift 2 ;;
    *) shift ;;
  esac
done
case "${CURL_MODO:-ok}" in
  ok) cp "$CURL_FONTE" "$arq" ;;
  parcial) head -c 10 "$CURL_FONTE" > "$arq"; exit 18 ;;
  falha) exit 22 ;;
esac
""")
    (bin7 / "php").write_text("""#!/bin/sh
case "$*" in
  *"cli version"*) printf 'WP-CLI 3.0.1\\n' ;;
  *) exit 1 ;;
esac
""")
    # `mv` que falha SÓ quando o destino é o phar de uso (disco cheio, permissão, pasta que sumiu): o `.novo` já foi conferido pelo hash, e a troca
    # não aconteceu. O resto do `mv` do sistema segue igual (nada mais chama `mv`, mas o shim não pode ser mais largo que o caso).
    (bin7 / "mv").write_text("""#!/bin/sh
if [ "${MV_MODO:-ok}" = "falha" ]; then
  for ultimo in "$@"; do :; done
  case "$ultimo" in
    *wp-cli.phar) echo "mv: nao foi possivel mover: disco cheio (simulado)" >&2; exit 1 ;;
  esac
fi
exec /bin/mv "$@"
""")
    for nome in ("curl", "php", "mv"):
        (bin7 / nome).chmod(0o755)
    if subprocess.run(["sh", "-c", "command -v sha512sum"], capture_output=True).returncode != 0:
        (bin7 / "sha512sum").write_text('#!/bin/sh\nexec shasum -a 512 "$@"\n')
        (bin7 / "sha512sum").chmod(0o755)
    fonte_ok, fonte_ruim = t7 / "fonte-ok.phar", t7 / "fonte-adulterada.phar"
    fonte_ok.write_text(CONTEUDO_PHAR)
    fonte_ruim.write_text("phar adulterado, com outro conteudo")
    phar7 = t7 / "wp-cli.phar"
    novo7 = pathlib.Path(str(phar7) + ".novo")
    log7 = t7 / "curl.log"
    ANTIGO = "um phar de outra versao"
    phar_real, sha_real7 = ensaio.PHAR, ensaio.WPCLI_SHA512

    def rodar_download(modo, fonte=fonte_ok, phar_antes=ANTIGO, novo_antes=None, estourar=False, mv="ok", interromper=False, rm_quebra=False):
        """Um `preparar_wpcli` com o estado de disco `phar_antes`/`novo_antes`. Devolve (resultado ou exceção, local)."""
        phar7.unlink(missing_ok=True)
        novo7.unlink(missing_ok=True)
        log7.unlink(missing_ok=True)
        if phar_antes is not None:
            phar7.write_text(phar_antes)
        if novo_antes is not None:
            novo7.write_text(novo_antes)
        env = {**os.environ, "PATH": f"{bin7}:{os.environ['PATH']}", "CURL_MODO": modo, "CURL_FONTE": str(fonte), "CURL_LOG": str(log7), "MV_MODO": mv}
        loc7 = LocalHostil(t7, env) if (interromper or rm_quebra) else LocalReal(t7, env)
        loc7.estourar = estourar
        loc7.interromper, loc7.rm_quebra = interromper, rm_quebra
        try:
            return loc7.preparar_wpcli(), loc7
        except Exception as erro:  # noqa: BLE001 — o teste confere o tipo adiante
            return erro, loc7
        except KeyboardInterrupt as erro:
            if not interromper:
                raise  # o Ctrl-C de quem roda o teste continua valendo
            return erro, loc7

    def chamadas_curl():
        return len(log7.read_text().splitlines()) if log7.exists() else 0

    try:
        ensaio.PHAR = str(phar7)
        ensaio.WPCLI_SHA512 = hashlib.sha512(CONTEUDO_PHAR.encode()).hexdigest()

        # a) download certo: o phar fixado entra no lugar de uso e nada sobra
        res, _ = rodar_download("ok")
        checar(res == "WP-CLI 3.0.1" and phar7.read_text() == CONTEUDO_PHAR and not novo7.exists() and chamadas_curl() == 1,
               f"download certo: phar no lugar, sem .novo, uma chamada ao curl: {res!r} novo={novo7.exists()} curl={chamadas_curl()}")
        # O comando do curl leva os limites: só https (também nos redirecionamentos), teto de tamanho e de tempo. O curl
        # do teste só registra os argumentos; que o curl real recusa `http` com `--proto =https` foi medido no contêiner
        # (`curl: (1) Protocol "http" disabled`), e aqui o teste garante que o comando continua pedindo isso.
        args_curl = log7.read_text().split() if log7.exists() else []
        for opcao, valor in (("--proto", "=https"), ("--proto-redir", "=https"), ("--max-filesize", str(ensaio.WPCLI_TETO_BYTES)), ("--max-time", "240")):
            checar(opcao in args_curl and args_curl[args_curl.index(opcao) + 1] == valor,
                   f"o curl do download deveria levar {opcao} {valor}: {' '.join(args_curl)}")
        checar(args_curl and args_curl[-1] == ensaio.WPCLI_URL and ensaio.WPCLI_URL.startswith("https://"),
               f"o curl deveria baixar a URL https da release fixada: {args_curl[-1:] if args_curl else args_curl}")

        # b) phar já é o fixado: o curl não roda
        res, _ = rodar_download("ok", phar_antes=CONTEUDO_PHAR)
        checar(res == "WP-CLI 3.0.1" and chamadas_curl() == 0 and phar7.read_text() == CONTEUDO_PHAR,
               f"phar já conferido não pode ser baixado de novo: {res!r} curl={chamadas_curl()}")

        # c) o curl falha sem entregar nada (404, rede): recusa, o phar antigo continua e não sobra .novo
        res, _ = rodar_download("falha")
        checar(isinstance(res, ensaio.Falha) and "download" in str(res) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"curl que falha: Falha de download, phar antigo intacto, sem .novo: {res!r} phar={phar7.read_text()!r} novo={novo7.exists()}")

        # d) o curl entrega um pedaço e sai com erro (conexão cortada): recusa e NÃO deixa o pedaço no disco
        res, _ = rodar_download("parcial")
        checar(isinstance(res, ensaio.Falha) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"download cortado: Falha, phar antigo intacto, e o pedaço baixado é apagado: {res!r} novo={novo7.exists()}")

        # e) download adulterado: o hash recusa, o adulterado não vai para o lugar de uso e não sobra .novo
        res, _ = rodar_download("ok", fonte=fonte_ruim)
        checar(isinstance(res, ensaio.Falha) and "sha512" in str(res) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"download adulterado: recusado pelo sha512, phar antigo intacto, sem .novo: {res!r} novo={novo7.exists()}")

        # f) sobra de uma rodada anterior (um .novo adulterado) e o download novo falha: a sobra também é apagada
        res, _ = rodar_download("falha", novo_antes="sobra adulterada de ontem")
        checar(isinstance(res, ensaio.Falha) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"sobra de uma rodada anterior não pode ficar depois de uma falha: {res!r} novo={novo7.exists()}")

        # g) o `podman exec` passa do tempo no meio do curl: a exceção segue para quem chamou, e o pedaço é apagado
        res, _ = rodar_download("ok", estourar=True)
        checar(isinstance(res, subprocess.TimeoutExpired) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"timeout no meio do download: a exceção segue adiante e o pedaço é apagado: {res!r} novo={novo7.exists()}")

        # h) o download confere pelo hash, mas o `mv` para o lugar de uso FALHA (disco cheio, permissão): recusa com a causa, o phar antigo
        #    segue intacto (e `preparar_wpcli` nunca devolve a versão desse phar antigo, de hash não fixado, como se fosse o fixado) e o `.novo`
        #    conferido é apagado, para não ficar um phar à espera. Sem este caso, tirar o `raise Falha` do `mv` mantinha a suíte verde.
        res, _ = rodar_download("ok", mv="falha")
        checar(isinstance(res, ensaio.Falha) and "lugar" in str(res) and "disco cheio" in str(res) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"`mv` que falha: Falha com a causa do mv, phar antigo intacto, sem .novo: {res!r} phar={phar7.read_text()!r} novo={novo7.exists()}")
        checar(not isinstance(res, str), f"`mv` que falha não pode devolver a versão do WP-CLI (o phar antigo não é o fixado): {res!r}")
        # controle do shim: com o `mv` normal o mesmo cenário termina bem, e o shim só falha quando pedido
        res, _ = rodar_download("ok", mv="ok")
        checar(res == "WP-CLI 3.0.1" and phar7.read_text() == CONTEUDO_PHAR and not novo7.exists(),
               f"controle do `mv` falso: com o `mv` normal o download termina e põe o phar fixado no lugar: {res!r}")

        # i) sobra de uma rodada anterior com o phar JÁ fixado: ninguém baixa nada, e o `.novo` esquecido (queda, falta de luz) é apagado.
        #    O comentário do código diz "qualquer saída... inclusive a sobra de uma rodada anterior"; sem o `rm` antes da verificação, isso só
        #    valia quando havia download.
        res, _ = rodar_download("ok", phar_antes=CONTEUDO_PHAR, novo_antes="sobra de uma queda anterior")
        checar(res == "WP-CLI 3.0.1" and chamadas_curl() == 0 and not novo7.exists(),
               f"phar já fixado e `.novo` esquecido: nada é baixado e a sobra é apagada: {res!r} curl={chamadas_curl()} novo={novo7.exists()}")

        # j) Ctrl-C no meio do curl: KeyboardInterrupt não é `Exception`, e o pedaço do download não pode ficar no contêiner. A limpeza vale para QUALQUER saída
        #    (`BaseException`), e a interrupção segue para quem chamou (o laço do ensaio a trata e libera o que abriu).
        res, _ = rodar_download("ok", interromper=True)
        checar(isinstance(res, KeyboardInterrupt) and phar7.read_text() == ANTIGO and not novo7.exists(),
               f"Ctrl-C no meio do download: a interrupção segue adiante, o phar antigo fica e o pedaço baixado é apagado: {res!r} novo={novo7.exists()}")

        # k) a limpeza é MELHOR-ESFORÇO: se o `rm -f` também falhar (o contêiner não responde), a falha que importa é a do download, e é ela que sobe. Sem o
        #    `try`, um OSError da limpeza substituía a causa real (curl 22, hash que não bate) e quem lia o relatório via só "podman exec não respondeu".
        res, _ = rodar_download("falha", rm_quebra=True)
        checar(isinstance(res, ensaio.Falha) and "download" in str(res) and phar7.read_text() == ANTIGO,
               f"`rm -f` que falha depois de um download que falhou: a Falha do download prevalece, e não o OSError da limpeza: {res!r}")
        res, _ = rodar_download("ok", fonte=fonte_ruim, rm_quebra=True)
        checar(isinstance(res, ensaio.Falha) and "sha512" in str(res) and phar7.read_text() == ANTIGO,
               f"`rm -f` que falha depois de um hash que não bate: a recusa do sha512 prevalece: {res!r}")

        # l) o mesmo vale quando o phar JÁ é o fixado: a sobra do `.novo` é só higiene, e o `rm -f` que não responde não pode impedir de devolver a versão
        #    de um phar que já está conferido (o ensaio inteiro dependeria de uma limpeza que não muda nada do que vai ser executado).
        res, _ = rodar_download("ok", phar_antes=CONTEUDO_PHAR, novo_antes="sobra de uma queda anterior", rm_quebra=True)
        checar(res == "WP-CLI 3.0.1" and chamadas_curl() == 0 and phar7.read_text() == CONTEUDO_PHAR,
               f"phar já fixado e `rm -f` que falha: a versão é devolvida do mesmo jeito e nada é baixado: {res!r} curl={chamadas_curl()}")

        # m) o teto do download, com números LITERAIS (e não lido da constante, que mudaria junto com o código): o phar real tem 5.828.830 bytes (medido em
        #    2026-12-28) e o teto tem de deixá-lo passar; acima de 200 MB o teto deixa de proteger o disco do contêiner. O curl do teste não aplica o teto, então o
        #    que se prova aqui é o valor que o comando leva (o caso (a) confere que `--max-filesize` leva exatamente a constante).
        checar(5_828_830 < ensaio.WPCLI_TETO_BYTES <= 200_000_000,
               f"o teto do download tem de caber o phar real (5.828.830 bytes) e não passar de 200 MB: {ensaio.WPCLI_TETO_BYTES}")
    finally:
        ensaio.PHAR, ensaio.WPCLI_SHA512 = phar_real, sha_real7

# --------------------------------------------------------------------------- #
# 8. fidelidade ensaio x produção no lock (P0-2)
#    Em 2026-11-25 o WooCommerce 11.3.1 só passou na jornada com o mu-plugin 34 do master, que ainda não
#    estava em produção. O ensaio agora mede o que o contêiner SERVE e compara com o que o inventário leu
#    de produção; o resultado entra no lock selado.
# --------------------------------------------------------------------------- #
PROD_IGUAL = {"manifesto": dict(GERENCIADO_SERVIDO), "ambiente": {"php": "8.5.13", "wp_cli": "3.0.1", "db": "10.11.19-MariaDB-ubu2204"}}


def ensaiar_com(producao, ajustar=None):
    """Roda o caminho verde com `producao` no inventário; devolve (saída, lock, relatório, local)."""
    with tempfile.TemporaryDirectory() as tmp8:
        saida8 = pathlib.Path(tmp8)
        loc8 = FakeLocal()
        if ajustar:
            ajustar(loc8)
        inv8 = {**inv_prod, **({"producao": producao} if producao is not None else {})}
        r8 = executar(loc8, plano_exec, inv8, {}, contratos_ok, saida8, None, {"kadence-child"})
        lock8 = json.loads((saida8 / "lock.json").read_text()) if (saida8 / "lock.json").exists() else {}
        rel8 = (saida8 / "relatorio.md").read_text()
        return r8, lock8, rel8, loc8


# a) código servido igual ao de produção: o lock registra o manifesto, e o escopo exclui uonix-local e .DS_Store
r, lock, rel, loc = ensaiar_com(PROD_IGUAL)
fid = lock.get("fidelidade") or {}
checar(r == 0 and fid.get("codigo_confere") is True, f"código igual deveria gravar codigo_confere=true (saída {r}): {fid}")
checar(fid.get("arquivos") == len(GERENCIADO_SERVIDO) == 5 and fid.get("manifesto_sha256") == fidelidade.agregado(GERENCIADO_SERVIDO),
       f"o manifesto do lock deveria cobrir só o código gerenciado (sem uonix-local nem .DS_Store): {fid}")
checar(fid.get("ambiente_ensaio") == AMBIENTE_LOCAL, f"o lock deveria registrar o ambiente do ensaio: {fid.get('ambiente_ensaio')}")
checar(fid.get("divergencias_ambiente") == [], f"só o patch do PHP difere: não é divergência: {fid.get('divergencias_ambiente')}")
checar(lockmod.validar(lock, dt.datetime.now(), 72)[0] == lock["sha256"][:12], "o lock com fidelidade precisa passar pelo validador")
checar("fidelidade" in rel and "igual" in rel.lower(), f"o relatório deveria dizer o resultado da fidelidade: {rel[-500:]}")

# b) o caso de 2026-11-25: o ensaio serve o 34 e produção não o tem. O ensaio fica VERDE (a jornada passou), mas o
#    lock registra a divergência com o nome do arquivo, e o relatório avisa
sem34 = {"manifesto": {p: s_ for p, s_ in GERENCIADO_SERVIDO.items() if p != N34}, "ambiente": PROD_IGUAL["ambiente"]}
r, lock, rel, loc = ensaiar_com(sem34)
fid = lock.get("fidelidade") or {}
checar(r == 0 and fid.get("codigo_confere") is False and fid.get("so_ensaio") == [N34],
       f"deploy pendente deveria gravar a divergência nomeando o arquivo (saída {r}): {fid}")
checar(N34 in rel and "deploy" in rel.lower(), f"o relatório deveria nomear o arquivo e dizer que falta deploy: {rel[-600:]}")
checar(lockmod.validar(lock, dt.datetime.now(), 72)[0] == lock["sha256"][:12],
       "divergência registrada não pode tornar o lock inválido (o deploy pode sair antes de aplicar)")

# c) série de PHP diferente é aviso: não bloqueia o código, mas fica registrada e aparece no relatório
r, lock, rel, loc = ensaiar_com({**PROD_IGUAL, "ambiente": {**PROD_IGUAL["ambiente"], "php": "8.4.9"}})
fid = lock.get("fidelidade") or {}
checar(r == 0 and fid.get("codigo_confere") is True and [d["item"] for d in fid.get("divergencias_ambiente", [])] == ["php"],
       f"série de PHP diferente deveria ser aviso registrado: {fid}")
checar("php" in rel.lower() and "8.4.9" in rel, f"o relatório deveria mostrar a divergência de PHP: {rel[-600:]}")

# d) inventário sem a leitura de produção (anterior ao P0-2, ou leitura que falhou): vermelho com motivo, sem derrubar o ensaio
for rotulo, producao in (("sem o campo", None), ("leitura com erro", {"erro": "manifesto incompleto: 3 linhas lidas de 9"})):
    r, lock, rel, loc = ensaiar_com(producao)
    fid = lock.get("fidelidade") or {}
    checar(r == 0 and fid.get("codigo_confere") is False and fid.get("motivo"),
           f"[{rotulo}] sem leitura de produção o ensaio segue, com fidelidade vermelha e motivo (saída {r}): {fid}")

# e) o ensaio NÃO consegue ler o próprio código servido (podman, comando ou lista vazia): é falha de preparação.
#    Sem lock: gastar 20 minutos para gravar um lock que a aplicação recusaria depois seria pior que parar já
for rotulo, modo in (("leitura quebra", "erro"), ("lista vazia", "vazio")):
    r, lock, rel, loc = ensaiar_com(PROD_IGUAL, lambda l, m=modo: setattr(l, "falha_manifesto", m))
    checar(r == 30 and not lock and "falha de preparação" in rel and not any(len(c) > 1 and c[1] == "update" for c in loc.chamadas),
           f"[{rotulo}] sem ler o código servido o ensaio para na preparação, sem atualizar nada nem gravar lock (saída {r}): {rel[-300:]}")
# a leitura do fim falha: o ensaio não fecha, e também não grava lock
r, lock, rel, loc = ensaiar_com(PROD_IGUAL, lambda l: setattr(l, "falha_manifesto", "erro_no_fim"))
checar(r == 20 and not lock and "falha ao fechar o ensaio" in rel, f"leitura final do código servido que falha não pode gerar lock (saída {r}): {rel[-300:]}")

# f) o ambiente do ensaio não pôde ser lido: o código ainda é comparado, e o ambiente fica sem registro, com motivo
r, lock, rel, loc = ensaiar_com(PROD_IGUAL, lambda l: setattr(l, "falha_ambiente", True))
fid = lock.get("fidelidade") or {}
checar(r == 0 and fid.get("codigo_confere") is True and not fid.get("ambiente_ensaio"),
       f"ambiente ilegível não pode derrubar a comparação do código (saída {r}): {fid}")

# g) o código servido mudou DURANTE o ensaio (alguém editou o checkout): o manifesto é lido antes e depois, e o lock recusa
r, lock, rel, loc = ensaiar_com(PROD_IGUAL, lambda l: setattr(l, "muda_codigo_apos", 1))
checar(loc.leituras_manifesto >= 2, f"o manifesto deveria ser lido no começo e no fim do ensaio ({loc.leituras_manifesto} leitura(s))")
checar(r == 20 and not lock and "mudou durante o ensaio" in rel,
       f"código que muda no meio do ensaio invalida o ensaio (saída {r}, lock={bool(lock)}): {rel[-500:]}")


# --------------------------------------------------------------------------- #
# 8b. O código servido é lido DENTRO do contêiner (podman exec), com o mesmo comando que produção roda.
#     O FakeLocal substitui manifesto_servido, então o método real só é exercitado aqui: uma pasta de teste
#     faz o papel do wp-content do contêiner, e o comando roda de verdade.
# --------------------------------------------------------------------------- #
class LocalServido(ensaio.Local):
    def __init__(self, pasta: pathlib.Path, conteudo: pathlib.Path):
        super().__init__(pasta)
        self.conteudo = conteudo
        self.chamadas_exec: list[list[str]] = []

    def _exec(self, args, timeout=600):
        self.chamadas_exec.append(list(args))
        trocado = [a.replace(fidelidade.RAIZ_CONTEUDO_CONTEINER, str(self.conteudo)) for a in args]
        return subprocess.run(trocado, capture_output=True, text=True, timeout=timeout)


compose = (RAIZ / "local/compose.yml").read_text()
for sub in ("mu-plugins", "themes/kadence-child"):
    checar(f":{fidelidade.RAIZ_CONTEUDO_CONTEINER}/{sub}" in compose,
           f"o wp-content do contêiner (RAIZ_CONTEUDO_CONTEINER) deveria ser onde o compose monta {sub}")
checar(fidelidade.COMANDO_SERVIDO.startswith(f"cd {fidelidade.RAIZ_CONTEUDO_CONTEINER} && "),
       f"o comando do contêiner deveria começar entrando no wp-content: {fidelidade.COMANDO_SERVIDO[:60]!r}")

with tempfile.TemporaryDirectory() as tmp8b:
    base8b = pathlib.Path(tmp8b)
    conteudo = base8b / "wp-content"
    arquivos = {
        "themes/kadence-child/functions.php": "<?php // tema",
        "themes/kadence-child/snippets/01 com espaco.php": "<?php // 01",
        "mu-plugins/uonix-core.php": "<?php // core",
        "mu-plugins/uonix-woocommerce/module.php": "<?php // module",
        "mu-plugins/uonix-local/mailpit.php": "<?php // so local",
        "themes/kadence-child/.DS_Store": "lixo do macOS",
        "plugins/woocommerce/woocommerce.php": "<?php // fora das duas pastas",
    }
    for caminho, texto in arquivos.items():
        (conteudo / caminho).parent.mkdir(parents=True, exist_ok=True)
        (conteudo / caminho).write_text(texto)
    esperado = {c: _sha(t) for c, t in arquivos.items() if fidelidade.gerenciado(c)}
    checar(len(esperado) == 4, f"a árvore de teste deveria ter 4 arquivos gerenciados: {sorted(esperado)}")

    loc = LocalServido(base8b, conteudo)
    try:
        medido = ensaio.codigo_servido(loc)
        checar(medido == esperado, f"o manifesto lido no contêiner deveria ser o do código gerenciado: {sorted(set(medido) ^ set(esperado))}")
    except Exception as erro:  # noqa: BLE001
        falhas.append(f"codigo_servido deveria ler a árvore de teste: {type(erro).__name__}: {erro}")
    checar(len(loc.chamadas_exec) == 1 and loc.chamadas_exec[0][:2] == ["sh", "-c"] and loc.chamadas_exec[0][2:] == [fidelidade.COMANDO_SERVIDO],
           f"o código servido deveria ser listado por UM `sh -c COMANDO_SERVIDO` dentro do contêiner (via _exec): {loc.chamadas_exec}")

    # sem o wp-content (o contêiner não montou nada): falha de preparação, nunca "lista vazia que confere"
    sem = LocalServido(base8b, base8b / "nao-existe")
    try:
        sem.manifesto_servido()
        falhas.append("wp-content inexistente no contêiner deveria levantar Falha")
    except ensaio.Falha as erro:
        checar("código servido" in str(erro), f"a Falha deveria dizer que não leu o código servido: {erro}")

    # wp-content existe mas sem as duas pastas gerenciadas: a lista vem vazia e isso também é recusado
    vazio = base8b / "wp-content-vazio"
    (vazio / "mu-plugins/uonix-local").mkdir(parents=True)
    (vazio / "mu-plugins/uonix-local/mailpit.php").write_text("local")
    try:
        ensaio.codigo_servido(LocalServido(base8b, vazio))
        falhas.append("contêiner sem código gerenciado deveria ser recusado")
    except (ensaio.Falha, fidelidade.FidelidadeInvalida):
        pass

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print("OK: plano, comparação e fluxo do ensaio")
