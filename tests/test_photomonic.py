"""Testes de aceitação. Rode com:  python -m pytest tests -q"""
import struct
import sys
import threading
from pathlib import Path

import cv2
import numpy as np
import pytest
import tifffile
from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import batch  # noqa: E402
import color_engine as ce  # noqa: E402
import exporter as ex  # noqa: E402

P = ce.load_presets()


def matrix_icc(colorants, gamma=None):
    """Perfil ICC mínimo RGB matriz/TRC (curva sRGB se gamma=None)."""
    def xyz(v):
        return b"XYZ \0\0\0\0" + b"".join(struct.pack(">i", round(x * 65536)) for x in v)

    if gamma:
        trc = b"curv\0\0\0\0" + struct.pack(">IH", 1, round(gamma * 256)) + b"\0\0"
    else:
        trc = b"para\0\0\0\0" + struct.pack(">HH", 3, 0) + b"".join(
            struct.pack(">i", round(x * 65536)) for x in (2.4, 1 / 1.055, 0.055 / 1.055, 1 / 12.92, 0.04045))
    tags = [(b"wtpt", xyz((0.9642, 1, 0.8249)))]
    tags += [(k, xyz(colorants[:, i])) for i, k in enumerate((b"rXYZ", b"gXYZ", b"bXYZ"))]
    tags += [(k, trc) for k in (b"rTRC", b"gTRC", b"bTRC")]
    offset, table, body = 132 + 12 * len(tags), b"", b""
    for sig, data in tags:
        table += struct.pack(">4sII", sig, offset + len(body), len(data))
        body += data
    size = offset + len(body)
    head = struct.pack(">I4sI4s4s4s", size, b"lcms", 0x04300000, b"mntr", b"RGB ", b"XYZ ")
    head += b"\0" * 12 + b"acsp" + b"\0" * 28 + struct.pack(">3i", 63190, 65536, 54061)
    return head.ljust(128, b"\0") + struct.pack(">I", len(tags)) + table + body


def photo(h=600, w=900, seed=3):
    """Cena sintética: degradê, manchas de cor, textura e ruído leve."""
    rng = np.random.default_rng(seed)
    yy, xx = np.mgrid[0:h, 0:w].astype(np.float32)
    base = 0.15 + 0.6 * xx / w
    img = np.stack([base * 1.05, base, base * 0.92], -1)
    for _ in range(25):
        cx, cy, r = rng.integers(0, w), rng.integers(0, h), rng.integers(20, 90)
        m = ((xx - cx) ** 2 + (yy - cy) ** 2) < r * r
        img[m] = rng.random(3) * 0.8 + 0.1
    img += rng.normal(0, 0.012, img.shape)
    return (np.clip(img, 0, 1) * 255).astype(np.uint8)


def render(path, look="sony", stock=True, **kw):
    src = ce.load_image(path)
    d = ce.diagnose(src)
    b = ce.build_base(src, d, P["base"], stock)
    return src, d, ce.render_look(b, P["looks"][look], d, P["auditoria"], stock=stock, **kw)


# ---------------------------------------------------------------- cor
def test_ida_e_volta_neutra(tmp_path):
    """Só gestão de cor: erro máximo de 1 nível em 8 bits (com dithering)."""
    a = photo()
    Image.fromarray(a).save(tmp_path / "a.png")
    out = ex.to_uint8(ce.render_original(ce.load_image(tmp_path / "a.png")))
    assert np.abs(out.astype(int) - a).max() <= 1


def test_lab_ida_e_volta():
    x = np.random.default_rng(0).uniform(-0.1, 1.2, (100, 100, 3)).astype(np.float32)
    assert np.abs(ce.lab_to_linear(ce.linear_to_lab(x)) - x).max() < 2e-3


def test_16_bits_preservados(tmp_path):
    ramp = np.linspace(20000, 24000, 512).astype(np.uint16)
    a = np.repeat(np.tile(ramp, (64, 1))[..., None], 3, 2)
    tifffile.imwrite(tmp_path / "a.tif", a, photometric="rgb")
    cv2.imwrite(str(tmp_path / "a.png"), a)
    for name in ("a.tif", "a.png"):
        src = ce.load_image(tmp_path / name)
        assert src.bits == 16
        out = ex.to_uint16(ce.render_original(src))
        assert len(np.unique(out)) > 500, name
        assert np.abs(out.astype(int) - a).max() <= 2


