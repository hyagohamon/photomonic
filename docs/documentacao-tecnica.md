# Documentação técnica

[← Voltar ao README](../README.md)

- [Arquitetura](#arquitetura)
- [Processamento de cor](#processamento-de-cor)
- [Auditoria](#auditoria)
- [Exportação e metadados](#exportação-e-metadados)
- [presets.json](#presetsjson)
- [Linha de comando](#linha-de-comando)
- [Usar como biblioteca](#usar-como-biblioteca)
- [Testes](#testes)
- [Empacotamento](#empacotamento)

## Arquitetura

| Arquivo | Responsabilidade |
|---|---|
| `photomonic.py` | Janela principal, fila, desfazer e exportação |
| `widgets.py` | Comparação com zoom, grade de miniaturas e dicas |
| `preview.py` | Cálculo da prévia em uma thread própria |
| `batch.py` | Estrutura das edições, processamento do lote e linha de comando |
| `color_engine.py` | Leitura, perfis ICC, correções, looks e auditoria |
| `raw_reader.py` | Revelação de RAW e DNG |
| `exporter.py` | Gravação, validação de metadados, pranchas e relatório |
| `presets.json` | Todos os números das correções, filtros, câmeras e pré-ajustes |
| `localizador_rosto.onnx` | YuNet, que devolve a posição dos rostos |

```mermaid
flowchart LR
    UI[photomonic.py] --> W[widgets.py]
    UI --> V[preview.py]
    UI --> B[batch.py]
    V --> B
    V --> C[color_engine.py]
    B --> C
    B --> X[exporter.py]
    C --> R[raw_reader.py]
    C --> P[(presets.json)]
```

A thread da interface nunca processa imagem. A prévia e o lote rodam em threads separadas e enviam mensagens por uma única fila (`Studio.inbox`), lida a cada 50 ms. Toda mudança em uma edição passa por `Studio._change`, que registra o estado para desfazer.

## Processamento de cor

O trabalho interno é em `float32`. Os valores fora do sRGB são preservados até o fim.

1. **Leitura.** TIFF e PNG de 16 bits não passam por 8 bits. A orientação EXIF é aplicada nos pixels.
2. **Perfil ICC.** Perfis de matriz, como o Display P3 do iPhone, são convertidos em ponto flutuante, sem corte. Perfis por tabela e CMYK usam o LittleCMS em 8 bits, e o relatório avisa.
3. **Balanço de branco.** Estimado em áreas quase neutras, com ganhos entre 0,92 e 1,08. Áreas já estouradas não são corrigidas.
4. **Ruído.** Reduzido antes de qualquer contraste, para não ser amplificado.
5. **Correção para iPhone.** Atenua contornos fortes, devolve contraste às grandes áreas, aprofunda sombras e ajusta verdes e pele. A pele escura é protegida para não ser tratada como sombra.
6. **Ajustes manuais.** Luz e cor, na ordem em que aparecem em `adjust_light` e `adjust_color`.
7. **Câmera e depois filtro.** Curva e cor se somam. Em grão, halação, nitidez e microcontraste vale o mais forte dos dois, para a textura não dobrar.
8. **Detalhe e efeitos.** Claridade, halação, nitidez com trava de halo, vinheta e grão. A semente do grão vem do SHA-256 da foto, então o resultado se repete.
9. **Gama e auditoria.** Só o que passa do sRGB é comprimido, mantendo a luminância.
10. **Codificação** em sRGB. As saídas de 8 bits recebem *dithering*, para o céu liso não formar faixas.

Sem filtro, câmera, ajustes e correção para iPhone, a foto recebe apenas a conversão para sRGB.

## Leitura de RAW

`raw_reader.develop` devolve a foto em 16 bits, linear, em gama ampla (ProPhoto), mais uma curva de tom.

1. **Decodificação.** O LibRaw é tentado primeiro. Ele não abre DNG comprimido em JPEG XL, usado pelos iPhones 16 em diante e pelo Galaxy S24. Nesse caso, os pixels vêm do `tifffile` com `imagecodecs`, e a cor é calculada com as matrizes do próprio DNG, pelo procedimento da especificação da Adobe.
2. **Brilho.** O RAW não traz o contraste da câmera. `match_curve` compara a distribuição de tons da luz medida com a da prévia JPEG embutida e monta uma curva crescente, com inclinação limitada. Sem prévia, vale uma curva padrão suave.
3. **Plano B.** Se o LibRaw não tem a calibração de cor da câmera ou os dados não podem ser lidos, é usada a prévia JPEG, desde que tenha pelo menos 1500 px no maior lado. A tela e o relatório avisam.

Não são aplicados os mapas de ganho locais (`ProfileGainTableMap`), responsáveis pelo efeito HDR do iPhone, nem as correções de lente (`OpcodeList`).

AVIF, HEIF e JPEG XL em HDR (PQ ou HLG) são trazidos para SDR: o branco de referência de 203 nits é mantido e só o que passa de 60% dele é comprimido.

## Auditoria

Antes de gravar, o motor mede dois valores na luminância sRGB codificada:

| Medida | Definição | Limite padrão |
|---|---|---|
| Altas luzes | pixels acima de 99% | 0,5% |
| Sombras | pixels abaixo de 2% | 2,5% |

O limite real é o maior entre três: o valor padrão, o da foto original mais 0,3 ponto percentual e, se você mexeu nos controles de Luz, o resultado desses ajustes mais 0,3. Assim, uma foto noturna não é clareada só para cumprir uma meta, e a auditoria não desfaz o que você escolheu.

Se um look ultrapassar o limite, são feitos até três refinos suaves. O relatório registra quantos foram necessários e se o resultado ficou dentro do limite.

## Exportação e metadados

- Cada arquivo é gravado como `.tmp`, reaberto, conferido e só então renomeado.
- PNG e TIFF são comparados pixel a pixel com o que deveria ter sido gravado.
- A validação usa **lista de permissões**: qualquer bloco que não seja imagem ou perfil de cor reprova o arquivo.
- O perfil ICC sRGB é mantido, para a cor aparecer certa em qualquer programa.
- Se o original declara conteúdo gerado por IA ou traz Content Credentials (C2PA), o relatório avisa que essa informação não vai para as cópias.
- No modo para banco de imagens, o JPEG fica abaixo de 45 MB, e o relatório avisa quando a foto está fora da faixa de 4 a 100 MP.

## presets.json

É possível ajustar ou criar filtros sem mexer no código. Edite, salve e reabra o programa.

| Seção | Conteúdo |
|---|---|
| `base` | Balanço de branco, véu, contraste e vinheta da base |
| `iphone` | Doses máximas da correção para iPhone |
| `auditoria` | Limites e número de refinos |
| `ajustes` | Pré-ajustes prontos |
| `looks` | Filtros e câmeras |

Campos de um look:

| Campo | Significado |
|---|---|
| `grupo` | `"filtro"` ou `"camera"`: define a aba |
| `nome`, `curto`, `rotulo`, `descricao` | Textos na tela |
| `pasta` | Pasta usada ao exportar uma versão com cada look |
| `curva` | Pontos `[entrada, saída]` em CIE L* (0 a 100) |
| `saturacao` | Multiplicador geral |
| `sombras`, `altas` | Tingimento `[a*, b*]` |
| `faixas` | Mudanças por cor: `matiz` e `largura` em graus, `girar`, `sat` e `claridade` |
| `protege_pele` | De 0 a 1: quanto do tingimento a pele deixa de receber |
| `microcontraste`, `nitidez` | Textura e contorno |
| `luz_flash_ev`, `fundo` | Luz no assunto e tratamento do fundo |
| `halacao`, `granulacao` | Brilho em volta das luzes e grão |
| `ruido_sombras` | Limpeza extra nas sombras |
| `pb` | `true` para preto e branco |
| `auditoria` | Limites próprios, como o de sombras no filtro Noite |

Referência de matiz: vermelho 40, pele 45 a 65, amarelo 100, folhagem 110 a 135, céu 240 a 270 e azul 300.

Para criar um filtro, copie um existente dentro de `looks`, dê uma chave nova e altere os valores. Ele aparece na aba correspondente. Rode os testes em seguida: eles verificam todos os looks em dez tons de pele e as combinações entre filtros e câmeras.

## Linha de comando

```
python batch.py C:\Fotos -o C:\Saida
python batch.py C:\Fotos -o C:\Saida --auto
python batch.py C:\Fotos -o C:\Saida --ajuste Vivo --filtro auto
python batch.py C:\Fotos -o C:\Saida --filtro golden --camera leica --intensidade-camera 60
python batch.py C:\Fotos -o C:\Saida --um-de-cada retrato golden --formatos jpeg tiff
```

| Opção | Valores | Padrão |
|---|---|---|
| `entrada` | fotos ou pastas, uma ou mais | obrigatório |
| `-o`, `--saida` | pasta de saída | obrigatório |
| `--filtro` | `nenhum`, `auto`, `retrato`, `golden`, `editorial`, `filme`, `noite`, `pb` | `nenhum` |
| `--camera` | `nenhuma`, `leica`, `hasselblad`, `ricoh`, `contax`, `cinestill`, `digicam`, `canon`, `fuji`, `sony` | `nenhuma` |
| `--um-de-cada` | lista de looks; vazio usa todos | desligado |
| `--intensidade` | 0 a 150, do filtro | 100 |
| `--intensidade-camera` | 0 a 150 | 100 |
| `--auto` | mede cada foto e define os ajustes | desligado |
| `--ajuste` | `Natural`, `Vivo`, `Suave`, `Contraste`, `Pele` | nenhum |
| `--exposicao` | -1 a 1, em EV | 0 |
| `--temperatura` | -100 a 100 | 0 |
| `--formatos` | `jpeg`, `png`, `tiff` | `jpeg` |
| `--sem-base-iphone` | desliga a correção para iPhone | ligada |
| `--banco-de-imagens` | sem vinheta, halação ou grão | desligado |
| `--recortes` | gera a prancha em 100% | desligado |
| `--manter-autoria` | preserva autoria e copyright | desligado |

`--auto` e `--ajuste` não podem ser usados juntos. O executável aceita as mesmas opções, mas não mostra texto no terminal.

## Usar como biblioteca

```python
from pathlib import Path

import batch

fotos = batch.collect(["fotos"])
edicoes = {f: batch.Edit(look="golden", camera="leica", intensity=0.8, vibrance=10) for f in fotos}
pasta, resumo = batch.run_batch(fotos, batch.Options(Path("saida"), edicoes))
print(pasta, resumo["fotos"][0]["status"])
```

## Testes

```
python -m pip install pytest
python -m pytest tests -q
```

São 78 testes, que verificam, entre outros pontos:

- gestão de cor: ida e volta com erro de até 1 nível, 16 bits, Display P3 e conferência com o LittleCMS;
- pele: matiz e claridade estáveis em dez tons, em todos os looks coloridos;
- cada controle de Ajustes, para os dois lados;
- todas as combinações de filtro e câmera dentro da auditoria;
- RAW: cor e brilho de um DNG sintético, com e sem JPEG XL, prévia ausente e arquivo corrompido;
- lote: acentos no caminho, duplicatas, arquivo corrompido, cancelamento e metadados.

## Empacotamento

`gerar_exe.bat` instala as dependências e executa:

```
python -m PyInstaller --noconfirm --clean --noconsole --onefile --name Photomonic --add-data "presets.json;." --add-data "localizador_rosto.onnx;." --collect-submodules imagecodecs --collect-all pillow_heif --collect-all rawpy photomonic.py
```

No Linux e no macOS, troque `;.` por `:.` nos dois `--add-data`. Um `presets.json` colocado ao lado do executável tem prioridade sobre o embutido.
