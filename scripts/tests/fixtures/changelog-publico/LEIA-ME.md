# Changelog público de plugins (cópia para teste)

Recortes exatos, sem edição, do campo `sections.changelog` que a API de plugins do wordpress.org devolve (GET só com o slug), lidos em
2026-12-31:

| Arquivo | Plugin | Seções (títulos) |
|---|---|---|
| `megamenu-3.11.html` | `megamenu` | 3.11, 3.10.11, 3.10.10, 3.10.9, 3.10.8 |
| `loco-translate-2.8.12.html` | `loco-translate` | 2.8.12, 2.8.11, 2.8.10 |

**Para que serve:** o bloco do #506 de `scripts/tests/test-plugins-ensaio.py` confere `plano.trecho_changelog` contra o formato real. Os
títulos `3.10.11` e `3.10.10` (megamenu) e `2.8.12`, `2.8.11` e `2.8.10` (loco-translate) vêm sozinhos na linha, no formato D.D.DD, o mesmo de uma
data solta como `25.09.26`. O teste conta linhas e itens dessas seções.

**Não editar estes arquivos:** as contagens do teste dependem de eles serem idênticos aos do wordpress.org.
