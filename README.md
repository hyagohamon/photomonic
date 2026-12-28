# Photomonic

Editor de fotos para quem fotografa com iPhone e quer um acabamento profissional. Corrige o que o celular exagera, aplica o estilo que você escolher e exporta em lote. Tudo roda no seu computador: nenhuma foto é enviada para a internet.

![Tela principal do Photomonic, com a foto original à esquerda e a editada à direita](docs/imagens/tela-principal.jpg)

## O que ele faz

- **Correção para iPhone:** reduz o efeito HDR, a nitidez artificial e os verdes fortes. A dose é medida em cada foto.
- **Ajustes:** 15 controles de luz, cor, detalhe e efeitos, com modo automático e pré-ajustes.
- **6 filtros e 9 câmeras:** independentes entre si. Use um, outro, os dois ou nenhum.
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

1. Clique em **Selecionar fotos**. Prefira os originais em HEIC, porque o WhatsApp comprime as imagens.
2. Edite no painel da direita: **Ajustes**, **Filtros** ou **Câmeras**.
3. Clique em **Exportar**. Os originais nunca são alterados.

O [guia de uso](docs/guia-de-uso.md) mostra cada tela em detalhe.

## Filtros

![A mesma foto com cada um dos seis filtros](docs/imagens/galeria-filtros.jpg)

## Câmeras

![A mesma foto com cada uma das nove câmeras](docs/imagens/galeria-cameras.jpg)

São interpretações do estilo de cada câmera ou filme, feitas com matemática de cor. Não são perfis oficiais, e este projeto não tem ligação com os fabricantes.

## Formatos

| Entrada | Saída |
|---|---|
| HEIC, HEIF, JPEG, PNG, TIFF, WebP e BMP, em 8 ou 16 bits | JPEG, PNG e TIFF de 16 bits, sempre em sRGB |

## Limites conhecidos

- Não abre ProRAW (`.DNG`) nem outros formatos RAW.
- O mapa de ganho HDR do HEIC é ignorado. A saída é SDR.
- O **Automático** segue regras simples e pode errar. Em foto clara com céu pálido, ele tende a escurecer demais e acinzentar o céu; nesse caso, volte Exposição e Matiz para zero.
- Fotos grandes pedem memória. Nos testes, o pico foi de 1,4 GB com 24 MP e de 2,2 GB com 40 MP.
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

**Localizador de rostos:** YuNet, do [OpenCV Zoo](https://github.com/opencv/opencv_zoo), licença MIT. O texto está em `localizador_rosto_LICENSE.txt`.

Os nomes de câmeras e filmes são marcas dos seus respectivos donos.
