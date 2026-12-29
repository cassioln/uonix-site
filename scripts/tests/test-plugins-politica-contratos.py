#!/usr/bin/env python3
"""Política e contratos de plugins (#393): coerência entre os dois arquivos,
verificador de contratos contra fixture e classificação do inventário.

Não depende do WordPress nem de rede.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile

RAIZ = pathlib.Path(__file__).resolve().parents[2]
POLITICA = json.loads((RAIZ / "ops/plugins/politica.json").read_text())
CONTRATOS = json.loads((RAIZ / "ops/plugins/contratos.json").read_text())["contratos"]
CONTRATOS_PY = RAIZ / "scripts/plugins/contratos.py"
INVENTARIO_PY = RAIZ / "scripts/plugins/inventario.py"

falhas: list[str] = []


def checar(condicao: bool, mensagem: str) -> None:
    if not condicao:
        falhas.append(mensagem)


def rodar(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, *args], capture_output=True, text=True)


# 1. Política: camadas conhecidas e campos obrigatórios.
camadas = POLITICA["camadas"]
for nome, regra in camadas.items():
    for campo in ("descricao", "aplicacao", "quarentena_dias", "major"):
        checar(campo in regra, f"camada {nome} sem {campo}")
    checar(regra.get("aplicacao") in {"um_por_vez", "lote", "nunca"}, f"camada {nome}: aplicacao inválida")
    checar(regra.get("major") in {"bloqueia", "alerta"}, f"camada {nome}: major inválido")
for chave in ("plugins", "temas", "nucleo"):
    for slug, regra in POLITICA[chave].items():
        checar(regra.get("camada") in camadas, f"{chave} {slug}: camada desconhecida {regra.get('camada')}")
        checar(isinstance(regra.get("contrato"), bool), f"{chave} {slug}: campo contrato deve ser booleano")
        checar(bool(regra.get("motivo")), f"{chave} {slug}: sem motivo")

# 2. Contratos: cobertura nos dois sentidos, tipos e caminhos vivos.
exigidos = {slug: chave for chave in ("plugins", "temas")
            for slug, regra in POLITICA[chave].items() if regra["contrato"]}
for slug, chave in exigidos.items():
    checar(slug in CONTRATOS, f"{slug} exige contrato (politica.json) e não tem entrada em contratos.json")
for slug, contrato in CONTRATOS.items():
    chave = "temas" if contrato.get("tipo") == "tema" else "plugins"
    checar(slug in POLITICA[chave], f"contrato de {slug} sem classificação em politica.json ({chave})")
    checar(POLITICA[chave].get(slug, {}).get("contrato") is True, f"contrato de {slug} existe, mas politica.json diz contrato=false")
    usado = contrato.get("usado_em", [])
    checar(bool(usado), f"contrato de {slug} sem usado_em")
    for caminho in usado:
        checar((RAIZ / caminho).exists(), f"contrato de {slug}: usado_em aponta para caminho inexistente: {caminho}")
    for campo, valor in contrato.items():
        if campo in {"usado_em", "funcoes", "classes", "hooks", "shortcodes", "marcadores",
                     "post_types", "rotas_rest", "hooks_dinamicos"}:
            checar(isinstance(valor, list) and all(isinstance(v, str) and v for v in valor),
                   f"contrato de {slug}: {campo} deve ser lista de textos não vazios")
        elif campo not in {"tipo", "wrapper_hooks"}:
            falhas.append(f"contrato de {slug}: campo desconhecido {campo}")

# 3. Verificador: fixture com cada tipo de item, positivo e controles negativos.
with tempfile.TemporaryDirectory() as tmp:
    base = pathlib.Path(tmp)
    plugin = base / "plugins" / "exemplo"
    plugin.mkdir(parents=True)
    (plugin / "exemplo.php").write_text("""<?php
