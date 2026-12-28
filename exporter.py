"""Exportação limpa: PNG, TIFF de 16 bits, JPEG, grade, recortes e relatório.

Cada arquivo é gravado como .tmp, reaberto e validado, e só então recebe o nome
final. A validação de metadados usa lista de permissões: qualquer bloco que não
seja pixel ou perfil de cor reprova o arquivo.
"""
from __future__ import annotations

import io
import os
import struct
from datetime import datetime
from pathlib import Path

import cv2
import numpy as np
import tifffile
from PIL import Image, ImageCms, ImageDraw, ImageFont

STOCK_MAX_BYTES = 45_000_000
STOCK_MIN_MP, STOCK_MAX_MP = 4, 100


class ExportError(Exception):
    """O arquivo gravado não passou na validação."""


def _srgb_profile():
    data = bytearray(ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB")).tobytes())
    data[24:36] = struct.pack(">6H", 2000, 1, 1, 0, 0, 0)  # sem a data de criação real
    return bytes(data)


SRGB_ICC = _srgb_profile()


# --------------------------------------------------------------------------
# Quantização
# --------------------------------------------------------------------------
def to_uint16(img):
    return np.rint(np.clip(img, 0, 1) * 65535).astype(np.uint16)


def to_uint8(img, seed=0):
    """8 bits com dithering de ±0,5 nível, para céu e fundo liso não criarem faixas."""
    out = np.empty(img.shape, np.uint8)
    rng = np.random.default_rng(seed)
    for y in range(0, img.shape[0], 512):
        part = np.clip(img[y:y + 512], 0, 1) * 255
        part += rng.random(part.shape, np.float32) - 0.5
        out[y:y + 512] = np.clip(np.rint(part), 0, 255)
    return out


# --------------------------------------------------------------------------
# Validação de metadados
# --------------------------------------------------------------------------
TIFF_ALLOWED = {254, 256, 257, 258, 259, 262, 273, 277, 278, 279, 282, 283, 284,
                296, 317, 339, 34675}
AUTHOR_TAGS = {315, 33432}
PNG_ALLOWED = {b"IHDR", b"IDAT", b"IEND", b"iCCP"}


def find_metadata(path, allow_author=False):
    """Lista tudo que não for pixel ou perfil de cor. Lista vazia = limpo."""
    data = Path(path).read_bytes()
    found = []
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        pos = 8
        while pos + 8 <= len(data):
            size, kind = struct.unpack(">I4s", data[pos:pos + 8])
            if kind == b"eXIf" and allow_author:
                found += _bad_exif(data[pos + 8:pos + 8 + size])
            elif kind not in PNG_ALLOWED:
                found.append(f"PNG {kind.decode('latin1')}")
            pos += 12 + size
        if pos != len(data):
            found.append("bytes após o fim do PNG")
    elif data[:2] == b"\xff\xd8":
        pos = 2
        while pos + 4 <= len(data) and data[pos] == 0xFF:
            marker = data[pos + 1]
            size = struct.unpack(">H", data[pos + 2:pos + 4])[0]
            body = data[pos + 4:pos + 2 + size]
            if marker == 0xE0 and body[:4] == b"JFIF":
                pass
            elif marker == 0xE2 and body[:11] == b"ICC_PROFILE":
                pass
            elif marker == 0xE1 and body[:6] == b"Exif\0\0" and allow_author:
                found += _bad_exif(body[6:])
            elif 0xE0 <= marker <= 0xEF or marker == 0xFE:
                found.append(f"JPEG 0x{marker:02X} {body[:12]!r}")
            pos += 2 + size
            if marker == 0xDA:
                break
        if data[-2:] != b"\xff\xd9":
            found.append("bytes após o fim do JPEG")
    elif data[:4] in (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"):
        allowed = TIFF_ALLOWED | (AUTHOR_TAGS if allow_author else set())
        with tifffile.TiffFile(io.BytesIO(data)) as tif:
            if len(tif.pages) != 1:
                found.append("páginas extras no TIFF")
            found += [f"TIFF {t.code} {t.name}" for t in tif.pages[0].tags if t.code not in allowed]
    else:
        found.append("formato inesperado")
    return found


def _bad_exif(raw):
    exif = Image.Exif()
    exif.load(raw if raw[:4] == b"Exif" else b"Exif\0\0" + raw)
    return [f"EXIF {tag}" for tag in exif if tag not in AUTHOR_TAGS]


# --------------------------------------------------------------------------
# Gravação
# --------------------------------------------------------------------------
def _commit(path, writer, shape, expected=None, author=None):
    """Grava em .tmp, valida e renomeia. Nunca deixa um arquivo pela metade."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        writer(tmp)
        problems = find_metadata(tmp, allow_author=bool(author))
        if problems:
            raise ExportError(f"{path.name}: metadados encontrados: {', '.join(problems)}")
        if path.suffix == ".tif":
            with tifffile.TiffFile(tmp) as tif:
                back = tif.pages[0].asarray()
        else:
            with Image.open(tmp) as im:
                back = np.asarray(im)
        if back.shape[:2] != shape[:2]:
            raise ExportError(f"{path.name}: resolução diferente da original")
        if expected is not None and not np.array_equal(back, expected):
            raise ExportError(f"{path.name}: os pixels gravados não conferem")
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)
    return path


def _author_exif(author):
    if not author:
        return None
    exif = Image.Exif()
    for tag, value in zip((315, 33432), author):
        if value:
            exif[tag] = value
    return exif.tobytes() if len(exif) else None


def save_png(path, u8, author=None):
    exif = _author_exif(author)

    def write(tmp):
        extra = {"exif": exif} if exif else {}
        Image.fromarray(u8).save(tmp, "PNG", compress_level=4, icc_profile=SRGB_ICC, **extra)

    return _commit(path, write, u8.shape, u8, exif)


def save_tiff16(path, u16, author=None):
    tags = []
    for tag, value in zip((315, 33432), author or ()):
        if value:
            raw = value.encode("utf-8") + b"\0"
            tags.append((tag, "s", len(raw), raw, True))

    def write(tmp):
        tifffile.imwrite(tmp, u16, photometric="rgb", compression="adobe_deflate",
                         compressionargs={"level": 6}, predictor=True, iccprofile=SRGB_ICC,
                         software=False, metadata=None, extratags=tags or None)

    return _commit(path, write, u16.shape, u16, tags)


def save_jpeg(path, u8, author=None, quality=98, max_bytes=None):
    exif = _author_exif(author)
    image = Image.fromarray(u8)

    def write(tmp):
        extra = {"exif": exif} if exif else {}
        for q in (quality, 96, 94, 92, 90, 85):
            image.save(tmp, "JPEG", quality=q, subsampling=0, optimize=True,
                       icc_profile=SRGB_ICC, **extra)
            if not max_bytes or tmp.stat().st_size <= max_bytes:
                return

    return _commit(path, write, u8.shape, None, exif)


# --------------------------------------------------------------------------
# Pranchas
# --------------------------------------------------------------------------
def _font(size):
    for name in ("segoeui.ttf", "arial.ttf", "DejaVuSans.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except OSError:
            continue
    return ImageFont.load_default(size)


BG, INK = (24, 24, 24), (232, 232, 232)


def panel(srgb, long_side):
    """Miniatura para a grade (nunca amplia)."""
    s = min(1.0, long_side / max(srgb.shape[:2]))
    if s < 1:
        srgb = cv2.resize(srgb, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)
    return to_uint8(srgb)


def comparison_grid(panels):
    """panels: [(rótulo, uint8)] -> grade. Até 4 imagens usa 2 colunas; mais, 4."""
    h, w = panels[0][1].shape[:2]
    size = max(16, round(max(h, w) / 48))
    bar, gap = size * 2, max(8, size // 2)
    cols = 2 if len(panels) <= 4 else 4
    rows = (len(panels) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w + (cols + 1) * gap, rows * (h + bar) + (rows + 1) * gap), BG)
    draw, font = ImageDraw.Draw(sheet), _font(size)
    for i, (label, img) in enumerate(panels):
        x = gap + (i % cols) * (w + gap)
        y = gap + (i // cols) * (h + bar + gap)
        draw.text((x + 4, y + bar / 2), label, INK, font, anchor="lm")
        sheet.paste(Image.fromarray(img), (x, y + bar))
    return np.asarray(sheet)


def crop_regions(srgb, side=560):
    """Três regiões para inspeção 1:1, na mesma posição em todas as versões."""
    h, w = srgb.shape[:2]
    cw, ch = min(side, max(32, w // 2)), min(side, max(32, h // 2))  # fotos pequenas: metade do quadro
    s = max(1, max(h, w) // 1200)
    gray = cv2.cvtColor(srgb[::s, ::s], cv2.COLOR_RGB2GRAY)
    detail = np.abs(gray - cv2.GaussianBlur(gray, (0, 0), 2))
    kw, kh = max(1, cw // s), max(1, ch // s)
    energy = cv2.blur(detail, (kw | 1, kh | 1))
    gh, gw = gray.shape

    def place(cx, cy):
        x = int(np.clip(cx * s - cw / 2, 0, w - cw))
        y = int(np.clip(cy * s - ch / 2, 0, h - ch))
        return x, y, cw, ch

    def peak(region):
        _, _, _, (x, y) = cv2.minMaxLoc(region)
        return x, y

    # terço superior: ponto mais detalhado, com preferência pela faixa central
    xs = np.linspace(-1, 1, gw, dtype=np.float32)
    top = energy[: max(1, gh // 3)] * (1 - 0.5 * xs * xs)
    x1, y1 = peak(top)
    center = (gw // 2, gh // 2)
    rest = energy.copy()
    for cx, cy in ((x1, y1), center):  # o terceiro recorte não repete os outros
        rest[max(0, cy - kh // 2):cy + kh // 2, max(0, cx - kw // 2):cx + kw // 2] = 0
    x3, y3 = peak(rest) if rest.max() > 0 else peak(energy)
    return [("Terço superior", place(x1, y1)), ("Centro", place(*center)),
            ("Maior contraste local", place(x3, y3))]


def cut_crops(srgb, regions):
    return [to_uint8(srgb[y:y + h, x:x + w]) for _, (x, y, w, h) in regions]


def crop_sheet(regions, columns):
    """columns: [(rótulo, [recortes])]. Os pixels não são redimensionados."""
    cw, ch = regions[0][1][2:]
    gap, bar = 12, 40
    sheet = Image.new("RGB", (len(columns) * (cw + gap) + gap,
                              len(regions) * (ch + bar + gap) + gap), BG)
    draw, font = ImageDraw.Draw(sheet), _font(20)
    for r, (name, _) in enumerate(regions):
        for c, (label, crops) in enumerate(columns):
            x, y = gap + c * (cw + gap), gap + r * (ch + bar + gap)
            text = f"{label} · {name}"
            while draw.textlength(text, font) > cw and len(text) > 4:
                text = text[:-2] + "…"
            draw.text((x + 2, y + bar / 2), text, INK, font, anchor="lm")
            sheet.paste(Image.fromarray(crops[r]), (x, y + bar))
    return np.asarray(sheet)


# --------------------------------------------------------------------------
# Relatório
# --------------------------------------------------------------------------
def _n(v, digits=2):
    return f"{v:.{digits}f}".replace(".", ",")


def _cell(text):
    return str(text).replace("|", "\\|").replace("\n", " ")


def write_report(path, batch):
    """batch: dicionário montado por batch.py."""
    ok = [p for p in batch["fotos"] if p["status"] == "ok"]
    out = [
        "# Relatório Photomonic", "",
        f"- **Lote:** {batch['nome']}",
        f"- **Gerado em:** {datetime.now():%d/%m/%Y %H:%M}",
        f"- **Modo:** {batch['modo']}",
        f"- **Processadas:** {len(ok)} de {len(batch['fotos'])}",
        f"- **Arquivos gravados e validados:** {sum(p['arquivos'] for p in ok)}",
        f"- **Metadados:** {batch['metadados']}",
    ]
    if batch.get("cancelado"):
        out.append("- **Lote cancelado pelo usuário antes do fim.**")
    out += ["", "Altas luzes = pixels acima de 99% e sombras = pixels abaixo de 2% da luminância em "
            "sRGB codificado. O limite é o valor fixo do preset ou o do original mais a tolerância, "
            "o que for maior: uma foto noturna não é clareada só para cumprir uma meta.", ""]

    for p in batch["fotos"]:
        out += [f"## {p['nome']}", ""]
        if p["status"] != "ok":
            out += [f"**{p['status'].capitalize()}:** {p['motivo']}", ""]
            continue
        d, b = p["diagnostico"], p["base"]
        veil = "sim" if b["veu"] > 0 else "não foi necessário"
        wb = " / ".join(_n(g, 3) for g in b["wb"])
        out += [
            "| Diagnóstico do original | |", "|---|---|",
            f"| Resolução | {d['largura']} × {d['altura']} ({_n(d['megapixels'], 1)} MP), {d['bits']} bits por canal |",
            f"| Perfil ICC | {_cell(d['icc'])} |",
            f"| Orientação EXIF | {d['orientacao']} |",
            f"| Luminância p01 / p50 / p99 | {_n(d['p01'], 1)}% / {_n(d['p50'], 1)}% / {_n(d['p99'], 1)}% |",
            f"| Altas luzes / sombras | {_n(d['altas'])}% / {_n(d['sombras'])}% |",
            f"| Ruído estimado em L* | {_n(d['ruido_L'])} |",
            f"| Fora do sRGB | {_n(d['fora_srgb'])}% dos pixels |",
            f"| Ganhos de WB (R / G / B) | {wb} |",
            f"| Remoção de véu | {veil} |",
            f"| Câmera / rostos localizados | {_cell(d['camera'] or 'não informada')} / {d['rostos']} |",
            f"| Look | {_cell(p['escolha'])} |",
            f"| Intensidade | filtro {p['ajustes'].intensity * 100:.0f}%, câmera "
            f"{p['ajustes'].camera_intensity * 100:.0f}% |",
            f"| Ajustes | {_cell(p['texto_ajustes'] or 'nenhum')} |",
            *([f"| Base iPhone | contraste +{b['iphone']['contraste'] * 100:.0f}%, sombras "
               f"-{_n(b['iphone']['sombras'], 1)} L*, exposição {_n(b['iphone']['ev'])} EV, pele "
               f"{_n(b['iphone']['pele'], 1)}° |"] if "iphone" in b else []), "",
            "| Versão | Altas | Limite | Sombras | Limite | Refinos | ΔE médio | Auditoria |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for r in p["looks"]:
            out.append(f"| {r['nome']} | {_n(r['altas'])}% | {_n(r['lim_altas'])}% | {_n(r['sombras'])}% | "
                       f"{_n(r['lim_sombras'])}% | {r['passes']} | {_n(r['delta_e'], 1)} | "
                       f"{'aprovada' if r['aprovado'] else '**acima do limite**'} |")
        out.append("")
        out += [f"- {_cell(n)}" for n in p["notas"]]
        if p["notas"]:
            out.append("")
    Path(path).write_text("\n".join(out), encoding="utf-8")
