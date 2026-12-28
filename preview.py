"""Cálculo da prévia em uma thread própria, para a janela nunca travar."""
from __future__ import annotations

import dataclasses
import threading

import batch
import color_engine as ce
import exporter as ex

PREVIEW_SIDE = 1600
THUMB_SIDE = 220


def copy_edit(edit, **changes):
    return batch.Edit(**{**vars(edit), **changes})


def signature(edit, stock):
    """Tudo que muda o resultado de uma foto."""
    return (*vars(edit).values(), stock)


class PreviewWorker(threading.Thread):
    """Calcula a prévia. Só o pedido mais recente importa; os demais são descartados."""

    def __init__(self, inbox, presets):
        super().__init__(daemon=True)
        self.inbox, self.presets = inbox, presets
        self.pending, self.wake = None, threading.Event()
        self.src_key = self.thumb_key = None
        self.src = self.diag = self.before = self.tip = None
        self.bases, self.minis = {}, {}   # bases por tratamento, da foto atual
        self.full_key = self.full_base = self.full_before = self.full_diag = None
        looks = presets["looks"]
        self.tiles = {"nenhum": {"look": None}, "nenhuma": {"camera": None},
                      **{k: {"camera" if v["grupo"] == "camera" else "look": k} for k, v in looks.items()}}

    def request(self, path, edit, stock, full=False, quiet=False, thumbs=True):
        """full: também calcula em 100%, idêntico ao arquivo que será exportado.
        quiet: a tela já mostra esta prévia; não a envia de novo.
        thumbs: as grades estão vazias e precisam das miniaturas.
        """
        self.pending = (path, edit, stock, full, quiet, thumbs)
        self.wake.set()

    def release(self):
        """Devolve a memória do detalhe em 100% (um lote vai começar)."""
        self.pending = ("release",)
        self.wake.set()

    def _check(self):
        if self.pending:
            raise ce.Cancelled

    def run(self):
        while True:
            self.wake.wait()
            self.wake.clear()
            job, self.pending = self.pending, None
            if job is None:
                continue
            if job == ("release",):
                self.full_key = self.full_base = self.full_before = None
                continue
            try:
                self._render(*job)
            except ce.Cancelled:
                continue  # chegou um pedido mais novo
            except MemoryError:
                self.full_key = self.full_base = self.full_before = None
                self.inbox.put(("full_error", job[0], "memória insuficiente para o detalhe em 100%"))
            except Exception as exc:
                self.src_key = self.thumb_key = None
                self.inbox.put(("preview_error", job[0], str(exc) or type(exc).__name__))

    def _paint(self, base, layers, edit, stock, for_stock, full=False):
        seed = ce.seed_for(self.src.sha256, f"{edit.look}+{edit.camera}")
        r = ce.render_look(base, layers, self.full_diag if full else self.diag, self.presets["auditoria"],
                           stock=stock, seed=seed, preview=not full, **edit.adjusts(for_stock),
                           check=self._check if full else lambda: None)
        return ex.to_uint8(r.srgb, seed if full else 0)

    def _version(self, src, store, edit, stock):
        """Prévia de um conjunto de ajustes; a base é reaproveitada entre eles."""
        layers, label, flags = batch.plan(edit, self.presets, self.tip, True, stock)
        return self._paint(self._base(src, store, flags), layers, edit, flags["stock"], stock), label

    def _base(self, src, store, flags):
        key = (flags["stock"], flags["plain"], flags["iphone"] is not None)
        if key not in store:
            store[key] = ce.build_base(src, self.diag, self.presets["base"], **flags)
        return store[key]

    def _render(self, path, edit, stock, full, quiet, thumbs):
        if self.src_key != path:
            self.inbox.put(("preview_busy", path))
            self.src = None
            self.bases, self.minis = {}, {}
            src = ce.load_image(path)
            diag = ce.diagnose(src)
            self.tip = ce.suggest_look(src, diag)
            src.linear = ce._small(src.linear, PREVIEW_SIDE)
            small = ce.diagnose(src)
            self.raw_diag = diag
            self.diag = dict(diag, ruido_L=small["ruido_L"], ruido_ab=small["ruido_ab"])
            self.src, self.src_key = src, path
            self.mini = dataclasses.replace(src, linear=ce._small(src.linear, THUMB_SIDE))
            self.before = ex.to_uint8(ce.render_original(src))
        if self.pending:
            return  # já há um pedido mais novo
        if edit.auto:
            _, _, flags = batch.plan(edit, self.presets, self.tip, True, stock)
            values = ce.auto_adjust(self._base(self.src, self.bases, flags), self.src, self.raw_diag)
            edit = edit.filled(values)
            self.inbox.put(("auto", path, values))
        sig = signature(edit, stock)
        if not quiet:
            img, label = self._version(self.src, self.bases, edit, stock)
            self.inbox.put(("preview", path, sig, self.before, img, label, self.diag, self.tip))
        if thumbs or self.thumb_key != (path, sig):
            # cada miniatura mostra o que aconteceria ao clicar, com o resto dos ajustes mantido
            for tile, change in self.tiles.items():
                if self.pending:
                    return
                img, _ = self._version(self.mini, self.minis, copy_edit(edit, **change), stock)
                self.inbox.put(("thumb", path, tile, img))
            self.thumb_key = (path, sig)
        if full:
            self._render_full(path, edit, stock, sig)

    def _render_full(self, path, edit, stock, sig):
        layers, _, flags = batch.plan(edit, self.presets, self.tip, True, stock)
        key = (path, flags["stock"], flags["plain"], flags["iphone"] is not None)
        if self.full_key != key:
            same_photo = self.full_key is not None and self.full_key[0] == path
            self.full_key = self.full_base = None
            src = ce.load_image(path)
            self._check()
            self.full_diag = ce.diagnose(src)
            if not same_photo or self.full_before is None:
                self.full_before = ex.to_uint8(ce.render_original(src))
            self._check()
            self.full_base = ce.build_base(src, self.full_diag, self.presets["base"], check=self._check, **flags)
            self.full_key = key
        self._check()
        self.inbox.put(("full", path, sig, self.full_before,
                        self._paint(self.full_base, layers, edit, flags["stock"], stock, True)))