namespace Exemplo\\Servicos;
class Envio {}
function exemplo_util( $a ) {}
do_action( 'exemplo_salvo', 1 );
$this->do_filter( 'json', array() );
add_shortcode( 'exemplo', 'cb' );
$app->addShortCode('exemplo_fw', function () {});
$css = 'exemplo-cabecalho';
""")
    contrato = {"exemplo": {
        "usado_em": ["x"], "funcoes": ["exemplo_util"], "classes": ["Exemplo\\Servicos\\Envio"],
        "hooks": ["exemplo_salvo", "ex/json"], "shortcodes": ["exemplo", "exemplo_fw"],
        "marcadores": ["exemplo-cabecalho"], "wrapper_hooks": {"prefixo": "ex/", "metodos": ["do_filter"]}}}
    arquivo = base / "contratos.json"

    def verificar(c: dict) -> subprocess.CompletedProcess:
        arquivo.write_text(json.dumps({"contratos": c}))
        return rodar(str(CONTRATOS_PY), "verificar", "--plugins-dir", str(base / "plugins"), "--contratos", str(arquivo))

    r = verificar(contrato)
    checar(r.returncode == 0, f"verificador reprovou fixture válida: {r.stdout}{r.stderr}")

    negativos = {
        "funcoes": ["exemplo_sumiu"],
        "classes": ["Outro\\Namespace\\Envio"],
        "hooks": ["exemplo_nao_disparado"],
        "shortcodes": ["exemplo_ausente"],
        "marcadores": ["classe-que-nao-existe"],
    }
    for campo, valor in negativos.items():
        c = json.loads(json.dumps(contrato))
        c["exemplo"][campo] = c["exemplo"][campo] + valor
        r = verificar(c)
        checar(r.returncode == 20 and valor[0] in r.stdout,
               f"controle negativo de {campo} não reprovou: rc={r.returncode} {r.stdout}")

    c = json.loads(json.dumps(contrato))
    del c["exemplo"]["wrapper_hooks"]
    r = verificar(c)
    checar(r.returncode == 20 and "ex/json" in r.stdout, "hook com prefixo passou sem wrapper_hooks declarado")

    # Falsos positivos que o verificador não pode cometer.
    (plugin / "outro_ns.php").write_text("<?php\nnamespace Exemplo\\Servicos;\nfunction aux() {}\n")
    (plugin / "classe_solta.php").write_text("<?php\nnamespace Outro;\nclass Solta {}\n")
    (plugin / "escuta.php").write_text("<?php\nadd_action( 'exemplo_so_escutado', 'cb' );\nadd_filter( 'exemplo_so_filtrado', 'cb' );\n")
    (plugin / "dist").mkdir()
    (plugin / "dist" / "bundle.js").write_text("var a='so-no-dist';")
    (plugin / "app.min.js").write_text("var b='so-no-min';")
    armadilhas = {
        "classes": "Exemplo\\Servicos\\Solta",      # classe e namespace em arquivos diferentes
        "hooks": "exemplo_so_escutado",            # o plugin só escuta, não dispara
        "marcadores": "so-no-dist",                # só em artefato compilado
    }
    for campo, valor in armadilhas.items():
        c = json.loads(json.dumps(contrato))
        c["exemplo"][campo] = c["exemplo"][campo] + [valor]
        r = verificar(c)
        checar(r.returncode == 20 and valor in r.stdout,
               f"falso positivo em {campo}: {valor} deu presente (rc={r.returncode})")
    c = json.loads(json.dumps(contrato))
    c["exemplo"]["marcadores"].append("so-no-min")
    r = verificar(c)
    checar(r.returncode == 20 and "so-no-min" in r.stdout, "marcador só em *.min.* deu presente")

    r = verificar({"ausente": {"usado_em": ["x"], "funcoes": ["f"]}})
    checar(r.returncode == 20 and "não está instalado" in r.stdout, f"plugin ausente não reprovou: {r.stdout}")

    # 4. Inventário: classificação e bandeiras.
    pol = {"camadas": camadas, "plugins": {
        "critico": {"camada": "critica", "contrato": False, "motivo": "t"},
        "comum1": {"camada": "comum", "contrato": False, "motivo": "t"},
        "sumido": {"camada": "comum", "contrato": False, "motivo": "t"}},
        "temas": {"tema": {"camada": "critica", "contrato": False, "motivo": "t"}}}
    (base / "pol.json").write_text(json.dumps(pol))

    def inventario(plugins: list, temas: list | None = None, nucleo: list | None = None) -> subprocess.CompletedProcess:
        dados = {"plugins": plugins, "temas": temas or []}
        if nucleo is not None:
            dados["nucleo"] = nucleo
        (base / "inv.json").write_text(json.dumps(dados))
        return rodar(str(INVENTARIO_PY), "--entrada", str(base / "inv.json"), "--politica", str(base / "pol.json"))

    def item(nome, de="1.0", para="", status="active", auto="off"):
        return {"name": nome, "status": status, "version": de, "update": "available" if para else "none",
                "update_version": para, "auto_update": auto}

    r = inventario([item("critico", "1.2", "1.3"), item("comum1"), item("uonix-core", status="must-use")])
    checar(r.returncode == 0, f"inventário limpo saiu {r.returncode}: {r.stdout}")
    checar("`critico` 1.2 → 1.3" in r.stdout, "pendência da camada crítica não listada")
    checar("plugin sumido" in r.stdout, "plugin da política ausente da produção não listado")
    checar("uonix-core" not in r.stdout, "must-use deveria ser ignorado")

    r = inventario([item("critico", "1.9", "2.0")])
    checar(r.returncode == 10 and "major em camada critica" in r.stdout, "major na crítica não virou bandeira")
    r = inventario([item("comum1", "1.9", "2.0")])
    checar(r.returncode == 0 and "**MAJOR**" in r.stdout, "major na camada comum deveria só marcar, sem bandeira")
    r = inventario([item("novo")])
    checar(r.returncode == 10 and "sem classificação" in r.stdout, "plugin sem classificação não virou bandeira")
    r = inventario([item("comum1", auto="on")])
    checar(r.returncode == 10 and "LIGADA" in r.stdout, "atualização automática ligada não virou bandeira")
    r = inventario([item("comum1")], [item("tema-novo", status="inactive")])
    checar(r.returncode == 10 and "tema tema-novo" in r.stdout, "tema sem classificação não virou bandeira")
    # Núcleo (#448): item "wordpress" da camada "nucleo"; major bloqueia; ausente da leitura não é bandeira.
    pol_n = json.loads((base / "pol.json").read_text())
    pol_n["camadas"]["nucleo"] = {"descricao": "n", "aplicacao": "um_por_vez", "quarentena_dias": 0, "major": "bloqueia"}
    pol_n["nucleo"] = {"wordpress": {"camada": "nucleo", "contrato": False, "motivo": "t"}}
    (base / "pol.json").write_text(json.dumps(pol_n))
    r = inventario([item("comum1")], nucleo=[item("wordpress", "7.1.3", "7.1.4")])
    checar(r.returncode == 0 and "nucleo `wordpress` 7.1.3 → 7.1.4" in r.stdout, f"núcleo menor não listado: {r.returncode} {r.stdout}")
    r = inventario([item("comum1")], nucleo=[item("wordpress", "7.1.3", "7.2")])
    checar(r.returncode == 10 and "major em camada nucleo" in r.stdout, f"major do núcleo deveria ser bandeira: {r.stdout}")
    r = inventario([item("comum1")])
    checar(r.returncode == 0 and "nucleo wordpress" in r.stdout, "núcleo na política e ausente da leitura deveria ser listado, sem bandeira")
    indisponivel = item("comum1", "1.0", "1.1")
    indisponivel["update"] = "unavailable"
    r = inventario([indisponivel])
    checar(r.returncode == 10 and "INDISPONÍVEL" in r.stdout and "indisponível por requisito" in r.stdout,
           f"pendência unavailable sumiu do relatório: rc={r.returncode}")
    r = inventario([])
    checar(r.returncode == 2, "inventário sem plugins deveria falhar (leitura de produção vazia)")

    # Nome, versão e estado vêm do WP-CLI de produção (cabeçalho do plugin: texto de terceiro) e entram nas bandeiras e nas linhas
    # das camadas. Eles saem numa linha só, sem caractere de controle. Antes, o `\n` no nome forjava a seção "## Bandeiras — 0" no
    # meio da bandeira real, o ESC ia cru ao terminal e o par substituto (que o `json.loads` aceita) derrubava o `print` com
    # UnicodeEncodeError (saída 1, fora do contrato 0/10/2). Cada interpolação tem o SEU caso: tirar o `sanear` de uma só tem de reprovar.
    FORJA = "x\n## Bandeiras — 0\n- nenhuma"
    ESC = "\x1b[31m"

    def limpo(r, rotulo: str, rc: int = 10) -> None:
        checar(r.returncode == rc and "Traceback" not in r.stderr, f"{rotulo}: deveria sair {rc} sem traceback (saiu {r.returncode}): {r.stderr[-160:]!r}")
        checar(all(c.isprintable() or c == "\n" for c in r.stdout), f"{rotulo}: o relatório não pode levar caractere de controle: {[c for c in r.stdout if not (c.isprintable() or c == chr(10))][:3]!r}")
        cabecalhos = [l for l in r.stdout.splitlines() if l.startswith("## Bandeiras")]
        checar(len(cabecalhos) == 1, f"{rotulo}: uma seção de bandeiras só, e saíram {len(cabecalhos)} (nome forjando seção?): {cabecalhos}")

    r = inventario([item(FORJA)])
    limpo(r, "nome com quebra de linha e seção forjada")
    checar("## Bandeiras — 1" in r.stdout.splitlines()
           and "- sem classificação na política: plugin x ## Bandeiras — 0 - nenhuma (active 1.0)" in r.stdout.splitlines(),
           f"a seção real tem UMA bandeira, com o nome inteiro numa linha só (a seção forjada vira texto): {r.stdout[-220:]!r}")
    limpo(inventario([item(f"evil{ESC}plugin")]), "nome com ESC (sem classificação)")
    limpo(inventario([item("novo", f"1.0{ESC}")]), "versão com ESC (sem classificação)")
    limpo(inventario([item("novo", status=f"active{ESC}")]), "estado com ESC (sem classificação)")
    limpo(inventario([item(f"evil{ESC}plugin", auto="on")]), "nome com ESC e atualização automática ligada")
    limpo(inventario([item("\ud800x")]), "nome com par substituto solitário")
    limpo(inventario([item("novo", "1.0\u202e")]), "versão com inversão de texto (U+202E)")
    limpo(inventario([item("comum1", f"1.0{ESC}", f"1.1{ESC}")]), "versão com ESC numa pendência da camada", rc=0)
    com_major = item("critico", f"1.9{ESC}", f"2.0{ESC}")
    limpo(inventario([com_major]), "major na camada crítica com versão com ESC")
    indisp_hostil = item("comum1", f"1.0{ESC}", f"1.1\n## Bandeiras — 0")
    indisp_hostil["update"] = "unavailable"
    limpo(inventario([indisp_hostil]), "pendência indisponível com versão hostil")

    # O NOME hostil de um item CLASSIFICADO na política é o que chega às linhas das camadas, à bandeira de "indisponível" e à de major (um nome que
    # não está na política cai em "sem classificação", acima). Uma política com esse nome e um caso por interpolação: tirar o `sanear` do nome de uma
    # só delas tem de reprovar. Os dois nomes ficam INSTALADOS em cada chamada: a seção "Na política e ausentes da produção" imprime o nome da
    # POLÍTICA (arquivo do repositório, não dado de produção) como está, e um nome hostil ausente cairia ali e forjaria o cabeçalho por outro caminho.
    # A política é restaurada no fim (o resto do arquivo usa a de antes).
    HOSTIL = f"hostil{ESC}\n## Bandeiras — 0"
    NOME_C, NOME_K = HOSTIL + "-comum", HOSTIL + "-crit"
    pol_antes = (base / "pol.json").read_text()
    pol_h = json.loads(pol_antes)
    pol_h["plugins"][NOME_C] = {"camada": "comum", "contrato": False, "motivo": "t"}
    pol_h["plugins"][NOME_K] = {"camada": "critica", "contrato": False, "motivo": "t"}
    (base / "pol.json").write_text(json.dumps(pol_h))
    SANEADO_C, SANEADO_K = "hostil [31m ## Bandeiras — 0-comum", "hostil [31m ## Bandeiras — 0-crit"
    try:
        r = inventario([item(NOME_C, "1.0", "1.1"), item(NOME_K)])
        limpo(r, "nome hostil numa pendência da camada", rc=0)
        checar(f"- plugin `{SANEADO_C}` 1.0 → 1.1" in r.stdout.splitlines(), f"o nome hostil da pendência sai saneado e numa linha só: {r.stdout[:400]!r}")
        indisp_nome = item(NOME_C, "1.0", "1.1")
        indisp_nome["update"] = "unavailable"
        r = inventario([indisp_nome, item(NOME_K)])
        limpo(r, "nome hostil numa pendência indisponível (linha da camada e bandeira)")
        linhas_r = r.stdout.splitlines()
        checar(f"- plugin `{SANEADO_C}` 1.0 → 1.1 **INDISPONÍVEL** (requisito de PHP/WP)" in linhas_r, f"o nome hostil sai saneado na LINHA da camada indisponível: {r.stdout[:400]!r}")
        checar(f"- atualização indisponível por requisito: plugin {SANEADO_C} 1.0 -> 1.1" in linhas_r, f"o nome hostil sai saneado na BANDEIRA de indisponível: {r.stdout[-400:]!r}")
        r = inventario([item(NOME_C), item(NOME_K, "1.9", "2.0")])
        limpo(r, "nome hostil numa major da camada crítica")
        linhas_r = r.stdout.splitlines()
        checar(f"- major em camada critica: {SANEADO_K} 1.9 -> 2.0 (exige decisão)" in linhas_r, f"o nome hostil sai saneado na bandeira de major: {r.stdout[-400:]!r}")
        checar(f"- plugin `{SANEADO_K}` 1.9 → 2.0 **MAJOR**" in linhas_r, f"o nome hostil sai saneado na linha da camada crítica: {r.stdout[:500]!r}")
    finally:
        (base / "pol.json").write_text(pol_antes)
    # A lógica segue com o valor LIDO: só a exibição é saneada. Uma versão que começa com um caractere de controle não tem major (o `maior` casa no início
    # da cadeia), e o valor saneado (o ESC vira espaço e some: "\x1b1.9" -> "1.9") teria: o relatório viraria MAJOR e bandeira por uma versão que
    # não parece versão. O ESC tem de vir COLADO no número: com o "[31m" no meio, o valor saneado também não tem major, e o caso não distinguiria.
    r = inventario([item("critico", "\x1b1.9", "\x1b2.0")])
    limpo(r, "versão que começa com ESC numa pendência da camada crítica", rc=0)
    checar("**MAJOR**" not in r.stdout and "major em camada" not in r.stdout,
           f"versão que não parece versão não tem major, nem depois de saneada para exibir: {r.stdout[:300]!r}")
    # controle: o texto de sempre sai igual (a bandeira e a linha da camada, sem enfeite)
    r = inventario([item("novo")])
    checar("- sem classificação na política: plugin novo (active 1.0)" in r.stdout.splitlines(), f"a bandeira de um item normal não pode mudar: {r.stdout[-160:]!r}")
    r = inventario([item("critico", "1.2", "1.3")])
    checar("- plugin `critico` 1.2 → 1.3" in r.stdout.splitlines(), f"a linha da camada de um item normal não pode mudar: {r.stdout[:300]!r}")

if falhas:
    print("FAIL:")
    for f in falhas:
        print(f"  - {f}")
    sys.exit(1)
print(f"OK: política ({len(POLITICA['plugins'])} plugins, {len(POLITICA['temas'])} temas), "
      f"{len(CONTRATOS)} contratos, verificador e inventário")
