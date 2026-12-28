"""Orquestração do lote, sem interface. A tela e a linha de comando usam isto.

Uso direto:
    python batch.py C:\\Fotos -o C:\\Saida                    (só a correção para iPhone)
    python batch.py C:\\Fotos -o C:\\Saida --filtro auto
    python batch.py C:\\Fotos -o C:\\Saida --filtro golden --camera leica --intensidade 80
"""
from __future__ import annotations

import argparse
import shutil
import threading
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path

import color_engine as ce
import exporter as ex


@dataclass
class Edit:
    """Ajustes de uma foto."""
    look: str | None = None      # filtro; None = nenhum, "auto" = sugerido para a foto
    camera: str | None = None    # look de câmera; None = nenhuma. Soma-se ao filtro
    intensity: float = 1.0       # do filtro, 0 a 1,5
    camera_intensity: float = 1.0
    auto: bool = False           # medir a foto e preencher os ajustes ao abrir/processar
    iphone: bool = True          # corrigir o processamento do iPhone nesta foto
    exposure: float = 0.0        # EV
    contrast: float = 0.0        # daqui em diante, -100 a 100
    highlights: float = 0.0
    shadows: float = 0.0
    whites: float = 0.0
    blacks: float = 0.0
    temperature: float = 0.0     # fria a quente
    tint: float = 0.0            # verde a magenta
    saturation: float = 0.0
    vibrance: float = 0.0
    sharpness: float = 0.0
    clarity: float = 0.0
    noise: float = 0.0           # 0 a 100
    vignette: float = 0.0
    grain: float = 0.0           # 0 a 100

    def adjusts(self, stock=False):
        """Ajustes manuais para o motor. Banco de imagens não leva vinheta nem grão."""
        return {k: 0.0 if stock and k in ce.EFFECTS else getattr(self, k) for k in ce.ADJUSTS}

    def filled(self, values):
        """Cópia com os ajustes sugeridos pelo Auto."""
        return replace(self, auto=False, **values)


ADJUST_NAMES = {
    "exposure": "exposição", "contrast": "contraste", "highlights": "altas luzes", "shadows": "sombras",
    "whites": "brancos", "blacks": "pretos", "temperature": "temperatura", "tint": "matiz",
    "saturation": "saturação", "vibrance": "vibração", "sharpness": "nitidez", "clarity": "claridade",
    "noise": "redução de ruído", "vignette": "vinheta", "grain": "grão"}


def describe_adjusts(edit):
    """Texto com os ajustes diferentes de zero."""
    parts = []
    for key, name in ADJUST_NAMES.items():
        v = getattr(edit, key)
        if v:
            parts.append(f"{name} {v:+.2f} EV".replace(".", ",") if key == "exposure" else f"{name} {v:+.0f}")
    return ", ".join(parts)


def plan(edit, presets, tip, iphone, stock):
    """Traduz os ajustes em (camadas, rótulo, opções da base).

    A câmera entra antes do filtro, como na vida real: primeiro a captura,
    depois a edição. Sem nenhum dos dois, a vinheta e a luz também saem; e, se a
    correção para iPhone estiver desligada, a foto fica como veio.
    """
    iphone = iphone and edit.iphone
    looks, layers, names = presets["looks"], [], []
    if edit.camera:
        layers.append((looks[edit.camera], edit.camera_intensity))
    look = tip[0] if edit.look == "auto" else edit.look
    if look:
        layers.append((looks[look], edit.intensity))
        names.append(looks[look]["curto"])
    if edit.camera:
        names.append(looks[edit.camera]["curto"])
    if any(getattr(edit, k) for k in ce.ADJUSTS):
        plain_label = "Correção + ajustes" if iphone else "Só ajustes"
    else:
        plain_label = "Só correção" if iphone else "Sem tratamento"
    label = " + ".join(names) or plain_label
    return layers, label, {"stock": stock or not layers, "plain": not layers and not iphone,
                           "iphone": presets["iphone"] if iphone else None}


@dataclass
class Options:
    output: Path
    edits: dict = field(default_factory=dict)  # Path -> Edit; ausente = sem filtro
    looks: tuple | None = None   # um arquivo por look, cada um na sua pasta
    iphone: bool = True          # False desliga a correção para iPhone em todas
    stock: bool = False          # banco de imagens: sem vinheta, luz, fundo, halação e grão
    jpeg: bool = True
    png: bool = False
    tiff: bool = False
    grid: bool = True
    crops: bool = False
    report: bool = True
    keep_author: bool = False


