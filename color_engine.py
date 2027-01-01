"""Motor de cor do Photomonic.

Tudo aqui é matemática sobre os pixels originais: nada é gerado, sem inpainting
e sem redimensionar o resultado. O trabalho é feito em float32. A única rede
neural é o YuNet, que devolve a posição dos rostos e nunca toca nos pixels.

Fluxo:
    load_image  -> RGB linear sRGB *sem corte* (valores <0 e >1 são preservados)
    diagnose    -> medidas do original
    build_base  -> balanço de branco, véu, ruído, base iPhone     (CIE Lab)
    render_look -> look, nitidez, grão, auditoria, gama, codificação sRGB
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import struct
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

os.environ.setdefault("OPENCV_LOG_LEVEL", "ERROR")

import cv2
import imagecodecs
import numpy as np
import tifffile
from PIL import Image, ImageCms, UnidentifiedImageError
from scipy.interpolate import PchipInterpolator

import raw_reader

try:
    import pillow_heif

    pillow_heif.register_heif_opener()
except ImportError:  # suporte opcional
    pillow_heif = None

Image.MAX_IMAGE_PIXELS = 400_000_000

HEIF = {".heic", ".heif", ".hif"}
EXTENSIONS = {".jpg", ".jpeg", ".jpe", ".jfif", ".png", ".tif", ".tiff", ".webp", ".bmp",
              ".avif", ".jxl", ".jp2"} | raw_reader.EXTENSIONS
if pillow_heif:
    EXTENSIONS |= HEIF

THREADS = max(1, (os.cpu_count() or 2) - 1)  # sobra um núcleo para a interface
cv2.setNumThreads(THREADS)


class Cancelled(Exception):
    """O usuário cancelou o processamento."""


class ImageError(Exception):
    """Arquivo que não pode ser processado, com mensagem legível."""


# --------------------------------------------------------------------------
# Constantes de cor
# --------------------------------------------------------------------------
RGB2XYZ = np.array(
    [[0.4124564, 0.3575761, 0.1804375],
     [0.2126729, 0.7151522, 0.0721750],
     [0.0193339, 0.1191920, 0.9503041]], np.float64)
WHITE = RGB2XYZ.sum(axis=1)
RGB2XYZN = (RGB2XYZ / WHITE[:, None]).astype(np.float32)  # branco -> (1,1,1)
XYZN2RGB = np.linalg.inv(RGB2XYZ / WHITE[:, None]).astype(np.float32)
LUMA = RGB2XYZ[1].astype(np.float32)

# Primárias sRGB já adaptadas a D50 (é assim que um perfil ICC as descreve)
SRGB_D50 = np.array(
    [[0.4360747, 0.3850649, 0.1430804],
     [0.2225045, 0.7168786, 0.0606169],
     [0.0139322, 0.0971045, 0.7141733]], np.float64)
ADOBE_D50 = np.array(
    [[0.6097559, 0.2052401, 0.1492240],
     [0.3111242, 0.6256560, 0.0632197],
     [0.0194811, 0.0608902, 0.7448387]], np.float64)
BT2020_D50 = np.array(
    [[0.6734241, 0.1656411, 0.1251286],
     [0.2790177, 0.6753402, 0.0456377],
     [-0.0019300, 0.0299784, 0.7973330]], np.float64)
P3_D50 = np.array(
    [[0.5151187, 0.2919778, 0.1571035],
     [0.2411892, 0.6922441, 0.0665668],
     [-0.0010505, 0.0418791, 0.7840713]], np.float64)


def srgb_decode(v):
    v = np.asarray(v, np.float64)
    return np.where(v <= 0.04045, v / 12.92, ((np.maximum(v, 0) + 0.055) / 1.055) ** 2.4)


def srgb_encode(x):
    x = np.asarray(x)
    return np.where(x <= 0.0031308, x * 12.92,
                    1.055 * np.power(np.maximum(x, 0.0031308), 1 / 2.4) - 0.055)


# Limiares da auditoria: 99% e 2% do valor sRGB codificado, levados a luz linear.
HIGH_LIN = float(srgb_decode(0.99))
LOW_LIN = float(srgb_decode(0.02))


def smoothstep(lo, hi, x):
    t = np.clip((x - lo) / (hi - lo), 0, 1)
    return t * t * (3 - 2 * t)


def _by_rows(fn, height):
    """Executa fn(slice) em faixas horizontais, em paralelo."""
    step = max(64, min(512, height // THREADS + 1))
    parts = [slice(y, min(y + step, height)) for y in range(0, height, step)]
    if len(parts) == 1 or THREADS == 1:
        for p in parts:
            fn(p)
        return
    with ThreadPoolExecutor(THREADS) as pool:
        list(pool.map(fn, parts))


def linear_to_lab(rgb):
    out = np.empty_like(rgb)

    def work(s):
        xyz = cv2.transform(rgb[s], RGB2XYZN)
        f = np.where(xyz > 0.008856452, np.cbrt(xyz), xyz * 7.787037 + 0.13793103)
        out[s, :, 0] = 116 * f[..., 1] - 16
        out[s, :, 1] = 500 * (f[..., 0] - f[..., 1])
        out[s, :, 2] = 200 * (f[..., 1] - f[..., 2])

    _by_rows(work, rgb.shape[0])
    return out


def lab_to_linear(lab):
    out = np.empty_like(lab)

    def work(s):
        p = lab[s]
        fy = (p[..., 0] + 16) / 116
        f = np.stack([fy + p[..., 1] / 500, fy, fy - p[..., 2] / 200], -1)
        xyz = np.where(f > 0.20689655, f * f * f, (f - 0.13793103) * 0.12841855)
        out[s] = cv2.transform(xyz.astype(np.float32), XYZN2RGB)

    _by_rows(work, lab.shape[0])
    return out


def encode_srgb(lin):
    """RGB linear -> sRGB codificado em [0,1]. Opera no próprio array."""
    def work(s):
        lin[s] = srgb_encode(np.clip(lin[s], 0, 1))

    _by_rows(work, lin.shape[0])
    return lin


def luminance(lin):
    return cv2.transform(lin, LUMA[None, :])


# --------------------------------------------------------------------------
# Compressão de gama
# --------------------------------------------------------------------------
def compress_gamut(lin, knee=0.9):
    """Traz para dentro do sRGB somente se a imagem realmente sair dele.

    A saturação de cada pixel é medida em relação à borda do cubo sRGB na mesma
    luminância (1 = na borda). Quando existem excursões, a faixa [knee, máximo]
    é comprimida suavemente para [knee, 1]: dois vermelhos distintos fora da
    gama continuam distintos dentro dela. Luminância e cinzas não mudam.
    Opera no próprio array; devolve o percentual de pixels fora da gama.
    """
    h = lin.shape[0]
    sat = np.empty(lin.shape[:2], np.float32)

    def measure(s):
        p = lin[s]
        y = p @ LUMA
        r, g, b = p[..., 0], p[..., 1], p[..., 2]  # muito mais rápido que max(axis=-1)
        hi, lo = np.maximum(np.maximum(r, g), b), np.minimum(np.minimum(r, g), b)
        up = (hi - y) / np.maximum(1 - y, 1e-4)
        dn = (y - lo) / np.maximum(y, 1e-4)
        sat[s] = np.maximum(up, dn)

    _by_rows(measure, h)
    sample = sat[::3, ::3]
    # pretos quase puros têm saturação numericamente instável; não contam
    solid = (lin[::3, ::3] @ LUMA) > 0.002
    outside = float(np.mean((sample > 1.002) & solid) * 100)
    values = sample[solid]
    peak = float(np.percentile(values, 99.95)) if values.size else 1.0
    peak = min(peak, 2.5)
    soft = peak > 1.002
    xm = max((peak - knee) / (1 - knee), 1.0001)

    def apply(s):
        p, q = lin[s], sat[s]
        if soft:
            x = np.maximum(q - knee, 0) / (1 - knee)
            target = np.where(q > knee, knee + (1 - knee) * np.minimum(
                x * (1 + x / (xm * xm)) / (1 + x), 1), q)
        else:
            target = np.minimum(q, 1)
        k = np.where(q > 1e-6, target / np.maximum(q, 1e-6), 1)[..., None]
        y = np.clip(p @ LUMA, 0, 1)[..., None]
        lin[s] = y + (p - (p @ LUMA)[..., None]) * k

    _by_rows(apply, h)
    return outside


# --------------------------------------------------------------------------
# Perfis ICC
# --------------------------------------------------------------------------
def _icc_tags(data):
    count = struct.unpack(">I", data[128:132])[0]
    tags = {}
    for i in range(min(count, 200)):
        sig, off, size = struct.unpack(">4sII", data[132 + 12 * i:144 + 12 * i])
        tags[sig] = data[off:off + size]
    return tags


def _icc_curve(tag):
    """Devolve uma função codificado[0,1] -> linear para tags curv/para."""
    kind = tag[:4]
    if kind == b"curv":
        n = struct.unpack(">I", tag[8:12])[0]
        if n == 0:
            return lambda v: v
        table = np.frombuffer(tag[12:12 + 2 * n], ">u2").astype(np.float64)
        if n == 1:
            gamma = table[0] / 256
            return lambda v: v ** gamma
        xs = np.linspace(0, 1, n)
        return lambda v: np.interp(v, xs, table / 65535)
    if kind == b"para":
        ftype = struct.unpack(">H", tag[8:10])[0]
        n = [1, 3, 4, 5, 7][ftype]
        p = np.frombuffer(tag[12:12 + 4 * n], ">i4") / 65536
        g, a, b, c, d, e, f = (list(p) + [0] * 7)[:7]
        if ftype == 0:
            return lambda v: v ** g
        if ftype in (1, 2):
            off = c if ftype == 2 else 0.0
            return lambda v: np.where(v >= -b / a, np.maximum(a * v + b, 0) ** g + off, off)
        return lambda v: np.where(v >= d, np.maximum(a * v + b, 0) ** g + e, c * v + f)
    raise ValueError("curva ICC desconhecida")


def _soften_hdr(light):
    """Comprime o que passa do branco, sem mexer nos tons abaixo de 60%."""
    k = 0.6
    return np.where(light <= k, light, k + (1 - k) * (1 - np.exp(-(light - k) / (1 - k))))


def _pq_decode(v):
    """Curva PQ (HDR10). O branco de referência, 203 nits, vira 1."""
    p = np.asarray(v, np.float64) ** (1 / 78.84375)
    nits = 10000 * (np.maximum(p - 0.8359375, 0) / (18.8515625 - 18.6875 * p)) ** (1 / 0.1593017578125)
    return _soften_hdr(nits / 203)


def _hlg_decode(v):
    """Curva HLG numa tela de 1000 nits, com o mesmo branco de referência."""
    v = np.asarray(v, np.float64)
    scene = np.where(v <= 0.5, v * v / 3, (np.exp((v - 0.55991073) / 0.17883277) + 0.28466892) / 12)
    return _soften_hdr(1000 * scene ** 1.2 / 203)


def _coded_space(primaries, transfer):
    """Espaço declarado por códigos (AVIF, HEIF, JPEG XL), ou None se for sRGB."""
    curves = {16: (_pq_decode, " HDR (PQ)"), 18: (_hlg_decode, " HDR (HLG)")}
    spaces = {9: ("Rec. 2020", BT2020_D50), 11: ("Display P3", P3_D50), 12: ("Display P3", P3_D50)}
    curve, suffix = curves.get(transfer, (srgb_decode, ""))
    name, cols = spaces.get(primaries, ("sRGB", SRGB_D50))
    return (name + (suffix or " (declarado)"), cols, curve) if suffix or cols is not SRGB_D50 else None


def _to_srgb_matrix(colorants_d50):
    m = np.linalg.inv(SRGB_D50) @ colorants_d50
    m = m / m.sum(axis=1, keepdims=True)  # branco do perfil -> branco exato
    if np.abs(m - np.eye(3)).max() < 0.003:
        return None  # é sRGB: evita arredondamento inútil
    return m


def parse_matrix_profile(icc):
    """(curvas, matriz para sRGB linear) ou None se o perfil for por tabela."""
    try:
        if icc[16:20] == b"GRAY":
            curve = _icc_curve(_icc_tags(icc)[b"kTRC"])
            return [curve] * 3, None
        if icc[16:20] != b"RGB ":
            return None
        tags = _icc_tags(icc)
        cols = [np.frombuffer(tags[k][8:20], ">i4") / 65536 for k in (b"rXYZ", b"gXYZ", b"bXYZ")]
        curves = [_icc_curve(tags[k]) for k in (b"rTRC", b"gTRC", b"bTRC")]
        return curves, _to_srgb_matrix(np.stack(cols, axis=1))
    except (KeyError, ValueError, struct.error, IndexError):
        return None


def profile_name(icc):
    try:
        text = ImageCms.getProfileDescription(ImageCms.ImageCmsProfile(io.BytesIO(icc)))
        return " ".join(text.split()) or "Perfil sem nome"
    except Exception:
        return "Perfil ilegível"


# --------------------------------------------------------------------------
# Leitura
# --------------------------------------------------------------------------
@dataclass
class SourceImage:
    path: Path
    linear: np.ndarray            # float32, sRGB linear, sem corte
    bits: int
    icc: str
    orientation: int
    sha256: str
    notes: list = field(default_factory=list)
    author: str = ""
    copyright: str = ""
    camera: str = ""
    hour: int | None = None       # hora local do clique, se o EXIF tiver
    faces: list = field(default_factory=list)  # (cx, cy, largura, altura) relativos

    @property
    def size(self):
        return self.linear.shape[1], self.linear.shape[0]


def file_sha256(path):
    with open(path, "rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _orient(a, o):
    if o == 2:
        a = a[:, ::-1]
    elif o == 3:
        a = a[::-1, ::-1]
    elif o == 4:
        a = a[::-1]
    elif o == 5:
        a = a.transpose(1, 0, 2)
    elif o == 6:
        a = a.transpose(1, 0, 2)[:, ::-1]
    elif o == 7:
        a = a.transpose(1, 0, 2)[::-1, ::-1]
    elif o == 8:
        a = a.transpose(1, 0, 2)[::-1]
    return np.ascontiguousarray(a)


def _read_tiff(data, meta):
    """TIFF pelo tifffile, que preserva 16 bits (o Pillow reduziria a 8)."""
    with tifffile.TiffFile(io.BytesIO(data)) as tif:
        page = tif.pages[0]
        photometric = getattr(page.photometric, "name", "")
        if photometric not in ("RGB", "MINISBLACK", "MINISWHITE", "YCBCR"):
            return None
        a = page.asarray()
        if a.dtype.kind not in "uf" or a.dtype.itemsize > 4 or a.dtype == np.uint32:
            return None
        if a.ndim == 3 and page.planarconfig == 2:
            a = a.transpose(1, 2, 0)
        if a.ndim == 2:
            a = a[..., None]
        if a.ndim != 3:
            return None
        if photometric == "MINISWHITE":
            a = (np.iinfo(a.dtype).max - a) if a.dtype.kind == "u" else 1 - a
        icc = page.tags.get(34675)
        meta["icc"] = bytes(icc.value) if icc else None
        o = page.tags.get(274)
        meta["orientation"] = int(o.value) if o else 1
        for tag, key in ((315, "author"), (33432, "copyright")):
            t = page.tags.get(tag)
            if t:
                meta[key] = str(t.value)
        return a


def _read_raw(data, meta):
    try:
        dev = raw_reader.develop(data)
    except raw_reader.RawError as exc:
        raise ImageError(str(exc)) from None
    tags = dev.tags
    meta["orientation"] = dev.orientation
    meta["author"], meta["copyright"], meta["camera"] = (str(tags.get(c) or "") for c in (315, 33432, 272))
    exif = tags.get(34665) if isinstance(tags.get(34665), dict) else {}
    taken = str(exif.get("DateTimeOriginal") or tags.get(36867) or tags.get(306) or "")
    if taken[11:13].isdigit():
        meta["hour"] = int(taken[11:13])
    if dev.curve:
        meta["developed"] = ("RAW revelado", raw_reader.WIDE_TO_SRGB, dev.curve)
    else:
        meta["icc"] = dev.icc
        meta["label"] = "prévia JPEG do RAW"
        meta["notes"] = [f"RAW não revelado ({tags['motivo']}); usada a prévia JPEG de 8 bits que a câmera gravou"]
    return dev.pixels


def _read_jxl(data, meta):
    info = imagecodecs.jpegxl_info(data)
    a = imagecodecs.jpegxl_decode(data, index=0, numthreads=THREADS)
    if a.dtype.kind == "f":
        a = (np.clip(a.astype(np.float32), 0, 1) * 65535 + 0.5).astype(np.uint16)
    primaries, transfer = int(info["primaries"] or 0), int(info["transfer"] or 0)
    if primaries in (1, 9, 11) and transfer in (13, 16, 18):
        space = _coded_space(primaries, transfer)
        if space:
            meta["assumed"] = space
    elif info["iccprofile"]:
        meta["icc"] = bytes(info["iccprofile"])
    return a[..., None] if a.ndim == 2 else a


def _nclx(data):
    """(primárias, curva) declaradas no contêiner HEIF/AVIF."""
    at = data.find(b"colrnclx")
    return struct.unpack(">HH", data[at + 8:at + 12]) if at >= 0 and len(data) >= at + 12 else (1, 13)


def _decode_pixels(path, data, meta):
    ext = path.suffix.lower()
    if ext in raw_reader.EXTENSIONS:
        return _read_raw(data, meta)
    if ext == ".jxl":
        return _read_jxl(data, meta)
    if ext in (".tif", ".tiff"):
        a = _read_tiff(data, meta)
        if a is not None:
            return a

    with Image.open(io.BytesIO(data)) as im:
        exif = im.getexif()
        meta["orientation"] = int(exif.get(274, 1) or 1)
        meta["author"] = str(exif.get(315, "") or "")
        meta["copyright"] = str(exif.get(33432, "") or "")
        meta["camera"] = str(exif.get(272, "") or "")
        taken = str(exif.get_ifd(0x8769).get(36867) or exif.get(306) or "")
        if taken[11:13].isdigit():
            meta["hour"] = int(taken[11:13])
        meta["icc"] = im.info.get("icc_profile")
        if not meta["icc"]:
            if exif.get_ifd(0xA005).get(1) == "R03":
                meta["assumed"] = ("Adobe RGB (pelo EXIF)", ADOBE_D50, lambda v: v ** 2.19921875)
            elif ext in HEIF or ext == ".avif":
                space = _coded_space(*_nclx(data))
                if space:
                    meta["assumed"] = space

        if ext == ".avif":
            depth = imagecodecs.avif_info(data).get("bitspersample") or 8
            if depth > 8:
                a = imagecodecs.avif_decode(data, index=0, numthreads=THREADS)
                return (a[..., None] if a.ndim == 2 else a) << (16 - depth)
        if ext in HEIF:
            # o decodificador já aplica a rotação do contêiner
            meta["shown_orientation"] = int(im.info.get("original_orientation") or 1)
            meta["orientation"] = 1
            if (im.info.get("bit_depth") or 8) > 8:
                hf = pillow_heif.open_heif(io.BytesIO(data), convert_hdr_to_8bit=False)
                return np.asarray(hf)
        if ext == ".png" and data[24] == 16:
            a = cv2.imdecode(np.frombuffer(data, np.uint8), cv2.IMREAD_UNCHANGED)
            if a is None:
                raise ImageError("PNG de 16 bits ilegível")
            if a.ndim == 2:
                return a[..., None]
            return a[..., [2, 1, 0, 3][:a.shape[2]]]

        if im.mode == "CMYK" or (meta["icc"] and im.mode in ("RGB", "RGBA")
                                 and parse_matrix_profile(meta["icc"]) is None):
            # Perfis por tabela (impressão, scanner): só o LittleCMS resolve.
            meta["lut"] = True
            srgb = ImageCms.createProfile("sRGB")
            if meta["icc"]:
                src = ImageCms.ImageCmsProfile(io.BytesIO(meta["icc"]))
                rgb = im if im.mode == "CMYK" else im.convert("RGB")
                return np.asarray(ImageCms.profileToProfile(
                    rgb, src, srgb, renderingIntent=ImageCms.Intent.PERCEPTUAL, outputMode="RGB"))
            return np.asarray(im.convert("RGB"))
        if im.mode in ("I;16", "I;16B", "I;16L"):
            return np.asarray(im).astype(np.uint16)[..., None]
        if im.mode == "L":
            return np.asarray(im)[..., None]
        alpha = im.mode in ("RGBA", "LA", "PA") or "transparency" in im.info
        return np.asarray(im.convert("RGBA" if alpha else "RGB"))


def load_image(path):
    """Lê o arquivo e devolve RGB linear sRGB float32, sem cortar a gama."""
    path = Path(path)
    data = path.read_bytes()  # também evita o bug do cv2.imread com acentos no Windows
    meta = {"icc": None, "orientation": 1, "author": "", "copyright": ""}
    try:
        a = _decode_pixels(path, data, meta)
    except (ImageError, MemoryError):
        raise
    except UnidentifiedImageError:
        raise ImageError("arquivo corrompido ou em formato não reconhecido") from None
    except Exception as exc:
        raise ImageError(f"não foi possível ler a imagem ({exc})") from exc
    notes = meta.get("notes", [])

    # curva e matriz do espaço de origem
    curves, matrix, name = [srgb_decode] * 3, None, "sRGB (sem perfil embutido)"
    if meta["icc"]:
        name = profile_name(meta["icc"])
        parsed = None if meta.get("lut") else parse_matrix_profile(meta["icc"])
        if parsed:
            curves, matrix = parsed
        elif not meta.get("lut"):
            notes.append("Perfil ICC não suportado nesta profundidade; tratado como sRGB")
        else:
            notes.append("Perfil por tabela convertido pelo LittleCMS em 8 bits, intenção perceptual")
    elif "developed" in meta:
        name, matrix, curve = meta["developed"]
        curves = [curve] * 3
    elif "assumed" in meta:
        name, cols, curve = meta["assumed"]
        curves, matrix = [curve] * 3, _to_srgb_matrix(cols)
    elif meta.get("lut"):
        notes.append("CMYK sem perfil: conversão aproximada")

    if "label" in meta:
        name = f"{meta['label']}, {name}"
    channels = a.shape[2]
    alpha = a[..., -1] if channels in (2, 4) else None
    color = a[..., :3] if channels >= 3 else np.repeat(a[..., :1], 3, axis=2)
    if a.dtype.kind == "f":
        bits = 32
        lin = np.ascontiguousarray(color, np.float32).copy()
        notes.append("TIFF em ponto flutuante interpretado como luz linear")
        full = 1.0
    else:
        bits = a.dtype.itemsize * 8
        full = 2 ** bits - 1
        codes = np.linspace(0, 1, full + 1)
        luts = [np.asarray(c(codes), np.float32) for c in curves]
        lin = np.empty(color.shape, np.float32)

        def work(s):
            for i in range(3):
                lin[s, :, i] = luts[i][color[s, :, i]]

        _by_rows(work, lin.shape[0])
    if alpha is not None and alpha.min() < full:
        k = (alpha.astype(np.float32) / full)[..., None]
        lin = lin * k + (1 - k)
        notes.append("Transparência achatada sobre branco")
    if matrix is not None:
        lin = cv2.transform(lin, matrix.astype(np.float32))
    lin = _orient(lin, meta["orientation"])
    if min(lin.shape[:2]) < 32:
        raise ImageError("imagem menor que 32 px")

    if b"trainedAlgorithmicMedia" in data:
        notes.append("O arquivo declara conteúdo gerado por IA; essa declaração não vai para as cópias limpas")
    elif b"c2pa" in data:
        notes.append("O arquivo tem Content Credentials (C2PA); elas não vão para as cópias limpas")

    return SourceImage(path, lin, bits, name,
                       meta.get("shown_orientation", meta["orientation"]),
                       hashlib.sha256(data).hexdigest(), notes,
                       meta["author"].strip("\0 "), meta["copyright"].strip("\0 "),
                       meta.get("camera", "").strip("\0 "), meta.get("hour"), find_faces(lin))


# --------------------------------------------------------------------------
# Localização de rostos (só posição)
# --------------------------------------------------------------------------
_face_lock = threading.Lock()
_face_net = None


def find_faces(lin):
    """Caixas relativas dos rostos, do maior para o menor. Falhou? Lista vazia."""
    global _face_net
    thumb = _small(lin, 800)
    bgr = (srgb_encode(np.clip(thumb, 0, 1))[..., ::-1] * 255).astype(np.uint8)
    bgr = np.ascontiguousarray(bgr)
    h, w = bgr.shape[:2]
    try:
        with _face_lock:
            if _face_net is None:
                # pelos bytes, porque o OpenCV não abre caminhos com acento no Windows
                model = np.frombuffer(resource("localizador_rosto.onnx").read_bytes(), np.uint8)
                _face_net = cv2.FaceDetectorYN.create("onnx", model, np.empty(0, np.uint8), (w, h), 0.8)
            _face_net.setInputSize((w, h))
            _, found = _face_net.detect(bgr)
    except (cv2.error, OSError):
        return []
    faces = [((x + fw / 2) / w, (y + fh / 2) / h, fw / w, fh / h)
             for x, y, fw, fh in (found[:, :4].tolist() if found is not None else [])]
    return sorted(faces, key=lambda f: -f[2] * f[3])


# --------------------------------------------------------------------------
# Diagnóstico
# --------------------------------------------------------------------------
def tone_metrics(lin):
    """Percentuais de altas luzes (>99%) e sombras (<2%) pela luminância sRGB."""
    y = luminance(lin)
    return {"altas": float(np.count_nonzero(y > HIGH_LIN) / y.size * 100),
            "sombras": float(np.count_nonzero(y < LOW_LIN) / y.size * 100)}


def _noise_sigma(plane):
    """Desvio do ruído: mediana robusta por blocos, usando os blocos mais lisos."""
    k = np.array([[1, -2, 1], [-2, 4, -2], [1, -2, 1]], np.float32) / 6
    r = np.abs(cv2.filter2D(plane, -1, k))
    t = 32
    h, w = (r.shape[0] // t) * t, (r.shape[1] // t) * t
    if h == 0 or w == 0:
        return float(np.median(r) / 0.6745)
    step = max(1, int(np.sqrt(h * w / (t * t) / 1500)))  # ~1500 blocos bastam
    blocks = r[:h, :w].reshape(h // t, t, w // t, t)[::step, :, ::step]
    med = np.median(blocks, axis=(1, 3))
    return float(np.percentile(med, 25) / 0.6745)


def diagnose(src):
    lin = src.linear
    y = np.clip(luminance(lin[::2, ::2] if lin.size > 6e6 else lin), 0, 1)
    p01, p50, p99 = srgb_encode(np.percentile(y, [1, 50, 99])) * 100
    d = tone_metrics(lin)
    crop = lin[: 4096, : 4096]
    lab = linear_to_lab(np.ascontiguousarray(crop))
    half = cv2.resize(lab[..., 1:], None, fx=0.5, fy=0.5, interpolation=cv2.INTER_AREA)
    d.update(
        largura=src.size[0], altura=src.size[1], megapixels=src.size[0] * src.size[1] / 1e6,
        bits=src.bits, icc=src.icc, orientacao=src.orientation,
        p01=float(p01), p50=float(p50), p99=float(p99),
        ruido_L=_noise_sigma(lab[..., 0]),
        ruido_ab=max(_noise_sigma(half[..., 0]), _noise_sigma(half[..., 1])),
        camera=src.camera, rostos=len(src.faces),
        fora_srgb=float(np.mean((lin[::3, ::3].min(-1) < -0.002) | (lin[::3, ::3].max(-1) > 1.002)) * 100),
    )
    return d


# --------------------------------------------------------------------------
# Ferramentas espaciais
# --------------------------------------------------------------------------
def _small(img, long_side):
    s = long_side / max(img.shape[:2])
    if s >= 1:
        return img.copy()
    return cv2.resize(img, None, fx=s, fy=s, interpolation=cv2.INTER_AREA)


def _full(mask, shape):
    return cv2.resize(mask, (shape[1], shape[0]), interpolation=cv2.INTER_CUBIC)


def _edge_aware_base(L, radius, eps=60.0):
    """Filtro guiado rápido: separa a base sem criar halo nas bordas fortes."""
    s = max(1, int(radius / 6))
    small = cv2.resize(L, None, fx=1 / s, fy=1 / s, interpolation=cv2.INTER_AREA) if s > 1 else L
    r = max(1, int(radius / s))
    k = (2 * r + 1, 2 * r + 1)
    mean = cv2.blur(small, k)
    var = cv2.blur(small * small, k) - mean * mean
    a = np.maximum(var, 0) / (np.maximum(var, 0) + eps)
    b = mean * (1 - a)
    a, b = cv2.blur(a, k), cv2.blur(b, k)
    if s > 1:
        size = (L.shape[1], L.shape[0])
        a = cv2.resize(a, size, interpolation=cv2.INTER_LINEAR)
        b = cv2.resize(b, size, interpolation=cv2.INTER_LINEAR)
    return a * L + b


def _people_mask(shape, faces, wide, tall, down=0.0):
    """Elipses suaves ao redor dos rostos principais (ignora figurantes ao fundo)."""
    h, w = shape
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    out = np.zeros((h, w), np.float32)
    for cx, cy, fw, fh in faces:
        if fw * fh < 0.15 * faces[0][2] * faces[0][3]:
            continue
        dx, dy = (xx - cx * w) / (wide * fw * w), (yy - (cy + down * fh) * h) / (tall * fh * h)
        out = np.maximum(out, np.exp(-0.5 * (dx * dx + dy * dy) ** 1.5))
    return out.astype(np.float32)


def _skin_guard(thumb, faces):
    """Onde pode haver pele, de qualquer tom. Pele escura não é sombra a corrigir."""
    L, a, b = thumb[..., 0], thumb[..., 1], thumb[..., 2]
    chroma, hue = np.hypot(a, b), np.degrees(np.arctan2(b, a))
    skin = np.exp(-0.5 * ((hue - 56) / 16) ** 4) * smoothstep(2.5, 5.5, chroma) * smoothstep(4, 9, L)
    skin = cv2.GaussianBlur(skin.astype(np.float32), (0, 0), 3)
    return np.maximum(np.clip(skin * 1.3, 0, 1), np.clip(1.3 * _people_mask(L.shape, faces, 0.9, 1.0), 0, 1))


def subject_map(L_small, faces=()):
    """Onde provavelmente está o assunto: rostos, detalhe em foco e o centro."""
    h, w = L_small.shape
    detail = np.minimum(np.abs(L_small - cv2.GaussianBlur(L_small, (0, 0), 1.5)), 8)
    energy = cv2.GaussianBlur(detail, (0, 0), 0.06 * max(h, w))
    energy /= max(float(np.percentile(energy, 98)), 1e-3)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    center = np.exp(-(((xx / w - 0.5) / 0.42) ** 2 + ((yy / h - 0.48) / 0.42) ** 2))
    m = cv2.GaussianBlur(np.clip(0.6 * np.clip(energy, 0, 1) + 0.4 * center, 0, 1).astype(np.float32),
                         (0, 0), 0.05 * max(h, w))
    lo, hi = float(m.min()), float(m.max())
    m = (m - lo) / max(hi - lo, 1e-3)
    people = _people_mask((h, w), faces, 1.5, 1.9, 0.55)  # rosto, cabelo e ombros
    if people.any():
        m = np.maximum(0.45 * m, people)
        m = cv2.GaussianBlur(m.astype(np.float32), (0, 0), 0.03 * max(h, w))
    return m.astype(np.float32)


def _expose(lab, ev):
    """Exposição (escalar ou mapa em EV) direto em Lab: escala X, Y e Z juntos.

    Preserva a relação entre claridade e croma, como luz de verdade faria.
    """
    h = lab.shape[0]
    k = np.power(np.float32(2), np.asarray(ev, np.float32) / 3)

    def work(s):
        p = lab[s]
        ks = k[s] if k.ndim else k
        # pretos ficam pretos e branco puro fica branco (fundo de estúdio)
        guard = np.where(ks > 1, 1 - smoothstep(80, 99, p[..., 0]), 1 - smoothstep(90, 99.5, p[..., 0]))
        ks = 1 + (ks - 1) * np.clip(p[..., 0] / 8, 0, 1) * guard
        p[..., 0] = (p[..., 0] + 16) * ks - 16
        p[..., 1] *= ks
        p[..., 2] *= ks

    _by_rows(work, h)


def _map_L(lab, xs, ys):
    """Aplica uma curva monotônica somente ao canal L*."""
    grid = np.linspace(-10, 140, 6001)
    lut = PchipInterpolator(xs, ys, extrapolate=True)(np.clip(grid, xs[0], xs[-1]))
    lut = np.where(grid < xs[0], ys[0] + (grid - xs[0]), lut)
    lut = np.where(grid > xs[-1], ys[-1], lut).astype(np.float32)

    def work(s):
        t = np.clip((lab[s, :, 0] + 10) * 40, 0, 5999)
        i = t.astype(np.int32)
        f = t - i
        lab[s, :, 0] = lut[i] * (1 - f) + lut[i + 1] * f

    _by_rows(work, lab.shape[0])


def _core(plane, smooth, limit):
    """Encolhe só diferenças pequenas (ruído); bordas e detalhe passam intactos."""
    d = plane - smooth
    d2 = d * d
    return smooth + d * (d2 / (d2 + limit * limit + 1e-9))


# --------------------------------------------------------------------------
# Base
# --------------------------------------------------------------------------
@dataclass
class Base:
    lab: np.ndarray
    subject: np.ndarray
    noise_L: float
    info: dict


def white_balance_gains(thumb, cfg):
    """Ganhos conservadores a partir de regiões quase neutras (miniatura)."""
    lab = linear_to_lab(thumb)
    chroma = np.hypot(lab[..., 1], lab[..., 2])
    w = np.clip(1 - chroma / cfg["wb_croma_neutro"], 0, 1) * ((lab[..., 0] > 20) & (lab[..., 0] < 94))
    fraction = float(np.mean(w > 0))
    if fraction < cfg["wb_fracao_minima"]:
        return np.ones(3, np.float32), fraction
    mean = (thumb * w[..., None]).sum((0, 1)) / w.sum()
    gains = np.power(mean[1] / np.maximum(mean, 1e-4), cfg["wb_forca"])
    gains /= float(np.dot(gains * mean, LUMA) / np.dot(mean, LUMA))  # brilho constante
    return np.clip(gains, cfg["wb_min"], cfg["wb_max"]).astype(np.float32), fraction


def undo_iphone(lab, cfg, faces=()):
    """Desfaz os excessos do processamento do iPhone. As doses são medidas na foto.

    1. nitidez: reduz mais o contorno forte (o halo); textura fina quase não muda
    2. HDR: devolve contraste entre as grandes áreas e profundidade às sombras
    3. exposição: aproxima a mediana de um alvo, com teto; não mexe em foto noturna
    4. cor: pele amarelada (medida nos rostos), verdes e céu
    """
    L = np.ascontiguousarray(lab[..., 0])
    h, w = L.shape
    sigma = float(np.clip(1.1 * np.sqrt(h * w / 12e6), 0.5, 2.0))
    d = L - cv2.GaussianBlur(L, (0, 0), sigma)
    L = L - d * (0.18 + (cfg["nitidez_reduzir"] - 0.18) * smoothstep(1.0, 4.0, np.abs(d)))
    del d

    thumb = _small(lab, 512)
    p05, p50 = np.percentile(thumb[..., 0], [5, 50])
    wide = _edge_aware_base(np.ascontiguousarray(thumb[..., 0]), 20)
    spread = float(np.ptp(np.percentile(wide, [10, 90])))
    gain = float(np.clip(cfg["espalhamento_alvo"] / max(spread, 1) - 1, 0, 1)) * cfg["contraste_max"] * 2
    gain = min(gain, cfg["contraste_max"])
    drop = float(np.clip((p05 - cfg["sombra_alvo_L"]) * 0.55, 0, cfg["sombra_max"]))
    if gain > 0.01 or drop > 0.3:
        # Age nas grandes áreas de luz e deixa a textura como está. Escurecer pixel
        # a pixel aumentaria o contraste fino, que o iPhone já exagera.
        base = _edge_aware_base(L, 0.035 * max(h, w), eps=300.0)
        pivot = float(np.clip(p50, 38, 62))
        shift = gain * (base - pivot) * smoothstep(0, 14, base) * (1 - smoothstep(84, 99, base))
        shift -= drop * smoothstep(0, 9, base) * (1 - smoothstep(18, 58, base))
        if faces or shift.min() < 0:
            guard = np.clip(_full(_skin_guard(thumb, faces), L.shape), 0, 1)
            shift = np.where(shift < 0, shift * (1 - 0.92 * guard), shift)
        L = L + shift * smoothstep(0, 10, L)
        del base, shift
    lab[..., 0] = L

    night = p50 < 24
    ev = 0.0 if night else float(np.clip((cfg["mediana_alvo_L"] - p50) / 40, -1, 1)) * cfg["exposicao_max_ev"]
    if ev < 0 and faces:
        ev = 0.0  # nunca escurece uma foto com gente só porque a cena é clara
    if abs(ev) > 0.02:
        _expose(lab, ev)

    # matiz da pele: só com rosto localizado, senão madeira e areia enganariam
    turn = 0.0
    th, tw = thumb.shape[:2]
    samples = []
    for cx, cy, fw, fh in faces:
        y0, y1 = int((cy - fh * 0.30) * th), int((cy + fh * 0.30) * th) + 1
        x0, x1 = int((cx - fw * 0.30) * tw), int((cx + fw * 0.30) * tw) + 1
        samples.append(thumb[max(y0, 0):y1, max(x0, 0):x1, 1:].reshape(-1, 2))
    if samples:
        ab = np.concatenate(samples)
        hue = np.degrees(np.arctan2(ab[:, 1], ab[:, 0]))
        ok = (np.hypot(ab[:, 0], ab[:, 1]) > 8) & (hue > 20) & (hue < 95)
        if ok.sum() > 10:
            turn = float(np.clip(cfg["pele_matiz_max"] - np.median(hue[ok]), -cfg["pele_girar_max"], 0))
    bands = list(cfg["faixas"])
    if turn < -0.3:
        bands.append({"matiz": 66, "largura": 14, "girar": turn, "sat": 0.96, "claridade": 0})
    _color(lab, {"saturacao": 1, "faixas": bands, "sombras": [0, 0], "altas": [0, 0]}, 1.0)
    return {"contraste": gain, "sombras": drop, "ev": ev, "pele": turn}


def build_base(src, diag, cfg, stock=False, check=lambda: None, iphone=None, plain=False):
    """cfg: seção 'base' do preset. iphone: seção 'iphone', ou None para não corrigir.

    plain: nenhum tratamento, só gestão de cor (foto sem filtro e sem correção).
    """
    if plain:
        lab = linear_to_lab(src.linear)
        subject = subject_map(_small(np.ascontiguousarray(lab[..., 0]), 512), src.faces)
        return Base(lab, subject, 0.0, {"wb": [1.0, 1.0, 1.0], "neutros_pct": 0.0, "piso_L": 0.0, "veu": 0.0})
    thumb = _small(src.linear, 512)
    gains, fraction = white_balance_gains(thumb, cfg)
    info = {"wb": [float(g) for g in gains], "neutros_pct": fraction * 100}

    # Véu óptico: só quando o preto está levantado, mas não numa foto high-key
    thumb = thumb * gains
    # pele fica fora da medida: a pele escura não pode ser confundida com preto lavado
    scene = np.clip(luminance(thumb), 0, 1).reshape(thumb.shape[:2])
    scene = scene[_skin_guard(linear_to_lab(thumb.astype(np.float32)), src.faces) < 0.5]
    floor_y = float(np.percentile(scene, 0.5)) if scene.size > 0.2 * thumb.shape[0] * thumb.shape[1] else 0.0
    floor_L = float(linear_to_lab(np.full((1, 1, 3), floor_y, np.float32))[0, 0, 0])
    veil = 0.0
    # com a base iPhone ligada, quem cuida das sombras é ela
    if not iphone and cfg["veu_piso_L"] < floor_L < cfg["veu_teto_L"]:
        veil = cfg["veu_forca"] * (floor_y - float(srgb_decode(0.05)))
    info.update(piso_L=floor_L, veu=veil)
    check()

    lin = np.empty_like(src.linear)
    def work(s):
        p = src.linear[s]
        # branco já saturado no sensor não tem dominante para corrigir
        blown = smoothstep(0.90, 0.99, np.minimum(np.minimum(p[..., 0], p[..., 1]), p[..., 2]))[..., None]
        g = gains + (1 - gains) * blown
        lin[s] = (p * g - veil) / (1 - veil)

    _by_rows(work, lin.shape[0])
    lab = linear_to_lab(lin)
    del lin
    check()

    # Ruído antes de qualquer contraste, para não amplificá-lo depois
    noise_ab, noise_L = diag["ruido_ab"], diag["ruido_L"]
    if noise_ab > 0.25:
        for c in (1, 2):
            plane = lab[..., c]
            smooth = cv2.GaussianBlur(plane, (0, 0), 2.2)
            lab[..., c] = _core(plane, smooth, min(3.0 * noise_ab, 7.0))
    if noise_L > 0.35:
        L = lab[..., 0]
        clean = _core(L, cv2.GaussianBlur(L, (0, 0), 1.3), min(2.5 * noise_L, 6.0))
        shadow = 1 - smoothstep(14, 34, cv2.GaussianBlur(L, (0, 0), 2))
        lab[..., 0] = L + (clean - L) * shadow * 0.8
        del clean, shadow
    check()

    if iphone:
        info["iphone"] = undo_iphone(lab, iphone, src.faces)
        check()

    # Curva base em L*: um S sutil, cujo topo já tem inclinação < 1 (roll-off).
    # Se algo passou do branco, o excesso é comprimido em vez de cortado.
    top = float(lab[..., 0].max())
    c = cfg["contraste"]
    xs = np.linspace(0, 100, 21)
    ys = xs
    if top > 100.05:
        start = max(cfg["rolloff_inicio_L"], 100 - max(2.0, 3 * (top - 100)))
        room, q = 100 - start, (top - start) / (100 - start)
        xs = np.concatenate([xs[xs < start], np.linspace(start, top, 12)])
        x = np.maximum(xs - start, 0) / room
        ys = np.where(xs < start, xs, start + room * x * (1 + x / (q * q)) / (1 + x))
    n = ys / 100
    ys = 100 * (n + 2 * c * n * (1 - n) * (2 * n - 1))
    _map_L(lab, xs, np.maximum.accumulate(ys))
    check()

    subject = subject_map(_small(np.ascontiguousarray(lab[..., 0]), 512), src.faces)
    if not stock:
        h, w = subject.shape
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        r2 = (((xx / w - 0.5) * 2) ** 2 + ((yy / h - 0.5) * 2) ** 2) / 2
        ev = cfg["luz_sujeito_ev"] * (subject - 0.5) - cfg["vinheta_ev"] * smoothstep(0.35, 1.0, r2)
        _expose(lab, _full(ev.astype(np.float32), lab.shape))
    return Base(lab, subject, noise_L, info)


# --------------------------------------------------------------------------
# Looks
# --------------------------------------------------------------------------
def _hue_tables(look, t):
    """Resume todas as faixas de matiz em três tabelas de 1440 posições."""
    hue = np.arange(1440) / 4
    sat = np.full(1440, 1 + (look["saturacao"] - 1) * t)
    rot, light = np.zeros(1440), np.zeros(1440)
    for f in look["faixas"]:
        d = (hue - f["matiz"] + 180) % 360 - 180
        w = np.exp(-0.5 * (d / f["largura"]) ** 2) * t
        sat *= 1 + (f["sat"] - 1) * w
        rot += f["girar"] * w
        light += f["claridade"] * w
    # Trava de pele: entre 42° e 72° o look só pode ajustar de leve
    skin = np.exp(-0.5 * (((hue - 57 + 180) % 360 - 180) / 14) ** 2)
    sat = sat * (1 - skin) + np.clip(sat, 0.90, 1.10) * skin
    rot = rot * (1 - skin) + np.clip(rot, -4, 4) * skin
    return sat.astype(np.float32), np.radians(rot).astype(np.float32), light.astype(np.float32)


def _color(lab, look, t):
    sat, rot, light = _hue_tables(look, t)
    sh, hi = np.array(look["sombras"]) * t, np.array(look["altas"]) * t
    hue = np.arange(1440) / 4
    skin = (np.exp(-0.5 * ((hue - 57) / 16) ** 2) * look.get("protege_pele", 0)).astype(np.float32)
    cos, sin = np.cos(rot) * sat, np.sin(rot) * sat

    def work(s):
        p = lab[s]
        L, a, b = p[..., 0].copy(), p[..., 1].copy(), p[..., 2].copy()
        idx = (np.degrees(np.arctan2(b, a)) * 4).astype(np.int32) % 1440
        chroma = np.hypot(a, b)
        p[..., 1] = a * cos[idx] - b * sin[idx]
        p[..., 2] = a * sin[idx] + b * cos[idx]
        # proporcional a L*: céu escuro escurece sem virar uma mancha preta
        p[..., 0] = L + light[idx] * chroma / (chroma + 15) * np.clip(L / 50, 0, 1)
        ws = (1 - smoothstep(10, 55, L)) * smoothstep(0, 8, L)
        wh = smoothstep(45, 85, L) * (1 - smoothstep(94, 100, L))
        if skin.any():  # a pele recebe menos tinta, para não ficar laranja ou verde
            keep = 1 - skin[idx] * smoothstep(6, 16, chroma) * (1 - smoothstep(45, 65, chroma))
            ws, wh = ws * keep, wh * keep
        p[..., 1] += ws * sh[0] + wh * hi[0]
        p[..., 2] += ws * sh[1] + wh * hi[1]

    _by_rows(work, lab.shape[0])


def _halation(lab, cfg, t, px):
    """Brilho quente ao redor de reflexos pequenos. Fundos brancos não contam."""
    if cfg["quantidade"] <= 0:
        return
    L = np.ascontiguousarray(lab[..., 0])
    small = _small(L, max(L.shape) / 4)
    spec = smoothstep(cfg.get("limiar", 94), 100, small).astype(np.float32)
    if spec.max() <= 0:
        return
    radius = max(1.0, cfg["raio"] * px / 4)
    wide = cv2.GaussianBlur(spec, (0, 0), max(2.0, 4.3 * radius))
    spec *= 1 - smoothstep(0.15, 0.5, wide)
    glow = cv2.GaussianBlur(spec.astype(np.float32), (0, 0), radius)
    glow = np.clip(_full(glow, L.shape) * cfg.get("ganho", 1.0), 0, 1) * t * (1 - np.clip(L / 100, 0, 1))
    lab[..., 0] += glow * cfg["quantidade"] * 4
    lab[..., 1] += glow * cfg["tinta"][0] * 4
    lab[..., 2] += glow * cfg["tinta"][1] * 4


def _sharpen(lab, amount, noise_L):
    """Nitidez só em L*, com limiar de ruído e trava de halo."""
    L = np.ascontiguousarray(lab[..., 0])
    d = L - cv2.GaussianBlur(L, (0, 0), 0.9)
    limit = max(0.5, 1.6 * noise_L)
    d *= d * d / (d * d + limit * limit)
    d *= smoothstep(4, 18, L)
    k = np.ones((3, 3), np.uint8)
    margin = 0.7
    out = np.clip(L + amount * d, cv2.erode(L, k) - margin, cv2.dilate(L, k) + margin)
    lab[..., 0] = out


def _grain(lab, cfg, t, px, seed):
    """Grão monocromático; a semente vem do SHA-256, então é reproduzível."""
    std = cfg["quantidade"] * t
    if std <= 0:
        return
    L = lab[..., 0]
    g = np.random.default_rng(seed).standard_normal(L.shape, np.float32)
    sigma = cfg["tamanho"] * max(px, 0.35)
    if sigma > 0.3:
        g = cv2.GaussianBlur(g, (0, 0), sigma)
    g *= std / max(float(g[::4, ::4].std()), 1e-6)
    n = np.clip(L / 100, 0, 1)
    lab[..., 0] = L + g * (0.25 + 3.0 * n * (1 - n))


# --------------------------------------------------------------------------
# Ajustes manuais
# --------------------------------------------------------------------------
# exposure em EV; os demais de -100 a 100 (noise e grain, de 0 a 100). Zero = sem efeito.
LIGHT = ("exposure", "contrast", "highlights", "shadows", "whites", "blacks")
COLOR = ("temperature", "tint", "saturation", "vibrance")
DETAIL = ("sharpness", "clarity", "noise")
EFFECTS = ("vignette", "grain")
ADJUSTS = LIGHT + COLOR + DETAIL + EFFECTS

HIGH_L = 116 * HIGH_LIN ** (1 / 3) - 16
LOW_L = LOW_LIN * 903.2963


def _shift_L(lab, shift):
    """Soma um mapa a L* levando o croma junto, para a cor não desbotar nem gritar."""
    def work(s):
        p = lab[s]
        new = np.maximum(p[..., 0] + shift[s], 0)
        k = np.clip((new + 16) / (np.maximum(p[..., 0], 0) + 16), 0.6, 1.6)
        p[..., 0] = new
        p[..., 1] *= k
        p[..., 2] *= k

    _by_rows(work, lab.shape[0])


def adjust_light(lab, a):
    """Exposição, altas luzes, sombras, brancos, pretos e contraste, nessa ordem."""
    if a["exposure"]:
        _expose(lab, float(a["exposure"]))
    hi, sh = a["highlights"] / 100, a["shadows"] / 100
    if hi or sh:
        # máscara por grandes áreas: recupera céu e abre sombra sem achatar a textura
        L = np.ascontiguousarray(lab[..., 0])
        base = _edge_aware_base(L, max(4, 0.02 * max(L.shape)), eps=120.0)
        shift = np.zeros_like(L)
        if hi:
            room = 1 - smoothstep(84, 99, base) if hi > 0 else 1 - 0.5 * smoothstep(97, 100, L)
            shift += hi * 17 * smoothstep(48, 90, base) * room
        if sh:
            shift += sh * 19 * (1 - smoothstep(8, 52, base)) * smoothstep(0, 9, base)
        _shift_L(lab, shift.astype(np.float32))
    c, w, b = a["contrast"] / 100 * 0.48, a["whites"] / 100, a["blacks"] / 100
    if c or w or b:
        xs = np.linspace(0, 100, 101)
        n = xs / 100
        ys = 100 * (n + 2 * c * n * (1 - n) * (2 * n - 1))
        ys = ys + 11 * w * smoothstep(45, 100, xs) + 11 * b * (1 - smoothstep(0, 45, xs))
        _map_L(lab, xs, np.clip(np.maximum.accumulate(ys), 0, 100))


def adjust_color(lab, a):
    """Temperatura, matiz (verde-magenta), saturação e vibração."""
    t, m = a["temperature"] / 100, a["tint"] / 100
    s, v = a["saturation"] / 100, a["vibrance"] / 100
    if not (t or m or s or v):
        return
    gain = 1 + (s if s < 0 else 0.7 * s)

    def work(rows):
        p = lab[rows]
        L, x, y = p[..., 0], p[..., 1], p[..., 2]
        if t or m:
            body = smoothstep(0, 60, L) * (1 - 0.6 * smoothstep(92, 100, L))
            x += (2.5 * t + 10 * m) * body
            y += 13 * t * body
        k = np.float32(gain)
        if v:
            chroma = np.hypot(x, y)
            hue = np.degrees(np.arctan2(y, x))
            skin = np.exp(-0.5 * ((hue - 57) / 16) ** 2)
            # cores fracas recebem mais; as fortes e a pele, menos
            k = k * (1 + 0.75 * v * np.exp(-((chroma / 42) ** 2)) * (1 - 0.7 * skin))
        x *= k
        y *= k

    _by_rows(work, lab.shape[0])


def adjust_noise(lab, amount, sigma):
    """Redução de ruído pedida pela pessoa, em todos os tons."""
    s = amount / 100
    L = np.ascontiguousarray(lab[..., 0])
    limit = (0.8 + 3.0 * s) * max(sigma, 0.5)
    lab[..., 0] = L + (_core(L, cv2.GaussianBlur(L, (0, 0), 1.4), limit) - L) * min(1.0, 0.35 + 0.65 * s)
    for c in (1, 2):
        plane = np.ascontiguousarray(lab[..., c])
        lab[..., c] = _core(plane, cv2.GaussianBlur(plane, (0, 0), 2.6), 1.5 + 6 * s)


def auto_adjust(base, src, diag):
    """Mede a foto (já com a correção escolhida) e sugere um valor para cada controle.

    São regras simples sobre a distribuição de luz e cor; os valores aparecem nos
    controles e a pessoa muda o que quiser.
    """
    lab = _small(base.lab, 512)
    L, chroma = lab[..., 0], np.hypot(lab[..., 1], lab[..., 2])
    p1, p50, p95, p99 = np.percentile(L, [1, 50, 95, 99])
    spread = float(np.ptp(np.percentile(L, [10, 90])))
    night = p50 < 22
    out = dict.fromkeys(ADJUSTS, 0.0)

    ev = float(np.clip((50 - p50) / 36, -0.45, 0.55))
    if night:
        ev = min(ev, 0.12)               # noite continua noite
    if p99 > 95:
        ev = min(ev, 0.15)               # não estoura o que já está no limite
    if ev < 0:
        # Céu claro ou fundo branco não é erro de exposição. Só escurece se houver
        # estouro de verdade (ou a foto toda lavada) e se o resto também estiver claro.
        burnt = float(np.mean(L > 96))
        content = float(np.median(L[L <= 94])) if (L <= 94).any() else 100.0
        need = max(smoothstep(0.08, 0.30, burnt), smoothstep(42, 62, np.percentile(L, 10)))
        ev = float(np.clip((58 - content) / 36, -0.3, 0)) * float(need)
    if src.faces:
        ev = max(ev, 0.0)                # nunca escurece gente porque a cena é clara
    if abs(ev) >= 0.05:
        out["exposure"] = round(ev / 0.05) * 0.05
    lift = 22 * out["exposure"]          # quanto a exposição sobe L*, aproximadamente

    bright = float(np.mean(L + lift * 0.6 > 94))
    out["highlights"] = -float(np.clip((bright - 0.02) * 200, 0, 30))
    top = float(p99) + lift * 0.5
    out["whites"] = float(np.clip((95 - top) * 4, 0, 40)) if not night and ev >= 0 else 0.0

    # pele escura não conta como "sombra fechada" nem como "preto lavado"
    scene = _skin_guard(lab, src.faces) < 0.5
    dark = float(np.mean((L < 17) & scene))
    out["shadows"] = float(np.clip((dark - 0.12) * 110, 0, 12 if night else 32))
    if scene.mean() > 0.2:
        floor = float(np.percentile(L[scene], 0.7))
        out["blacks"] = -float(np.clip((floor - 5) * 5, 0, 40))
    out["contrast"] = float(np.clip((58 - spread) * 0.9, -8, 24)) if not night else 0.0

    colored = chroma[(chroma > 6) & (L > 12)]
    if colored.size > 0.05 * chroma.size:
        # com gente na foto, uma roupa forte não pode descorar a pessoa
        low, high = (-5, 14) if src.faces else (-15, 28)
        out["vibrance"] = float(np.clip((27 - np.median(colored)) * 2.2, low, high))

    # resto de dominante nas áreas neutras; luz de fim de tarde é clima, não erro
    late = src.hour is not None and (16 <= src.hour <= 19 or 5 <= src.hour <= 7)
    neutral = (chroma < 11) & (L > 25) & (L < 92)
    hue = np.degrees(np.arctan2(lab[..., 2], lab[..., 1])) % 360
    sky = neutral & (L > 60) & (chroma > 3) & (hue > 200) & (hue < 290)
    if (neutral & ~sky).mean() > 0.06:
        neutral &= ~sky  # azul pálido com outros cinzas na cena é céu, não dominante
    if neutral.mean() > 0.06 and not late and not night:
        trust = 0.5 if src.faces else 1.0
        out["temperature"] = trust * float(np.clip(-lab[..., 2][neutral].mean() / 13 * 60, -16, 16))
        out["tint"] = trust * float(np.clip(-lab[..., 1][neutral].mean() / 10 * 60, -12, 12))

    noise = diag["ruido_L"]
    out["noise"] = float(np.clip((noise - 0.7) * 45, 0, 45))
    out["sharpness"] = float(np.clip(18 - noise * 14, 0, 14))
    out["clarity"] = 0.0 if night else 6.0 if src.faces else 10.0
    for k in ADJUSTS[1:]:
        out[k] = float(round(out[k])) if abs(out[k]) >= 2 else 0.0
    return out


@dataclass
class LookResult:
    srgb: np.ndarray              # float32 codificado em [0,1], resolução nativa
    metrics: dict
    limits: dict
    passes: int
    approved: bool
    gamut_pct: float


def audit_limits(diag, cfg):
    """Limites relativos: uma foto noturna não é 'corrigida' até virar cinza."""
    tol = cfg["tolerancia_pp"]
    return {"altas": max(cfg["altas_max_pct"], diag["altas"] + tol),
            "sombras": max(cfg["sombras_max_pct"], diag["sombras"] + tol)}


def _audit_curve(lab, m, limits):
    """Curva em L* que devolve o excesso de estouro/esmagamento ao limite."""
    L = lab[::3, ::3, 0]
    xs, ys = [0.0, 100.0], [0.0, 100.0]
    if m["altas"] > limits["altas"]:
        q = float(np.percentile(L, 100 - limits["altas"] * 0.9))
        top = max(100.0, float(L.max()))
        xs, ys = [0.0, 82.0, max(q, 98.8), top + 1.5], [0.0, 82.0, 98.3, 100.0]
    if m["sombras"] > limits["sombras"]:
        q = float(np.percentile(L, limits["sombras"] * 0.9))
        q = float(np.clip(q, 0.15, 1.4))
        xs, ys = [0.0, q, 14.0] + xs[1:], [0.0, 1.75, 14.0] + ys[1:]
    _map_L(lab, np.array(xs), np.array(ys))


def render_look(base, look, diag, audit_cfg, intensity=1.0, stock=False, seed=0,
                preview=False, check=lambda: None, last=False, **adjust):
    """Aplica os looks à base e devolve a imagem final auditada.

    look: um preset, ou uma lista [(preset, intensidade), ...] aplicada em ordem.
          Lista vazia = só a base e os ajustes da pessoa.
          Cor e curva se somam; grão, halação, nitidez e microcontraste não: vale
          o mais forte, para dois looks não dobrarem a textura.
    preview: imagem reduzida para a tela; pula nitidez e limpeza por pixel.
    last:    reaproveita a memória da base (use no último look da foto).
    adjust:  ajustes manuais, com os nomes de ADJUSTS.
    """
    a = dict.fromkeys(ADJUSTS, 0.0)
    if unknown := set(adjust) - set(a):
        raise TypeError(f"ajuste desconhecido: {sorted(unknown)}")
    a.update(adjust)
    layers = look if isinstance(look, list) else [(look, intensity)]
    layers = [(k, float(np.clip(t, 0, 1.5))) for k, t in layers]
    lab = base.lab if last else base.lab.copy()
    px = max(lab.shape[:2]) / 6000  # raios ópticos acompanham a resolução

    def strongest(key, field="quantidade"):
        """(configuração, intensidade) do look em que este efeito é mais forte."""
        return max(((k[key], t) for k, t in layers), key=lambda c: c[0][field] * c[1], default=(None, 0.0))

    if a["noise"] and not preview:
        adjust_noise(lab, a["noise"], max(base.noise_L, diag["ruido_L"]))
    adjust_light(lab, a)
    adjust_color(lab, a)
    check()
    # O que a pessoa fez de propósito vira referência: a auditoria só contém o
    # excesso que os looks acrescentarem.
    chosen = {}
    if any(a[k] for k in LIGHT):
        L = lab[..., 0]
        chosen = {"altas": float(np.count_nonzero(L > HIGH_L) / L.size * 100),
                  "sombras": float(np.count_nonzero(L < LOW_L) / L.size * 100)}

    flash = max((k["luz_flash_ev"] * t for k, t in layers), default=0.0)
    back = next(((k["fundo"], t) for k, t in layers if k.get("fundo")), None)
    if not stock and (flash or back):
        subject = np.clip(_full(base.subject, lab.shape), 0, 1)
        ev = flash * (subject - 0.55)
        if back:
            cfg, t = back
            ev = ev + cfg["ev"] * t * (1 - subject)
            lab[..., 1:] *= (1 + (cfg["sat"] - 1) * t * (1 - subject))[..., None]
        _expose(lab, ev)
        del subject, ev

    for k, t in layers:
        pts = np.array(k["curva"], float)
        xs = np.linspace(0, 100, 41)
        ys = xs + t * (PchipInterpolator(pts[:, 0], pts[:, 1])(xs) - xs)
        _map_L(lab, xs, np.maximum.accumulate(ys))
        check()
        if k.get("pb"):
            _color(lab, k, 1.0)
            lab[..., 1:] = 0
        else:
            _color(lab, k, t)
        check()

    softer = 0.25 if "iphone" in base.info else 1.0  # o arquivo já veio nítido demais
    extra = max((k["ruido_sombras"] for k, _ in layers), default=0.0)
    if extra and base.noise_L > 0.35 and not preview:
        L = lab[..., 0]
        clean = _core(L, cv2.GaussianBlur(L, (0, 0), 1.2), min(2.2 * base.noise_L, 5.0))
        lab[..., 0] = L + (clean - L) * (1 - smoothstep(12, 38, L)) * min(extra * 0.7, 0.95)
        del clean

    micro = max((k["microcontraste"] * t for k, t in layers), default=0.0) * softer
    micro += a["clarity"] / 100 * (0.50 if a["clarity"] > 0 else 0.38)
    if micro:
        L = np.ascontiguousarray(lab[..., 0])
        d = L - _edge_aware_base(L, max(4, 0.012 * max(L.shape)))
        mid = smoothstep(6, 28, L) * (1 - smoothstep(80, 98, L))
        weight = 0.55 + 0.45 * _full(base.subject, L.shape)  # menos nas bordas/fundo
        noise_gate = d * d / (d * d + max(0.3, 1.2 * base.noise_L) ** 2)
        lab[..., 0] = L + np.clip(d * noise_gate * micro * 2.2, -9, 9) * mid * weight
        del d, mid, weight, noise_gate
    check()

    if layers and not stock:
        _halation(lab, *strongest("halacao"), px)
    sharp = max((k["nitidez"] for k, _ in layers), default=0.0)
    sharp = sharp * 1.8 * softer + max(a["sharpness"], 0) / 100 * 1.8
    if sharp and not preview:
        _sharpen(lab, sharp, max(base.noise_L, 0.3))
    if a["sharpness"] < 0 and not preview:
        L = np.ascontiguousarray(lab[..., 0])
        lab[..., 0] = L + (cv2.GaussianBlur(L, (0, 0), 1.1) - L) * (-a["sharpness"] / 100 * 0.75)
    if a["vignette"]:
        h, w = base.subject.shape
        yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
        r2 = (((xx / w - 0.5) * 2) ** 2 + ((yy / h - 0.5) * 2) ** 2) / 2
        _expose(lab, _full((a["vignette"] / 100 * 1.3 * smoothstep(0.12, 1.0, r2)).astype(np.float32), lab.shape))
    grain = ({"quantidade": 2.4, "tamanho": 0.9}, a["grain"] / 100)
    if layers and not stock:
        cfg, t = strongest("granulacao")
        if cfg["quantidade"] * t > grain[0]["quantidade"] * grain[1]:
            grain = (cfg, t)
    _grain(lab, grain[0], grain[1] * (0.6 if preview else 1), px, seed)
    if any(k.get("pb") for k, _ in layers):
        lab[..., 1:] = 0  # a tinta da halação não volta a colorir o P&B
    check()

    audit = dict(audit_cfg)
    for k, _ in layers:
        for name, value in k.get("auditoria", {}).items():
            audit[name] = max(audit[name], value)
    limits = audit_limits(diag, audit)
    for name, value in chosen.items():
        limits[name] = max(limits[name], value + audit["tolerancia_pp"])
    passes = 0
    while True:
        lin = lab_to_linear(lab)
        gamut = compress_gamut(lin)
        m = tone_metrics(lin)
        ok = m["altas"] <= limits["altas"] and m["sombras"] <= limits["sombras"]
        if ok or passes >= audit_cfg["passes_max"]:
            break
        check()
        del lin
        _audit_curve(lab, m, limits)
        passes += 1
    check()
    return LookResult(encode_srgb(lin), m, limits, passes, ok, gamut)


def suggest_look(src, diag):
    """Filtro sugerido por regras simples e visíveis; a escolha final é da pessoa."""
    lab = _small(linear_to_lab(_small(src.linear, 256)), 256)
    L, a, b = lab[..., 0], lab[..., 1], lab[..., 2]
    chroma, hue = np.hypot(a, b), np.degrees(np.arctan2(b, a)) % 360
    if diag["p50"] < 20 and (src.hour is None or src.hour >= 17 or src.hour < 7):
        return "noite", "foto escura"
    if src.faces and src.faces[0][2] * src.faces[0][3] > 0.012:
        return "retrato", "rosto em destaque"
    late = src.hour is not None and (16 <= src.hour <= 19 or 5 <= src.hour <= 7)
    bright = L > np.percentile(L, 70)
    if late and float(np.median(b[bright])) > 9:
        return "golden", "luz quente no fim ou começo do dia"
    nature = ((hue > 95) & (hue < 160) & (chroma > 14)) | ((hue > 215) & (hue < 290) & (chroma > 14))
    if float(nature.mean()) > 0.25:
        return "filme", "céu ou vegetação"
    return "editorial", "uso geral"


def render_original(src):
    """Original apenas com gestão de cor, para as comparações."""
    lin = src.linear.copy()
    compress_gamut(lin)
    return encode_srgb(lin)


def mean_delta_e(a_srgb, b_srgb):
    """ΔE*ab médio entre duas imagens sRGB, em miniatura."""
    def lab(x):
        return linear_to_lab(srgb_decode(_small(x, 512)).astype(np.float32))

    return float(np.mean(np.linalg.norm(lab(a_srgb) - lab(b_srgb), axis=-1)))


# --------------------------------------------------------------------------
# Presets
# --------------------------------------------------------------------------
def app_dir():
    """Pasta do programa (do .exe, quando empacotado)."""
    return Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent


def resource(name):
    """Arquivo que acompanha o programa; ao lado do .exe tem prioridade."""
    path = app_dir() / name
    return path if path.exists() else Path(getattr(sys, "_MEIPASS", app_dir())) / name


def load_presets(path=None):
    with open(path or resource("presets.json"), encoding="utf-8") as fh:
        return json.load(fh)


def seed_for(sha256, look_id):
    return int.from_bytes(hashlib.sha256((sha256 + look_id).encode()).digest()[:8], "big")