def test_p3_mantem_detalhe_fora_do_srgb(tmp_path):
    """Dois vermelhos P3 além do sRGB continuam distintos depois da compressão."""
    a = np.full((200, 400, 3), 128, np.uint8)
    for i, r in enumerate(range(225, 256, 5)):
        a[50:150, 20 + i * 50:70 + i * 50] = (r, 30, 25)
    Image.fromarray(a).save(tmp_path / "p3.png", icc_profile=matrix_icc(ce.P3_D50))
    src = ce.load_image(tmp_path / "p3.png")
    assert src.linear.min() < -0.005, "o excedente de gama precisa chegar vivo"
    out = ce.render_original(src)
    reds = [out[100, 45 + i * 50] for i in range(7)]
    assert all(np.abs(b - c).max() > 0.008 for b, c in zip(reds, reds[1:]))
    assert np.abs(out[10, 10] - 128 / 255).max() < 0.002, "cinza não pode mudar"


def test_icc_equivale_ao_littlecms(tmp_path):
    from PIL import ImageCms
    import io
    a = (photo() * 0.5 + 60).astype(np.uint8)  # cores dentro das duas gamas
    icc = matrix_icc(ce.ADOBE_D50, 2.19921875)
    Image.fromarray(a).save(tmp_path / "a.png", icc_profile=icc)
    mine = ce.srgb_encode(np.clip(ce.load_image(tmp_path / "a.png").linear, 0, 1)) * 255
    ref = np.asarray(ImageCms.profileToProfile(
        Image.fromarray(a), ImageCms.ImageCmsProfile(io.BytesIO(icc)), ImageCms.createProfile("sRGB"),
        renderingIntent=ImageCms.Intent.RELATIVE_COLORIMETRIC))
    inside = (ref > 3).all(-1) & (ref < 252).all(-1)
    assert np.abs(mine - ref)[inside].max() < 1.0


def test_rampa_de_cinza_sem_dominante(tmp_path):
    ramp = np.tile(np.linspace(0, 255, 800).astype(np.uint8), (300, 1))
    Image.fromarray(np.repeat(ramp[..., None], 3, 2)).save(tmp_path / "g.png")
    _, _, r = render(tmp_path / "g.png")
    assert np.ptp(r.srgb, axis=-1).max() < 0.004
    line = r.srgb[150, :, 1]
    assert np.diff(cv2.blur(line[None], (9, 1))[0]).min() > -0.002, "tons fora de ordem"
    assert line[0] < 0.01 and line[-1] > 0.985


def test_wb_travado(tmp_path):
    a = np.full((200, 200, 3), (190, 160, 140), np.uint8)
    Image.fromarray(a).save(tmp_path / "w.png")
    src = ce.load_image(tmp_path / "w.png")
    g, _ = ce.white_balance_gains(src.linear, dict(P["base"], wb_croma_neutro=60, wb_forca=1.0))
    assert g.min() >= 0.92 - 1e-6 and g.max() <= 1.08 + 1e-6


def test_pele_nao_deriva():
    """Tons de pele: nenhum look gira mais de 4° nem muda a saturação além de 12%."""
    for look in P["looks"].values():
        sat, rot, _ = ce._hue_tables(look, 1.0)
        skin = slice(50 * 4, 64 * 4)
        assert np.degrees(np.abs(rot[skin])).max() <= 4.5
        assert np.abs(sat[skin] - 1).max() <= 0.12


def test_nitidez_sem_halo():
    L = np.full((64, 64), 30, np.float32)
    L[:, 32:] = 80
    L = cv2.GaussianBlur(L, (0, 0), 1.0)
    lab = np.dstack([L, np.zeros_like(L), np.zeros_like(L)])
    ce._sharpen(lab, 2.0, 0.0)
    assert lab[..., 0].max() <= 80.8 and lab[..., 0].min() >= 29.2


# ---------------------------------------------------------------- iPhone e filtros
SKIN = [(246, 237, 228), (243, 231, 219), (247, 234, 208), (234, 218, 186), (215, 189, 150),
        (160, 126, 86), (130, 92, 67), (96, 65, 52), (58, 49, 42), (41, 36, 32)]  # escala Monk