def collect(paths):
    """Expande pastas (e subpastas), ignorando saídas de lotes anteriores."""
    found, seen = [], set()
    for p in map(Path, paths):
        if p.is_dir():
            files = [f for f in sorted(p.rglob("*"))
                     if not any(d.startswith("lote_") for d in f.relative_to(p).parts[:-1])]
        else:
            files = [p]
        for f in files:
            key = str(f.resolve()).lower()
            if f.suffix.lower() in ce.EXTENSIONS and f.is_file() and key not in seen:
                seen.add(key)
                found.append(f)
    return found


def _new_batch_dir(root):
    base = f"lote_{datetime.now():%Y%m%d_%H%M%S}"
    for i in range(1, 100):
        path = Path(root) / (base if i == 1 else f"{base}_{i}")
        try:
            path.mkdir(parents=True)
            return path
        except FileExistsError:
            continue
    raise OSError("não foi possível criar a pasta do lote")


def _bytes_needed(mp, opt):
    per_look = (opt.tiff * 5.6 + opt.png * 2.6 + opt.jpeg * 1.4) * mp * 1e6
    return per_look * len(opt.looks or (1,)) + 40e6


def run_batch(files, opt, log=print, progress=lambda f, text: None,
              status=lambda path, state: None, cancel=None):
    """Processa o lote. Uma foto com defeito não interrompe as demais.

    Devolve (pasta do lote, resumo). Lança OSError só se a pasta de saída
    não puder ser criada.
    """
    cancel = cancel or threading.Event()

    def check():
        if cancel.is_set():
            raise ce.Cancelled

    presets = ce.load_presets()
    out = _new_batch_dir(opt.output)
    batch = {"nome": out.name,
             "modo": ("Um arquivo por look" if opt.looks else "Edição própria de cada foto")
             + (", versão para banco de imagens (sem vinheta, halação ou grão)" if opt.stock else ""),
             "metadados": "removidos e validados; mantidos apenas autoria e copyright" if opt.keep_author
             else "removidos e validados; restou apenas o perfil de cor sRGB",
             "fotos": []}
    hashes, names = {}, set()
    total = max(1, len(files))
    log(f"Lote {out.name}: {len(files)} foto(s)")

    for index, path in enumerate(files):
        path = Path(path)
        entry = {"nome": path.name, "status": "ok", "notas": [], "looks": [], "arquivos": 0}
        started = time.time()
        steps = 2 + len(opt.looks or (1,))

        def step(n, text):
            check()
            progress((index + n / steps) / total, f"{index + 1}/{total} · {path.name} · {text}")

        try:
            check()
            status(path, "processando")
            log(f"\n[{index + 1}/{total}] {path.name}")
            step(0, "lendo")
            sha = ce.file_sha256(path)
            if sha in hashes:
                entry.update(status="ignorada", motivo=f"duplicata exata de {hashes[sha]} (SHA-256)")
                log(f"  Duplicata exata de {hashes[sha]}; ignorada")
                batch["fotos"].append(entry)
                status(path, "duplicata")
                continue
            hashes[sha] = path.name

            stem, n = path.stem, 2
            while stem.lower() in names:  # IMG_1.jpg e IMG_1.png no mesmo lote
                stem, n = f"{path.stem}_{n}", n + 1
            names.add(stem.lower())

            _process(path, stem, opt.edits.get(path) or Edit(), opt, out, presets, entry, step, check, log)
            log(f"  Concluída em {time.time() - started:.1f} s")
            status(path, "ok")
        except ce.Cancelled:
            entry.update(status="cancelada", motivo="processamento interrompido pelo usuário")
            batch["fotos"].append(entry)
            batch["cancelado"] = True
            status(path, "cancelada")
            log("\nLote cancelado.")
            break
        except MemoryError:
            entry.update(status="erro", motivo="memória insuficiente para esta resolução")
            log("  ERRO: memória insuficiente para esta resolução")
            status(path, "erro")
        except Exception as exc:  # registra e segue para a próxima
            entry.update(status="erro", motivo=str(exc) or type(exc).__name__)
            log(f"  ERRO: {entry['motivo']}")
            status(path, "erro")
        batch["fotos"].append(entry)

    if opt.report:
        ex.write_report(out / "relatorio_auditoria.md", batch)
    done = sum(p["status"] == "ok" for p in batch["fotos"])
    errors = sum(p["status"] == "erro" for p in batch["fotos"])
    skipped = sum(p["status"] == "ignorada" for p in batch["fotos"])
    text = f"{done} de {len(files)} foto(s) concluída(s)"
    text += f", {errors} com erro" if errors else ""
    text += f", {skipped} duplicata(s)" if skipped else ""
    if not batch.get("cancelado"):
        progress(1.0, text)
    log(f"\n{text}")
    return out, batch


