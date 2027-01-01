"""Leitura de arquivos RAW, incluindo os DNG do iPhone (ProRAW).

O RAW guarda a luz medida pelo sensor, sem o contraste que a câmera aplica ao
mostrar a foto. Por isso ele abre escuro e sem vida. Aqui a luz é revelada e o
brilho é igualado ao da prévia que a própria câmera gravou no arquivo: a edição
parte da foto que você viu na tela, com a folga de tons do RAW.
"""
import io
import logging
from dataclasses import dataclass

import cv2
import numpy as np
import tifffile
from PIL import Image
from scipy.interpolate import PchipInterpolator

try:
    import rawpy
except ImportError:  # suporte opcional
    rawpy = None

EXTENSIONS = {
    ".dng", ".cr2", ".cr3", ".crw", ".nef", ".nrw", ".arw", ".sr2", ".raf", ".orf",
    ".rw2", ".rwl", ".pef", ".srw", ".3fr", ".fff", ".iiq", ".x3f",
} if rawpy else {".dng"}

# sRGB linear -> ProPhoto linear com branco D65, a mesma matriz do LibRaw.
# A revelação usa essa gama ampla para não cortar cores vivas.
WIDE = np.array([[0.529317, 0.330092, 0.140588],
                 [0.098368, 0.873465, 0.028169],
                 [0.016879, 0.117663, 0.865457]])
WIDE /= WIDE.sum(axis=1, keepdims=True)
WIDE_TO_SRGB = np.linalg.inv(WIDE)
XYZ_D50_TO_SRGB = np.array([[3.1338561, -1.6168667, -0.4906146],
                            [-0.9787684, 1.9161415, 0.0334540],
                            [0.0719453, -0.2289914, 1.4052427]])
BRADFORD = np.array([[0.8951, 0.2664, -0.1614], [-0.7502, 1.7135, 0.0367], [0.0389, -0.0685, 1.0296]])
D50 = np.array([0.9642, 1.0, 0.8249])
ILLUMINANT_K = {1: 5500, 2: 4200, 3: 2850, 4: 5500, 9: 5500, 10: 6500, 11: 7500, 17: 2856, 18: 4874,
                19: 6774, 20: 5503, 21: 6504, 22: 7504, 23: 5003, 24: 3200}
# Sem prévia para comparar: contraste suave, parecido com o padrão das câmeras.
DEFAULT_KNOTS = ((0, 0), (0.1, 0.08), (0.25, 0.27), (0.46, 0.55), (0.7, 0.82), (0.87, 0.95), (1, 1))

logging.getLogger("tifffile").setLevel(logging.CRITICAL)  # avisos sobre campos dos fabricantes


@dataclass
class Developed:
    """Pixels prontos para o motor. `curve` é None quando só havia a prévia JPEG."""
    pixels: np.ndarray
    orientation: int
    curve: object
    icc: bytes | None
    tags: dict


class RawError(Exception):
    """RAW que não pode ser aberto, com mensagem legível."""


def _encode(v):
    v = np.clip(v, 0, 1)
    return np.where(v <= 0.0031308, v * 12.92, 1.055 * v ** (1 / 2.4) - 0.055)


def _decode(v):
    v = np.clip(v, 0, 1)
    return np.where(v <= 0.04045, v / 12.92, ((v + 0.055) / 1.055) ** 2.4)


# --------------------------------------------------------------------------
# Curva de tom
# --------------------------------------------------------------------------
def match_curve(light, preview):
    """Curva que leva a luz do RAW ao brilho da prévia da câmera.

    light: luminância linear; preview: luminância codificada, as duas em 0..1.
    Compara a distribuição de tons, então recorte e rotação não atrapalham.
    """
    # Há celulares que gravam tudo numa faixa baixíssima: traz para a faixa útil sem cortar luzes.
    gain = float(np.clip(0.7 / max(np.quantile(light, 0.9998), 1e-6), 1, 32))
    levels = np.linspace(0.005, 0.995, 60)
    x, y = np.quantile(_encode(light * gain), levels), np.quantile(preview, levels)
    knots = [(0.0, 0.0)]
    for a, b in zip(x, y):
        x0, y0 = knots[-1]
        if a - x0 >= 0.05 and a <= 0.97:
            step = a - x0  # limita a inclinação: nem degraus nas sombras, nem trechos chapados
            knots.append((float(a), float(min(np.clip(b, y0 + 0.15 * step, y0 + 5 * step), 0.995))))
    knots.append((1.0, 1.0))
    if len(knots) < 4:
        return tone_curve(DEFAULT_KNOTS)
    curve = tone_curve(knots)
    return lambda v: curve(np.asarray(v, np.float64) * gain)