@pytest.mark.parametrize("name", [k for k, v in P["looks"].items() if not v.get("pb")])
def test_todos_os_tons_de_pele(tmp_path, name):
    """Do mais claro ao mais escuro: matiz de pele estável e ordem de claridade mantida."""
    a = np.full((400, 1000, 3), 118, np.uint8)
    for i, c in enumerate(SKIN):
        a[100:300, i * 100 + 10:i * 100 + 90] = c
    Image.fromarray(a).save(tmp_path / "s.png")
    src = ce.load_image(tmp_path / "s.png")
    src.faces = [(i / 10 + 0.05, 0.5, 0.08, 0.4) for i in range(10)]  # como se fossem rostos
    d = ce.diagnose(src)
    b = ce.build_base(src, d, dict(P["base"], wb_forca=0), True, iphone=P["iphone"])
    r = ce.render_look(b, P["looks"][name], d, P["auditoria"], stock=True)
    out = ce.linear_to_lab(ce.srgb_decode(r.srgb).astype(np.float32))
    before = ce.linear_to_lab(src.linear)

    def patches(lab):
        return [np.median(lab[150:250, i * 100 + 30:i * 100 + 70], (0, 1)) for i in range(10)]

    new, old = patches(out), patches(before)
    for (n1, n2), (o1, o2) in zip(zip(new, new[1:]), zip(old, old[1:])):
        if o1[0] - o2[0] > 2:
            assert n1[0] > n2[0]
    for i, (m, o) in enumerate(zip(new, old)):
        assert abs(m[0] - o[0]) < 6.5, (name, i, "claridade", o, m)
        if np.hypot(*o[1:]) > 15:
            turn = np.degrees(np.arctan2(m[2], m[1]) - np.arctan2(o[2], o[1]))
            assert abs(turn) < (11 if name == "golden" else 9), (name, i, "matiz", turn)


def test_base_iphone_devolve_profundidade(tmp_path):
    """Foto achatada ganha contraste; foto já contrastada quase não muda."""
    a = photo().astype(np.float32)
    Image.fromarray((70 + a * 0.45).astype(np.uint8)).save(tmp_path / "flat.png")
    ramp = np.tile(np.linspace(0, 255, 900), (600, 1)).astype(np.uint8)
    Image.fromarray(np.repeat(ramp[..., None], 3, 2)).save(tmp_path / "full.png")
    doses = []
    for name in ("flat.png", "full.png"):
        src = ce.load_image(tmp_path / name)
        b = ce.build_base(src, ce.diagnose(src), P["base"], True, iphone=P["iphone"])
        doses.append(b.info["iphone"])
    assert doses[0]["contraste"] > 0.05 and doses[0]["sombras"] > 2
    assert doses[1]["contraste"] < 0.02 and doses[1]["sombras"] < 0.5


def test_base_iphone_reduz_halo():
    L = np.full((3000, 4000), 30, np.float32)  # 12 MP, como o iPhone
    L[:, 2000:] = 75
    soft = cv2.GaussianBlur(L, (0, 0), 1.2)
    halo = soft + 1.5 * (soft - cv2.GaussianBlur(soft, (0, 0), 1.5))
    lab = np.dstack([halo, np.zeros_like(L), np.zeros_like(L)])
    over = halo.max() - 75
    ce.undo_iphone(lab, dict(P["iphone"], contraste_max=0, sombra_max=0, exposicao_max_ev=0))
    assert lab[..., 0].max() - 75 < 0.9 * over


def test_pb_sem_cor_e_ceu_sem_mancha(tmp_path):
    y = np.linspace(20, 70, 400)[:, None]
    a = np.stack([y * 0.25, y * 0.6, y * 1.5], -1).repeat(600, 1).clip(0, 255).astype(np.uint8)
    Image.fromarray(a).save(tmp_path / "ceu.png")
    r = render(tmp_path / "ceu.png", "pb")[2].srgb
    assert np.ptp(r, axis=-1).max() < 0.003
    column = cv2.blur(r[:, 300:301, 1], (1, 25)).ravel()[20:-20]
    assert np.abs(np.diff(column)).max() < 0.004 and column.min() > 0.005


def test_ajustes_por_foto(tmp_path):
    Image.fromarray(photo()).save(tmp_path / "a.png")
    src = ce.load_image(tmp_path / "a.png")
    d = ce.diagnose(src)
    b = ce.build_base(src, d, P["base"], True)

    def run(**k):
        return ce.render_look(b, P["looks"]["editorial"], d, P["auditoria"], stock=True, **k).srgb

    zero, bright, warm = run(), run(exposure=0.5), run(temperature=60)
    assert bright.mean() > zero.mean() + 0.05
    assert (warm[..., 0] - warm[..., 2]).mean() > (zero[..., 0] - zero[..., 2]).mean() + 0.04


