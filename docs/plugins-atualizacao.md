# Atualização de plugins, do tema pai e do núcleo do WordPress

Plugins, o tema pai (`kadence`) e o núcleo do WordPress de produção são atualizados por uma esteira, e não pelo painel nem pela atualização automática do WordPress. A esteira ensaia no ambiente local, trava as versões ensaiadas num lock, faz backup e aplica em produção com restauração automática se algo falhar. O desenho original está na issue #393.

## Como rodar, em resumo

Tudo roda no **seu Mac**, com `scripts/plugins/atualizar.sh`. Os três passos abaixo exigem a **janela SSH da Locaweb aberta** (no painel da hospedagem, em Configurações → Segurança → Habilitar, segundo a página de ajuda da Locaweb; vale 3 h). Com a janela fechada, o comando pendura e é cortado por tempo.

O preparo de uma sessão de navegador exclusiva e a habilitação limitada por ciclo estão em [Abertura da janela SSH](plugins-ssh-painel.md). A CLI exige autorização do recurso/ciclo, confirmação do painel após recarga e sonda autenticada; não fecha nem renova janela preexistente. Sua instalação não autoriza sobrescrita local, atualização de plugins ou integração automática do cron sem as provas descritas no guia.

| # | Comando | O que faz | Muda algo? |
|---|---|---|---|
| 1 | `atualizar.sh inventario` | Lê produção, lista o que tem atualização, por camada, e acusa **deriva** de versão. | Não (só com `--aceitar-deriva`, que grava na pasta de saídas local) |
| 2 | `atualizar.sh ensaiar` | Clona produção para o local, atualiza lá, confere o site e grava um **lock** se ficar verde. | Só o local |
| 3 | `atualizar.sh aplicar-producao --lock=… --confirmacao=…` | Aplica em produção as versões exatas do lock. | **Produção** |
| — | `atualizar.sh deriva-publica` | Alarme de deriva **sem SSH**, por duas páginas públicas. Não é prova. | Não |
| — | `atualizar.sh estado-producao` | Mostra manutenção, job vivo e fim do log. Use depois de qualquer queda. | Não |

O ciclo, na prática:

```bash
# 1. O que há para atualizar?
bash scripts/plugins/atualizar.sh inventario

# 2. Ensaiar no local (leva alguns minutos; clona produção). Termina com "Resultado: verde" e um lock.
bash scripts/plugins/atualizar.sh ensaiar

# 3. Aplicar. O primeiro comando só valida o lock e imprime a frase de confirmação:
bash scripts/plugins/atualizar.sh aplicar-producao --lock=tmp/plugins/ensaio-<data>/lock.json
bash scripts/plugins/atualizar.sh aplicar-producao --lock=tmp/plugins/ensaio-<data>/lock.json --confirmacao='ATUALIZAR PROD <sha12>'
```

Ao fim da aplicação, a esteira envia o relatório por e-mail (veja "Relatório por e-mail"). O lock vale 72 h.

**Se a conexão cair no meio da aplicação (saída 40): não rode de novo.** O job continua no servidor. Rode `estado-producao` e leia o resultado.

### Antes de rodar

- **Ambiente local no ar, só para o `ensaiar`** (o `inventario` e o `aplicar-producao` não usam o local): `podman-compose -p uonix-local -f local/compose.yml up -d`; o site fica em `http://localhost:8080`. Para recriar o local do zero, veja `local/README.md`.
- **`.env` do checkout principal** com as variáveis de produção: `LOCAWEB_DOCUMENT_ROOT`, `LOCAWEB_ACCOUNT_ROOT`, `LOCAWEB_PHP_BIN`, `LOCAWEB_WP_BIN`, `LOCAWEB_SSH_PASSWORD_FILE` e `LOCAWEB_SSH_KNOWN_HOSTS_FILE`, além das `RELATORIO_*` do e-mail (tabela mais abaixo). O `.env` não é versionado.
- **De onde rodar.** Os scripts de `scripts/plugins/` só existem no `master`. Se o checkout principal estiver no branch `local` e atrás do `master`, rode de uma worktree do `origin/master`; o `atualizar.sh` acha sozinho o checkout principal (pelo `git --git-common-dir`) e usa o `.env`, o `local/wp-content` e a pasta `tmp/plugins/` de lá. Para forçar outro, use `UONIX_CHECKOUT_PRINCIPAL=<caminho>`:

  ```bash
  git worktree add --detach .claude/worktrees/esteira origin/master
  bash .claude/worktrees/esteira/scripts/plugins/atualizar.sh inventario
  git worktree remove .claude/worktrees/esteira   # ao terminar
  ```
- **Python 3** (os scripts rodam no 3.9 e no 3.14; o código usa `:=`, então não serve o 3.7), `podman` (o ensaio fala com os contêineres do local) e `rsync` (o clone). O `shellcheck` só é preciso para rodar os testes.
- **Jornada vital do ensaio:** Node 22+, Chrome/Chromium e Mailpit em `http://localhost:8025`. Ausência de qualquer dependência bloqueia o lock; não pula o teste. Veja [Jornada vital local](plugins-jornada-vital.md) para o contrato, isolamento, evidências e limites.

### O que a esteira cobre, e o que não cobre