def _process(path, stem, edit, opt, out, presets, entry, step, check, log):
    src = ce.load_image(path)
    author = (src.author, src.copyright) if opt.keep_author and (src.author or src.copyright) else None
    diag = entry["diagnostico"] = ce.diagnose(src)
    entry["notas"] += src.notes
    for note in src.notes:
        log(f"  Aviso: {note}")
    log(f"  {diag['largura']}×{diag['altura']} ({diag['megapixels']:.1f} MP), {diag['bits']} bits, "
        f"{diag['icc']}, orientação {diag['orientacao']}")
    log(f"  Luminância p01/p50/p99: {diag['p01']:.1f} / {diag['p50']:.1f} / {diag['p99']:.1f}%  "
        f"altas {diag['altas']:.2f}%  sombras {diag['sombras']:.2f}%  ruído L* {diag['ruido_L']:.2f}")

    if diag["camera"] or diag["rostos"]:
        log(f"  {diag['camera'] or 'Câmera não informada'}, {diag['rostos']} rosto(s) localizado(s)")
    tip = ce.suggest_look(src, diag)
    if opt.looks:
        versions = []
        for key in opt.looks:
            look = presets["looks"][key]
            power = edit.camera_intensity if look["grupo"] == "camera" else edit.intensity
            versions.append((key, look["curto"], look["pasta"], [(look, power)]))
        flags = {"stock": opt.stock, "plain": False, "iphone": presets["iphone"] if opt.iphone and edit.iphone else None}
        entry["escolha"] = "um arquivo por look"
    else:
        layers, label, flags = plan(edit, presets, tip, opt.iphone, opt.stock)
        versions = [(f"{edit.look}+{edit.camera}", label, "", layers)]
        entry["escolha"] = label + (f" (filtro automático: {tip[1]})" if edit.look == "auto" else "")
    entry["ajustes"] = edit
    log(f"  Look: {entry['escolha']}")

    mp = diag["megapixels"]
    need, free = _bytes_needed(mp, opt), shutil.disk_usage(out).free
    if free < need:
        raise ce.ImageError(f"espaço em disco insuficiente (livre {free / 1e9:.1f} GB, "
                            f"necessário cerca de {need / 1e9:.1f} GB)")
    if opt.stock and not ex.STOCK_MIN_MP <= mp <= ex.STOCK_MAX_MP:
        note = f"{mp:.1f} MP fica fora da faixa de 4 a 100 MP aceita pelo Adobe Stock"
        entry["notas"].append(note)
        log(f"  Aviso: {note}")

    step(1, "base")
    original = ce.render_original(src)
    side = 1600
    small_original = ex.panel(original, side) if opt.grid else None
    regions = ex.crop_regions(original) if opt.crops else None
    columns = [("Original", ex.cut_crops(original, regions))] if opt.crops else None
    reference = ce._small(original, 512)
    del original

    base = ce.build_base(src, diag, presets["base"], check=check, **flags)
    if edit.auto:
        edit = entry["ajustes"] = edit.filled(ce.auto_adjust(base, src, diag))
        if not opt.looks:
            layers, label, _ = plan(edit, presets, tip, opt.iphone, opt.stock)
            versions = [(versions[0][0], label, "", layers)]
    entry["texto_ajustes"] = changed = describe_adjusts(edit)
    if changed:
        log(f"  Ajustes: {changed}")
    src.linear = None  # libera ~290 MB numa foto de 24 MP
    entry["base"] = base.info
    log("  WB R/G/B: " + " / ".join(f"{g:.3f}" for g in base.info["wb"])
        + (f"  véu removido ({base.info['veu'] * 100:.1f}%)" if base.info["veu"] else ""))

    if "iphone" in base.info:
        i = base.info["iphone"]
        log(f"  Base iPhone: contraste +{i['contraste'] * 100:.0f}%  sombras -{i['sombras']:.1f} L*  "
            f"exposição {i['ev']:+.2f} EV  pele {i['pele']:+.1f}°")

    panels = [("Original", small_original)] if opt.grid else None
    for i, (key, label, folder_name, layers) in enumerate(versions):
        step(2 + i, label)
        seed = ce.seed_for(src.sha256, key)
        r = ce.render_look(base, layers, diag, presets["auditoria"], stock=flags["stock"], seed=seed,
                           check=check, last=i == len(versions) - 1,
                           **edit.adjusts(opt.stock))
        folder = out / folder_name
        if opt.tiff:
            ex.save_tiff16(folder / "TIFF_16bit" / f"{stem}.tif", ex.to_uint16(r.srgb), author)
            entry["arquivos"] += 1
            check()
        if opt.png or opt.jpeg:
            u8 = ex.to_uint8(r.srgb, seed)
            if opt.png:
                ex.save_png(folder / "PNG" / f"{stem}.png", u8, author)
                entry["arquivos"] += 1
                check()
            if opt.jpeg:
                ex.save_jpeg(folder / "JPEG" / f"{stem}.jpg", u8, author,
                             max_bytes=ex.STOCK_MAX_BYTES if opt.stock else None)
                entry["arquivos"] += 1
            del u8
        delta = ce.mean_delta_e(reference, r.srgb)
        entry["looks"].append({
            "nome": label, "passes": r.passes, "aprovado": r.approved, "delta_e": delta,
            "altas": r.metrics["altas"], "sombras": r.metrics["sombras"],
            "lim_altas": r.limits["altas"], "lim_sombras": r.limits["sombras"]})
        log(f"  {label}: altas {r.metrics['altas']:.2f}% (lim. {r.limits['altas']:.2f})  "
            f"sombras {r.metrics['sombras']:.2f}% (lim. {r.limits['sombras']:.2f})  "
            f"refinos {r.passes}  ΔE {delta:.1f}  {'aprovada' if r.approved else 'ACIMA DO LIMITE'}")
        if opt.grid:
            panels.append((label, ex.panel(r.srgb, side)))
        if opt.crops:
            columns.append((label, ex.cut_crops(r.srgb, regions)))
        del r

    if opt.grid:
        ex.save_jpeg(out / "Comparacoes" / f"{stem}_comparacao.jpg", ex.comparison_grid(panels), quality=95)
        entry["arquivos"] += 1
    if opt.crops:
        ex.save_png(out / "Auditoria_100pct" / f"{stem}_100pct.png", ex.crop_sheet(regions, columns))
        entry["arquivos"] += 1
    log(f"  Metadados: {entry['arquivos']} arquivo(s) gravado(s) e validado(s)")