def tone_curve(knots):
    """Função luz linear -> luz linear a partir de pontos no domínio codificado."""
    spline = PchipInterpolator(*zip(*knots))
    return lambda v: _decode(spline(_encode(np.asarray(v, np.float64))))


# --------------------------------------------------------------------------
# DNG linear (ProRAW e Samsung), que o LibRaw não abre em JPEG XL
# --------------------------------------------------------------------------
def _rational(value, shape=None):
    a = np.asarray(value, np.float64).reshape(-1, 2)
    a = a[:, 0] / np.where(a[:, 1] == 0, 1, a[:, 1])
    return a.reshape(shape) if shape else a


def camera_to_srgb(tags):
    """Matriz RGB da câmera -> sRGB linear pelo procedimento da especificação DNG."""
    def matrix(code):
        return _rational(tags[code], (3, 3)) if code in tags else None

    color = [matrix(50721), matrix(50722)]
    if color[0] is None:
        raise RawError("o DNG não traz a calibração de cor da câmera")
    if color[1] is None:
        color[1] = color[0]
    forward = [matrix(50964), matrix(50965)]
    calib = [np.eye(3) if matrix(c) is None else matrix(c) for c in (50723, 50724)]
    balance = np.diag(_rational(tags[50727])) if 50727 in tags else np.eye(3)
    kelvin = [ILLUMINANT_K.get(int(tags.get(c, 0)), 5000) for c in (50778, 50779)]
    neutral = _rational(tags[50728]) if 50728 in tags else None

    def blend(pair, k):
        if kelvin[0] == kelvin[1]:
            return pair[0]
        g = np.clip((1 / k - 1 / kelvin[1]) / (1 / kelvin[0] - 1 / kelvin[1]), 0, 1)
        return g * pair[0] + (1 - g) * pair[1]

    def to_camera(k):
        return balance @ blend(calib, k) @ blend(color, k)

    # A temperatura da cena depende da matriz, e a matriz depende da temperatura.
    k = 5003.0
    if neutral is None:
        neutral = to_camera(k) @ D50
    for _ in range(30):
        white = np.linalg.solve(to_camera(k), neutral)
        px, py = white[0] / white.sum(), white[1] / white.sum()
        n = (px - 0.3320) / (0.1858 - py)
        new = float(np.clip(((449 * n + 3525) * n + 6823.3) * n + 5520.33, 2000, 25000))  # McCamy
        if abs(new - k) < 1:
            break
        k = new
    if forward[0] is not None:
        if forward[1] is None:
            forward[1] = forward[0]
        undo = np.linalg.inv(balance @ blend(calib, k))
        to_xyz = blend(forward, k) @ np.diag(1 / (undo @ neutral)) @ undo
    else:
        white = white / white[1]
        adapt = np.linalg.inv(BRADFORD) @ np.diag((BRADFORD @ D50) / (BRADFORD @ white)) @ BRADFORD
        to_xyz = adapt @ np.linalg.inv(to_camera(k)) 
    m = XYZ_D50_TO_SRGB @ to_xyz @ np.diag(neutral)  # entra com o branco já em (1, 1, 1)
    return m / m.sum(axis=1, keepdims=True), neutral


def _linear_dng(page, tags):
    """Decodifica a imagem principal e a leva à gama ampla, em 16 bits."""
    own = {t.code: t.value for t in page.tags}
    if 52547 in own or 52536 in own:
        raise RawError("DNG com pixels entrelaçados")
    a = page.asarray()
    if a.ndim != 3 or a.shape[2] != 3 or a.dtype.kind != "u":
        raise RawError("organização de pixels não suportada")
    top = 2 ** (8 * a.dtype.itemsize) - 1

    def per_channel(code, default):
        v = own.get(code)
        v = np.atleast_1d(np.asarray(default if v is None else v, np.float64))
        if code == 50714 and page.tags[code].dtype in (5, 10):
            v = _rational(v)
        return v[:3] if v.size == 3 else np.full(3, v.mean())

    table = np.asarray(own.get(50712, ()), np.float64)
    black = per_channel(50714, 0) if 50714 in own else np.zeros(3)
    white = per_channel(50717, 2 ** int(np.max(own.get(258, 16))) - 1)
    matrix, neutral = camera_to_srgb(tags)
    codes = np.arange(top + 1, dtype=np.float64)
    if table.size:
        codes = table[np.minimum(codes, table.size - 1).astype(int)]
    # Balanço de branco com corte no mesmo ponto, para o céu estourado não ficar rosa.
    gain = neutral.max() / neutral
    luts = [np.float32(np.clip((codes - black[i]) / (white[i] - black[i]) * gain[i], 0, 1))
            for i in range(3)]
    matrix = np.float32(WIDE @ matrix)
    out = np.empty(a.shape, np.uint16)
    for y in range(0, a.shape[0], 256):  # em faixas: 48 MP em ponto flutuante não cabem à toa
        rows = a[y:y + 256]
        lin = cv2.merge([luts[i][rows[..., i]] for i in range(3)])
        out[y:y + 256] = np.clip(cv2.transform(lin, matrix), 0, 1) * 65535 + 0.5
    if 50719 in own and 50720 in own:
        def pair(code):
            v = own[code]
            return (_rational(v) if len(v) == 4 else np.asarray(v, float)).round().astype(int)
        (x, y), (w, h) = pair(50719), pair(50720)
        out = out[y:y + h, x:x + w]
    return out


