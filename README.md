# Photomonic

Editor de fotos para iPhone que **simula o visual de câmeras profissionais e clássicas**. Ele corrige o que o celular exagera, aplica o estilo da câmera que você escolher e exporta em lote. Tudo roda no seu computador: nenhuma foto é enviada para a internet.

**Câmeras e filmes simulados:** Leica Q3, Hasselblad X2D, Ricoh GR III, Contax T2, Canon PowerShot G7 X Mark III, Fujifilm X100VI, Sony RX100 VII, digicam dos anos 2000 e filme CineStill 800T.

![Tela principal do Photomonic, com a foto original à esquerda e a editada à direita](docs/imagens/tela-principal.jpg)

## Antes e depois

![Cinco retratos, com a foto original à esquerda e a editada à direita](docs/imagens/antes-depois-pessoas.jpg)

O Photomonic muda luz, cor e textura. Ele não altera o rosto nem o corpo de ninguém.

## O que ele faz

- **Correção para iPhone:** reduz o efeito HDR, a nitidez artificial e os verdes fortes. A dose é medida em cada foto.
- **Ajustes:** 15 controles de luz, cor, detalhe e efeitos, com modo automático e pré-ajustes.
- **Simulação de 9 câmeras e filmes:** cor, contraste, grão e brilho no estilo de cada modelo, com intensidade ajustável.
- **6 filtros por situação:** Retrato, Golden, Editorial, Filme, Noite e P&B. Combine com uma câmera ou use sozinhos.
- **Antes e depois:** divisória ou lado a lado, com zoom que mostra os mesmos pixels do arquivo exportado.
- **Lote:** edite uma foto e copie só o que quiser para as outras.
- **Exportação limpa:** JPEG, PNG ou TIFF de 16 bits, na resolução original e sem GPS, data ou modelo do aparelho.

O Photomonic **não gera imagem por IA**. Não inventa detalhe, não altera rosto, corpo, fundo ou enquadramento. A única rede neural usada apenas informa onde há rostos, sem tocar nos pixels.

## Instalar e abrir