def main():
    p = argparse.ArgumentParser(description="Photomonic em linha de comando")
    p.add_argument("entrada", nargs="+", help="fotos ou pastas")
    p.add_argument("-o", "--saida", required=True)
    presets = ce.load_presets()["looks"]
    filters = [k for k, v in presets.items() if v["grupo"] == "filtro"]
    cameras = [k for k, v in presets.items() if v["grupo"] == "camera"]
    p.add_argument("--filtro", default="nenhum", choices=["nenhum", "auto", *filters])
    p.add_argument("--camera", default="nenhuma", choices=["nenhuma", *cameras])
    p.add_argument("--um-de-cada", nargs="*", metavar="LOOK", choices=[*filters, *cameras],
                   help="um arquivo por look; sem nomes, usa todos")
    p.add_argument("--intensidade", type=float, default=100, help="do filtro, 0 a 150 (padrão 100)")
    p.add_argument("--intensidade-camera", type=float, default=100, help="da câmera, 0 a 150")
    p.add_argument("--exposicao", type=float, default=0, help="em EV, -1 a 1")
    p.add_argument("--temperatura", type=float, default=0, help="-100 (fria) a 100 (quente)")
    p.add_argument("--auto", action="store_true", help="mede cada foto e define os ajustes")
    p.add_argument("--ajuste", choices=list(ce.load_presets()["ajustes"]), help="pré-ajuste pronto")
    p.add_argument("--formatos", nargs="+", default=["jpeg"], choices=["jpeg", "png", "tiff"])
    p.add_argument("--sem-base-iphone", action="store_true")
    p.add_argument("--banco-de-imagens", action="store_true", help="sem vinheta, halação ou grão")
    p.add_argument("--recortes", action="store_true", help="gera a prancha de recortes em 100%%")
    p.add_argument("--manter-autoria", action="store_true")
    a = p.parse_args()
    if a.auto and a.ajuste:
        p.error("use --auto ou --ajuste, não os dois")
    files = collect(a.entrada)
    many = None if a.um_de_cada is None else tuple(a.um_de_cada or presets)
    edit = Edit(None if a.filtro == "nenhum" else a.filtro, None if a.camera == "nenhuma" else a.camera,
                a.intensidade / 100, a.intensidade_camera / 100, a.auto,
                **(ce.load_presets()["ajustes"][a.ajuste] if a.ajuste else {}))
    edit.exposure = a.exposicao or edit.exposure
    edit.temperature = a.temperatura or edit.temperature
    opt = Options(Path(a.saida), {f: edit for f in files}, many, not a.sem_base_iphone, a.banco_de_imagens,
                  *(f in a.formatos for f in ("jpeg", "png", "tiff")), crops=a.recortes,
                  keep_author=a.manter_autoria)
    out, _ = run_batch(files, opt)
    print(out)


if __name__ == "__main__":
    main()