| Cobre | Não cobre (por decisão) |
|---|---|
| Plugins (camadas `critica`, `acoplada`, `comum`) | Plugins `decisao_pendente` e código próprio (`kadence-child`, mu-plugins): só por deploy |
| O tema pai `kadence` | **Agendamento**: a janela SSH da Locaweb só abre por clique no painel, então cada ciclo é manual |
| O núcleo do WordPress (só versão da mesma série x.y; série nova exige `--aceitar-major=wordpress`) | Plugin `fluent-smtp`: o código dele não carrega no ensaio local e precisa ser ensaiado à parte |

Opções úteis do `ensaiar`: `--reusar-clone` (reaproveita o clone de até 24 h), `--aceitar-major=a,b` e `--dispensar-quarentena=a,b`. A lista completa de comandos e opções está em `bash scripts/plugins/atualizar.sh` (sem argumentos).

## Temas (#445)

O tema pai `kadence` (camada crítica) passa pela mesma esteira, na mesma ordem e com a mesma quarentena de 7 dias. Diferenças:

- O job usa `wp theme update/get` e guarda a pasta em `wp-content/themes/<slug>` como `tema-<slug>.tar.gz`. A linha da lista do job ganhou o 5º campo, `tipo` (`plugin` ou `tema`); sem ele vale `plugin`.
- A API de temas do wordpress.org dá versão e data (a quarentena funciona), mas **não traz changelog**. O tema fica sem "novidades" no e-mail, que aponta para `wordpress.org/themes/<slug>/`. Na chave do mapa da API o tema leva o prefixo `tema:`, porque plugin e tema podem ter o mesmo slug.
- `kadence-child` (camada `propria`) e `twentytwentythree` (`decisao_pendente`) nunca são aplicados.
- Restaurar o tema ativo move a pasta atual para `descartado-<slug>` e devolve a do tar, como nos plugins. O smoke roda em seguida.

## Núcleo do WordPress (#448)

O núcleo (`wordpress`, item único da camada `nucleo`) passa pela mesma esteira, sempre **por último** e sozinho.

- **Leitura:** `wp core version` e `wp core check-update` entram na mesma conexão SSH do inventário. Das ofertas vale a **mais nova da mesma série x.y** (7.1.3 → 7.1.5); só sem nenhuma, a de série nova (7.2), que fica **bloqueada** (`--aceitar-major=wordpress`). A série é calculada das versões, não do `update_type` do WP-CLI.
- **Sem quarentena:** nem a API de plugins nem a de temas conhecem o núcleo, então não há data de lançamento. O WordPress já aplica sozinho as versões menores de segurança; esta via existe para que a aplicação passe por ensaio, backup e smoke.
- **Ensaio:** o núcleo local é igualado ao de produção (`wp core download --force --skip-content`), depois atualizado com `wp core update --version=<lock> --locale=<do site>`, `wp core update-db` e `wp core verify-checksums`. O smoke ganhou o check "núcleo: arquivos íntegros (checksums)".
- **Job de produção:** o backup é `nucleo-wordpress.tar.gz` com `wp-admin/`, `wp-includes/` e os arquivos do núcleo na raiz. **Nunca** leva `wp-config.php`, `.htaccess` nem `wp-content/`. A restauração devolve só esses caminhos e move o que estava no lugar para `descartado-wordpress`. A atualização usa `--locale` do site (sem ele, um site pt_BR viraria en_US).
- **O banco não volta:** `update-db` não é desfeito pela restauração. O dump do deploy (`db-prod-<data>.sql.gz`) cobre isso.
- **E-mail:** o núcleo aparece como "WordPress" e aponta para `wordpress.org/news/category/releases/`.

## Regra de ouro

**O que vai para produção é exatamente o que foi ensaiado no local.** Atualiza-se para a versão ensaiada (`--version=<v>`), nunca "para a última".

Por isso, desde 2026-10-05, a atualização automática está **desligada** em todos os plugins e temas de produção. O `inventario` reprova (bandeira) se alguma voltar a ser ligada.