def test_filtro_e_camera_independentes(tmp_path):
    """Sem filtro, automático, só câmera e os dois juntos."""
    edits = {"a": batch.Edit(), "b": batch.Edit("auto"), "c": batch.Edit(camera="leica"),
             "d": batch.Edit("pb", "cinestill", 0.8, 1.2, 0.1, 10)}
    paths = {}
    for i, name in enumerate(edits):
        paths[name] = tmp_path / f"{name}.png"
        Image.fromarray(photo(seed=i)).save(paths[name])
    out, info = batch.run_batch(list(paths.values()), batch.Options(
        tmp_path / "s", {paths[k]: e for k, e in edits.items()}, png=True), log=lambda s: None)
    chosen = [p["escolha"] for p in info["fotos"]]
    assert chosen[0] == "Só correção" and "automático" in chosen[1]
    assert chosen[2] == "Leica Q3" and chosen[3] == "P&B + CineStill 800T"
    pb = np.asarray(Image.open(out / "PNG" / "d.png")).astype(int)
    assert np.ptp(pb, axis=-1).max() <= 2, "P&B com câmera precisa continuar sem cor"


def test_sem_tratamento_devolve_a_foto(tmp_path):
    """Sem filtro, sem câmera e sem correção: no máximo 1 nível de diferença."""
    a = photo()
    Image.fromarray(a).save(tmp_path / "a.png")
    out, _ = batch.run_batch([tmp_path / "a.png"], batch.Options(tmp_path / "s", iphone=False, png=True),
                             log=lambda s: None)
    assert np.abs(np.asarray(Image.open(out / "PNG" / "a.png")).astype(int) - a).max() <= 1


def test_combinacoes_passam_na_auditoria(tmp_path):
    """Todo filtro com toda câmera: sem estouro, sem preto esmagado, sem erro."""
    Image.fromarray(photo()).save(tmp_path / "a.png")
    src = ce.load_image(tmp_path / "a.png")
    d = ce.diagnose(src)
    b = ce.build_base(src, d, P["base"], iphone=P["iphone"])
    looks = P["looks"].items()
    for f, fl in looks:
        for c, cl in looks:
            if fl["grupo"] == "filtro" and cl["grupo"] == "camera":
                r = ce.render_look(b, [(cl, 1.0), (fl, 1.0)], d, P["auditoria"])
                assert r.approved, (f, c, r.metrics, r.limits)


# ---------------------------------------------------------------- auditoria
def test_foto_noturna_nao_e_clareada(tmp_path):
    a = np.zeros((400, 600, 3), np.uint8)
    a[150:250, 200:400] = 180
    Image.fromarray(a).save(tmp_path / "n.png")
    _, d, r = render(tmp_path / "n.png")
    assert d["sombras"] > 80 and r.approved and r.passes == 0
    assert r.srgb[10, 10].max() < 0.01


def test_fundo_branco_continua_branco(tmp_path):
    a = np.full((400, 600, 3), 255, np.uint8)
    a[100:300, 200:400] = photo()[:200, :200]
    Image.fromarray(a).save(tmp_path / "b.png")
    for look in P["looks"]:
        _, _, r = render(tmp_path / "b.png", look, stock=False)
        corner = np.median(r.srgb[:80, :150].reshape(-1, 3), axis=0)
        assert corner.min() > 0.985, (look, corner)


def test_auditoria_corrige_excesso(tmp_path):
    """Um look que estoura as luzes e afunda os pretos precisa ser contido."""
    Image.fromarray(photo()).save(tmp_path / "a.png")
    src = ce.load_image(tmp_path / "a.png")
    d = ce.diagnose(src)
    harsh = dict(P["looks"]["sony"], curva=[[0, 0], [30, 2], [70, 98], [100, 100]])
    b = ce.build_base(src, d, P["base"], True)
    r = ce.render_look(b, harsh, d, P["auditoria"], stock=True)
    assert 1 <= r.passes <= 3 and r.approved, (r.metrics, r.limits)


# ---------------------------------------------------------------- exportação
def with_metadata(path):
    exif = Image.Exif()
    exif[271], exif[272], exif[305] = "Apple", "iPhone", "Editor"
    exif[315], exif[33432], exif[274] = "Ana Conceição", "(c) Ana", 6
    exif.get_ifd(0x8825)[1] = "S"
    Image.fromarray(photo()).save(path, quality=95, exif=exif, comment=b"segredo")


# ---------------------------------------------------------------- ajustes manuais
def _adjusted(tmp_path, **a):
    Image.fromarray(photo()).save(tmp_path / "a.png")
    src = ce.load_image(tmp_path / "a.png")
    d = ce.diagnose(src)
    b = ce.build_base(src, d, P["base"], plain=True)
    out = ce.render_look(b, [], d, P["auditoria"], stock=True, **a).srgb
    return ce.linear_to_lab(ce.srgb_decode(out).astype(np.float32))