# --------------------------------------------------------------------------
# Leitura
# --------------------------------------------------------------------------
def _open_tiff(data):
    """(páginas, campos) do contêiner TIFF. Nem todo RAW é TIFF."""
    try:
        tif = tifffile.TiffFile(io.BytesIO(data))
        pages = [q for p in tif.pages for q in [p, *(p.pages or [])]]
        return pages, {t.code: t.value for t in tif.pages[0].tags}
    except Exception:
        return [], {}


def _tiff_preview(pages):
    """Maior JPEG embutido de um DNG que o LibRaw recusou."""
    best = None
    for p in pages:
        if getattr(p.photometric, "name", "") == "YCBCR" and (best is None or p.size > best.size):
            best = p
    if best is None:
        return None
    a = best.asarray()
    return a if a.ndim == 3 and a.dtype == np.uint8 else None


def _thumb(raw):
    """(pixels, ICC, orientação, EXIF) da prévia, ou None."""
    try:
        t = raw.extract_thumb()
        if t.format != rawpy.ThumbFormat.JPEG:
            return None
        with Image.open(io.BytesIO(t.data)) as im:
            exif = im.getexif()
            tags = {c: exif.get(c) for c in (272, 306, 315, 33432) if exif.get(c)}
            tags[36867] = exif.get_ifd(0x8769).get(36867)
            # Sem EXIF na prévia, o LibRaw inventa um com a data de 1969.
            tags = {c: v for c, v in tags.items() if v and not str(v).startswith(("1969:", "1970:"))}
            return np.asarray(im.convert("RGB")), im.info.get("icc_profile"), exif.get(274), tags
    except Exception:
        return None


def _luma(a):
    a = a[::max(1, a.shape[0] // 500), ::max(1, a.shape[1] // 500)]
    return (a @ np.array([0.2126, 0.7152, 0.0722]) / np.iinfo(a.dtype).max).ravel()


def develop(data):
    """Revela o arquivo. Levanta RawError se nem a prévia puder ser usada."""
    pages, tags = _open_tiff(data)
    orientation = int(tags.get(274) or 1)
    icc, turn, pixels, reason = None, None, None, "formato não suportado"
    try:
        preview = _tiff_preview(pages) if 50706 in tags else None
    except Exception:
        preview = None

    if rawpy:
        try:
            with rawpy.imread(io.BytesIO(data)) as raw:
                found = _thumb(raw)
                if found:
                    shown, *more, extra = found
                    tags = {**extra, **tags}
                    # Com a prévia dividida em tiras, o LibRaw devolve só a primeira.
                    if preview is None or shown.size >= preview.size:
                        preview, (icc, turn) = shown, more
                known = 50721 in tags or np.any(raw.rgb_xyz_matrix)
                if not known or min(raw.camera_whitebalance[:3]) <= 0:
                    reason = "câmera desconhecida, as cores sairiam erradas"
                else:
                    pixels = raw.postprocess(
                        use_camera_wb=True, no_auto_bright=True, output_bps=16, gamma=(1, 1),
                        output_color=rawpy.ColorSpace.ProPhoto)
                    orientation = 1  # o LibRaw já entrega a foto em pé
        except rawpy.LibRawError:
            pass
    if pixels is None:
        main = next((p for p in pages if getattr(p.photometric, "name", "") == "LINEAR_RAW"), None)
        if main is not None:
            try:
                pixels = _linear_dng(main, tags)
            except RawError as exc:
                reason = str(exc)
            except MemoryError:
                raise
            except Exception as exc:
                reason = f"dados ilegíveis ({exc})"

    if pixels is not None:
        if preview is not None:
            curve = match_curve(_luma(pixels), _luma(preview))
        else:
            curve = tone_curve(DEFAULT_KNOTS)
        return Developed(pixels, orientation, curve, None, tags)
    if preview is not None and max(preview.shape[:2]) >= 1500:
        return Developed(preview, int(turn or orientation), None, icc, {**tags, "motivo": reason})
    raise RawError(f"não foi possível abrir este RAW ({reason})")