Desligar o interruptor **não bastou**: em 2026-12-10 o WooCommerce de produção foi de 11.3.1 para 11.3.2 sozinho, por uma atualização automática do próprio WordPress (o log do `fluent-smtp` registra o e-mail "Alguns plugins foram atualizados automaticamente"), com `auto_update=off` em todos os itens e sem ensaio. A causa não foi provada; a hipótese é que a resposta da API do wordpress.org marca a versão como atualização forçada, e isso não passa pelo interruptor do painel. Por isso o `inventario` não confia no interruptor e também compara cada versão com o que a última aplicação deixou em produção: [deriva de versão](#deriva-de-versão).

## Inventário de produção (só leitura)

Requer a janela SSH da Locaweb aberta. Rode do checkout principal, que tem o `.env`:

```bash
bash scripts/plugins/atualizar.sh inventario
```

O comando faz uma única conexão SSH, cortada em 150 s (`UONIX_PLUGINS_LIMITE_SSH`) se a janela estiver fechada. Ele salva o JSON lido em `tmp/plugins/` e imprime, por camada, o que tem atualização pendente.

| Saída | Significado |
|---|---|
| `0` | Nenhuma bandeira. |
| `10` | Há bandeira: versão major na camada crítica, plugin ou tema sem classificação, atualização automática ligada, versão nova indisponível por exigir PHP ou WordPress acima do site, ou [deriva de versão](#deriva-de-versão). |
| `1`/`2` | A leitura falhou. Quando a saída de produção vem incompleta, ela fica guardada em `tmp/plugins/*.bruto.txt`. |

Para reclassificar um JSON já salvo, sem conectar: `atualizar.sh inventario --entrada=tmp/plugins/<arquivo>.json`.

A mesma conexão lê, além das versões, o **ambiente** de produção (PHP, WP-CLI e MariaDB, por `wp eval`) e o **manifesto** do código gerenciado (`sha256` de cada arquivo de `themes/kadence-child` e `mu-plugins`). O `ler_saida.py` os separa pelos marcadores `@@AMBIENTE`, `@@MANIFESTO` e `@@MANIFESTO_TOTAL`, e o inventário vai para o ensaio com eles em `producao`. O total é impresso **depois** da última linha: se a conexão cortar no meio, o total não chega ou não bate, e o manifesto é descartado sem derrubar o inventário (vira `producao.erro`). As linhas são contadas como o servidor as conta, só pela quebra de linha (`\n`, ou `\r\n` de um terminal): um nome de arquivo com outro separador de linha do Python (U+2028, NEL, `\x0b`) não parte a linha nem faz o total deixar de bater. O inventário é gravado em ASCII (o que não é ASCII sai escapado e volta idêntico), então o mesmo arquivo vale em qualquer locale de quem o lê depois; a saída bruta de uma leitura recusada fica em `<inventário>.bruto.txt`, byte a byte como chegou. Nada é gravado em produção.

### Deriva de versão

A **linha de base** é o que a esteira sabe que está em produção, item a item: o que a última aplicação deixou (as linhas `@@VERSAO` do bloco final do `aplicar-plugins-<carimbo>.log`, que só valem se o log tem `@@STATUS=`, sem slug repetido e sem versão `?`) e o que foi aceito depois (`deriva-aceita.json`, na pasta de saídas). Vale o mais recente, item a item. O `inventario` acusa **deriva** quando a versão instalada é outra:

```text
- deriva: plugin woocommerce esperado 11.3.1, atual 11.3.2 (aplicação plugins-20261126-011733)
  Se é o estado que você quer em produção: atualizar.sh inventario --aceitar-deriva=woocommerce
```

A deriva é bandeira (saída `10`). Fora dela: o código próprio (camada `propria`, o tema filho: o deploy o publica, a esteira não o aplica e ele não tem linha de base), `must-use` e `drop-in`, e o item sem leitura de versão. **Item que a esteira nunca aplicou não tem linha de base** e não pode derivar; o relatório o lista, e `--aceitar-deriva=@sem-base` adota a versão de hoje como base de todos de uma vez (nunca mexe em item que já tem base). Silêncio não é verde: sem nenhuma aplicação nem aceite lido, ou com base mas sem nenhum item comparável (versão ilegível, inventário de outro lugar), o relatório traz um `AVISO` dizendo que nada foi comparado, para que "nenhuma deriva" não seja lida como saúde. Um inventário que não é JSON legível ou que não tem o formato esperado (nome, estado, `update`, `update_version` ou `auto_update` com tipo errado) sai `2` com mensagem; uma `version` que não é texto é leitura incompleta: o item não é comparado nem adotado.

O que a base **não** aceita como evidência, e vira `AVISO` no relatório (e na saída do `--aceitar-deriva`) em vez de valer: log de aplicação ou aceite com data à frente do relógio (folga de 10 minutos; um deles venceria toda aplicação seguinte e travaria a deriva num valor que ninguém conferiu), log ou arquivo de aceites que não é arquivo regular (um FIFO travaria a leitura) ou passa de 2 MB, pasta de saídas ou subpasta que não se lê (permissão, disco: o que há nela não conta, e um aviso só diz quantas e quais; sem o aviso, "nenhuma aplicação" pareceria saúde), e, no log do formato anterior ao #430 (a versão sai de texto livre, com a saída de hooks de terceiros), o item cujo nome ou versão não parece nome ou versão. Dois `--aceitar-deriva` ao mesmo tempo não se atropelam: o arquivo de aceites é lido, somado e gravado sob um `flock` (`.deriva-aceita.lock`, ao lado dele, que o kernel solta se o processo morre). Se a pasta de saídas não dá para usar (só leitura, dono errado, o caminho é um arquivo), o `--aceitar-deriva` sai `2` com `ERRO: a pasta de saídas não pôde ser usada` e o motivo, sem traceback; o que já estava gravado fica como estava. Ao contrário, quando o `--aceitar-deriva` grava, o arquivo é reescrito só com as entradas válidas: o aceite que a leitura ignorou (data no futuro, entrada inválida, arquivo ilegível) **sai do arquivo**, e a saída diz `removido do arquivo ao regravá-lo` em vez de só `ignorado`. A data do aceite só vale em dígitos ASCII (`2026-12-15T10:00:00Z`).

`--aceitar-deriva=a,b` move a linha de base de cada item para a versão que produção tem **agora**. Aceitar vem antes do relatório: na mesma chamada a deriva já não aparece. É tudo ou nada para os itens pedidos pelo nome: um que não existe no inventário, que é código próprio ou com versão ilegível recusa a chamada inteira (saída `2`) sem gravar nada. `@sem-base` é diferente: ele pula o item de nome ou versão ilegível, diz quais pulou e adota os demais. Use só depois de conferir que esse é o estado que você quer em produção: aceitar uma subida que ninguém ensaiou é decisão sua, e fica registrada com data e a versão de antes.

Sem a janela SSH: `atualizar.sh deriva-publica` faz dois GET anônimos (`/` e `/cotacao/`) e compara o que o site mostra com a linha de base: o `?ver=` dos ativos de `woocommerce`, `megamenu`, `kadence-blocks`, `fluentform`, `woocommerce-products-filter` e do tema `kadence`, e o `<meta generator>` do WordPress e do Site Kit. Saída `0` sem alarme, `10` com alarme, `2` se uma página não pôde ser lida (conexão, status de erro, resposta que não é HTTP, que chegou menor que o tamanho prometido ou que veio vazia, sem corpo; com uma página a menos não há comparação) **ou se nenhum item pôde ser comparado**: o site não mostrou nenhuma versão reconhecível, ou nenhum dos itens que ele mostra tem linha de base. Silêncio não é verde, e o relatório diz qual dos dois casos foi. A busca só segue redirecionamento para `http` e `https`, e nunca de `https` para `http` (o site faz o contrário: `http://` responde 301 para `https://`), e o leitor é linear no tamanho da página (a página é dado não confiável). O `--timeout` vale por operação de socket, não como prazo total da busca (#496), e só aceita um número maior que 0 e até 3600 (`inf`, `nan`, `0` e negativo saem `2`, antes de abrir conexão). **É alarme, não prova**: cobre 8 dos itens, uma página em cache pode mostrar a versão anterior, e quem confirma é o inventário. **Ambiguidade não alarma**: se uma página mostra 11.3.1 (cache) e a outra 11.3.2 para o mesmo item, o relatório diz "não é sinal" e a saída pode ser `0` com os demais itens conferindo; hoje (13/12) nenhum item está ambíguo, mas leia a linha de ambiguidade do relatório antes de concluir que não há deriva. Ficam de fora, de propósito, o `woocommerce-products-slider` (o `?ver=` dele é a versão do WordPress) e o `woo-rfq-for-woocommerce` (o mu-plugin 32 troca o `?ver=` por um carimbo); o `Stable tag` do `readme.txt` também não prova versão. Item novo só entra na lista (`versao_publica.py`) depois de medido contra o WP-CLI de produção.

## Ensaio local — muta só o ambiente local

Requer a janela SSH aberta (para o inventário e o clone) e o ambiente local no ar. Rode do checkout principal:

```bash
bash scripts/plugins/atualizar.sh ensaiar
```

O comando faz, nesta ordem:

1. **Inventário** de produção, que é só leitura.
2. **Plano** (`plano.py`): para cada pendência, decide se entra e em que ordem, ou por que fica de fora. Fica de fora:
   - versão lançada há menos dias que a quarentena da camada;
   - major na camada crítica;
   - camada `decisao_pendente` ou `propria`;
   - versão que exige PHP ou WordPress acima do site.

   A quarentena é **dispensada quando o changelog do intervalo cita correção de segurança**. Precisa ser correção:
   - "security" diante de recurso ("security settings page", "Security: new settings tab") não conta;
   - classe **forte** (SQL/object injection, privilege escalation, arbitrary file…, cross-site scripting/request forgery por extenso) e CVE contam sozinhos;
   - classe **fraca** (XSS, CSRF, SSRF, open redirect, vulnerability) conta com verbo de correção ("Fixed", "prevent", "sanitize", "escape", "protect against"…), qualificador de aviso ("Stored XSS", "Authenticated … Cross-Site Scripting", "Potential XSS") ou na forma "XSS vulnerability", e não diante de nome de recurso ("XSS filter toggle", "CSRF token"), salvo se a linha falar em bypass, exploit ou attack. A data e o changelog vêm da API do wordpress.org.
3. **Clone `prod → local`.** Com `--reusar-clone`, reaproveita um clone desta esteira de menos de 24 h que **nenhum ensaio tocou** (`tmp/plugins/ultimo-clone.json`). O marcador é apagado antes da primeira jornada vital, que já cria registros; depois das atualizações o banco local também pode estar migrado. Um novo ensaio precisa partir novamente do estado de produção.
4. **Alinhamento:** versões e ativação do local iguais às de produção. O clone exclui alguns plugins e preserva a lista de ativos do destino. Plugins das camadas `decisao_pendente` e `propria` não são alinhados por versão. Um item **ativo em produção e ausente no local** reprova o ensaio (saída 30), mesmo nessas camadas: o smoke rodaria sem ele, por exemplo com outro tema. O `fluent-smtp` fica inativo no local, que usa o Mailpit. Por isso ele **nunca entra no lock**: o código dele não carrega no ensaio e precisa ser ensaiado à parte.
5. **Backup** do banco local por `mariadb-dump`, validado pelo número de tabelas e pela linha `Dump completed`.
6. **Smoke antes**, como linha de base, e **jornada vital real obrigatória**: navegador conclui uma cotação e confere orçamento persistido, lead Form 4 e notificações no Mailpit. Qualquer falha vital, inclusive pré-existente, reprova sem lock. Depois, a atualização para as **versões exatas** do plano:
   - lote (acoplada e comum) primeiro;
   - a camada crítica um por vez, com o WooCommerce por último;
   - `wp wc update` depois do WooCommerce;
   - contratos estáticos do que mudou, smoke e jornada vital depois de cada etapa concluída; falha vital, dependência ausente, prova incompleta ou limpeza incompleta bloqueiam o lock.
7. **Lock** (`lock.json`), gravado **só quando tudo fica verde**, com as versões que a entrega 3 vai aplicar em produção.

**WP-CLI fixo.** O ensaio roda o WP-CLI de uma release fixada no código (`WPCLI_VERSAO`, `WPCLI_SHA512` e `WPCLI_URL`, em `ensaio.py`). O phar existente é conferido pelo sha512; se não bater, é baixado para um arquivo novo, conferido de novo e só então substitui o antigo (se o baixado não bater, é apagado e o ensaio sai `30`). O download é só `https`, também nos redirecionamentos, com teto de 50 MB e de 240 s; o arquivo novo (`.novo`) é apagado em qualquer saída (download que falha, hash que não bate, `mv` que falha), e a sobra de uma queda anterior é apagada mesmo quando o phar de uso já é o fixado. A versão vai para o lock (`wpcli_local`). Antes, o ensaio baixava o "último" phar e conferia o hash contra um `.sha512` publicado no mesmo lugar, que acompanha qualquer troca; assim o WP-CLI foi de 2.12.0 para 3.0.1 sem aviso e sem que o ensaio dissesse. **Para trocar a versão:** altere as três constantes (`WPCLI_VERSAO`, `WPCLI_SHA512` e, se o padrão da URL mudar, `WPCLI_URL`) e obtenha o sha512 de uma fonte independente do arquivo baixado: o `.sha512` que a release publica, ou o `sha512sum` de um phar que você baixou e conferiu por outro caminho. O teste (`test-plugins-ensaio.py`) cobre o fluxo, e o ensaio seguinte mostra `WP-CLI: <versão>` no relatório.

**Fidelidade com produção** (`fidelidade.py`). O ensaio só vale para o que produção de fato roda. Em 2026-11-25 o WooCommerce 11.3.1 passou na jornada porque o mu-plugin 34 do master estava no ensaio e ainda não estava em produção; a diferença só apareceu na leitura manual do log. Agora o ensaio mede o manifesto do código gerenciado **servido pelo contêiner** (o que o `compose.yml` monta em `/var/www/html/wp-content`, e não o repositório) logo depois do alinhamento e de novo no fim; se mudou no meio, sai `20`. O escopo é o mesmo do deploy (`prepare-deploy-bundle.sh`): o tema `kadence-child`, `mu-plugins/uonix-core.php` e `mu-plugins/uonix-*/`, sem `uonix-local`, `.DS_Store` nem `._*`. O resultado entra no lock (campo `fidelidade`, selado pelo sha256) e no relatório do ensaio:

- `código gerenciado igual ao de produção`: tudo certo;
- `DIVERGE`: o ensaio exercitou código diferente do de produção, com os nomes dos arquivos (falta em produção, conteúdo diferente, só existe em produção) e o aviso para publicar o master por deploy. **Não reprova o ensaio**: o deploy pendente pode sair antes da aplicação;
- `NÃO CONFERIDA`: a leitura não trouxe o manifesto (inventário anterior ao P0-2, ou cortado).

O **ambiente** (PHP, WP-CLI e MariaDB, comparados só pela série `x.y`) é só aviso: ambiente que não pôde ser lido, de um lado ou do outro, não apaga a comparação do código.

Tudo fica em `tmp/plugins/ensaio-<data>/`: inventário, plano, backup, smokes, relatório e lock. A jornada acrescenta `jornada-antes.json`, `jornada-etapa-N.json` e subpastas homônimas com `relatorio.json` e `cotacao.png`; falhas também geram `jornada-falha.json`. Só os dados sintéticos exclusivos do teste são removidos; não se limpa o banco ou a caixa Mailpit globalmente.

| Saída | Significado |
|---|---|
| `0` | Verde, com o lock gravado, ou nada a ensaiar. |
| `20` | Regressão: um check verde na linha de base ficou vermelho ou sumiu. Também sai assim com jornada vital reprovada (mesmo na baseline), prova/limpeza incompleta, contrato quebrado, atualização que falhou ou instalou versão diferente da do plano, ou erro durante uma etapa. O relatório diz em qual etapa. |
| `30` | Falha de preparação: clone, alinhamento, backup ou WP-CLI. Nada foi atualizado. |

Opções: `--aceitar-major=a,b`, `--dispensar-quarentena=a,b`, `--reusar-clone`, `--entrada=<inventário salvo>`.

### O que o smoke confere

A lista sai de `ensaio.py`, na função `smoke()`:

- **Páginas:** home, blog, serviços, produtos, cotação, sitemap, REST, login, um produto, um post e uma página de serviço (do Pods). Cada uma precisa responder 200, sem erro fatal.
- **Megamenu:** itens e widgets nas colunas.
- **SEO:** `meta description` e `ld+json`.
- **Tema:** o CSS global do `kadence`, a classe `wp-theme-kadence` e a `wp-child-theme-kadence-child` no `<body>`, e o rodapé `#colophon`. Medidos com o `kadence-child` ativo (1 de cada) e com o `twentytwentythree` no lugar (0 de cada).
- **Cotação:** adicionar um produto pela Store API.
- **Gate vital separado do smoke:** finalizar a cotação pelo navegador real, conferir orçamento, Form 4 e notificações capturadas. Falha anterior não é tolerada aqui. A captura no Mailpit não comprova entrega SMTP de produção, antispam real ou integrações CRM/newsletter; veja [contrato e limites](plugins-jornada-vital.md).
- **Contratos em execução:** post type `servicos` e rotas da Store API.
- **WooCommerce:** banco migrado.
- **Log:** nenhum `PHP Fatal` novo no `debug.log`.

Cada marcador foi **medido desligando o plugin** no local, e o check precisa ficar vermelho nesse caso. Exemplo: o texto `mega-menu-item` sozinho não serve, porque o nosso CSS inline o repete. Sem o Max Mega Menu, sobravam 71 ocorrências. Ao mudar um marcador, repita a medição.

O WP-CLI do ensaio roda dentro do container do site, no mesmo PHP que serve as páginas, a partir do `wp-cli.phar` da release fixada no código (`WPCLI_VERSAO`), conferido pelo sha512 que também está no código.

## Aplicação em produção

Requer a janela SSH aberta. Rode do checkout principal, com o lock de um ensaio verde de no máximo 72 h:

```bash
bash scripts/plugins/atualizar.sh aplicar-producao --lock=tmp/plugins/ensaio-<data>/lock.json
```

Sem `--confirmacao`, o comando só valida o lock e mostra a frase exata. Ela inclui o sha256 curto do lock, e é preciso repeti-la:

```bash
bash scripts/plugins/atualizar.sh aplicar-producao --lock=tmp/plugins/ensaio-<data>/lock.json --confirmacao='ATUALIZAR PROD <sha12>'
```

O comando faz, nesta ordem:

1. **Validação do lock** (`lock.py`). O lock é recusado se o sha256 não conferir, se o resultado não for verde, se tiver mais de 72 h (`UONIX_PLUGINS_LOCK_MAX_HORAS`), se tiver algum item cujo código não carrega no local ou se tiver um slug inválido. Plugin e tema são aceitos (campo `tipo` do item); qualquer outro tipo é recusado. Plugin e tema são aceitos (`tipo` do item); outro tipo é recusado.
2. **Sonda da janela SSH**, com corte em 30 s. Janela fechada pendura em silêncio; aqui ela falha rápido. A mesma conexão lê o manifesto do código gerenciado de produção (só leitura).
3. **Conferência da fidelidade** (`fidelidade.py conferir`), **antes do backup**: recusar aqui não custa nada. O manifesto lido agora tem de ser o que o ensaio exercitou. Divergência sai `30`, com `Nada foi alterado.` e o motivo:
   - `o ensaio exercitou código gerenciado que produção ainda não tem (…)`: falta o deploy; publique o master e rode de novo (o lock segue válido até vencer);
   - `o código gerenciado de produção mudou desde o ensaio`: produção mudou depois do ensaio; refaça o ensaio;
   - `não consegui ler o manifesto`: o manifesto não pôde ser lido por inteiro, e **não é janela fechada**. O texto da recusa diz qual das causas: a conexão cortou antes do total (`o servidor não informou o total…`) ou o total não bate com as linhas; uma linha que não é de manifesto (o `find` ou o `sha256sum` reclamou, por exemplo `Permission denied` num arquivo ou pasta que o usuário do SSH não lê, **mesmo fora do escopo gerenciado**: a listagem cobre todo o `mu-plugins`); a resposta não é UTF-8; o nome de um arquivo gerenciado tem caractere de controle ou passa de 200 caracteres; ou o manifesto não traz nenhum arquivo gerenciado. A conexão do `aplicar-producao` e a do `inventario` leem o mesmo manifesto.

   Se o ensaio tinha achado divergência e o deploy saiu depois, a conferência passa e diz `o deploy que faltava no dia do ensaio já foi feito`. Lock anterior ao P0-2 (sem o campo) segue com `AVISO`.
4. **Backup do banco** de produção (`backup-remote-database.sh`), sob cão de guarda.
5. **Job remoto** (`remoto-aplicar.sh`). Ele é enviado ao servidor e roda **desacoplado da conexão** (`nohup`, com log e status em `_uonix-deploy-backups/plugins-<data>/`):
   - **preflight:** produção precisa estar nas versões "de" do lock; se divergir, sai 30 sem alterar nada;
   - backup das pastas dos plugins e dos temas (`plugin-<slug>.tar.gz` e `tema-<slug>.tar.gz`); o `tar` que sai com 1 (arquivo mudou durante a leitura, comum com o site vivo) é repetido até 3 vezes, 5 s entre elas (`TAR_TENTATIVAS`, `TAR_ESPERA`), e um erro de verdade (2 ou mais) aborta na hora; o arquivo gerado precisa ser legível (`tar -tzf`);
   - modo de manutenção e atualização em **etapas**: os plugins fora da camada crítica formam um lote, e cada crítico é uma etapa sozinho; a versão instalada é conferida, e o `wp wc update` também;
   - smoke depois de cada etapa e depois da limpeza de cache.

   **Se uma etapa falhar:**
   1. os plugins **dela** são restaurados, sem apagar nada; a pasta quebrada vai para `descartado-<slug>` no backup;
   2. se o site seguir vermelho, **tudo o que foi aplicado nesta execução** é restaurado, em ordem reversa.

   Os plugins de etapas anteriores que passaram no smoke ficam aplicados.

   **A restauração devolve as pastas, não o banco.** Migrações de banco (`wp wc update`, upgrades de plugin) não são desfeitas. Se for preciso voltar o banco, o dump está em `_uonix-deploy-backups/plugins-<data>/db-prod-<data>.sql.gz`. Restaurar esse dump desfaz também o que foi gravado depois dele, como solicitações de orçamento, e por isso é uma decisão manual.
6. **Smoke de produção** do Mac (`smoke_producao.py`), só leitura, com os mesmos marcadores do ensaio e as páginas extras do ensaio (produto, post, serviço).
7. **Registro** em `aplicacao-<backup>.json`, ao lado do lock, com o log do job em `aplicar-<backup>.log`.
8. **Relatório por e-mail** (`relatorio_email.py`), veja abaixo. Ele roda em toda saída que chegou ao job (0, 20, 30 do preflight, 40 e 50) e **nunca muda a saída**: se o envio falhar, só aparece um aviso com o comando para reenviar.

Aplicar o mesmo lock duas vezes é seguro: na segunda vez, produção já está nas versões "para", o preflight detecta drift e nada muda.

| Saída | Significado |
|---|---|
| `0` | Aplicado, com o smoke do job e o smoke de produção do Mac verdes. |
| `20` | Parou numa etapa, restaurou, e o site ficou **verde** de novo, nos dois smokes. |
| `30` | Recusado sem alterar nada: lock, confirmação, janela, código gerenciado de produção diferente do ensaio, backup, drift ou site já falhando antes. |
| `40` | O job não terminou normalmente: a conexão caiu ou ele foi interrompido por sinal. **Não reexecute:** rode `estado-producao`. |
| `50` | **Intervenção necessária:** uma restauração falhou, o site seguiu vermelho depois de restaurar tudo, ou o smoke do Mac ficou vermelho depois de o job dizer que estava verde. Os caminhos do backup são impressos. |

O smoke de produção do Mac roda depois de **toda** execução que mudou produção (0, 20 e 50). Ele é a segunda opinião e não depende de o job ter avaliado certo.

Se o job receber TERM, INT ou HUP, ele desliga a manutenção e grava o status 143, que o Mac reporta como 40. **SIGKILL não pode ser tratado**, e o matador de processos da hospedagem compartilhada usa SIGKILL. Nesse caso o status fica ausente e o `.maintenance` pode ficar no lugar; o WordPress o ignora depois de 10 minutos. `estado-producao` mostra as duas coisas.

### Relatório por e-mail

**Versões finais e lock (#430, #431).** O job imprime uma linha `@@VERSAO <slug> <versão>` por item no fim; a versão passa por regex no servidor e vira `?` se não casar (um Warning do PHP no stdout do WP-CLI não vira "versão"). O relatório lê só essas linhas, **depois da última `== versões finais`** (o stdout de um plugin, antes disso, não vale), e **só se o log tiver uma linha `@@STATUS=<n>`**, isto é, se o job terminou; um slug repetido invalida a leitura inteira: numa conexão cortada, uma versão pela metade (`3.8` de `3.8.1`) não vira "mantido". Logs já gravados, no formato antigo, seguem lidos pelo bloco `== versões finais`. O registro `aplicacao-<backup>.json` guarda o caminho absoluto do lock aplicado (`lock`), e o relatório lê esse lock; um lock com `sha256` diferente do `lock_sha12` do registro é de outro ciclo e não vale. O envio tem limite total (`UONIX_RELATORIO_LIMITE`, 90 s), e o Ctrl-C do operador durante o envio não troca a saída final do `aplicar-producao`.

Ao fim da aplicação, sai um e-mail de `cassio@ksio.dev`, assinado por Cassio Lima (ksiodev). O destino depende do resultado:

- **Cliente** (`RELATORIO_PARA`): só quando tudo deu certo, isto é, saída 0, todo plugin confirmado na versão nova e smoke de produção todo verde. O e-mail é pessoal e não menciona automação.
- **Técnico** (`RELATORIO_PARA_TECNICO`, padrão `uonix@ksio.dev`): em **qualquer** outro caso, inclusive saída 0 com ressalva. O cliente não é notificado. O e-mail técnico traz os motivos, a versão de cada item, o registro, os comandos de diagnóstico e restauração e as últimas 120 linhas do log do job.

O e-mail do cliente segue a linguagem visual do ksio.dev: fundo `#080d12`, ciano `#00c9eb` e o símbolo `<K>`. O símbolo vai como PNG inline (`scripts/plugins/marca/ksio-mark.png`, gerado com `rsvg-convert -w 171` a partir de `assets/brand/ksio-mark.svg` do site), porque SVG não aparece no Gmail nem no Outlook. Cada plugin tem o nome ligado à página oficial no wordpress.org (só quando a API respondeu, então plugin pago fica sem link) e as novidades da versão nova, até 8 itens, com link para o changelog completo. A seção "Quarentena" explica ao cliente o prazo de observação das versões novas (lido do motivo do plano) e quando cada item entra; os outros motivos do plano são internos e ficam no relatório técnico.

O relatório do cliente traz:
- o resultado;
- cada plugin, com nome comercial e função, e a versão de antes e a que ficou instalada;
- as correções de segurança e as notas do fabricante;
- o smoke de produção, com os pontos que falharam;
- o que ficou para o próximo ciclo;
- o backup.

A versão "depois" é a que o WP-CLI de produção leu no fim do job (as linhas `@@VERSAO` depois da última `== versões finais` do log), nunca a do plano. Sem log, ela aparece como "não confirmada". A prévia HTML fica em `relatorio-<backup>.html`, ao lado do lock.

A configuração fica no `.env` do checkout principal:

| Variável | Padrão |
|---|---|
| `RELATORIO_SMTP_HOST` / `RELATORIO_SMTP_PORTA` | `mail.ksio.dev` / `465` (SSL) |
| `RELATORIO_SMTP_USUARIO` | `cassio@ksio.dev` |
| `RELATORIO_SMTP_SENHA` ou `RELATORIO_SMTP_SENHA_FILE` | obrigatória |
| `RELATORIO_DE` | o usuário |
| `RELATORIO_PARA` | o remetente; vários separados por vírgula. O destino do cliente é `marketing@uonix.com.br`. |
| `RELATORIO_PARA_TECNICO` | `uonix@ksio.dev` |
| `RELATORIO_CCO` | `uonix@ksio.dev`: cópia oculta do e-mail do cliente, só no envelope SMTP (o cliente não vê). Vazio desliga. |

`UONIX_RELATORIO_EMAIL=0` desliga o envio; a prévia é gravada mesmo assim.

Para reenviar, ou só gerar a prévia de uma aplicação já registrada:

```bash
bash scripts/plugins/atualizar.sh relatorio --aplicacao=tmp/plugins/ensaio-<data>/aplicacao-<backup>.json [--sem-enviar]
```

**Para testar o template sem enviar nada para fora**, use o Mailpit do ambiente local (`http://localhost:8025`). Ele captura tudo e tem uma checagem de compatibilidade do HTML com os clientes de e-mail. Sem SSL só é aceito para `localhost`, e nesse caso a senha nem é carregada.

```bash
RELATORIO_SMTP_HOST=localhost RELATORIO_SMTP_PORTA=1025 RELATORIO_SMTP_SEGURANCA=nenhuma python3 scripts/plugins/relatorio_email.py --dir tmp/plugins/ensaio-<data> --aplicacao tmp/plugins/ensaio-<data>/aplicacao-<backup>.json --saida-final 0 --log tmp/plugins/ensaio-<data>/aplicar-<backup>.log --enviar
```

### Depois de uma queda: `estado-producao`

```bash
bash scripts/plugins/atualizar.sh estado-producao [--backup=plugins-<data>]
```

O comando é só leitura e mostra:
- se a manutenção está ativa;
- se há job vivo;
- o status e o fim do log do último job, ou do job indicado.

Em 2026-10-07, um job ainda ligado à conexão morreu no meio e deixou o site em manutenção por cerca de 5 minutos. Por isso o job roda desacoplado, e o primeiro passo depois de qualquer queda é **ler o estado**, nunca reexecutar.

## Camadas — `ops/plugins/politica.json`

| Camada | Quando | Aplicação | Quarentena | Major |
|---|---|---|---|---|
| `critica` | Orçamento, lead, e-mail, SEO, navegação, cache e páginas de serviço. | Um por vez, com smoke depois de cada um | 7 dias após o lançamento, salvo correção de segurança | Bloqueia: exige decisão |
| `acoplada` | Nosso código depende de símbolo, marcação ou opção do plugin. | Em lote | — | Alerta |
| `comum` | Sem dependência medida e fora dos fluxos críticos. | Em lote | — | Alerta |
| `decisao_pendente` | Inativo ou ferramenta pontual; decidir entre remover e manter. | Nunca pela esteira | — | Não se aplica |
| `propria` | Código deste repositório (`kadence-child`). | Só por deploy | — | Não se aplica |
| `nucleo` | Núcleo do WordPress (item único `wordpress`). | Um por vez, sempre por último | — (a API não informa a data) | Bloqueia a série nova (7.1 → 7.2) |

Todo plugin e todo tema que aparecem em produção precisam estar na política. Um plugin novo sem classificação vira bandeira no inventário.

## Contratos — `ops/plugins/contratos.json`

Um contrato é o que mu-plugins e tema filho usam de um plugin: funções, classes, hooks que ele precisa continuar disparando, shortcodes e marcadores. Marcador é um texto que precisa continuar no fonte do plugin, como uma classe CSS que estilizamos, um nome de opção que lemos ou o trecho que monta o nome de um hook dinâmico. A verificação lê o fonte instalado, sem carregar o WordPress:

```bash
bash scripts/plugins/atualizar.sh contratos            # todos, no ambiente local
bash scripts/plugins/atualizar.sh contratos fluentform # um plugin
```

Ela sai com `20` quando algum item sumiu e diz qual mu-plugin depende dele. Isso pega, **antes de qualquer teste de tela**, a atualização que renomeia uma classe interna. Exemplo: 6 mu-plugins pegam `FluentForm\App\Services\Form\SubmissionHandlerService` do container do Fluent Forms, e um rename quebraria todos os formulários em silêncio.

`post_types`, `rotas_rest` e `hooks_dinamicos` não se provam pelo fonte. Eles ficam no contrato para a checagem em execução do ensaio local, a entrega 2 da #393.

### Ao criar ou mudar um mu-plugin que usa um plugin de terceiros

1. Acrescente o símbolo ao contrato do plugin, com o arquivo em `usado_em`.
2. Se o plugin ainda não tinha contrato, marque `"contrato": true` na política.
3. Rode `atualizar.sh contratos <slug>` contra o local.

O teste `scripts/tests/test-plugins-politica-contratos.py` garante, no CI, que política e contratos são coerentes e que todo `usado_em` aponta para um arquivo existente.
