"""Photomonic: janela principal.

Organização da tela:
    esquerda  quais fotos
    centro    a foto, antes e depois, e o que está ativo nela
    direita   uma ferramenta por vez: Ajustes, Filtros ou Câmeras
    rodapé    andamento e exportação

As três ferramentas são independentes: cada uma tem o seu "remover" e o seu
"usar em todas", que só mexem nela. A thread do Tk nunca processa imagem; o lote
e a prévia conversam com a janela por uma única fila (self.inbox).
"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

if sys.stdout is None:  # .exe sem console: print() não pode derrubar o programa
    sys.stdout = sys.stderr = open(os.devnull, "w")

import customtkinter as ctk

import batch
import color_engine as ce
from preview import PreviewWorker, copy_edit, signature
from widgets import (ACCENT, ACCENT_HOVER, BAD, BG, DIM, FAINT, FIELD, INK, LINE, MONO, OK, ON_ACCENT, PANEL,
                     UI_FONT, WARN, CompareView, LookGrid, Tooltip)

STATUS = {"fila": ("Na fila", FAINT), "processando": ("Exportando", INK), "ok": ("Pronta", OK),
          "duplicata": ("Duplicata", WARN), "erro": ("Erro", BAD), "cancelada": ("Cancelada", WARN)}
TOOLS = ("Ajustes", "Filtros", "Câmeras")
SCOPES = {"edicao": "Minha edição", "filtro": "Uma versão com cada filtro", "camera": "Uma versão com cada câmera"}

# chave, nome, explicação
GROUPS = (
    ("Luz", (
        ("exposure", "Exposição", "Clareia ou escurece a foto inteira."),
        ("contrast", "Contraste", "Afasta ou aproxima os claros dos escuros."),
        ("highlights", "Altas luzes", "Só as partes claras. Para a esquerda, recupera céu e pele brilhando."),
        ("shadows", "Sombras", "Só as partes escuras. Para a direita, mostra o que está na sombra."),
        ("whites", "Brancos", "Define até onde vai o branco mais claro."),
        ("blacks", "Pretos", "Define a profundidade do preto."))),
    ("Cor", (
        ("temperature", "Temperatura", "Esquerda: mais fria e azulada. Direita: mais quente e amarelada."),
        ("tint", "Matiz", "Esquerda: esverdeada. Direita: rosada. Corrige luz fluorescente."),
        ("saturation", "Saturação", "Intensidade de todas as cores por igual."),
        ("vibrance", "Vibração", "Realça só as cores fracas e poupa a pele."))),
    ("Detalhe", (
        ("sharpness", "Nitidez", "Define contornos. Aparece na prévia a partir de 100%."),
        ("clarity", "Claridade", "Contraste nas texturas. Para a esquerda, deixa a foto mais suave."),
        ("noise", "Reduzir ruído", "Limpa a granulação de fotos escuras. Aparece na prévia a partir de 100%."))),
    ("Efeitos", (
        ("vignette", "Vinheta", "Esquerda: escurece os cantos. Direita: clareia."),
        ("grain", "Grão", "Textura de filme."))),
)
KNOB_RANGE = {"exposure": (-1, 1, 40), "noise": (0, 100, 100), "grain": (0, 100, 100),
              "intensity": (0, 150, 30), "camera_intensity": (0, 150, 30)}


def config_path(name="config.json"):
    root = os.environ.get("APPDATA") or Path.home() / ".config"
    return Path(root) / "Photomonic" / name


def show_value(key, v):
    if "intensity" in key:
        return f"{v:.0f}%"
    if key == "exposure":
        return f"{v:+.2f}".replace(".", ",") if round(v, 2) else "0"
    return f"{v:+.0f}" if round(v) else "0"


class Studio(ctk.CTk):
    def __init__(self):
        super().__init__(fg_color=BG)
        self.title("Photomonic")
        scale = ctk.ScalingTracker.get_window_scaling(self)  # cabe também em notebooks de 1366x768
        width = min(1360, int(self.winfo_screenwidth() / scale) - 16)
        height = min(860, int(self.winfo_screenheight() / scale) - 88)
        self.minsize(min(1300, width), min(620, height))
        self.geometry(f"{width}x{height}+8+8")

        self.presets = ce.load_presets()
        self.looks = self.presets["looks"]
        self.inbox, self.cancel = queue.Queue(), threading.Event()
        self.running, self.last_output = False, None
        self.files, self.edits = [], {}   # edits: Path -> batch.Edit
        self.tip = None                   # (filtro sugerido, motivo) da foto aberta
        self.undo_stack, self.redo_stack, self._last_change = [], [], (None, 0.0)
        self._debounce, self._full_coming = None, False
        self._on_view = self._view_sig = self._shown = None
        self.f = lambda size=13, weight="normal": ctk.CTkFont(UI_FONT, size, weight)

        self._load_config()
        self._load_mine()
        self.preview = PreviewWorker(self.inbox, self.presets)
        self._build()
        self.preview.start()
        self._refresh()
        for keys, action in (("<Control-o>", self.pick_files), ("<Control-z>", self.undo), ("<Control-y>", self.redo),
                             ("<F11>", self.toggle_focus)):
            self.bind(keys, lambda e, run=action: run())
        self.bind("<Escape>", lambda e: self.focus_on and self.toggle_focus(False))
        self.protocol("WM_DELETE_WINDOW", self._close)
        self.after(50, self._pump)

    # ================================================================ preferências
    def _load_config(self):
        try:
            cfg = json.loads(config_path().read_text(encoding="utf-8"))
        except (OSError, ValueError):
            cfg = {}
        out, default = cfg.get("saida"), Path.home() / "Pictures"
        self.output = Path(out) if out and Path(out).is_dir() else (default if default.is_dir() else Path.home())
        self.stock = tk.BooleanVar(value=bool(cfg.get("stock", False)))
        self.scope = tk.StringVar(value=cfg.get("versoes") if cfg.get("versoes") in SCOPES else "edicao")
        self.closed_groups = set(cfg.get("grupos_fechados", ["Detalhe", "Efeitos"]))
        outs = cfg.get("saidas", {})
        defaults = {"jpeg": True, "png": False, "tiff": False, "grid": True, "crops": False, "report": True,
                    "keep_author": False}
        self.outs = {k: tk.BooleanVar(value=outs.get(k, v)) for k, v in defaults.items()}

    def _save_config(self):
        self._write_json("config.json", {
            "saida": str(self.output), "stock": self.stock.get(), "versoes": self.scope.get(),
            "grupos_fechados": sorted(self.closed_groups), "saidas": {k: v.get() for k, v in self.outs.items()}})

    def _write_json(self, name, data):
        try:
            config_path(name).parent.mkdir(parents=True, exist_ok=True)
            config_path(name).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            return True
        except OSError:
            return False

    def _load_mine(self):
        """Pré-ajustes da pessoa. Guardam só os Ajustes, nunca filtro ou câmera."""
        try:
            data = json.loads(config_path("meus_ajustes.json").read_text(encoding="utf-8"))
            self.mine = {str(n): {k: float(d.get(k, 0)) for k in ce.ADJUSTS} for n, d in data.items()}
        except (OSError, ValueError, AttributeError, TypeError):
            self.mine = {}

    # ================================================================ montagem
    def _button(self, master, text, command, primary=False, tip=None, **kw):
        colors = dict(fg_color=ACCENT, hover_color=ACCENT_HOVER, text_color=ON_ACCENT,
                      text_color_disabled="#6a6a6a") if primary else \
            dict(fg_color=FIELD, hover_color=LINE, text_color=INK, text_color_disabled="#5e5e5e")
        kw = {"height": 32, "width": 60, "corner_radius": 4, **colors, **kw}
        b = ctk.CTkButton(master, text=text, command=command, font=self.f(13, "bold" if primary else "normal"), **kw)
        if tip:
            Tooltip(b, tip)
        return b

    def _label(self, master, text="", size=13, color=INK, weight="normal", **kw):
        return ctk.CTkLabel(master, text=text, font=self.f(size, weight), text_color=color,
                            **{"anchor": "w", "justify": "left", "height": 24, **kw})

    def _check(self, master, text, var, command=None):
        return ctk.CTkCheckBox(master, text=text, variable=var, onvalue=True, offvalue=False,
                               command=command or self._refresh, font=self.f(), text_color=INK,
                               fg_color=ACCENT, hover_color=ACCENT_HOVER, checkmark_color=ON_ACCENT,
                               border_color=FAINT, border_width=2, corner_radius=3,
                               checkbox_width=16, checkbox_height=16, height=28)

    def _segmented(self, master, values, command, width):
        return ctk.CTkSegmentedButton(
            master, values=values, command=command, font=self.f(), width=width, height=28, corner_radius=4,
            border_width=2, dynamic_resizing=False, fg_color=PANEL, unselected_color=PANEL,
            unselected_hover_color=FIELD, selected_color="#444444", selected_hover_color="#444444", text_color=INK)

    def _pair(self, master, *buttons):
        frame = ctk.CTkFrame(master, fg_color="transparent")
        frame.grid_columnconfigure(tuple(range(len(buttons))), weight=1, uniform="p")
        for i, b in enumerate(make(frame) for make in buttons):
            b.grid(row=0, column=i, sticky="ew", padx=(4 if i else 0, 0 if i == len(buttons) - 1 else 4))
        return frame

    def _build(self):
        self.grid_columnconfigure(1, weight=1)
        self.grid_rowconfigure(0, weight=1)
        self._build_queue()
        self._build_center()
        self._build_tools()
        self._build_footer()

    # ---------------------------------------------------------------- esquerda
    def _build_queue(self):
        side = self.left_panel = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, width=248)
        side.grid(row=0, column=0, sticky="nsew")
        side.grid_propagate(False)
        side.grid_columnconfigure(0, weight=1)
        side.grid_rowconfigure(3, weight=1)
        self.queue_title = self._label(side, "Fotos", 14, weight="bold")
        self.queue_title.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 8))
        self.b_files = self._button(side, "Selecionar fotos", self.pick_files, tip="Ctrl+O")
        self.b_files.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 8))
        self.b_folder = self._button(side, "Adicionar pasta", self.pick_folder)
        self.b_folder.grid(row=2, column=0, sticky="ew", padx=16, pady=(0, 12))

        scale = ctk.ScalingTracker.get_widget_scaling(self)
        style = ttk.Style(self)
        style.theme_use("clam")
        style.configure("Q.Treeview", background=PANEL, fieldbackground=PANEL, foreground=INK, borderwidth=0,
                        relief="flat", rowheight=round(30 * scale), font=(UI_FONT, -round(13 * scale)))
        style.map("Q.Treeview", background=[("selected", "#444444")])
        style.layout("Q.Treeview", [("Treeview.treearea", {"sticky": "nswe"})])
        self.tree = ttk.Treeview(side, columns=("status",), show="tree", style="Q.Treeview", selectmode="browse")
        self.tree.column("#0", width=round(130 * scale), minwidth=40, stretch=True)
        self.tree.column("status", width=round(84 * scale), minwidth=40, stretch=False, anchor="e")
        for key, (_, color) in STATUS.items():
            self.tree.tag_configure(key, foreground=INK if key in ("fila", "processando") else color)
        self.tree.tag_configure("intacta", foreground=DIM)
        self.tree.grid(row=3, column=0, sticky="nsew", padx=(4, 16))
        bar = ctk.CTkScrollbar(side, command=self.tree.yview, width=12, fg_color=PANEL,
                               button_color=LINE, button_hover_color=FAINT)
        bar.grid(row=3, column=0, sticky="nse", padx=(0, 2))
        self.tree.configure(yscrollcommand=bar.set)
        self.tree.bind("<<TreeviewSelect>>", lambda e: self._select())
        self.tree.bind("<Delete>", lambda e: self.remove_selected())
        self.queue_actions = self._pair(
            side, lambda m: self._keep("b_remove", self._button(m, "Remover", self.remove_selected,
                                                                tip="Tira a foto da fila. O arquivo não é apagado.")),
            lambda m: self._keep("b_clear", self._button(m, "Limpar fila", self.clear_queue)))
        self.queue_actions.grid(row=4, column=0, sticky="ew", padx=16, pady=12)

    def _keep(self, name, widget):
        setattr(self, name, widget)
        return widget

    # ---------------------------------------------------------------- centro
    def _build_center(self):
        mid = ctk.CTkFrame(self, fg_color=BG, corner_radius=0)
        mid.grid(row=0, column=1, sticky="nsew")
        mid.grid_columnconfigure(0, weight=1)
        mid.grid_rowconfigure(1, weight=1)

        bar = ctk.CTkFrame(mid, fg_color="transparent")
        bar.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 8))
        bar.grid_columnconfigure(3, weight=1)
        self.b_undo = self._button(bar, "Desfazer", self.undo, tip="Ctrl+Z", height=28, width=76)
        self.b_undo.grid(row=0, column=0)
        self.b_redo = self._button(bar, "Refazer", self.redo, tip="Ctrl+Y", height=28, width=72)
        self.b_redo.grid(row=0, column=1, padx=(8, 16))
        self.compare = self._segmented(bar, ["Divisória", "Lado a lado"],
                                       lambda v: self.view.set_mode(v == "Lado a lado"), 184)
        self.compare.set("Divisória")
        self.compare.grid(row=0, column=2)
        self.zoom_label = self._label(bar, "", 12, DIM, width=44, anchor="e")
        self.zoom_label.grid(row=0, column=3, sticky="e", padx=8)
        self.zooms = self._segmented(bar, ["Ajustar", "100%", "200%"], self._pick_zoom, 188)
        self.zooms.set("Ajustar")
        self.zooms.grid(row=0, column=4, padx=(0, 8))
        self.b_focus = self._button(bar, "Ampliar", self.toggle_focus, tip="F11. Esc volta.", height=28, width=76)
        self.b_focus.grid(row=0, column=5)
        self.focus_on = False

        self.view = CompareView(mid, self._zoom_changed)
        self.view.grid(row=1, column=0, sticky="nsew", padx=8)
        self.empty = ctk.CTkFrame(mid, fg_color=BG)
        self._label(self.empty, "Comece escolhendo suas fotos", 18, weight="bold").pack(pady=(0, 4))
        self._label(self.empty, "Prefira os originais do iPhone. Eles nunca são alterados.", 13, DIM).pack(pady=(0, 16))
        self._button(self.empty, "Selecionar fotos", self.pick_files, True, height=40, width=184).pack()

        # o que está ativo nesta foto: cada etiqueta abre a sua ferramenta e tem um ✕ para retirar
        self.chips = ctk.CTkFrame(mid, fg_color="transparent", height=32)
        self.chips.grid(row=2, column=0, sticky="ew", padx=16, pady=(8, 0))
        info = ctk.CTkFrame(mid, fg_color="transparent")
        info.grid(row=3, column=0, sticky="ew", padx=16, pady=(4, 8))
        info.grid_columnconfigure(0, weight=1)
        self.facts = self._label(info, "", 12, FAINT, height=20)
        self.facts.grid(row=0, column=0, sticky="ew")
        self.b_log = self._button(info, "Ver detalhes técnicos", self.toggle_log, height=24, width=140,
                                  fg_color="transparent", text_color=DIM)
        self.b_log.grid(row=0, column=1, sticky="e")
        self.log_box = ctk.CTkTextbox(mid, height=168, fg_color=PANEL, text_color="#c8c8c8", corner_radius=4,
                                      font=ctk.CTkFont(MONO, 12), wrap="word", border_spacing=8,
                                      scrollbar_button_color=LINE, scrollbar_button_hover_color=FAINT)
        self.log_box.insert("end", "O diagnóstico e a auditoria de cada foto aparecem aqui ao exportar.\n")
        self.log_box.configure(state="disabled")
        self.log_open = False

    def toggle_log(self, show=None):
        self.log_open = (not self.log_open) if show is None else show
        if self.log_open:
            self.log_box.grid(row=4, column=0, sticky="ew", padx=16, pady=(0, 12))
        else:
            self.log_box.grid_forget()
        self.b_log.configure(text="Ocultar detalhes" if self.log_open else "Ver detalhes técnicos")

    # ---------------------------------------------------------------- direita
    def _build_tools(self):
        panel = self.right_panel = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0, width=332)
        panel.grid(row=0, column=2, sticky="nsew")
        panel.grid_propagate(False)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(1, weight=1)
        self.knobs, self.group_ui, self.pages, self.bottoms = {}, {}, {}, {}

        self.tabbar = ctk.CTkFrame(panel, fg_color=PANEL, corner_radius=0)
        self.tabbar.grid(row=0, column=0, sticky="ew")
        self.tabbar.grid_columnconfigure((0, 1, 2), weight=1, uniform="t")
        self.tabs = {}
        for i, name in enumerate(TOOLS):
            b = ctk.CTkButton(self.tabbar, text=name, command=lambda n=name: self.open_tool(n), height=44, width=60,
                              corner_radius=0, font=self.f(14), fg_color=PANEL, hover_color=FIELD, text_color=DIM)
            b.grid(row=0, column=i, sticky="ew")
            line = ctk.CTkFrame(self.tabbar, height=2, corner_radius=0, fg_color=LINE)
            line.grid(row=1, column=i, sticky="ew")
            self.tabs[name] = (b, line)
        self.export_head = ctk.CTkFrame(panel, fg_color=PANEL, corner_radius=0)
        self._button(self.export_head, "‹ Voltar à edição", lambda: self.open_tool(self.tool), height=28, width=128,
                     fg_color="transparent").pack(side="left", padx=8, pady=8)

        for name, build in (("Ajustes", self._build_adjusts), ("Filtros", lambda p: self._build_looks(p, "filtro")),
                            ("Câmeras", lambda p: self._build_looks(p, "camera")), ("Exportar", self._build_export)):
            page = self.pages[name] = ctk.CTkScrollableFrame(panel, fg_color=PANEL, corner_radius=0,
                                                             scrollbar_button_color=LINE,
                                                             scrollbar_button_hover_color=FAINT)
            page.grid(row=1, column=0, sticky="nsew")
            page.grid_columnconfigure(0, weight=1)
            build(page)
        # as mesmas duas ações, no mesmo lugar, nas três ferramentas; cada uma só mexe na sua
        for name, clear in (("Ajustes", "Zerar ajustes"), ("Filtros", "Remover filtro"),
                            ("Câmeras", "Remover câmera")):
            box = self.bottoms[name] = ctk.CTkFrame(panel, fg_color="transparent")
            box.grid_columnconfigure(0, weight=1)
            if name != "Ajustes":  # descrição e intensidade ficam fixas: não somem ao rolar a grade
                self._look_controls(box, "camera" if name == "Câmeras" else "filtro")
            pair = self._pair(
                box, lambda m, n=name, c=clear: self._keep(f"b_clear_{n}", self._button(
                    m, c, lambda: self.clear_tool(n))),
                lambda m, n=name: self._keep(f"b_all_{n}", self._button(
                    m, "Usar em todas", lambda: self.copy_to_all(n),
                    tip=f"Copia só {n.lower()} desta foto para todas as outras. O resto de cada uma não muda.")))
            pair.grid(row=2, column=0, sticky="ew", pady=(4, 0))
            box.grid(row=2, column=0, sticky="ew", padx=(12, 26), pady=(8, 12))
        self.tool = "Ajustes"
        self.open_tool("Ajustes")

    def open_tool(self, name):
        """Mostra uma ferramenta por vez. 'Exportar' é um painel à parte, não uma ferramenta."""
        for key, page in self.pages.items():
            page.grid() if key == name else page.grid_remove()
        for key, bottom in self.bottoms.items():
            bottom.grid() if key == name else bottom.grid_remove()
        if name in TOOLS:
            self.tool = name
            self.export_head.grid_remove()
            self.tabbar.grid()
        else:
            self.tabbar.grid_remove()
            self.export_head.grid(row=0, column=0, sticky="ew")
        self.page = name
        self._paint_tabs()

    def _paint_tabs(self):
        edit = self._edit() or batch.Edit()
        active = {"Ajustes": self._adjust_count(edit) > 0, "Filtros": bool(edit.look), "Câmeras": bool(edit.camera)}
        for name, (button, line) in self.tabs.items():
            on = name == self.tool
            button.configure(text=f"{name}  •" if active[name] else name, text_color=INK if on else DIM,
                             font=self.f(14, "bold" if on else "normal"))
            line.configure(fg_color=ACCENT if on else LINE)

    def _placer(self, side):
        row = iter(range(100))

        def put(widget, top=0, bottom=0):
            widget.grid(row=next(row), column=0, sticky="ew", padx=(12, 8), pady=(top, bottom))
            return widget

        return put

    def _build_adjusts(self, side):
        put = self._placer(side)
        self.iphone = ctk.CTkSwitch(side, text="Correção para iPhone", command=self._toggle_iphone, font=self.f(),
                                    text_color=INK, progress_color="#8a8a8a", button_color=ACCENT, fg_color=LINE,
                                    button_hover_color=ACCENT_HOVER, switch_width=34, switch_height=18, height=28)
        Tooltip(put(self.iphone, 8, 8), "Desfaz o excesso de HDR, de nitidez e de verde que o iPhone aplica sozinho.")
        put(self._pair(side,
                       lambda m: self._keep("b_auto", self._button(
                           m, "Automático", self.auto_one,
                           tip="Mede esta foto e posiciona os controles. Depois, mude o que quiser.")),
                       lambda m: self._keep("b_auto_all", self._button(
                           m, "Automático em todas", self.auto_all,
                           tip="Mede cada foto da fila. Cada uma recebe os seus próprios valores."))), 0, 8)
        self.menu = put(ctk.CTkOptionMenu(
            side, values=["Pré-ajustes"], command=self.apply_preset, font=self.f(), dropdown_font=self.f(),
            height=32, corner_radius=4, fg_color=FIELD, button_color=FIELD, button_hover_color=LINE,
            text_color=INK, dropdown_fg_color=FIELD, dropdown_hover_color=LINE, dropdown_text_color=INK), 0, 4)
        links = put(ctk.CTkFrame(side, fg_color="transparent"), 0, 0)
        self.b_save = self._button(links, "Salvar como pré-ajuste", self.save_preset, height=24, width=150,
                                   fg_color="transparent", text_color=DIM)
        self.b_save.pack(side="left")
        self.b_delete = self._button(links, "Excluir", self.delete_preset, height=24, width=60,
                                     fg_color="transparent", text_color=DIM)
        self.b_delete.pack(side="right")
        for title, rows in GROUPS:
            head = put(ctk.CTkButton(side, text=title, anchor="w", height=32, corner_radius=4, font=self.f(14, "bold"),
                                     fg_color="transparent", hover_color=FIELD, text_color=INK,
                                     command=lambda t=title: self._toggle_group(t)), 6, 0)
            body = put(ctk.CTkFrame(side, fg_color="transparent"))
            body.grid_columnconfigure(0, weight=1)
            for i, (key, text, tip) in enumerate(rows):
                self._knob(body, key, text, tip).grid(row=i, column=0, sticky="ew", padx=(8, 0))
            self.group_ui[title] = (head, body, [k for k, *_ in rows])
        self._fill_menu()
        for title in self.group_ui:
            self._paint_group(title)

    def _toggle_group(self, title):
        self.closed_groups ^= {title}
        self._paint_group(title)

    def _paint_group(self, title):
        head, body, keys = self.group_ui[title]
        closed = title in self.closed_groups
        edit = self._edit() or batch.Edit()
        used = sum(bool(getattr(edit, k)) for k in keys)
        head.configure(text=f"{'▸' if closed else '▾'}  {title}" + (f"  ({used})" if closed and used else ""))
        body.grid_remove() if closed else body.grid()

    def _knob(self, master, key, text, tip):
        """Uma linha: nome, controle e valor. Clique no valor para digitar."""
        lo, hi, steps = KNOB_RANGE.get(key, (-100, 100, 200))
        line = ctk.CTkFrame(master, fg_color="transparent")
        line.grid_columnconfigure(1, weight=1)
        name = self._label(line, text, width=100, height=30)
        name.grid(row=0, column=0, sticky="w")
        Tooltip(name, tip)
        slider = ctk.CTkSlider(line, from_=lo, to=hi, number_of_steps=steps, width=120, height=18, fg_color=LINE,
                               progress_color=FAINT if lo == 0 else LINE, button_color=ACCENT,
                               button_hover_color=ACCENT_HOVER, command=lambda v: self._turn(key, v))
        slider.grid(row=0, column=1, sticky="ew")
        slider.bind("<Double-Button-1>", lambda e: self.after(1, lambda: self._turn(key, None)))
        slider._canvas.unbind("<MouseWheel>")  # rolar o painel sobre um controle não muda o valor
        value = self._label(line, "", 12, DIM, width=48, height=30, anchor="e")
        value.configure(cursor="xterm")
        value.grid(row=0, column=2, sticky="e")
        value.bind("<Button-1>", lambda e: self._type_value(key))
        self.knobs[key] = (slider, value, line)
        return line

    def _type_value(self, key):
        """Troca o número por um campo de texto. Enter confirma, Esc desiste."""
        slider, value, line = self.knobs[key]
        if slider.cget("state") == "disabled" or self._edit() is None:
            return
        entry = ctk.CTkEntry(line, width=52, height=26, font=self.f(12), fg_color=FIELD, border_width=1,
                             border_color=FAINT, text_color=INK, justify="right")
        entry.insert(0, value.cget("text").strip("%"))
        entry.grid(row=0, column=2, sticky="e")
        entry.select_range(0, "end")
        entry.focus_set()

        def finish(save):
            if not entry.winfo_exists():
                return
            text = entry.get().replace(",", ".").replace("%", "").strip()
            entry.destroy()
            if save:
                try:
                    lo, hi, _ = KNOB_RANGE.get(key, (-100, 100, 200))
                    self._turn(key, min(hi, max(lo, float(text))))
                except ValueError:
                    pass
            self._show_edit()

        entry.bind("<Return>", lambda e: finish(True))
        entry.bind("<Escape>", lambda e: (finish(False), "break")[1])
        entry.bind("<FocusOut>", lambda e: finish(True))

    def _build_looks(self, side, group):
        """Filtros e Câmeras: mesmo desenho, estados separados."""
        put, camera = self._placer(side), group == "camera"
        if not camera:
            self.tip_card = put(ctk.CTkFrame(side, fg_color=FIELD, corner_radius=4), 8, 4)
            self.tip_card.grid_columnconfigure(0, weight=1)
            self.tip_text = self._label(self.tip_card, "", 12, INK, wraplength=264, height=36)
            self.tip_text.grid(row=0, column=0, sticky="ew", padx=12, pady=(8, 4))
            self._pair(self.tip_card,
                       lambda m: self._keep("b_tip", self._button(m, "Usar nesta", self.use_tip, height=28,
                                                                  fg_color=LINE, hover_color="#4a4a4a")),
                       lambda m: self._keep("b_tip_all", self._button(
                           m, "Sugerir em todas", self.use_tip_all, height=28, fg_color=LINE, hover_color="#4a4a4a",
                           tip="Cada foto da fila recebe o filtro sugerido para ela."))
                       ).grid(row=1, column=0, sticky="ew", padx=12, pady=(0, 10))
        items = {"nenhuma": "Nenhuma"} if camera else {"nenhum": "Nenhum"}
        items |= {k: v["rotulo"] for k, v in self.looks.items() if v["grupo"] == group}
        grid = LookGrid(side, items, self.pick_look)
        put(grid, 8, 0)
        grid.grid(sticky="w")
        if camera:
            self.camera_grid = grid
        else:
            self.filter_grid = grid

    def _look_controls(self, box, group):
        about = self._label(box, "", 12, DIM, wraplength=290, height=34, anchor="w")
        about.grid(row=0, column=0, sticky="ew")
        key = "camera_intensity" if group == "camera" else "intensity"
        self._knob(box, key, "Intensidade", "Quanto do efeito entra na foto. 100% é o normal.").grid(
            row=1, column=0, sticky="ew", pady=(0, 4))
        if group == "camera":
            self.camera_about = about
        else:
            self.filter_about = about

    def _build_export(self, side):
        put = self._placer(side)
        self.export_locks = []

        def option(text, var, tip=None, command=None):
            box = put(self._check(side, text, var, command))
            self.export_locks.append(box)
            if tip:
                Tooltip(box, tip)

        put(self._label(side, "Pasta de saída", 14, weight="bold"), 0, 0)
        self.out_label = put(self._label(side, "", 12, DIM, wraplength=280), 0, 4)
        self.export_locks.append(put(self._button(side, "Escolher pasta de saída", self.pick_output), 0, 4))
        put(self._label(side, "Formato", 14, weight="bold"), 12, 0)
        option("JPEG", self.outs["jpeg"], "Para redes sociais, envio e impressão comum.")
        option("PNG sem perdas", self.outs["png"], "Arquivo maior, sem compressão com perda.")
        option("TIFF 16-bit", self.outs["tiff"], "Para continuar editando em outro programa. Arquivo bem grande.")
        put(self._label(side, "O que exportar", 14, weight="bold"), 12, 0)
        for key, text in SCOPES.items():
            self.export_locks.append(put(ctk.CTkRadioButton(
                side, text=text, variable=self.scope, value=key, command=self._refresh, font=self.f(),
                text_color=INK, fg_color=ACCENT, hover_color=ACCENT_HOVER, border_color=FAINT, height=28,
                radiobutton_width=16, radiobutton_height=16, border_width_unchecked=2, border_width_checked=5)))
        put(self._label(side, "Conferência", 14, weight="bold"), 12, 0)
        option("Comparação antes e depois", self.outs["grid"])
        option("Recortes em 100%", self.outs["crops"], "Uma prancha com três detalhes da foto em tamanho real.")
        option("Relatório técnico", self.outs["report"], "Arquivo .md com medidas, ajustes e auditoria.")
        put(self._label(side, "Publicação", 14, weight="bold"), 12, 0)
        option("Versão para banco de imagens", self.stock,
               "Retira vinheta, luz dirigida, halação e grão, que esses sites costumam recusar.", self._stock_changed)
        option("Manter autoria e copyright", self.outs["keep_author"])
        put(self._label(side, "Câmera, GPS, datas e os demais metadados são sempre removidos.", 12, DIM,
                        wraplength=280, height=36), 0, 16)

    # ---------------------------------------------------------------- rodapé
    def _build_footer(self):
        foot = self.footer = ctk.CTkFrame(self, fg_color=PANEL, corner_radius=0)
        foot.grid(row=1, column=0, columnspan=3, sticky="ew", pady=(1, 0))
        foot.grid_columnconfigure(0, weight=1)
        self.state_label = self._label(foot, "", height=20)
        self.state_label.grid(row=0, column=0, sticky="ew", padx=16, pady=(12, 4))
        self.bar = ctk.CTkProgressBar(foot, height=6, corner_radius=3, fg_color=LINE, progress_color=ACCENT)
        self.bar.set(0)
        self.bar.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 16))
        self.export_note = self._label(foot, "", 12, DIM, height=20)
        self.export_note.grid(row=1, column=0, sticky="ew", padx=16, pady=(0, 12))
        self.b_open = self._button(foot, "Abrir pasta", self.open_output, height=40, width=104)
        self.b_options = self._button(foot, "Opções de exportação", self.toggle_export, height=40, width=168)
        self.b_start = self._button(foot, "Exportar", self.start, True, height=40, width=168)
        self.b_cancel = self._button(foot, "Cancelar", self.stop, height=40, width=168)
        for col, b in ((1, self.b_open), (2, self.b_options), (3, self.b_start), (3, self.b_cancel)):
            b.grid(row=0, column=col, rowspan=2, padx=(0, 16 if col == 3 else 8), pady=12)

    def toggle_export(self):
        self.open_tool(self.tool if self.page == "Exportar" else "Exportar")

    # ================================================================ fila
    def pick_files(self):
        if self.running:
            return
        pattern = " ".join(f"*{e}" for e in sorted(ce.EXTENSIONS))
        self._add(filedialog.askopenfilenames(parent=self, title="Selecionar fotos",
                                              filetypes=[("Imagens", pattern), ("Todos os arquivos", "*.*")]))

    def pick_folder(self):
        folder = filedialog.askdirectory(parent=self, title="Adicionar pasta (inclui subpastas)")
        if folder:
            self._add([folder])

    def _add(self, paths):
        if paths:
            self.state_label.configure(text="Procurando fotos…")
            threading.Thread(target=lambda: self.inbox.put(("found", batch.collect(paths))), daemon=True).start()

    def _found(self, files):
        known = set(self.files)
        new = [f for f in files if f not in known]
        for f in new:
            self.files.append(f)
            self.edits[f] = batch.Edit()
            self.tree.insert("", "end", iid=str(f), text=f.name)
            self._show_row(f)
        self._refresh()
        if new and not self.tree.selection():
            self.tree.selection_set(str(new[0]))
        if not new:
            self.say("Nenhuma foto nova encontrada")

    def remove_selected(self):
        path = self._selected()
        if self.running or path is None:
            return
        i = self.files.index(path)
        self.files.remove(path)
        self.edits.pop(path, None)
        self.tree.delete(str(path))
        if self.files:
            self.tree.selection_set(str(self.files[min(i, len(self.files) - 1)]))
        self._refresh()

    def clear_queue(self):
        self.files.clear()
        self.edits.clear()
        self.undo_stack.clear()
        self.redo_stack.clear()
        self.tree.delete(*self.tree.get_children())
        self._refresh()

    def _selected(self):
        sel = self.tree.selection()
        return Path(sel[0]) if sel else None

    def _select(self):
        path = self._selected()
        if path is None or path == self._shown:
            return
        self._shown, self.tip = path, None
        if not self.running:
            self.filter_grid.clear()
            self.camera_grid.clear()
        self._show_edit()
        self._ask_preview(0)

    def _show_row(self, path):
        """Na fila basta saber se a foto foi mexida; o detalhe fica nas etiquetas."""
        e = self.edits[path]
        edited = e.auto or e.look or e.camera or self._adjust_count(e) or not e.iphone
        self.tree.item(str(path), values=("Editada" if edited else "",), tags=("fila" if edited else "intacta",))

    # ================================================================ edição
    def _edit(self):
        return self.edits.get(self._selected()) if hasattr(self, "tree") else None

    @staticmethod
    def _adjust_count(edit):
        return sum(bool(getattr(edit, k)) for k in ce.ADJUSTS)

    def _change(self, action, key=None, everyone=False):
        """Única porta de entrada para mudar uma edição: registra para desfazer e atualiza a tela."""
        if self.running or self._edit() is None:
            return self._show_edit()
        now = time.monotonic()
        # arrastar um controle conta como uma mudança só
        same = key is not None and self._last_change[0] == (key, self._selected()) and now - self._last_change[1] < 1
        if not same:
            self.undo_stack.append({p: copy_edit(e) for p, e in self.edits.items()})
            del self.undo_stack[:-60]
            self.redo_stack.clear()
        self._last_change = ((key, self._selected()), now)
        self.say(self._idle_text())  # quem chamou pode trocar por algo mais específico
        for edit in (self.edits.values() if everyone else (self._edit(),)):
            action(edit)
        for path in (self.files if everyone else (self._selected(),)):
            self._show_row(path)
        self._show_edit()
        self._ask_preview(120 if key else 0)

    def _step(self, source, target, text):
        if self.running or not source:
            return
        target.append({p: copy_edit(e) for p, e in self.edits.items()})
        for path, edit in source.pop().items():
            if path in self.edits:
                self.edits[path] = edit
                self._show_row(path)
        self._last_change = (None, 0.0)
        self.say(text)
        self._show_edit()
        self._ask_preview(0)

    def undo(self):
        self._step(self.undo_stack, self.redo_stack, "Última mudança desfeita")

    def redo(self):
        self._step(self.redo_stack, self.undo_stack, "Mudança refeita")

    def _turn(self, key, v):
        """v=None volta ao padrão."""
        power = "intensity" in key
        if v is None:
            v = 100.0 if power else 0.0
        v = v / 100 if power else round(v, 2) if key == "exposure" else float(round(v))

        def action(edit):
            setattr(edit, key, v)
            if not power:
                edit.auto = False

        self._change(action, key)

    def _toggle_iphone(self):
        on = bool(self.iphone.get())
        self._change(lambda e: setattr(e, "iphone", on))

    def pick_look(self, tile):
        self._change(lambda e: [setattr(e, k, v) for k, v in self.preview.tiles[tile].items()])

    def use_tip(self):
        if self.tip:
            self.pick_look(self.tip[0])

    def use_tip_all(self):
        self._change(lambda e: setattr(e, "look", "auto"), everyone=True)
        self.say(f"Cada uma das {len(self.files)} fotos terá o filtro sugerido para ela")

    def clear_tool(self, tool):
        blank = batch.Edit()
        keys = {"Ajustes": (*ce.ADJUSTS, "auto"), "Filtros": ("look", "intensity"),
                "Câmeras": ("camera", "camera_intensity")}[tool]
        self._change(lambda e: [setattr(e, k, getattr(blank, k)) for k in keys])

    def copy_to_all(self, tool):
        """Copia só a ferramenta aberta; as outras edições de cada foto ficam como estão."""
        source = self._edit()
        if source is None:
            return
        source = copy_edit(source)
        keys = {"Ajustes": (*ce.ADJUSTS, "auto", "iphone"), "Filtros": ("look", "intensity"),
                "Câmeras": ("camera", "camera_intensity")}[tool]
        self._change(lambda e: [setattr(e, k, getattr(source, k)) for k in keys], everyone=True)
        self.say(f"{tool} desta foto copiados para as {len(self.files)} fotos" if tool != "Câmeras"
                 else f"Câmera desta foto copiada para as {len(self.files)} fotos")

    # ---------------------------------------------------------------- automático e pré-ajustes
    def auto_one(self):
        self._change(lambda e: setattr(e, "auto", True))

    def auto_all(self):
        self._change(lambda e: setattr(e, "auto", True), everyone=True)
        self.say(f"Cada uma das {len(self.files)} fotos será medida e terá os seus próprios ajustes")

    def _auto_done(self, path, values):
        """A thread da prévia mediu a foto. Faz parte do mesmo passo de desfazer."""
        edit = self.edits.get(path)
        if edit is None or not edit.auto:
            return
        edit.auto = False
        for key, value in values.items():
            setattr(edit, key, value)
        if not self.running:
            self._show_row(path)
        if path == self._selected():
            self._show_edit()
            n = self._adjust_count(edit)
            if not self.running:
                self.say(f"Automático: {n} controles ajustados. Mude o que quiser." if n
                         else "Automático: esta foto não precisa de ajuste")

    def _fill_menu(self):
        self.menu.configure(values=[*self.presets["ajustes"], *(f"★ {n}" for n in self.mine)])

    def _preset_name(self, edit):
        """Pré-ajuste igual aos controles atuais, se houver."""
        now = {k: getattr(edit, k) for k in ce.ADJUSTS}
        if not any(now.values()):
            return "Pré-ajustes"
        for prefix, source in (("★ ", self.mine), ("", self.presets["ajustes"])):
            for name, values in source.items():
                if all(now[k] == values.get(k, 0) for k in ce.ADJUSTS):
                    return prefix + name
        return "Personalizado"

    def apply_preset(self, name):
        values = self.mine[name[2:]] if name.startswith("★ ") else self.presets["ajustes"][name]
        self._change(lambda e: [setattr(e, k, values.get(k, 0.0)) for k in ce.ADJUSTS] + [setattr(e, "auto", False)])

    def save_preset(self):
        if self._edit():
            dialog = ctk.CTkInputDialog(title="Salvar pré-ajuste", font=self.f(),
                                        text="Nome do pré-ajuste.\nGuarda só os controles de Ajustes.",
                                        button_fg_color=ACCENT, button_hover_color=ACCENT_HOVER,
                                        button_text_color=ON_ACCENT)
            self._save_as(dialog.get_input())

    def _save_as(self, name):
        name = " ".join((name or "").split())[:40]
        if not name:
            return
        self.mine[name] = {k: getattr(self._edit(), k) for k in ce.ADJUSTS}
        ok = self._write_json("meus_ajustes.json", self.mine)
        self._fill_menu()
        self._show_edit()
        self.say(f"Pré-ajuste “{name}” salvo" if ok else "Não foi possível gravar o pré-ajuste no disco")

    def delete_preset(self):
        name = self.menu.get()[2:]
        if name in self.mine and messagebox.askyesno("Photomonic", f"Excluir o pré-ajuste “{name}”?", parent=self):
            del self.mine[name]
            self._write_json("meus_ajustes.json", self.mine)
            self._fill_menu()
            self._show_edit()

    # ================================================================ tela
    def say(self, text):
        self.state_label.configure(text=text)

    def _idle_text(self):
        n = len(self.files)
        return f"{n} foto{'s' if n != 1 else ''} na fila"

    def _show_edit(self):
        """Leva a edição da foto aberta para abas, controles, grades e etiquetas."""
        edit = self._edit()
        e, live = edit or batch.Edit(), edit is not None and not self.running
        state = "normal" if live else "disabled"
        usable = {"intensity": e.look, "camera_intensity": e.camera,
                  **{k: not self.stock.get() for k in ce.EFFECTS}}
        for key, (slider, value, _) in self.knobs.items():
            v = getattr(e, key) * (100 if "intensity" in key else 1)
            on = live and usable.get(key, True)
            slider.set(v)
            slider.configure(state="normal" if on else "disabled", button_color=ACCENT if on else FAINT)
            value.configure(text=show_value(key, v), text_color=INK if on and v != (
                100 if "intensity" in key else 0) else DIM)
        self.iphone.select() if e.iphone else self.iphone.deselect()
        for w in (self.iphone, self.b_auto, self.menu):
            w.configure(state=state)
        self.menu.set(self._preset_name(e))
        adjusted = self._adjust_count(e) > 0
        self.b_save.configure(state=state if adjusted else "disabled")
        self.b_delete.configure(state=state if self.menu.get().startswith("★ ") else "disabled")
        for title in self.group_ui:
            self._paint_group(title)

        many = live and len(self.files) > 1
        self.b_auto_all.configure(state="normal" if many else "disabled")
        for tool, on in (("Ajustes", adjusted or e.auto), ("Filtros", e.look), ("Câmeras", e.camera)):
            getattr(self, f"b_clear_{tool}").configure(state="normal" if live and on else "disabled")
            getattr(self, f"b_all_{tool}").configure(state="normal" if many else "disabled")

        look = self.tip[0] if e.look == "auto" and self.tip else e.look
        self.filter_grid.choose("nenhum" if not look else look)
        self.camera_grid.choose(e.camera or "nenhuma")
        self.filter_grid.enabled = self.camera_grid.enabled = live
        for about, key, none in ((self.filter_about, look, "Sem filtro nesta foto."),
                                 (self.camera_about, e.camera, "Sem câmera nesta foto.")):
            about.configure(text=self.looks[key]["descricao"] if key in self.looks else none)
        if self.tip:
            name = self.looks[self.tip[0]]["nome"]
            used = look == self.tip[0]
            self.tip_text.configure(text=f"Sugestão: {name}, por {self.tip[1]}." + (" Em uso." if used else ""))
            self.b_tip.configure(state="normal" if live and not used else "disabled")
            self.b_tip_all.configure(state="normal" if many else "disabled")
            self.tip_card.grid()
        else:
            self.tip_card.grid_remove()
        self.b_undo.configure(state="normal" if self.undo_stack and not self.running else "disabled")
        self.b_redo.configure(state="normal" if self.redo_stack and not self.running else "disabled")
        self._paint_tabs()
        self._paint_chips(edit, look)

    def _paint_chips(self, edit, look):
        wanted = []
        if edit is not None:
            if edit.iphone:
                wanted.append(("Correção iPhone", "Ajustes", lambda: self._change(
                    lambda e: setattr(e, "iphone", False))))
            n = self._adjust_count(edit)
            if n:
                wanted.append((f"Ajustes: {n}", "Ajustes", lambda: self.clear_tool("Ajustes")))
            if edit.look:
                name = self.looks[look]["curto"] if look in self.looks else "sugerido"
                wanted.append((f"Filtro: {name}", "Filtros", lambda: self.clear_tool("Filtros")))
            if edit.camera:
                wanted.append((f"Câmera: {self.looks[edit.camera]['rotulo']}", "Câmeras",
                               lambda: self.clear_tool("Câmeras")))
        key = ([w[:2] for w in wanted], self.running, edit is None)
        if key == getattr(self, "_chip_key", None):
            return
        self._chip_key = key
        for child in self.chips.winfo_children():
            child.destroy()
        if edit is None:
            text = ""
        else:
            text = "Nesta foto:" if wanted else "Sem edição: a foto sai como está."

        scale = ctk.ScalingTracker.get_widget_scaling(self)
        room, font = self.chips.winfo_width() / scale, self.f(12)

        def new_row(pad):
            frame = ctk.CTkFrame(self.chips, fg_color="transparent")
            frame.pack(anchor="w", pady=pad)
            return frame

        row = new_row(0)
        self._label(row, text, 12, DIM, height=28).pack(side="left", padx=(0, 8))
        used = font.measure(text) + 8
        for text, tool, remove in wanted:
            width = font.measure(text) + 76  # texto, ✕ e respiros
            if room > 200 and used + width > room:  # não cabe: continua na linha de baixo
                row, used = new_row((6, 0)), 0
            used += width
            chip = ctk.CTkFrame(row, fg_color=FIELD, corner_radius=14, height=28)
            chip.pack(side="left", padx=(0, 8))
            ctk.CTkButton(chip, text=text, command=lambda t=tool: self.open_tool(t), height=24, width=20,
                          corner_radius=12, font=font, fg_color=FIELD, hover_color=LINE,
                          text_color=INK).pack(side="left", padx=(4, 0), pady=2)
            ctk.CTkButton(chip, text="✕", command=remove, height=24, width=24, corner_radius=12, font=self.f(11),
                          fg_color=FIELD, hover_color=LINE, text_color=DIM, text_color_disabled="#4a4a4a",
                          state="disabled" if self.running else "normal").pack(side="left", padx=(0, 4), pady=2)

    def _refresh(self):
        """Fila, rodapé e opções de exportação."""
        n = len(self.files)
        self.queue_title.configure(text=f"Fotos ({n})" if n else "Fotos")
        self.out_label.configure(text=str(self.output))
        formats = [t for k, t in (("jpeg", "JPEG"), ("png", "PNG"), ("tiff", "TIFF")) if self.outs[k].get()]
        images = formats or self.outs["grid"].get() or self.outs["crops"].get()
        problem = "Nenhuma foto na fila" if not n else "Escolha um formato nas opções de exportação" if not images else ""
        idle = "disabled" if self.running else "normal"
        for w in (self.b_files, self.b_folder, self.b_options, *self.export_locks):
            w.configure(state=idle)
        for w in (self.b_remove, self.b_clear):
            w.configure(state="normal" if n and not self.running else "disabled")
        # exportar e cancelar ocupam o mesmo lugar: só existe a ação que faz sentido agora
        if self.running:
            self.b_start.grid_remove()
            self.b_cancel.configure(state="normal")
            self.b_cancel.grid()
            self.export_note.grid_remove()
            self.bar.grid()
        else:
            self.b_cancel.grid_remove()
            self.b_start.configure(text=f"Exportar {n} foto{'s' if n != 1 else ''}" if n else "Exportar",
                                   state="disabled" if problem else "normal",
                                   fg_color=FIELD if problem else ACCENT)
            self.b_start.grid()
            self.bar.grid_remove()
            what = {"edicao": "", "filtro": ", uma versão com cada filtro", "camera": ", uma versão com cada câmera"}
            self.export_note.configure(
                text=f"{' + '.join(formats) or 'Só pranchas'}{what[self.scope.get()]}, em {self.output}")
            self.export_note.grid()
            self.say(problem or self._idle_text())
        if n:
            self.empty.place_forget()
        else:
            self.empty.place(relx=0.5, rely=0.45, anchor="center")
            self.view.say("", clear=True)
            self.facts.configure(text="")
            self._on_view = self._view_sig = self._shown = self.tip = None
            self.filter_grid.clear()
            self.camera_grid.clear()
            self._zoom_changed()
        for w in (self.compare, self.zooms, self.b_focus):
            w.configure(state="normal" if n else "disabled")
        self._show_edit()

    def _stock_changed(self):
        self._refresh()
        self._ask_preview(0)

    def pick_output(self):
        folder = filedialog.askdirectory(parent=self, title="Pasta de saída", initialdir=self.output)
        if folder:
            self.output = Path(folder)
            self._refresh()

    # ---------------------------------------------------------------- visualização
    def _pick_zoom(self, value):
        self.view.set_zoom({"Ajustar": None, "100%": 1.0, "200%": 2.0}[value])

    def _zoom_changed(self):
        if not hasattr(self, "view"):
            return
        has = self.view.small is not None
        self.zoom_label.configure(text=f"{self.view.scale() * 100:.0f}%" if has else "")
        name = {None: "Ajustar", 1.0: "100%", 2.0: "200%"}.get(self.view.zoom, "")
        if self.zooms.get() != name:
            self.zooms.set(name)
        if has and self.view.needs_full() and self.view.full is None and not (self.running or self._full_coming):
            self._ask_preview(120)

    def toggle_focus(self, on=None):
        """Esconde os painéis para a foto ocupar a janela inteira. Esc volta."""
        self.focus_on = (not self.focus_on) if on is None else on
        for panel in (self.left_panel, self.right_panel, self.footer):
            panel.grid_remove() if self.focus_on else panel.grid()
        self.b_focus.configure(text="Voltar" if self.focus_on else "Ampliar")

    def _signature(self, path):
        e = self.edits.get(path)
        return e and signature(e, self.stock.get())

    def _ask_preview(self, delay):
        if self._debounce:
            self.after_cancel(self._debounce)
        self._debounce = self.after(delay or 1, self._send_preview)

    def _send_preview(self):
        self._debounce = None
        path = self._selected()
        if path is None:
            return
        if self.running:  # o lote tem prioridade de memória e CPU
            self.view.say("A prévia volta quando a exportação terminar")
            return
        here = self._on_view == path
        self._full_coming = full = here and self.view.needs_full()
        missing = len(self.filter_grid.photos) + len(self.camera_grid.photos) < len(self.preview.tiles)
        self.preview.request(path, copy_edit(self.edits[path]), self.stock.get(), full,
                             quiet=here and self._view_sig == self._signature(path) and self.tip is not None,
                             thumbs=missing)

    # ================================================================ exportação
    def start(self):
        scope = self.scope.get()
        looks = None if scope == "edicao" else tuple(k for k, v in self.looks.items() if v["grupo"] == scope)
        opt = batch.Options(self.output, {f: copy_edit(e) for f, e in self.edits.items()}, looks,
                            stock=self.stock.get(), **{k: v.get() for k, v in self.outs.items()})
        self._save_config()
        self.preview.release()
        self.view.full = None
        self.running = True
        self.cancel.clear()
        self.bar.set(0)
        self.toggle_focus(False)
        self.log_box.configure(state="normal")
        self.log_box.delete("1.0", "end")
        self.log_box.configure(state="disabled")
        for f in self.files:
            self._set_status(f, "fila")
        self._refresh()
        files = list(self.files)

        def work():
            try:
                out, info = batch.run_batch(
                    files, opt, log=lambda s: self.inbox.put(("log", s)),
                    progress=lambda v, s: self.inbox.put(("progress", v, s)),
                    status=lambda p, s: self.inbox.put(("status", p, s)), cancel=self.cancel)
                self.inbox.put(("done", out, info))
            except Exception as exc:
                self.inbox.put(("failed", str(exc) or type(exc).__name__))

        threading.Thread(target=work, daemon=True).start()

    def stop(self):
        self.cancel.set()
        self.b_cancel.configure(state="disabled")
        self.say("Cancelando ao fim da etapa atual…")

    def _set_status(self, path, state):
        iid = str(path)
        if self.tree.exists(iid):
            self.tree.item(iid, values=(STATUS[state][0],), tags=(state,))
            if state == "processando":
                self.tree.see(iid)

    def _finish(self, text):
        self.running = False
        self._refresh()
        self.say(text)
        self._shown = None
        self._select()

    def open_output(self):
        target = self.last_output if self.last_output and self.last_output.is_dir() else self.output
        try:
            if sys.platform == "win32":
                os.startfile(target)
            else:
                subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", str(target)])
        except OSError as exc:
            messagebox.showerror("Photomonic", f"Não foi possível abrir a pasta:\n{exc}", parent=self)

    # ================================================================ mensagens das threads
    def _pump(self):
        lines = []
        try:
            for _ in range(200):
                kind, *data = self.inbox.get_nowait()
                if kind == "log":
                    lines.append(data[0])
                else:
                    getattr(self, f"_on_{kind}")(*data)
        except queue.Empty:
            pass
        if lines:
            at_end = self.log_box.yview()[1] > 0.98
            self.log_box.configure(state="normal")
            self.log_box.insert("end", "\n".join(lines) + "\n")
            self.log_box.configure(state="disabled")
            if at_end:
                self.log_box.see("end")
        self.after(50, self._pump)

    def _on_progress(self, value, text):
        self.bar.set(value)
        if not self.cancel.is_set():
            self.say(text)

    def _on_status(self, path, state):
        self._set_status(path, state)

    def _on_found(self, files):
        self._found(files)

    def _on_auto(self, path, values):
        self._auto_done(path, values)

    def _on_preview_busy(self, path):
        if path == self._selected():
            self.view.say("Carregando a foto…")

    def _on_preview(self, path, sig, before, after, label, d, tip):
        if path != self._selected() or self.running:
            return
        fresh = path != self._on_view
        self._on_view, self._view_sig, self.tip = path, sig, tip
        self.view.show(before, after, (d["largura"], d["altura"]), fresh)
        camera = f"{d['camera']}  ·  " if d["camera"] else ""
        self.facts.configure(text=f"{camera}{d['largura']} × {d['altura']}  ·  {d['icc']}")
        self._show_edit()

    def _on_full(self, path, sig, before, after):
        if path == self._selected() and not self.running and sig == self._signature(path):
            self._full_coming = False
            self.view.show_full(before, after)

    def _on_full_error(self, path, text):
        if path == self._selected():
            self.view.say(text)

    def _on_thumb(self, path, tile, img):
        if path == self._selected() and not self.running:
            grid = self.filter_grid if tile in self.filter_grid.items else self.camera_grid
            grid.set_thumb(tile, img)

    def _on_preview_error(self, path, text):
        self._on_view = self._view_sig = None
        if path == self._selected():
            self.view.say(f"Não foi possível abrir {path.name}: {text}", clear=True)
            self.facts.configure(text="")

    def _on_done(self, out, info):
        self.last_output = out
        photos = info["fotos"]
        done = sum(p["status"] == "ok" for p in photos)
        bad = sum(p["status"] == "erro" for p in photos)
        text = f"{done} foto{'s' if done != 1 else ''} exportada{'s' if done != 1 else ''} em {out.name}"
        if bad:
            text += f". {bad} com erro: veja os detalhes técnicos"
        self._finish("Exportação cancelada. As fotos já prontas foram mantidas." if info.get("cancelado") else text)

    def _on_failed(self, text):
        self._finish(f"A exportação não pôde começar: {text}")

    def _close(self):
        if self.running and not messagebox.askyesno(
                "Photomonic", "Uma exportação está em andamento. Cancelar e sair?", parent=self):
            return
        self.cancel.set()
        self._save_config()
        self.destroy()


def main():
    if len(sys.argv) > 1:  # com argumentos, funciona como a linha de comando de batch.py
        return batch.main()
    ctk.set_appearance_mode("dark")
    Studio().mainloop()


if __name__ == "__main__":
    main()

# Executável único para Windows (rode na pasta do projeto, em uma linha só):
#   python -m PyInstaller --noconfirm --clean --noconsole --onefile --name Photomonic
#       --add-data "presets.json;." --add-data "localizador_rosto.onnx;." --collect-submodules imagecodecs
#       --collect-all pillow_heif photomonic.py
# O arquivo gerar_exe.bat já faz isso.
