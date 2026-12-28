"""Componentes visuais do Photomonic: comparação, grade de looks, dica e cores.

A interface usa só cinzas neutros de propósito: cor ao redor da foto distorce a
percepção de cor da própria foto. O branco forte fica reservado para a ação
principal e para o que está selecionado.
"""
from __future__ import annotations

import sys
import tkinter as tk

import customtkinter as ctk
import cv2
import numpy as np
from PIL import Image, ImageTk

BG, PANEL, FIELD, LINE = "#1a1a1a", "#222222", "#2c2c2c", "#383838"
INK, DIM, FAINT = "#ececec", "#a8a8a8", "#7a7a7a"
ACCENT, ACCENT_HOVER, ON_ACCENT = "#e8e8e8", "#ffffff", "#161616"
OK, WARN, BAD = "#8fc79a", "#e0b867", "#e58a80"
UI_FONT = "Segoe UI" if sys.platform == "win32" else "Inter"
MONO = "Consolas" if sys.platform == "win32" else "DejaVu Sans Mono"


class Tooltip:
    """Explicação curta ao parar o mouse sobre um item."""

    def __init__(self, widget, text):
        self.widget, self.text, self.job, self.window = widget, text, None, None
        widget.bind("<Enter>", self._wait, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<Button-1>", self._hide, add="+")

    def _wait(self, _):
        self._hide()
        self.job = self.widget.after(450, self._show)

    def _show(self):
        self.job = None
        self.window = w = tk.Toplevel(self.widget)
        w.wm_overrideredirect(True)
        tk.Label(w, text=self.text, bg="#3a3a3a", fg=INK, font=(UI_FONT, 9), justify="left", padx=8, pady=6,
                 wraplength=280).pack()
        w.update_idletasks()
        x = min(self.widget.winfo_rootx(), w.winfo_screenwidth() - w.winfo_reqwidth() - 8)
        w.wm_geometry(f"+{x}+{self.widget.winfo_rooty() + self.widget.winfo_height() + 4}")

    def _hide(self, _=None):
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None
        if self.window:
            self.window.destroy()
            self.window = None


class LookGrid(tk.Canvas):
    """Grade de miniaturas: a foto aberta em cada opção. A primeira retira o efeito."""

    COLUMNS = 3

    def __init__(self, master, items, on_pick):
        """items: {id: rótulo}."""
        self.scale_by = ctk.ScalingTracker.get_widget_scaling(master)
        self.items, self.on_pick = items, on_pick
        self.size, self.gap = round(86 * self.scale_by), round(10 * self.scale_by)
        self.cell_h = self.size + round(32 * self.scale_by)
        rows = -(-len(items) // self.COLUMNS)
        super().__init__(master, bg=PANEL, highlightthickness=0, takefocus=0, height=rows * self.cell_h,
                         width=self.COLUMNS * (self.size + self.gap) - self.gap + 4)
        self.photos, self.chosen, self.hover, self.enabled = {}, None, None, True
        self.bind("<Button-1>", self._click)
        self.bind("<Motion>", lambda e: self._over(self._at(e)))
        self.bind("<Leave>", lambda e: self._over(None))
        self.paint()

    def _at(self, event):
        col, x = divmod(event.x - 2, self.size + self.gap)
        row = event.y // self.cell_h
        i = row * self.COLUMNS + col
        inside = 0 <= col < self.COLUMNS and x <= self.size and 0 <= i < len(self.items)
        return list(self.items)[i] if inside and self.photos and self.enabled else None

    def _click(self, event):
        name = self._at(event)
        if name:
            self.on_pick(name)

    def _over(self, name):
        if name != self.hover:
            self.hover = name
            self.configure(cursor="hand2" if name else "arrow")
            self.paint()

    def clear(self):
        self.photos.clear()
        self.paint()

    def set_thumb(self, name, img):
        im = Image.fromarray(img)
        side = min(im.size)
        x, y = (im.width - side) // 2, (im.height - side) // 3
        im = im.crop((x, y, x + side, y + side)).resize((self.size, self.size), Image.Resampling.LANCZOS)
        self.photos[name] = ImageTk.PhotoImage(im)
        self.paint()

    def choose(self, name):
        if name != self.chosen:
            self.chosen = name
            self.paint()

    def paint(self):
        self.delete("all")
        for i, (name, label) in enumerate(self.items.items()):
            row, col = divmod(i, self.COLUMNS)
            x, y = 2 + col * (self.size + self.gap), 2 + row * self.cell_h
            on = name == self.chosen and bool(self.photos)
            if name in self.photos:
                self.create_image(x, y, image=self.photos[name], anchor="nw")
            else:
                self.create_rectangle(x, y, x + self.size, y + self.size, fill=FIELD, outline="")
            if on or name == self.hover:
                self.create_rectangle(x + 1, y + 1, x + self.size - 1, y + self.size - 1,
                                      outline=ACCENT if on else FAINT, width=3 if on else 2)
            self.create_text(x + self.size / 2, y + self.size + round(13 * self.scale_by), text=label,
                             fill=INK if on else DIM,
                             font=(UI_FONT, -round(12 * self.scale_by), "bold" if on else "normal"))


class CompareView(tk.Canvas):
    """Antes/depois com zoom, arraste, divisória ou lado a lado.

    self.zoom é a escala em pixels de tela por pixel da foto original: 1.0 = 100%.
    None significa "ajustar à janela".
    """

    MAX_ZOOM = 4.0

    def __init__(self, master, on_zoom):
        super().__init__(master, bg=BG, highlightthickness=0, cursor="arrow")
        self.on_zoom = on_zoom           # avisa quando muda o zoom
        self.small = self.full = None    # pares (antes, depois) em uint8
        self.native = (1, 1)
        self.zoom, self.center = None, (0.5, 0.5)
        self.side_by_side = False
        self.split, self.grab = 0.5, None
        self.message = "Adicione fotos para ver a prévia aqui"
        self.photos, self.cache = [], (None, None)
        self.bind("<Configure>", lambda e: self._changed())
        self.bind("<Button-1>", self._press)
        self.bind("<B1-Motion>", self._drag)
        self.bind("<ButtonRelease-1>", lambda e: setattr(self, "grab", None))
        self.bind("<Double-Button-1>", self._double)
        self.bind("<Motion>", self._hover)
        self.bind("<MouseWheel>", lambda e: self._wheel(e, e.delta))
        self.bind("<Button-4>", lambda e: self._wheel(e, 1))
        self.bind("<Button-5>", lambda e: self._wheel(e, -1))

    # ---------------------------------------------------------- conteúdo
    def show(self, before, after, native, new_photo):
        self.small, self.native, self.message = (before, after), native, ""
        # o "antes" em 100% continua valendo; o "depois" espera o novo cálculo
        self.full = None
        if new_photo:
            self.zoom, self.center = None, (0.5, 0.5)
        self._changed()

    def show_full(self, before, after):
        self.full, self.message = (before, after), ""
        self._paint()

    def say(self, text, clear=False):
        self.message = text
        if clear:
            self.small = self.full = None
            self.zoom = None
        self._paint()

    # ---------------------------------------------------------- geometria
    def _pane(self):
        """Tamanho útil de cada painel."""
        w, h = max(40, self.winfo_width() - 16), max(40, self.winfo_height() - 16)
        return ((w - 8) // 2 if self.side_by_side else w), h

    def fit_scale(self):
        (pw, ph), (w, h) = self._pane(), self.native
        return min(pw / w, ph / h, 1.0)

    def scale(self):
        return self.zoom or self.fit_scale()

    def needs_full(self):
        """Precisa do resultado final? Sim em 100% ou quando faltam pixels à prévia,
        que é reduzida e não mostra nitidez nem redução de ruído."""
        if self.small is None:
            return False
        s = self.scale()
        return s >= 0.999 or s * self.native[0] > self.small[0].shape[1] * 1.05

    def _view(self):
        """(largura, altura na tela, x0, y0 na foto em 0..1, fração visível)."""
        (pw, ph), (w, h), s = self._pane(), self.native, self.scale()
        vw, vh = min(pw, round(w * s)), min(ph, round(h * s))
        fw, fh = min(1.0, vw / (w * s)), min(1.0, vh / (h * s))
        cx = min(max(self.center[0], fw / 2), 1 - fw / 2)
        cy = min(max(self.center[1], fh / 2), 1 - fh / 2)
        self.center = (cx, cy)
        return max(1, vw), max(1, vh), cx - fw / 2, cy - fh / 2, fw, fh

    def _origin(self):
        """Canto do primeiro painel na tela."""
        vw, vh, *_ = self._view()
        total = 2 * vw + 8 if self.side_by_side else vw
        return (self.winfo_width() - total) // 2, (self.winfo_height() - vh) // 2

    def set_zoom(self, zoom, at=None):
        if self.small is None:
            return
        fit = self.fit_scale()
        if zoom is not None:
            zoom = min(self.MAX_ZOOM, zoom)
            zoom = None if zoom <= fit * 1.001 else zoom
        if at and zoom:  # mantém sob o cursor o mesmo ponto da foto
            vw, vh, x0, y0, fw, fh = self._view()
            u, v = at
            px, py = x0 + u * fw, y0 + v * fh
            self.zoom = zoom
            vw, vh, _, _, fw, fh = self._view()
            self.center = (px + (0.5 - u) * fw, py + (0.5 - v) * fh)
        self.zoom = zoom
        self._changed()

    def set_mode(self, side_by_side):
        self.side_by_side = side_by_side
        self._changed()

    def _changed(self):
        self._paint()
        self.on_zoom()

    # ---------------------------------------------------------- mouse
    def _point(self, event):
        """Posição do cursor dentro do painel, em 0..1."""
        vw, vh, *_ = self._view()
        ox, oy = self._origin()
        x = event.x - ox
        if self.side_by_side and x > vw + 4:
            x -= vw + 8
        return min(max(x / vw, 0), 1), min(max((event.y - oy) / vh, 0), 1)

    def _near_split(self, event):
        if self.side_by_side or self.small is None:
            return False
        return abs(event.x - (self._origin()[0] + self._view()[0] * self.split)) < 16

    def _hover(self, event):
        if self.small is None:
            shape = "arrow"
        elif self._near_split(event) or not (self.side_by_side or self.zoom):
            shape = "sb_h_double_arrow"
        else:
            shape = "fleur" if self.zoom else "arrow"
        if self.cget("cursor") != shape:
            self.configure(cursor=shape)

    def _press(self, event):
        if self.small is None:
            return
        if self._near_split(event) or not (self.zoom or self.side_by_side):
            self.grab = "split"
            self._drag(event)
        elif self.zoom:
            self.grab = (event.x, event.y, self.center)

    def _drag(self, event):
        if self.grab == "split":
            vw = self._view()[0]
            self.split = min(1.0, max(0.0, (event.x - self._origin()[0]) / vw))
            self._paint()
        elif self.grab:
            x, y, (cx, cy) = self.grab
            s = self.scale()
            self.center = (cx - (event.x - x) / (self.native[0] * s), cy - (event.y - y) / (self.native[1] * s))
            self._paint()

    def _double(self, event):
        self.grab = None
        self.set_zoom(None if self.zoom else 1.0, self._point(event))

    def _wheel(self, event, delta):
        self.set_zoom(self.scale() * (1.25 if delta > 0 else 0.8), self._point(event))

    # ---------------------------------------------------------- desenho
    def _crop(self, img, view):
        vw, vh, x0, y0, fw, fh = view
        h, w = img.shape[:2]
        sx, sy = fw * w / vw, fh * h / vh  # pixels da fonte por pixel de tela
        if sx > 1:
            a = img[int(y0 * h):int(np.ceil((y0 + fh) * h)), int(x0 * w):int(np.ceil((x0 + fw) * w))]
            return cv2.resize(a, (vw, vh), interpolation=cv2.INTER_AREA)
        m = np.float32([[sx, 0, x0 * w + sx / 2 - 0.5], [0, sy, y0 * h + sy / 2 - 0.5]])
        # a partir de 200%, pixels nítidos: suavizar esconderia o que se quer inspecionar
        how = cv2.INTER_NEAREST if sx <= 0.5 or abs(sx - 1) < 1e-3 else cv2.INTER_LINEAR
        return cv2.warpAffine(img, m, (vw, vh), flags=how | cv2.WARP_INVERSE_MAP, borderMode=cv2.BORDER_REPLICATE)

    def _paint(self):
        self.delete("all")
        cw, ch = self.winfo_width(), self.winfo_height()
        font = (UI_FONT, 10)
        if self.small is None:
            self.configure(cursor="arrow")
            self.create_text(cw / 2, ch / 2, text=self.message, fill=DIM, font=(UI_FONT, 12), width=max(80, cw - 64))
            return
        view = self._view()
        pair = self.full if self.full and self.needs_full() else self.small
        key = (id(pair[0]), id(pair[1]), view)
        if self.cache[0] != key:
            self.cache = (key, tuple(self._crop(i, view) for i in pair))
        a, b = self.cache[1]
        vw, vh = view[:2]
        x0, y0 = self._origin()
        if self.side_by_side:
            self.photos = [ImageTk.PhotoImage(Image.fromarray(i)) for i in (a, b)]
            self.create_image(x0, y0, image=self.photos[0], anchor="nw")
            self.create_image(x0 + vw + 8, y0, image=self.photos[1], anchor="nw")
            self._tag(x0 + 8, y0 + 8, "Original", "nw", font)
            self._tag(x0 + vw + 16, y0 + 8, "Editada", "nw", font)
            middle = x0 + vw + 4
        else:
            cut = round(vw * self.split)
            self.photos = [ImageTk.PhotoImage(Image.fromarray(np.concatenate([a[:, :cut], b[:, cut:]], axis=1)))]
            self.create_image(x0, y0, image=self.photos[0], anchor="nw")
            x = x0 + cut
            self.create_line(x, y0, x, y0 + vh, fill="#ffffff", width=2)
            self.create_oval(x - 7, y0 + vh / 2 - 7, x + 7, y0 + vh / 2 + 7, fill="#ffffff", outline="#1a1a1a")
            if self.split > 0.12:
                self._tag(x0 + 8, y0 + 8, "Original", "nw", font)
            if self.split < 0.80:
                self._tag(x0 + vw - 8, y0 + 8, "Editada", "ne", font)
            middle = x0 + vw / 2
        text = self.message or ("Carregando o detalhe real…" if self.needs_full() and not self.full else "")
        if text:
            self._tag(middle, y0 + vh - 8, text, "s", font)

    def _tag(self, x, y, text, anchor, font):
        item = self.create_text(x, y, text=text, fill=INK, font=font, anchor=anchor)
        x1, y1, x2, y2 = self.bbox(item)
        dx = {"nw": 6, "ne": -6, "s": 0}[anchor]
        dy = -4 if anchor == "s" else 4
        self.move(item, dx, dy)
        self.tag_lower(self.create_rectangle(x1 - 6 + dx, y1 - 4 + dy, x2 + 6 + dx, y2 + 4 + dy,
                                             fill="#1a1a1a", outline=""), item)