def _measures(lab):
    L, C = lab[..., 0], np.hypot(lab[..., 1], lab[..., 2])
    fine = L - cv2.GaussianBlur(np.ascontiguousarray(L), (0, 0), 1.2)
    h, w = L.shape
    corners = np.mean([L[:h // 8, :w // 8].mean(), L[-h // 8:, -w // 8:].mean(), L[:h // 8, -w // 8:].mean()])
    return {"exposure": L.mean(), "contrast": L.std(), "highlights": np.percentile(L, 92),
            "shadows": np.percentile(L, 8), "whites": np.percentile(L, 98), "blacks": np.percentile(L, 3),
            "temperature": lab[..., 2].mean(), "tint": lab[..., 1].mean(), "saturation": C.mean(),
            "vibrance": C.mean(), "sharpness": fine.std(), "clarity": fine.std(), "noise": -fine.std(),
            "vignette": corners, "grain": fine.std()}


@pytest.mark.parametrize("name", ce.ADJUSTS)
def test_cada_controle_faz_o_que_promete(tmp_path, name):
    """Para a direita aumenta, para a esquerda diminui, e zero não muda nada."""
    big = 0.6 if name == "exposure" else 60
    zero = _measures(_adjusted(tmp_path))[name]
    assert _measures(_adjusted(tmp_path, **{name: big}))[name] > zero + 0.02
    if name not in ("noise", "grain"):
        assert _measures(_adjusted(tmp_path, **{name: -big}))[name] < zero - 0.02


def test_saturacao_e_vibracao_preservam_cinza_e_pele(tmp_path):
    a = np.full((300, 600, 3), 128, np.uint8)
    a[:, 200:400], a[:, 400:] = (160, 126, 110), (110, 126, 160)  # pele e azul fraco
    Image.fromarray(a).save(tmp_path / "c.png")
    src = ce.load_image(tmp_path / "c.png")
    d = ce.diagnose(src)
    b = ce.build_base(src, d, P["base"], plain=True)

    def chroma(**k):
        lab = ce.linear_to_lab(ce.srgb_decode(
            ce.render_look(b, [], d, P["auditoria"], stock=True, **k).srgb).astype(np.float32))
        return [float(np.median(np.hypot(lab[..., 1], lab[..., 2])[:, x:x + 100])) for x in (50, 250, 450)]

    zero, vib = chroma(), chroma(vibrance=80)
    assert vib[0] < 0.5
    assert vib[2] / zero[2] > 1.3 and vib[1] / zero[1] < 1.25


def test_auto_e_prudente(tmp_path):
    """Escura sobe, clara não estoura, noite continua noite, valores dentro da escala."""
    base = photo().astype(np.float32)
    cases = {"escura": base * 0.45, "clara": 120 + base * 0.53, "noite": base * 0.10}
    got = {}
    for name, a in cases.items():
        Image.fromarray(a.clip(0, 255).astype(np.uint8)).save(tmp_path / f"{name}.png")
        src = ce.load_image(tmp_path / f"{name}.png")
        d = ce.diagnose(src)
        b = ce.build_base(src, d, P["base"], True)
        got[name] = v = ce.auto_adjust(b, src, d)
        assert set(v) == set(ce.ADJUSTS) and abs(v["exposure"]) <= 0.6
        assert all(abs(v[k]) <= 60 for k in ce.ADJUSTS)
        r = ce.render_look(b, [], d, P["auditoria"], stock=True, **v)
        assert r.metrics["altas"] < d["altas"] + 1
    assert got["escura"]["exposure"] > 0.1 > got["clara"]["exposure"]
    assert got["noite"]["exposure"] <= 0.15


def _auto_values(path, a):
    Image.fromarray(a.clip(0, 255).astype(np.uint8)).save(path)
    src = ce.load_image(path)
    d = ce.diagnose(src)
    b = ce.build_base(src, d, P["base"], True)
    v = ce.auto_adjust(b, src, d)
    plain = ce.render_look(b, [], d, P["auditoria"], stock=True).srgb
    return v, plain, ce.render_look(b, [], d, P["auditoria"], stock=True, **v).srgb


def test_auto_preserva_ceu_palido(tmp_path):
    """Céu azul claro em cima, chão neutro embaixo: o céu não escurece nem fica cinza."""
    rng = np.random.default_rng(1)
    a = np.empty((400, 600, 3), np.float32)
    a[:240] = (205, 224, 244)
    a[240:] = 40 + 120 * rng.random((8, 30, 1), np.float32).repeat(20, 0).repeat(20, 1)
    v, before, after = _auto_values(tmp_path / "ceu.png", a)
    assert v["exposure"] >= 0 and abs(v["temperature"]) < 6

    def sky(x):
        return ce.linear_to_lab(ce.srgb_decode(x[40:180, 100:500]).astype(np.float32)).reshape(-1, 3).mean(0)

    old, new = sky(before), sky(after)
    assert new[0] > old[0] - 6 and new[2] < old[2] * 0.85


def test_auto_escurece_so_quando_estourou(tmp_path):
    """Fundo branco de estúdio não é estouro; uma foto lavada por inteiro é."""
    studio = np.full((400, 600, 3), 255, np.float32)
    studio[80:320, 150:450] = photo()[80:320, 150:450] * 0.8
    assert _auto_values(tmp_path / "e.png", studio)[0]["exposure"] >= 0
    washed = 175 + photo().astype(np.float32) * 0.4
    assert _auto_values(tmp_path / "l.png", washed)[0]["exposure"] < 0


@pytest.mark.parametrize("name", list(P["ajustes"]))
def test_pre_ajustes_prontos(tmp_path, name):
    assert set(P["ajustes"][name]) <= set(ce.ADJUSTS)
    lab = _adjusted(tmp_path, **P["ajustes"][name])
    assert 25 < lab[..., 0].mean() < 75


def test_auto_no_lote_e_relatorio(tmp_path):
    a, b = tmp_path / "a.png", tmp_path / "b.png"
    Image.fromarray((photo() * 0.5).astype(np.uint8)).save(a)
    Image.fromarray(photo(seed=2)).save(b)
    out, info = batch.run_batch([a, b], batch.Options(tmp_path / "s", {
        a: batch.Edit(auto=True), b: batch.Edit("golden", vibrance=30, vignette=-40)}), log=lambda s: None)
    assert not info["fotos"][0]["ajustes"].auto and "exposição" in info["fotos"][0]["texto_ajustes"]
    report = (out / "relatorio_auditoria.md").read_text(encoding="utf-8")
    assert "vibração +30, vinheta -40" in report


def test_lote_completo(tmp_path):
    src = tmp_path / "Edição de fotos"
    src.mkdir()
    with_metadata(src / "Praça.jpg")
    (src / "copia.jpg").write_bytes((src / "Praça.jpg").read_bytes())
    Image.fromarray(photo(seed=9)).save(src / "Praça.png")
    (src / "quebrada.jpg").write_bytes(b"\xff\xd8 nada")
    states = {}
    out, info = batch.run_batch(
        batch.collect([src]), batch.Options(
            tmp_path / "saída", looks=("canon", "fuji", "sony"), jpeg=True, png=True, tiff=True, crops=True), log=lambda s: None,
        status=lambda p, s: states.__setitem__(p.name, s))
    assert states == {"Praça.jpg": "ok", "copia.jpg": "duplicata", "Praça.png": "ok", "quebrada.jpg": "erro"} \
        or states == {"Praça.jpg": "duplicata", "copia.jpg": "ok", "Praça.png": "ok", "quebrada.jpg": "erro"}
    files = [f for f in out.rglob("*") if f.is_file()]
    images = [f for f in files if f.suffix != ".md"]
    assert len(images) == 2 * (3 * 3 + 2)
    assert not [f for f in files if f.suffix == ".tmp"]
    for f in images:
        assert ex.find_metadata(f) == [], f
        raw = f.read_bytes()
        assert b"iPhone" not in raw and b"segredo" not in raw and b"tifffile" not in raw
    tif = next(out.glob("Canon_G7X_III/TIFF_16bit/*.tif"))
    with tifffile.TiffFile(tif) as t:
        page = t.pages[0]
        assert page.dtype == np.uint16 and int(page.compression) == 8
        assert page.shape == (900, 600, 3) or page.shape == (600, 900, 3)
    report = (out / "relatorio_auditoria.md").read_text(encoding="utf-8")
    assert "duplicata exata" in report and "Ganhos de WB" in report


def test_orientacao_e_resolucao(tmp_path):
    with_metadata(tmp_path / "a.jpg")
    src = ce.load_image(tmp_path / "a.jpg")
    assert src.orientation == 6 and src.size == (600, 900)


def test_manter_autoria(tmp_path):
    with_metadata(tmp_path / "a.jpg")
    out, _ = batch.run_batch([tmp_path / "a.jpg"], batch.Options(
        tmp_path, looks=("sony",), png=True, tiff=True, grid=False, keep_author=True), log=lambda s: None)
    for ext in ("PNG/a.png", "JPEG/a.jpg", "TIFF_16bit/a.tif"):
        f = out / "Sony_RX100_VII" / ext
        assert ex.find_metadata(f) and ex.find_metadata(f, allow_author=True) == []
    with Image.open(out / "Sony_RX100_VII/JPEG/a.jpg") as im:
        assert "Ana" in im.getexif()[315] and 272 not in im.getexif()


def test_detecta_metadados(tmp_path):
    with_metadata(tmp_path / "a.jpg")
    assert len(ex.find_metadata(tmp_path / "a.jpg")) >= 2


def test_grao_reproduzivel(tmp_path):
    Image.fromarray(photo()).save(tmp_path / "a.png")
    a = render(tmp_path / "a.png", "fuji", False, seed=5)[2].srgb
    b = render(tmp_path / "a.png", "fuji", False, seed=5)[2].srgb
    c = render(tmp_path / "a.png", "fuji", False, seed=6)[2].srgb
    assert np.array_equal(a, b) and not np.array_equal(a, c)


def test_cancelar_nao_deixa_restos(tmp_path):
    Image.fromarray(photo()).save(tmp_path / "a.png")
    stop = threading.Event()
    out, info = batch.run_batch([tmp_path / "a.png"], batch.Options(
        tmp_path, looks=("canon", "fuji"), png=True), log=lambda s: None,
                                progress=lambda f, t: "Fuji" in t and stop.set(), cancel=stop)
    assert info["cancelado"] and not list(out.rglob("*.tmp"))


@pytest.mark.skipif(ce.pillow_heif is None, reason="pillow-heif não instalado")
def test_heic(tmp_path):
    Image.fromarray(photo()).save(tmp_path / "a.heic", quality=95)
    src = ce.load_image(tmp_path / "a.heic")
    assert src.size == (900, 600)
    a16 = (photo().astype(np.uint16) * 257)
    ce.pillow_heif.from_bytes("RGB;16", (900, 600), a16.tobytes()).save(tmp_path / "b.heic", quality=95)
    src = ce.load_image(tmp_path / "b.heic")
    assert src.bits == 16
    assert abs(ce.render_original(src).mean() - photo().mean() / 255) < 0.01


# --------------------------------------------------------------------------
# RAW e outros formatos
# --------------------------------------------------------------------------
def _dng(path, codec, scale=1.0, table=False, preview=True):
    """DNG linear como o do iPhone: cena conhecida, matriz de cor e prévia JPEG."""
    yy, xx = np.mgrid[0:480, 0:640]
    scene = np.zeros((480, 640, 3))  # sRGB linear
    patches = np.array([[.18, .18, .18], [.5, .1, .08], [.1, .3, .12], [.08, .15, .45], [.6, .5, .1], [.45, .28, .2]])
    scene[:] = patches[(xx // 107) % 6] * (0.25 + 1.1 * yy / 480)[..., None]
    scene = np.clip(scene, 0, 1)
    color = np.array([[1.0, -0.35, -0.13], [-0.43, 1.30, 0.085], [-0.10, 0.25, 0.60]])  # XYZ -> câmera
    srgb_d65 = np.array([[.4124564, .3575761, .1804375], [.2126729, .7151522, .0721750], [.0193339, .1191920, .9503041]])
    camera = scene @ (color @ srgb_d65).T
    neutral = color @ srgb_d65 @ np.ones(3)
    raw = np.clip(camera / neutral.max() * scale, 0, 1)  # o branco da cena satura o sensor
    neutral /= neutral.max()
    extra = [(50706, 1, 4, bytes((1, 4, 0, 0)), True), (50708, 2, 0, "Teste", True),
             (50721, 10, 9, [int(x) for v in color.ravel() for x in (round(v * 10000), 10000)], True),
             (50728, 5, 3, [int(x) for v in neutral for x in (round(v * 10000), 10000)], True),
             (50778, 3, 1, 21, True), (271, 2, 0, "Apple", True), (272, 2, 0, "iPhone Teste", True)]
    if table:  # 12 bits com tabela, como o ProRAW dos iPhones 12 a 15
        curve = (np.linspace(0, 1, 4096) ** 2 * 65535).round().astype(np.uint16)
        pixels = (np.sqrt(raw) * 4095).round().astype(np.uint16)
        extra.append((50712, 3, 4096, curve, True))
    else:
        pixels = (raw * 65535).round().astype(np.uint16)
    extra.append((50717, 4, 3, [65535] * 3, True))
    with tifffile.TiffWriter(path) as tif:
        tif.write(pixels, photometric=34892, compression=codec, extratags=extra, metadata=None,
                  planarconfig="contig", subifds=1 if preview else 0)
        if preview:
            shown = (ce.srgb_encode(np.clip(scene * 1.2, 0, 1)) * 255).round().astype(np.uint8)
            shown = np.asarray(Image.fromarray(shown).convert("YCbCr"))  # o tifffile não converte
            tif.write(shown, photometric="ycbcr", compression="jpeg", compressionargs={"level": 97},
                      subfiletype=1, metadata=None)
    return np.clip(scene * 1.2, 0, 1)


@pytest.mark.parametrize("codec,scale,table", [
    (None, 1.0, False),          # aberto pelo LibRaw
    (None, 1.0, True),
    ("jpegxl_dng", 1.0, False),  # aberto pelo leitor próprio
    ("jpegxl_dng", 0.06, False)])
def test_dng_cor_e_brilho(tmp_path, codec, scale, table):
    f = tmp_path / "a.dng"
    want = _dng(f, codec, scale, table)
    src = ce.load_image(f)
    assert src.icc == "RAW revelado" and src.bits == 16 and src.camera == "iPhone Teste"
    assert src.linear.shape == want.shape and src.hour is None
    lab = [cv2.cvtColor(ce.srgb_encode(np.clip(a, 0, 1)).astype(np.float32), cv2.COLOR_RGB2LAB)
           for a in (src.linear, want)]
    inner = np.s_[20:-20, 20:-20]
    assert np.median(np.linalg.norm(lab[0][inner] - lab[1][inner], axis=2)) < 4


def test_dng_sem_previa_e_lote(tmp_path):
    _dng(tmp_path / "IMG_1.dng", "jpegxl_dng", preview=False)
    assert ce.load_image(tmp_path / "IMG_1.dng").linear.max() > 0.5
    out, info = batch.run_batch([tmp_path / "IMG_1.dng"], batch.Options(tmp_path), log=lambda s: None)
    assert list(Path(out).rglob("IMG_1.jpg")), info


def test_raw_sem_cor_confiavel_usa_a_previa(tmp_path, monkeypatch):
    f = tmp_path / "a.dng"
    _dng(f, "jpegxl_dng")

    def fail(*_):
        raise ce.raw_reader.RawError("teste")

    monkeypatch.setattr(ce.raw_reader, "_linear_dng", fail)
    with pytest.raises(ce.ImageError, match="teste"):
        ce.load_image(f)  # prévia pequena demais para substituir a foto
    big = np.zeros((1200, 1600, 3), np.uint8) + 120
    monkeypatch.setattr(ce.raw_reader, "_tiff_preview", lambda pages: big)
    monkeypatch.setattr(ce.raw_reader, "rawpy", None)
    src = ce.load_image(f)
    assert src.icc.startswith("prévia JPEG do RAW") and "não revelado (teste)" in src.notes[0]


def test_raw_corrompido(tmp_path):
    for name in ("a.dng", "b.cr3", "c.nef", "d.jxl", "e.avif"):
        (tmp_path / name).write_bytes(b"II*\0" + b"lixo" * 500)
        with pytest.raises(ce.ImageError):
            ce.load_image(tmp_path / name)


def test_curva_do_raw_e_monotona():
    rng = np.random.default_rng(1)
    for light, shown in ((rng.random(5000) ** 6, rng.random(5000)), (np.zeros(5000), np.zeros(5000)),
                         (rng.random(5000) * 0.01, np.ones(5000)), (np.ones(5000), rng.random(5000))):
        y = ce.raw_reader.match_curve(light, shown)(np.linspace(0, 1, 4096))
        assert np.isfinite(y).all() and np.diff(y).min() > -1e-9 and y.min() >= 0 and y.max() <= 1


@pytest.mark.parametrize("ext", ["avif", "jxl", "jp2", "jfif"])
def test_formatos_novos(tmp_path, ext):
    f, a = tmp_path / f"a.{ext}", photo(300, 400)
    a = cv2.GaussianBlur(a, (0, 0), 2)
    if ext == "jxl":
        f.write_bytes(ce.imagecodecs.jpegxl_encode(a, lossless=True))
    else:
        Image.fromarray(a).save(f, {"avif": "AVIF", "jp2": "JPEG2000", "jfif": "JPEG"}[ext], quality=95)
    got = ce.srgb_encode(np.clip(ce.load_image(f).linear, 0, 1)) * 255
    assert np.abs(got - a).mean() < 2.5


def test_curvas_hdr():
    v = np.linspace(0, 1, 1024)
    for curve in (ce._pq_decode, ce._hlg_decode):
        y = curve(v)
        assert y[0] < 1e-6 and np.diff(y).min() >= 0 and 0.99 < y.max() <= 1
    assert abs(float(ce._pq_decode(0.5081)) - 100 / 203) < 0.005  # 100 nits