Você precisa do [Python 3.12](https://www.python.org/downloads/).

```
git clone https://github.com/hyagohamon/photomonic.git
cd photomonic
python -m pip install -r requirements.txt
python photomonic.py
```

No Linux, instale também o Tk do sistema (no Ubuntu e no Debian, `sudo apt install python3-tk`).

### Gerar um .exe para Windows

Dê dois cliques em `gerar_exe.bat`. O programa sai em `dist\Photomonic.exe`.

## Primeiros passos

1. Clique em **Selecionar fotos**. Prefira os originais em HEIC ou DNG (ProRAW), porque o WhatsApp comprime as imagens.
2. Edite no painel da direita: **Ajustes**, **Filtros** ou **Câmeras**.
3. Clique em **Exportar**. Os originais nunca são alterados.

O [guia de uso](docs/guia-de-uso.md) mostra cada tela em detalhe.

## Filtros

![A mesma foto com cada um dos seis filtros](docs/imagens/galeria-filtros.jpg)

![O mesmo retrato com cada um dos seis filtros](docs/imagens/pessoa-filtros.jpg)

## Câmeras simuladas

| Modelo | Visual simulado |
|---|---|
| **Leica Q3** | contraste forte, sombras densas |
| **Hasselblad X2D** | cor natural, transição suave |
| **Ricoh GR III** | azuis marcantes, contraste seco |
| **Contax T2** | cara de filme, pele quente |
| **CineStill 800T** (filme) | noite azulada, brilho vermelho em volta das luzes |
| **Digicam anos 2000** | flash, cor viva, leve granulado |
| **Canon PowerShot G7 X Mark III** | pele quente e rosada, flash suave |
| **Fujifilm X100VI** | âmbar nas luzes, verdes fechados, azuis contidos |
| **Sony RX100 VII** | neutra e nítida, fiel à cena |

![A mesma foto com cada uma das nove câmeras](docs/imagens/galeria-cameras.jpg)

![O mesmo retrato com cada uma das nove câmeras](docs/imagens/pessoa-cameras.jpg)

A simulação reproduz o estilo de cada câmera ou filme com matemática de cor. Não usa perfis oficiais, não imita a óptica nem o sensor, e o projeto não tem ligação com os fabricantes.

## Formatos

| Entrada | Saída |
|---|---|
| **Fotos:** HEIC, HEIF, HIF, JPEG, PNG, TIFF, WebP, AVIF, JPEG XL, JPEG 2000 e BMP | JPEG, PNG e TIFF de 16 bits, sempre em sRGB |
| **RAW de celular:** DNG, incluindo o ProRAW do iPhone e o DNG da Samsung | |
| **RAW de câmera:** CR2, CR3, CRW, NEF, NRW, ARW, SR2, RAF, ORF, RW2, RWL, PEF, SRW, 3FR, FFF, IIQ e X3F | |

O RAW é revelado em 16 bits, com o brilho igualado ao da prévia que a câmera gravou no arquivo. Assim a edição parte da foto que você viu na tela, com mais folga de luz e cor.

## Limites conhecidos

- Testado com RAW de iPhone 15 Pro, Galaxy S24, Canon (CR2), Nikon, Sony, Panasonic e Ricoh. Os demais formatos RAW dependem do LibRaw e ainda não foram testados com fotos reais.
- Quando a câmera é nova demais para o LibRaw, o programa usa a prévia JPEG gravada no RAW e avisa sob a foto ("prévia JPEG do RAW").
- Correções de lente gravadas no RAW não são aplicadas.
- O mapa de ganho HDR do HEIC é ignorado. A saída é SDR.
- O **Automático** segue regras simples e pode errar. Os valores ficam visíveis nos controles, para você corrigir.
- Fotos grandes pedem memória. Nos testes, o pico foi de 1,4 GB com 24 MP, de 2,2 GB com 40 MP e de 3 GB com um ProRAW de 48 MP.
- Os testes automáticos foram executados em Linux, com Python 3.12.

## Documentação

- [Guia de uso](docs/guia-de-uso.md): cada tela, controle e atalho, com imagens.
- [Documentação técnica](docs/documentacao-tecnica.md): arquitetura, processamento de cor, `presets.json`, linha de comando e testes.

## Créditos

**Fotos usadas nas imagens** (redimensionadas e editadas com o Photomonic):

- Palácio: [danielbuechele](https://www.flickr.com/photos/danielbuechele/6061409035/), [CC BY 2.0](https://creativecommons.org/licenses/by/2.0/).
- Café: Rachel Michetti, CC0.
- Gato: Stefan van der Walt, CC0.
- Foguete: SpaceX, domínio público.
- Retratos: Unsplash, publicados sob CC0 e obtidos do acervo [cc0pictures](https://github.com/cslr/cc0pictures). Não foram feitos com iPhone, por isso a correção para iPhone está desligada neles. As pessoas retratadas não têm ligação com o projeto. Arquivos: `photo-1477814670986-8d8dccc5640d`, `photo-1476901192299-9a86d0454988`, `photo-1477724902304-4d75535625a0`, `photo-1477571350665-5fcf74349fd8`, `photo-1477454695765-278a21413cfd`.

**Localizador de rostos:** YuNet, do [OpenCV Zoo](https://github.com/opencv/opencv_zoo), licença MIT. O texto está em `localizador_rosto_LICENSE.txt`.

**Leitura de RAW:** [rawpy](https://github.com/letmaik/rawpy) (MIT) e [LibRaw](https://www.libraw.org/) (LGPL 2.1 ou CDDL 1.0), instalados à parte pelo `pip`.

Os nomes de câmeras e filmes são marcas dos seus respectivos donos.

## Licença

[MIT](LICENSE). As fotos e o localizador de rostos seguem as licenças indicadas nos créditos.
