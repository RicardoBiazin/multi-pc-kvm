"""Janela de configuracao e controle do Multi PC - KVM (tkinter).

Quatro partes: o papel desta maquina, a lista de PCs (nome e IP), o mapa onde se
arrasta cada PC para a posicao do monitor dele, e os PCs achados na rede.
"""

from __future__ import annotations

import logging
import queue
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk

import aviso
import configuracao as conf
import descoberta
import diagnostico
import layout as lay
import motor
import redes
import relatorio
import servico
import tema as tm

COLUNAS, LINHAS = 6, 4  # tamanho do mapa de posicoes
CELULA_L, CELULA_A = 118, 74
MARGEM_MAPA = 10

# As cores nao ficam aqui: vem de `tema.PALETAS`, por nome, e sao pedidas com
# `self._cor(...)`. Guardar literal no meio do codigo impediria trocar de tema
# com a janela ja' montada -- que e' justamente o que `_aplicar_tema` faz.


class ManipuladorDeLog(logging.Handler):
    """Empilha as linhas de log; a janela as consome no proprio laco do tkinter."""

    def __init__(self, fila: queue.Queue):
        super().__init__()
        self.fila = fila

    def emit(self, registro: logging.LogRecord) -> None:
        try:
            self.fila.put_nowait(self.format(registro))
        except queue.Full:
            pass


class Janela(tk.Tk):
    def __init__(self, cfg: dict, farol: descoberta.Farol | None = None):
        super().__init__()
        self.cfg = cfg
        self.farol = farol
        self.motor = motor.Motor(cfg)
        self.motor.ao_mudar = self._agendar_estado
        self.motor.ao_trocar = self._agendar_troca
        self.tarja = aviso.Tarja(self)
        self.fila_log: queue.Queue[str] = queue.Queue(maxsize=2000)
        self.selecionado: str | None = None
        self._arrastando: str | None = None
        self._icone_bandeja = None
        self._achados: dict[str, dict] = {}
        self._aviso_ate = 0.0
        self._salvar_volume_id = None

        self.title(f"{conf.APP} v{conf.VERSAO} -- um teclado e um mouse para "
                   f"varios PCs")
        # Widgets tk (nao-ttk) guardam a cor que receberam na criacao. Para o
        # tema poder mudar depois, cada um se registra aqui dizendo QUAL nome de
        # cor vai em qual opcao -- ver `_pintar`.
        self._pintados: list[tuple[tk.Misc, dict[str, str]]] = []
        self.paleta = tm.cores(cfg.get("tema", tm.SISTEMA))
        self.resizable(False, False)
        self._montar()
        self._aplicar_tema()
        self._carregar_na_tela()
        self.protocol("WM_DELETE_WINDOW", self._ao_fechar)

        self._ligar_log()
        self.after(120, self._consumir_log)
        self._laco_estado()
        self._laco_rede()
        self._verificar_rede()

        if cfg.get("iniciar_ao_abrir") and not lay.Layout.de_config(cfg).validar():
            self.after(400, lambda: self._iniciar(automatico=True))

    # -- tema ---------------------------------------------------------------

    def _cor(self, nome: str) -> str:
        return self.paleta[nome]

    def _pintar(self, widget, **mapa: str):
        """Aplica cores por NOME e registra o widget para o proximo tema.

        `mapa` liga opcao do widget -> nome na paleta, por exemplo
        `bg="fundo", fg="rodape"`.
        """
        self._pintados.append((widget, mapa))
        widget.configure(**{op: self._cor(nome) for op, nome in mapa.items()})
        return widget

    def _aplicar_tema(self) -> None:
        self.paleta = tm.cores(self.cfg.get("tema", tm.SISTEMA))
        self._estilo_ttk()
        self.configure(bg=self._cor("fundo"))
        for combo in (self.combo_eu, self.combo_ip):
            self._pintar_lista(combo)
        for widget, mapa in list(self._pintados):
            try:
                widget.configure(**{op: self._cor(n) for op, n in mapa.items()})
            except tk.TclError:
                self._pintados.remove((widget, mapa))  # widget ja' destruido
        self._desenhar_mapa()

    def _estilo_ttk(self) -> None:
        """Cor dos widgets ttk, que nao aceitam `configure(bg=...)` direto.

        O tema "vista" e' desenhado pelo proprio Windows e IGNORA cor de fundo --
        no escuro ele deixaria molduras e rotulos brancos no meio da janela. O
        "clam" e' desenhado pelo Tk e obedece, entao a troca de tema troca junto
        o motor de desenho. No claro seguimos no "vista", que e' o que combina
        com o resto do sistema.
        """
        escuro = self.cfg.get("tema") and tm.resolver(self.cfg["tema"]) == tm.ESCURO
        estilo = ttk.Style(self)
        try:
            estilo.theme_use("clam" if escuro else "vista")
        except tk.TclError:
            pass
        # A lista que abre do Combobox e' um Listbox do tk: nao segue o ttk.
        for opcao, cor in self._cores_da_lista(escuro).items():
            self.option_add(f"*TCombobox*Listbox.{opcao}", cor)
        if not escuro:
            return
        fundo, texto = self._cor("fundo"), self._cor("log_texto")
        campo, borda = self._cor("celula"), self._cor("celula_borda")
        linha, desligado = self._cor("linha"), self._cor("desligado")
        estilo.configure(".", background=fundo, foreground=texto,
                         fieldbackground=campo, bordercolor=linha,
                         lightcolor=fundo, darkcolor=fundo, arrowcolor=texto)
        # Por estado (desligado, mouse em cima, so' leitura) o "clam" traz as cores
        # CLARAS dele, que ganham das de cima: sem refazer estes mapas, a opcao
        # desligada vira uma faixa clara e o texto do Combobox some.
        estilo.map(".", background=[("disabled", fundo), ("active", borda)],
                   foreground=[("disabled", desligado)],
                   arrowcolor=[("disabled", desligado)])
        for nome in ("TFrame", "TLabel", "TLabelframe", "TCheckbutton",
                     "TRadiobutton"):
            estilo.configure(nome, background=fundo, foreground=texto)
        for nome in ("TCheckbutton", "TRadiobutton"):
            estilo.configure(nome, indicatorbackground=campo,
                             indicatorforeground=texto, upperbordercolor=linha,
                             lowerbordercolor=linha)
            estilo.map(nome, background=[("active", fundo)],
                       indicatorbackground=[("disabled", fundo), ("pressed", borda)],
                       indicatorforeground=[("disabled", desligado)])
        estilo.configure("TLabelframe.Label", background=fundo, foreground=texto)
        # A folga padrao do "clam" (5) faz cada botao 6 px mais alto que no "vista":
        # somadas as fileiras, o rodape (e o botao de tema) saia de uma tela 1080.
        estilo.configure("TButton", background=campo, foreground=texto,
                         padding=(5, 2))
        estilo.map("TButton", background=[("disabled", fundo), ("active", borda)],
                   lightcolor=[("pressed", borda)], darkcolor=[("pressed", borda)],
                   bordercolor=[("disabled", borda)])
        estilo.configure("TEntry", fieldbackground=campo, foreground=texto,
                         insertcolor=texto)
        estilo.configure("TCombobox", fieldbackground=campo, foreground=texto,
                         background=campo, insertcolor=texto)
        for nome in ("TEntry", "TCombobox"):
            estilo.map(nome, fieldbackground=[("disabled", fundo), ("readonly", campo)],
                       foreground=[("disabled", desligado), ("readonly", texto)],
                       bordercolor=[("disabled", borda), ("focus", self._cor("pc"))],
                       lightcolor=[("focus", fundo)])
        # So' leitura nao tem texto a selecionar: sem o realce depois da escolha.
        estilo.map("TCombobox", background=[("disabled", fundo), ("active", borda)],
                   selectbackground=[("readonly", campo)],
                   selectforeground=[("readonly", texto)])
        estilo.configure("Treeview", background=campo, foreground=texto,
                         fieldbackground=campo)
        estilo.map("Treeview", background=[("selected", self._cor("pc_selecionado"))],
                   foreground=[("selected", self._cor("texto_no_pc"))])
        estilo.configure("Treeview.Heading", background=borda, foreground=texto)
        estilo.map("Treeview.Heading",
                   background=[("disabled", fundo), ("active", linha)],
                   foreground=[("disabled", desligado),
                               ("active", self._cor("texto_no_pc"))])
        for nome in ("TScrollbar", "TScale"):
            estilo.configure(nome, background=linha, troughcolor=campo)
            estilo.map(nome, background=[("disabled", campo), ("active", desligado)])

    def _cores_da_lista(self, escuro: bool) -> dict[str, str]:
        """Cores da lista que abre do Combobox. No claro, as do proprio Windows."""
        if not escuro:
            return {"background": "SystemWindow", "foreground": "SystemWindowText",
                    "selectBackground": "SystemHighlight",
                    "selectForeground": "SystemHighlightText"}
        return {"background": self._cor("celula"), "foreground": self._cor("log_texto"),
                "selectBackground": self._cor("pc_selecionado"),
                "selectForeground": self._cor("texto_no_pc")}

    def _pintar_lista(self, combo: ttk.Combobox) -> None:
        """Repinta a lista de um Combobox que ja' existe: o option_add so' vale para
        os que nascem depois."""
        escuro = tm.resolver(self.cfg.get("tema", tm.SISTEMA)) == tm.ESCURO
        lista = self.tk.call("ttk::combobox::PopdownWindow", str(combo)) + ".f.l"
        for opcao, cor in self._cores_da_lista(escuro).items():
            self.tk.call(lista, "configure", f"-{opcao.lower()}", cor)

    def _trocar_tema(self) -> None:
        """Alterna claro/escuro e grava a escolha.

        A partir daqui a preferencia deixa de ser "sistema": quem clicou quer
        mandar. Voltar a seguir o Windows e' apagar `tema` do config.json.
        """
        atual = tm.resolver(self.cfg.get("tema", tm.SISTEMA))
        self.cfg["tema"] = tm.CLARO if atual == tm.ESCURO else tm.ESCURO
        conf.salvar(self.cfg)
        self._aplicar_tema()
        self._atualizar_botao_tema()

    def _atualizar_botao_tema(self) -> None:
        escuro = tm.resolver(self.cfg.get("tema", tm.SISTEMA)) == tm.ESCURO
        # O botao mostra para onde VAI, nao onde esta'.
        self.botao_tema.configure(text="Tema claro" if escuro else "Tema escuro")

    # -- construcao da janela ----------------------------------------------

    def _montar(self) -> None:
        self._estilo_ttk()

        # -- identidade e papel desta maquina
        topo = ttk.LabelFrame(self, text=" Esta maquina ")
        topo.grid(row=0, column=0, columnspan=2, sticky="ew", padx=10, pady=(10, 4))
        ttk.Label(topo, text="Este PC e':").grid(row=0, column=0, padx=(8, 4), pady=8)
        self.var_eu = tk.StringVar()
        self.combo_eu = ttk.Combobox(topo, textvariable=self.var_eu, width=20,
                                     state="readonly")
        self.combo_eu.grid(row=0, column=1, pady=8)
        self.combo_eu.bind("<<ComboboxSelected>>", self._ao_trocar_eu)

        self.var_papel = tk.StringVar(value="servidor")
        ttk.Radiobutton(topo, text="servidor -- tem o teclado e o mouse",
                        value="servidor", variable=self.var_papel,
                        command=self._definir_papel).grid(row=0, column=2, padx=(18, 6))
        ttk.Radiobutton(topo, text="cliente -- recebe o teclado e o mouse",
                        value="cliente", variable=self.var_papel,
                        command=self._definir_papel).grid(row=0, column=3, padx=6)

        ttk.Label(topo, text="Porta:").grid(row=1, column=0, padx=(8, 4), pady=(0, 8))
        self.var_porta = tk.StringVar()
        ttk.Entry(topo, textvariable=self.var_porta, width=8).grid(
            row=1, column=1, sticky="w", pady=(0, 8))
        chave = ttk.Frame(topo)
        chave.grid(row=1, column=2, columnspan=2, sticky="w", pady=(0, 8))
        ttk.Label(chave, text="Chave (igual em todos):").grid(row=0, column=0, padx=(8, 4))
        self.var_chave = tk.StringVar()
        ttk.Entry(chave, textvariable=self.var_chave, width=32).grid(row=0, column=1)
        ttk.Button(chave, text="Gerar", width=7,
                   command=self._gerar_chave).grid(row=0, column=2, padx=4)
        ttk.Button(chave, text="Copiar", width=7,
                   command=self._copiar_chave).grid(row=0, column=3)
        self.rotulo_chave_fraca = ttk.Label(
            chave,
            text="Chave fraca: qualquer um na rede pode adivinhar. Clique em Gerar.")
        self._pintar(self.rotulo_chave_fraca, foreground="alerta")
        self.rotulo_chave_fraca.grid(row=1, column=0, columnspan=4, sticky="w",
                                     padx=(8, 4))
        self.rotulo_chave_fraca.grid_remove()
        self.var_chave.trace_add("write", lambda *_: self._avaliar_chave())

        # -- lista de PCs
        esquerda = ttk.LabelFrame(self, text=" PCs ")
        esquerda.grid(row=1, column=0, sticky="new", padx=(10, 5), pady=4)
        self.arvore = ttk.Treeview(esquerda, columns=("ip", "papel"),
                                   show="tree headings", height=6, selectmode="browse")
        self.arvore.heading("#0", text="Nome")
        self.arvore.heading("ip", text="IP")
        self.arvore.heading("papel", text="Papel")
        self.arvore.column("#0", width=150)
        self.arvore.column("ip", width=120)
        self.arvore.column("papel", width=80, anchor="center")
        self.arvore.grid(row=0, column=0, columnspan=3, padx=8, pady=(8, 4))
        self.arvore.bind("<<TreeviewSelect>>", self._ao_selecionar)

        ttk.Button(esquerda, text="Adicionar",
                   command=self._adicionar).grid(row=1, column=0, padx=(8, 2), pady=4)
        ttk.Button(esquerda, text="Remover",
                   command=self._remover).grid(row=1, column=1, padx=2, pady=4)
        self.botao_servidor = ttk.Button(esquerda, text="Este e' o servidor",
                                         command=self._marcar_servidor)
        self.botao_servidor.grid(row=1, column=2, padx=(2, 8), pady=4)

        edicao = ttk.Frame(esquerda)
        edicao.grid(row=2, column=0, columnspan=3, sticky="ew", padx=8, pady=(6, 10))
        ttk.Label(edicao, text="Nome:").grid(row=0, column=0, sticky="w")
        self.var_nome = tk.StringVar()
        e_nome = ttk.Entry(edicao, textvariable=self.var_nome, width=22)
        e_nome.grid(row=0, column=1, padx=4, pady=2)
        ttk.Label(edicao, text="IP:").grid(row=0, column=2, sticky="w", padx=(12, 0))
        self.var_ip = tk.StringVar()
        # Combobox e nao Entry: com Wi-Fi e cabo na mesma maquina, escolher o IP
        # certo (e saber qual e' qual) e' metade do problema de conectar.
        self.combo_ip = ttk.Combobox(edicao, textvariable=self.var_ip, width=26)
        self.combo_ip.grid(row=0, column=3, padx=4, pady=2)
        self.combo_ip.bind("<<ComboboxSelected>>", lambda _e: self._aplicar_edicao())
        for campo in (e_nome, self.combo_ip):
            campo.bind("<FocusOut>", lambda _e: self._aplicar_edicao())
            campo.bind("<Return>", lambda _e: self._aplicar_edicao())
        ttk.Button(edicao, text="Testar conexao",
                   command=self._testar_conexao).grid(row=0, column=4, padx=(12, 0))

        # -- PCs achados na rede
        rede = ttk.LabelFrame(self, text=" Encontrados na rede ")
        rede.grid(row=2, column=0, sticky="new", padx=(10, 5), pady=4)
        self.arvore_rede = ttk.Treeview(rede,
                                        columns=("ip", "papel", "porta", "chave"),
                                        show="tree headings", height=4,
                                        selectmode="browse")
        self.arvore_rede.heading("#0", text="Nome")
        self.arvore_rede.heading("ip", text="IP")
        self.arvore_rede.heading("papel", text="Papel")
        self.arvore_rede.heading("porta", text="Porta")
        self.arvore_rede.heading("chave", text="Chave")
        self.arvore_rede.column("#0", width=150)
        self.arvore_rede.column("ip", width=120)
        self.arvore_rede.column("papel", width=70, anchor="center")
        self.arvore_rede.column("porta", width=80, anchor="center")
        self.arvore_rede.column("chave", width=80, anchor="center")
        self.arvore_rede.grid(row=0, column=0, columnspan=2, padx=8, pady=(8, 4))
        self.arvore_rede.bind("<Double-1>", lambda _e: self._adicionar_encontrado())
        ttk.Button(rede, text="Adicionar ao layout",
                   command=self._adicionar_encontrado).grid(row=1, column=0,
                                                            padx=(8, 4), pady=(0, 8))
        self.var_rede = tk.StringVar(value="procurando...")
        ttk.Label(rede, textvariable=self.var_rede).grid(row=1, column=1, sticky="w",
                                                         pady=(0, 8))

        # -- mapa de posicoes
        direita = ttk.LabelFrame(self, text=" Posicao dos monitores "
                                            "(arraste cada PC) ")
        direita.grid(row=1, column=1, rowspan=2, sticky="new", padx=(5, 10), pady=4)
        self.mapa = tk.Canvas(direita, highlightthickness=0,
                              width=COLUNAS * CELULA_L + 2 * MARGEM_MAPA,
                              height=LINHAS * CELULA_A + 2 * MARGEM_MAPA)
        self._pintar(self.mapa, bg="fundo")
        self.mapa.grid(row=0, column=0, padx=8, pady=8)
        self.mapa.bind("<Button-1>", self._mapa_clique)
        self.mapa.bind("<B1-Motion>", self._mapa_arrasto)
        self.mapa.bind("<ButtonRelease-1>", self._mapa_solta)

        # -- opcoes e acoes
        baixo = ttk.Frame(self)
        baixo.grid(row=3, column=0, columnspan=2, sticky="ew", padx=10, pady=(4, 0))
        self.var_auto = tk.BooleanVar()
        ttk.Checkbutton(baixo, text="Conectar ao abrir", variable=self.var_auto,
                        command=self._salvar_silencioso).grid(row=0, column=0)
        self.var_windows = tk.BooleanVar(value=servico.instalado())
        ttk.Checkbutton(baixo, text="Iniciar com o Windows",
                        variable=self.var_windows,
                        command=self._alternar_windows).grid(row=0, column=1, padx=12)
        self.var_bandeja = tk.BooleanVar()
        ttk.Checkbutton(baixo, text="Fechar para a bandeja",
                        variable=self.var_bandeja,
                        command=self._salvar_silencioso).grid(row=0, column=2)
        self.var_avisar = tk.BooleanVar()
        ttk.Checkbutton(baixo, text="Avisar ao trocar de PC",
                        variable=self.var_avisar,
                        command=self._salvar_silencioso).grid(row=0, column=3,
                                                              padx=(12, 0))

        ttk.Button(baixo, text="Liberar no Firewall",
                   command=self._liberar_firewall).grid(row=0, column=4, padx=(20, 4))
        ttk.Button(baixo, text="Salvar", width=10,
                   command=self._salvar).grid(row=0, column=5, padx=(4, 4))
        self.botao_iniciar = ttk.Button(baixo, text="Iniciar", width=10,
                                        command=self._iniciar)
        self.botao_iniciar.grid(row=0, column=6, padx=4)
        self.botao_parar = ttk.Button(baixo, text="Parar", width=10,
                                      command=self._parar, state="disabled")
        self.botao_parar.grid(row=0, column=7, padx=4)

        # Audio: ouvir, neste PC, o som de outro(s). Os botoes sao refeitos a
        # cada mudanca da lista de PCs (_desenhar_ouvir).
        self.quadro_ouvir = ttk.Frame(baixo)
        self.quadro_ouvir.grid(row=1, column=0, columnspan=8, sticky="w",
                               pady=(6, 0))
        # Regras da troca de PC e atualizacao das conexoes.
        mais = ttk.Frame(baixo)
        mais.grid(row=2, column=0, columnspan=8, sticky="w", pady=(6, 0))
        ttk.Button(mais, text="Opcoes da troca de PC...",
                   command=self._abrir_opcoes).grid(row=0, column=0)
        ttk.Button(mais, text="Atualizar conexoes",
                   command=self._atualizar_conexoes).grid(row=0, column=1, padx=8)
        self.botao_versao = ttk.Button(mais, text=f"Verificar atualizacao (v{conf.VERSAO})",
                                       command=self._verificar_atualizacao)
        self.botao_versao.grid(row=1, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.var_dica_atalhos = tk.StringVar(value=self._texto_dos_atalhos())
        ttk.Label(mais, textvariable=self.var_dica_atalhos, wraplength=640,
                  justify="left").grid(row=2, column=0, columnspan=4, sticky="w",
                                       pady=(6, 0))
        # Energia: age em TODOS os PCs. Desligar e hibernar pedem confirmacao.
        energia_q = ttk.Frame(baixo)
        energia_q.grid(row=3, column=0, columnspan=8, sticky="w", pady=(6, 0))
        ttk.Label(energia_q, text="Todos os PCs:").grid(row=0, column=0, padx=(0, 6))
        for i, (acao, texto) in enumerate(self.ACOES_DE_ENERGIA, start=1):
            ttk.Button(energia_q, text=texto,
                       command=lambda a=acao: self._energia(a)).grid(
                row=0, column=i, padx=3)
        self.var_ouvir: dict[str, tk.BooleanVar] = {}
        self.var_ouvir_todos = tk.BooleanVar()
        self.var_volume = tk.IntVar(value=int(self.cfg.get("volume_audio", 100)))

        self.var_aviso = tk.StringVar()
        self.rotulo_aviso = tk.Label(self, textvariable=self.var_aviso, anchor="w",
                                     justify="left",
                                     font=("Segoe UI", 8), padx=8, pady=4)
        self._pintar(self.rotulo_aviso, bg="aviso_fundo", fg="aviso_texto")
        # so' aparece quando ha' o que avisar -- ver _verificar_rede()

        # A faixa de aviso fica na linha 4 e a barra de estado na 5: as duas na
        # mesma linha se sobrepunham e o aviso ficava ilegivel.
        self.var_estado = tk.StringVar(value="parado")
        ttk.Label(self, textvariable=self.var_estado, anchor="w").grid(
            row=5, column=0, columnspan=2, sticky="ew", padx=14, pady=(6, 0))

        # O Registro e o Uso dividem a linha 6. Um container so' para os dois
        # evita mexer no grid da janela inteira.
        linha_de_baixo = ttk.Frame(self)
        linha_de_baixo.grid(row=6, column=0, columnspan=2, sticky="nsew",
                            padx=10, pady=(4, 10))
        linha_de_baixo.columnconfigure(0, weight=1)  # o log estica; o uso, nao

        quadro_log = ttk.LabelFrame(linha_de_baixo, text=" Registro ")
        quadro_log.grid(row=0, column=0, sticky="nsew")
        self.texto_log = tk.Text(quadro_log, height=8, width=125, wrap="none",
                                 font=("Consolas", 8), state="disabled",
                                 relief="flat")
        self._pintar(self.texto_log, bg="log_fundo", fg="log_texto")
        self.texto_log.grid(row=0, column=0, padx=6, pady=6, sticky="nsew")
        barra = ttk.Scrollbar(quadro_log, command=self.texto_log.yview)
        barra.grid(row=0, column=1, sticky="ns", pady=6)
        self.texto_log.configure(yscrollcommand=barra.set)
        self._montar_rodape()
        # Um Text desabilitado deixa selecionar, mas o Ctrl+C nao chega ate' ele.
        self.texto_log.bind("<Control-c>", self._copiar_selecao)
        self.texto_log.bind("<Control-C>", self._copiar_selecao)
        self.texto_log.bind("<Control-a>", self._selecionar_tudo)
        self.texto_log.bind("<Control-A>", self._selecionar_tudo)

        acoes_log = ttk.Frame(quadro_log)
        acoes_log.grid(row=1, column=0, columnspan=2, sticky="w", padx=6,
                       pady=(0, 8))
        ttk.Button(acoes_log, text="Copiar registro",
                   command=self._copiar_registro).grid(row=0, column=0)
        ttk.Button(acoes_log, text="Gerar relatorio para compartilhar",
                   command=self._gerar_relatorio).grid(row=0, column=1, padx=6)
        ttk.Button(acoes_log, text="Abrir pasta",
                   command=self._abrir_pasta).grid(row=0, column=2)
        ttk.Button(acoes_log, text="Limpar",
                   command=self._limpar_registro).grid(row=0, column=3, padx=6)

        self._montar_uso(linha_de_baixo)

    def _montar_uso(self, pai) -> None:
        """Quantas teclas e cliques caem em cada PC hoje.

        Os numeros vem do SERVIDOR: e' ele que sabe o destino de cada evento
        (ver contador.py). Na janela de um cliente nao ha' o que mostrar, e o
        painel diz isso em vez de exibir zeros que pareceriam contagem parada.
        """
        quadro = ttk.LabelFrame(pai, text=" Uso de hoje ")
        quadro.grid(row=0, column=1, sticky="nsew", padx=(8, 0))

        self.var_contar = tk.BooleanVar(
            value=bool(self.cfg.get("contar_uso", True)))
        ttk.Checkbutton(quadro, text="Contar", variable=self.var_contar,
                        command=self._alternar_contagem).grid(
                            row=0, column=0, sticky="w", padx=6, pady=(4, 0))

        self.texto_uso = tk.Text(quadro, height=7, width=44, wrap="none",
                                 font=("Consolas", 8), state="disabled",
                                 relief="flat")
        self._pintar(self.texto_uso, bg="log_fundo", fg="log_texto")
        self.texto_uso.grid(row=1, column=0, padx=6, pady=6, sticky="nsew")

        ttk.Button(quadro, text="Limpar contagem",
                   command=self._limpar_contagem).grid(
                       row=2, column=0, sticky="w", padx=6, pady=(0, 8))
        self._atualizar_uso()

    def _alternar_contagem(self) -> None:
        ligado = self.var_contar.get()
        self.cfg["contar_uso"] = ligado
        conf.salvar(self.cfg)
        contagem = getattr(self.motor, "contador", None)
        if contagem is not None:
            contagem.ativo = ligado
            if not ligado:
                contagem.gravar()  # nao perder o que ja' foi contado
        self._avisar("contagem de uso ligada" if ligado
                     else "contagem de uso parada (o que ja' contou fica)")
        self._atualizar_uso()

    def _limpar_contagem(self) -> None:
        contagem = getattr(self.motor, "contador", None)
        if contagem is None:
            self._avisar("nao ha' contagem nesta maquina")
            return
        if not messagebox.askyesno(
                conf.APP, "Zerar a contagem de teclas e cliques de hoje?"):
            return
        contagem.limpar()
        self._atualizar_uso()

    def _atualizar_uso(self) -> None:
        """Redesenha o painel. Reagendado sozinho enquanto a janela viver."""
        try:
            self._desenhar_uso()
        finally:
            self.after(2000, self._atualizar_uso)

    def _desenhar_uso(self) -> None:
        contagem = getattr(self.motor, "contador", None)
        if contagem is None:
            corpo = ("Quem conta e' o servidor: e' ele\n"
                     "que sabe em qual PC cada tecla\n"
                     "e cada clique aterrissou.\n\n"
                     "Esta maquina e' cliente (ou o\n"
                     "motor esta' parado).")
        elif not contagem.ativo:
            corpo = "Contagem parada.\nO que ja' foi contado esta' guardado."
        else:
            linhas = contagem.resumo()
            if not linhas:
                corpo = "Nada contado hoje ainda."
            else:
                corpo = f"{'PC':<16}{'teclas':>7}{'cliques':>8}{'/min':>7}\n"
                corpo += "-" * 38 + "\n"
                for linha in linhas:
                    corpo += (f"{linha['pc'][:16]:<16}{linha['teclas']:>7}"
                              f"{linha['cliques']:>8}"
                              f"{linha['por_minuto']:>7.1f}\n")
                corpo += ("\nmedia por minuto ATIVO (so' os minutos\n"
                          "em que houve alguma coisa)")
        self.texto_uso.configure(state="normal")
        self.texto_uso.delete("1.0", "end")
        self.texto_uso.insert("1.0", corpo)
        self.texto_uso.configure(state="disabled")

    def _montar_rodape(self) -> None:
        """Versao, autoria e a troca de tema."""
        rodape = tk.Frame(self)
        self._pintar(rodape, bg="fundo")
        rodape.grid(row=7, column=0, columnspan=2, sticky="ew", padx=14,
                    pady=(0, 8))
        rodape.columnconfigure(1, weight=1)

        versao = tk.Label(rodape, text=f"{conf.APP} v{conf.VERSAO}",
                          font=("Segoe UI", 8), anchor="w")
        self._pintar(versao, bg="fundo", fg="rodape")
        versao.grid(row=0, column=0, sticky="w")

        self.botao_tema = ttk.Button(rodape, width=12, command=self._trocar_tema)
        self.botao_tema.grid(row=0, column=1, padx=10)
        self._atualizar_botao_tema()

        credito = tk.Label(rodape, text=f"Desenvolvido por {conf.AUTOR}",
                           font=("Segoe UI", 8), cursor="hand2")
        self._pintar(credito, bg="fundo", fg="rodape")
        credito.grid(row=0, column=2, sticky="e")
        credito.bind("<Button-1>", lambda _e: self._abrir_linkedin())
        credito.bind("<Enter>",
                     lambda _e: credito.configure(font=("Segoe UI", 8, "underline")))
        credito.bind("<Leave>",
                     lambda _e: credito.configure(font=("Segoe UI", 8)))

    def _abrir_linkedin(self) -> None:
        import webbrowser
        try:
            webbrowser.open(conf.LINKEDIN)
        except Exception:
            self._avisar(conf.LINKEDIN, 20)  # sem navegador: mostra o endereco

    # -- config <-> tela ----------------------------------------------------

    def _pcs(self) -> list[dict]:
        return self.cfg["pcs"]

    def _pc(self, nome: str) -> dict | None:
        return next((p for p in self._pcs() if p["nome"] == nome), None)

    def _eu(self) -> dict | None:
        return self._pc(self.cfg.get("este_pc", ""))

    def _carregar_na_tela(self) -> None:
        self.var_porta.set(str(self.cfg.get("porta", conf.PORTA_PADRAO)))
        self.var_chave.set(self.cfg.get("chave", ""))
        self.var_auto.set(bool(self.cfg.get("iniciar_ao_abrir", True)))
        self.var_bandeja.set(bool(self.cfg.get("usar_bandeja", True)))
        self.var_avisar.set(bool(self.cfg.get("avisar_troca", True)))
        self._redesenhar()

    def _desenhar_ouvir(self) -> None:
        """Uma caixa por PC (menos este) e 'Todos', mais o volume."""
        for filho in self.quadro_ouvir.winfo_children():
            filho.destroy()
        eu = self.cfg.get("este_pc", "")
        outros = [p["nome"] for p in self._pcs() if p["nome"] != eu]
        escolhidos = set(self.cfg.get("ouvir") or [])
        ttk.Label(self.quadro_ouvir, text="Ouvir o audio de:").grid(row=0, column=0)
        self.var_ouvir = {}
        for i, nome in enumerate(outros, start=1):
            var = tk.BooleanVar(value=nome in escolhidos)
            self.var_ouvir[nome] = var
            ttk.Checkbutton(self.quadro_ouvir, text=nome, variable=var,
                            command=self._mudou_ouvir).grid(row=0, column=i,
                                                            padx=(10, 0))
        if len(outros) > 1:
            self.var_ouvir_todos.set(bool(outros) and escolhidos >= set(outros))
            ttk.Checkbutton(self.quadro_ouvir, text="Todos",
                            variable=self.var_ouvir_todos,
                            command=self._ouvir_todos).grid(
                row=0, column=len(outros) + 1, padx=(10, 0))
        coluna = len(outros) + 3
        ttk.Label(self.quadro_ouvir, text="Volume").grid(row=0, column=coluna,
                                                         padx=(24, 4))
        ttk.Scale(self.quadro_ouvir, from_=0, to=100, variable=self.var_volume,
                  length=110, command=lambda _v: self._mudou_volume()
                  ).grid(row=0, column=coluna + 1)

    # -- oferta do inicio automatico ---------------------------------------

    def _oferecer_inicio_automatico(self, forcar: bool = False) -> bool:
        """Pergunta uma vez se quer ligar o inicio automatico, quando nao esta'.

        Sem ele a tela de bloqueio e a de senha ficam sem teclado e mouse -- o
        sintoma que mais confundiu na esquerda (27/11/2026): a janela estava no
        ar e "tudo funcionava", ate' bloquear. Devolve True se mostrou a pergunta.
        """
        import sys
        if not forcar:
            if not getattr(sys, "frozen", False):
                return False  # rodando do codigo-fonte: nao ha' .exe para registrar
            if self.cfg.get("nao_perguntar_inicio_automatico"):
                return False
            try:
                if servico.instalado():
                    return False
            except Exception:
                return False
            if lay.Layout.de_config(self.cfg).validar():
                return False  # ainda configurando: nada a ligar
        d = tk.Toplevel(self)
        self._dialogo_inicio = d
        d.title(conf.APP)
        d.resizable(False, False)
        d.transient(self)
        corpo = ttk.Frame(d, padding=14)
        corpo.grid(row=0, column=0)
        ttk.Label(corpo, justify="left", wraplength=430, text=(
            "O inicio automatico nao esta' ligado neste PC.\n\n"
            "Sem ele:\n"
            "  - o teclado e o mouse NAO passam na tela de bloqueio nem na caixa "
            "de senha;\n"
            "  - o programa so' funciona depois que alguem o abre.\n\n"
            "Ligar agora? (Pede Administrador e leva alguns segundos.)")).grid(
            row=0, column=0, columnspan=2, sticky="w")
        nunca = tk.BooleanVar(value=False)
        ttk.Checkbutton(corpo, text="Nao perguntar de novo", variable=nunca).grid(
            row=1, column=0, columnspan=2, sticky="w", pady=(10, 0))

        def ligar() -> None:
            d.destroy()
            self.var_windows.set(True)
            self._alternar_windows()

        def agora_nao() -> None:
            if nunca.get():
                self.cfg["nao_perguntar_inicio_automatico"] = True
                try:
                    conf.gravar_chave("nao_perguntar_inicio_automatico", True)
                except OSError:
                    pass
            d.destroy()

        botoes = ttk.Frame(corpo)
        botoes.grid(row=2, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(botoes, text="Agora nao", command=agora_nao).grid(row=0, column=0,
                                                                     padx=4)
        ttk.Button(botoes, text="Ligar agora", command=ligar).grid(row=0, column=1)
        d.protocol("WM_DELETE_WINDOW", agora_nao)
        return True

    # -- atualizacao do programa (atualizacao.py) --------------------------

    def _verificar_atualizacao(self) -> None:
        """Consulta o GitHub numa thread e, se houver versao nova, oferece instalar."""
        self.botao_versao.configure(state="disabled", text="Consultando o GitHub...")

        def trabalho() -> None:
            texto = self.motor.verificar_atualizacao()
            release = self.motor.atualizador.disponivel
            self._na_interface(lambda: self._mostrar_versao(texto, release))

        threading.Thread(target=trabalho, name="verificar-atualizacao",
                         daemon=True).start()

    def _mostrar_versao(self, texto: str, release) -> None:
        self.botao_versao.configure(state="normal",
                                    text=f"Verificar atualizacao (v{conf.VERSAO})")
        if release is None:
            self._avisar(texto)
            return
        import sys
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(conf.APP, f"{texto}\n\nRodando do codigo-fonte: use "
                                          f"git pull; so' o .exe se atualiza sozinho.")
            return
        if messagebox.askyesno(
                conf.APP, f"{texto}\n\nInstalar agora? O programa baixa, confere e "
                          f"reinicia (cerca de um minuto); se a versao nova nao "
                          f"subir, a anterior volta sozinha."):
            self._instalar_atualizacao()

    def _instalar_atualizacao(self) -> None:
        self.botao_versao.configure(state="disabled", text="Baixando a atualizacao...")
        # Ao terminar, o ajudante ja' foi disparado: esta janela se encerra.
        self.motor.pedir_saida = lambda: self._na_interface(self._fechar_para_atualizar)

        def trabalho() -> None:
            try:
                self.motor.atualizar_agora()
            except Exception as exc:
                self._na_interface(lambda: self._falha_da_atualizacao(str(exc)))

        threading.Thread(target=trabalho, name="instalar-atualizacao",
                         daemon=True).start()

    def _falha_da_atualizacao(self, texto: str) -> None:
        self.botao_versao.configure(state="normal",
                                    text=f"Verificar atualizacao (v{conf.VERSAO})")
        messagebox.showerror(conf.APP, f"Nao atualizei:\n\n{texto}\n\nO programa "
                                       f"continua na versao {conf.VERSAO}.")

    def _fechar_para_atualizar(self) -> None:
        if self._icone_bandeja is not None:
            self._icone_bandeja.stop()
        self.motor.parar()
        self.destroy()

    ACOES_DE_ENERGIA = (("desligar_todos", "Desligar todos..."),
                        ("hibernar_todos", "Hibernar todos..."),
                        ("acordar_todos", "Acordar todos"),
                        ("cancelar_desligamento", "Cancelar desligamento"))
    PERGUNTAS_DE_ENERGIA = {
        "desligar_todos": ("Desligar TODOS os PCs (este tambem)?\n\nO que estiver "
                           "aberto e nao salvo pode ser perdido. Ha' 20 s para "
                           "desistir (Cancelar desligamento)."),
        "hibernar_todos": ("Hibernar TODOS os PCs (este tambem)?\n\nOs programas "
                           "voltam como estavam. Exige a hibernacao ligada no "
                           "Windows (powercfg /hibernate on).")}

    def _energia(self, acao: str) -> None:
        """Desligar/hibernar/acordar/cancelar em todos os PCs. Com o inicio
        automatico, o motor e' do agente (outro processo): o pedido vai pelo
        config.json e ele o executa em ate' 2 s."""
        pergunta = self.PERGUNTAS_DE_ENERGIA.get(acao)
        if pergunta and not messagebox.askyesno(conf.APP, pergunta, icon="warning"):
            return
        if self.motor.executar_acao(acao):
            self._avisar("pedido enviado")
            return
        try:
            conf.pedir_acao(acao)
        except OSError as exc:
            messagebox.showerror(conf.APP, f"Nao consegui pedir ao programa: {exc}")
            return
        self._avisar("pedido enviado ao inicio automatico (leva ate' 2 s)")

    def _texto_dos_atalhos(self) -> str:
        """A linha de dica sob os botoes, com as letras de agora."""
        import politica as pol
        p = pol.Politica.de_dict(self.cfg.get("opcoes"))
        if not p.atalhos:
            return "Atalhos de acao desligados (Opcoes da troca de PC)"
        textos = (("alternar_troca", "liga/desliga a troca"),
                  ("varias_maquinas", "teclado em todos os PCs"),
                  ("bloquear_todos", "(2x) bloqueia todos"),
                  ("desligar_todos", "(2x) desliga todos"),
                  ("hibernar_todos", "(2x) hiberna todos"),
                  ("acordar_todos", "acorda os que estao fora"),
                  ("reconectar", "atualiza as conexoes"))
        partes = [f"Ctrl+Alt+{p.letra_de(a)} {t}" for a, t in textos if p.letra_de(a)]
        return "  |  ".join(partes) or "Nenhum atalho de acao definido"

    def _atualizar_conexoes(self) -> None:
        if not self.motor.ativo():
            self._avisar("o programa nao esta' no ar nesta janela; quem mantem a "
                         "conexao e' o inicio automatico (use Ctrl+Alt+R ou o "
                         "menu do icone da bandeja)")
            return
        self.motor.atualizar_conexoes()
        self._avisar("atualizando as conexoes")

    # -- opcoes da troca de PC (politica.py) ---------------------------------

    OPCOES_DE_MARCAR = (
        ("troca_ligada", "Troca pela borda ligada (Ctrl+Alt+M)", True),
        ("bloquear_cantos", "Bloquear os cantos da tela (nao troca de PC "
                            "encostando num canto)", True),
        ("dar_a_volta", "Dar a volta: a borda do ultimo PC leva ao primeiro", True),
        ("bloquear_protetor", "Bloquear o protetor de tela nos outros PCs", True),
        ("compartilhar_clipboard", "Compartilhar a area de transferencia "
                                   "(texto, imagem e arquivos)", True),
        ("atalhos", "Atalhos de acao Ctrl+Alt+letra (letras abaixo)", True),
        ("avisos_na_bandeja", "Avisos na bandeja (troca ligada/desligada, modo "
                              "varios PCs)", True),
        ("so_mesma_subrede", "So' aceitar PCs da mesma sub-rede (seguranca)", True),
        ("validar_dns_reverso", "Validar o IP pelo DNS reverso: recusa so' se o DNS "
                                "disser OUTRO nome (seguranca)", True),
        ("acordar_ao_mexer", "Acordar os outros PCs (Wake-on-LAN) ao ligar o "
                             "programa e ao voltar a mexer no mouse", True),
    )
    ROTULOS_DE_ATUALIZACAO = {
        "avisar": "so' avisar quando houver versao nova (padrao)",
        "automatica": "instalar sozinho (num momento calmo)",
        "desligada": "nao consultar o GitHub"}
    ROTULOS_DO_MODIFICADOR = {"nenhum": "nenhuma tecla (troca sempre)",
                              "shift": "Shift apertado", "ctrl": "Ctrl apertado"}

    def _abrir_opcoes(self) -> None:
        import politica as pol
        atual = getattr(self, "_dialogo_opcoes", None)
        if atual is not None and atual.winfo_exists():
            atual.lift()
            return
        eu = self._eu()
        sou_servidor = bool(eu and eu.get("servidor"))
        p = pol.Politica.de_dict(self.cfg.get("opcoes"))

        d = tk.Toplevel(self)
        self._dialogo_opcoes = d
        d.title("Opcoes da troca de PC")
        d.resizable(False, False)
        d.transient(self)
        corpo = ttk.Frame(d, padding=12)
        corpo.grid(row=0, column=0)
        linha = 0
        if not sou_servidor:
            nota = ttk.Label(corpo, justify="left", text=(
                "Este PC e' cliente: as opcoes abaixo vem do SERVIDOR e valem "
                "para todos.\nEdite-as la'. So' o cursor desenhado e' deste PC."))
            self._pintar(nota, foreground="nota")
            nota.grid(row=linha, column=0, columnspan=2, sticky="w", pady=(0, 8))
            linha += 1

        variaveis: dict[str, tk.Variable] = {}
        estado = "normal" if sou_servidor else "disabled"
        for chave, texto, _ in self.OPCOES_DE_MARCAR:
            variaveis[chave] = tk.BooleanVar(value=bool(getattr(p, chave)))
            ttk.Checkbutton(corpo, text=texto, variable=variaveis[chave],
                            state=estado).grid(row=linha, column=0, columnspan=2,
                                               sticky="w", pady=1)
            linha += 1

        ttk.Label(corpo, text="Trocar de PC so' com:").grid(
            row=linha, column=0, sticky="w", pady=(8, 0))
        var_mod = tk.StringVar(value=self.ROTULOS_DO_MODIFICADOR[p.modificador])
        ttk.Combobox(corpo, textvariable=var_mod, state="disabled" if not sou_servidor
                     else "readonly", width=30,
                     values=list(self.ROTULOS_DO_MODIFICADOR.values())).grid(
            row=linha, column=1, sticky="w", pady=(8, 0))
        linha += 1

        var_cheia = tk.BooleanVar(value=p.ignorar_tela_cheia)
        ttk.Checkbutton(corpo, text="Nao trocar enquanto um programa esta' em "
                                    "tela cheia", variable=var_cheia,
                        state=estado).grid(row=linha, column=0, columnspan=2,
                                           sticky="w", pady=(8, 1))
        linha += 1
        ttk.Label(corpo, text="Excecoes (.exe, separados por virgula):").grid(
            row=linha, column=0, sticky="w")
        var_lib = tk.StringVar(value=", ".join(p.liberados))
        ttk.Entry(corpo, textvariable=var_lib, width=34, state=estado).grid(
            row=linha, column=1, sticky="w")
        linha += 1

        ttk.Label(corpo, text="Atualizacoes do programa:").grid(
            row=linha, column=0, sticky="w", pady=(8, 0))
        var_atu = tk.StringVar(value=self.ROTULOS_DE_ATUALIZACAO[p.atualizacao])
        ttk.Combobox(corpo, textvariable=var_atu, width=40,
                     state="disabled" if not sou_servidor else "readonly",
                     values=list(self.ROTULOS_DE_ATUALIZACAO.values())).grid(
            row=linha, column=1, sticky="w", pady=(8, 0))
        linha += 1

        # Letra de cada atalho (Ctrl+Alt+letra); vazio = sem atalho.
        quadro_teclas = ttk.LabelFrame(corpo, text=" Letras dos atalhos (Ctrl+Alt+...) ")
        quadro_teclas.grid(row=linha, column=0, columnspan=2, sticky="ew", pady=(8, 0))
        var_teclas: dict[str, tk.StringVar] = {}
        nomes = (("alternar_troca", "liga/desliga a troca"),
                 ("varias_maquinas", "teclado em todos"),
                 ("bloquear_todos", "bloquear todos (2x)"),
                 ("desligar_todos", "desligar todos (2x)"),
                 ("hibernar_todos", "hibernar todos (2x)"),
                 ("acordar_todos", "acordar os fora"),
                 ("reconectar", "atualizar conexoes"))
        for i, (acao, texto) in enumerate(nomes):
            var_teclas[acao] = tk.StringVar(value=p.letra_de(acao))
            ttk.Label(quadro_teclas, text=texto).grid(row=i // 2, column=(i % 2) * 2,
                                                      sticky="w", padx=(8, 4), pady=2)
            ttk.Entry(quadro_teclas, textvariable=var_teclas[acao], width=3,
                      state=estado).grid(row=i // 2, column=(i % 2) * 2 + 1,
                                         padx=(0, 12))
        linha += 1

        var_cursor = tk.BooleanVar(value=p.desenhar_cursor)
        ttk.Checkbutton(corpo, text="Desenhar o cursor neste PC se ele nao tiver "
                                    "mouse", variable=var_cursor).grid(
            row=linha, column=0, columnspan=2, sticky="w", pady=(8, 1))
        linha += 1

        def salvar() -> None:
            novas = {chave: bool(v.get()) for chave, v in variaveis.items()}
            rotulo = var_mod.get()
            novas["modificador"] = next(
                (k for k, v in self.ROTULOS_DO_MODIFICADOR.items() if v == rotulo),
                "nenhum")
            letras = {a: v.get().strip().upper() for a, v in var_teclas.items()}
            ruins = [f"'{v}' ({a})" for a, v in letras.items()
                     if v and not ("A" <= v <= "Z" and len(v) == 1)]
            usadas = [v for v in letras.values() if v]
            if ruins or len(usadas) != len(set(usadas)):
                messagebox.showwarning(
                    conf.APP, "Cada atalho precisa de UMA letra de A a Z, e duas "
                              "acoes nao podem usar a mesma"
                              + (f"\n\nInvalidas: {', '.join(ruins)}" if ruins else ""))
                return
            novas["teclas"] = letras
            novas["atualizacao"] = next(
                (k for k, v in self.ROTULOS_DE_ATUALIZACAO.items()
                 if v == var_atu.get()), "avisar")
            novas["ignorar_tela_cheia"] = bool(var_cheia.get())
            novas["liberados"] = var_lib.get()
            novas["desenhar_cursor"] = bool(var_cursor.get())
            if not sou_servidor:
                # Cliente: so' o que e' dele. O resto vem do servidor.
                novas = {"desenhar_cursor": novas["desenhar_cursor"]}
            final = pol.Politica.de_dict({**(self.cfg.get("opcoes") or {}),
                                          **novas}).para_dict()
            self.cfg["opcoes"] = final
            conf.gravar_chave("opcoes", final)
            self.motor.opcoes(final)
            self.var_dica_atalhos.set(self._texto_dos_atalhos())
            self._avisar("opcoes da troca de PC salvas")
            d.destroy()

        botoes = ttk.Frame(corpo)
        botoes.grid(row=linha, column=0, columnspan=2, sticky="e", pady=(12, 0))
        ttk.Button(botoes, text="Cancelar", command=d.destroy).grid(row=0, column=0,
                                                                    padx=4)
        ttk.Button(botoes, text="Salvar", command=salvar).grid(row=0, column=1)
        try:
            d.grab_set()
        except tk.TclError:
            pass  # janela ainda nao visivel: o dialogo funciona sem o travamento

    def _ouvir_todos(self) -> None:
        for var in self.var_ouvir.values():
            var.set(self.var_ouvir_todos.get())
        self._mudou_ouvir()

    def _mudou_ouvir(self) -> None:
        escolhidos = [n for n, v in self.var_ouvir.items() if v.get()]
        self.cfg["ouvir"] = escolhidos
        if self.var_ouvir_todos.get() and len(escolhidos) != len(self.var_ouvir):
            self.var_ouvir_todos.set(False)
        # Grava SO' esta chave: o resto da tela pode estar pela metade, e o
        # agente do inicio automatico (outro processo) le' esta mesma chave do
        # arquivo para saber o que tocar.
        conf.gravar_chave("ouvir", escolhidos)
        self.motor.ouvir(escolhidos)

    def _mudou_volume(self) -> None:
        volume = int(self.var_volume.get())
        self.cfg["volume_audio"] = volume
        self.motor.volume(volume / 100)
        if self._salvar_volume_id is not None:
            self.after_cancel(self._salvar_volume_id)
        self._salvar_volume_id = self.after(
            600, lambda: conf.gravar_chave("volume_audio", volume))

    def _redesenhar(self) -> None:
        nomes = [p["nome"] for p in self._pcs()]
        self.combo_eu["values"] = nomes
        if self.cfg.get("este_pc") not in nomes and nomes:
            self.cfg["este_pc"] = nomes[0]
        self.var_eu.set(self.cfg.get("este_pc", ""))
        self._desenhar_ouvir()
        eu = self._eu()
        self.var_papel.set("servidor" if (eu and eu.get("servidor")) else "cliente")

        self.arvore.delete(*self.arvore.get_children())
        for pc in self._pcs():
            papel = "servidor" if pc.get("servidor") else "cliente"
            self.arvore.insert("", "end", iid=pc["nome"], text=pc["nome"],
                               values=(pc.get("ip", ""), papel))
        if self.selecionado and self._pc(self.selecionado):
            self.arvore.selection_set(self.selecionado)
        self._atualizar_botao_servidor()
        self._desenhar_mapa()

    def _desenhar_mapa(self) -> None:
        self.mapa.delete("all")
        for coluna in range(COLUNAS):
            for linha in range(LINHAS):
                x = MARGEM_MAPA + coluna * CELULA_L
                y = MARGEM_MAPA + linha * CELULA_A
                self.mapa.create_rectangle(x + 3, y + 3, x + CELULA_L - 3,
                                           y + CELULA_A - 3,
                                           fill=self._cor("celula"),
                                           outline=self._cor("celula_borda"),
                                           dash=(2, 3))
        for pc in self._pcs():
            self._desenhar_pc(pc)

    def _desenhar_pc(self, pc: dict) -> None:
        x = MARGEM_MAPA + pc["coluna"] * CELULA_L
        y = MARGEM_MAPA + pc["linha"] * CELULA_A
        if pc.get("servidor"):
            cor = self._cor("pc_servidor")
        elif pc["nome"] == self.cfg.get("este_pc"):
            cor = self._cor("pc_eu")
        else:
            cor = self._cor("pc")
        largura = 3 if pc["nome"] == self.selecionado else 1
        etiqueta = f"pc:{pc['nome']}"
        self.mapa.create_rectangle(x + 6, y + 6, x + CELULA_L - 6, y + CELULA_A - 6,
                                   fill=cor, outline=self._cor("pc_borda"),
                                   width=largura, tags=etiqueta)
        legenda = pc["nome"]
        if pc.get("servidor"):
            legenda += "\n(teclado)"
        if pc["nome"] == self.cfg.get("este_pc"):
            legenda += "\n(este PC)"
        self.mapa.create_text(x + CELULA_L / 2, y + CELULA_A / 2, text=legenda,
                              fill=self._cor("texto_no_pc"),
                              font=("Segoe UI", 8, "bold"),
                              justify="center", tags=etiqueta)

    # -- papel desta maquina -----------------------------------------------

    def _ao_trocar_eu(self, _evento=None) -> None:
        self.cfg["este_pc"] = self.var_eu.get().strip()
        self._redesenhar()

    def _definir_papel(self) -> None:
        eu = self._eu()
        if eu is None:
            return
        if self.var_papel.get() == "servidor":
            for pc in self._pcs():  # so' pode haver um servidor
                pc["servidor"] = pc["nome"] == eu["nome"]
        else:
            eu["servidor"] = False
            if not any(p.get("servidor") for p in self._pcs()):
                self._avisar("agora nenhum PC e' o servidor: selecione na lista "
                             "qual e' e clique em 'Este e' o servidor'", 10)
        self._redesenhar()

    def _marcar_servidor(self) -> None:
        """Marca o PC selecionado na lista -- inclusive um que nao seja este."""
        alvo = self._pc(self.selecionado) if self.selecionado else None
        if alvo is None:
            return
        for pc in self._pcs():
            pc["servidor"] = pc["nome"] == alvo["nome"]
        self._redesenhar()

    # -- edicao da lista ----------------------------------------------------

    def _ao_selecionar(self, _evento=None) -> None:
        # Nao chamar _redesenhar aqui: ele repovoa a arvore e reemite
        # <<TreeviewSelect>>, o que voltaria para ca' em laco infinito.
        selecao = self.arvore.selection()
        self.selecionado = selecao[0] if selecao else None
        pc = self._pc(self.selecionado) if self.selecionado else None
        self.var_nome.set(pc["nome"] if pc else "")
        self.var_ip.set(pc.get("ip", "") if pc else "")
        self.combo_ip["values"] = self._ips_possiveis(pc)
        self._atualizar_botao_servidor()
        self._desenhar_mapa()

    def _atualizar_botao_servidor(self) -> None:
        pc = self._pc(self.selecionado) if self.selecionado else None
        self.botao_servidor.configure(
            state="disabled" if (pc is None or pc.get("servidor")) else "normal")

    def _celula_livre(self, perto_de: dict | None = None) -> tuple[int, int]:
        """De preferencia ao lado de `perto_de`, para ja' nascer fazendo fronteira."""
        ocupadas = {(p["coluna"], p["linha"]) for p in self._pcs()}
        if perto_de is not None:
            linha = perto_de["linha"]
            for coluna in (perto_de["coluna"] + 1, perto_de["coluna"] - 1):
                if 0 <= coluna < COLUNAS and (coluna, linha) not in ocupadas:
                    return coluna, linha
        for linha in range(LINHAS):
            for coluna in range(COLUNAS):
                if (coluna, linha) not in ocupadas:
                    return coluna, linha
        return 0, 0

    def _novo_pc(self, nome: str, ip: str) -> None:
        coluna, linha = self._celula_livre(self._eu())
        self._pcs().append({"nome": nome, "ip": ip, "coluna": coluna,
                            "linha": linha, "servidor": False})
        self.selecionado = nome
        self._redesenhar()
        self._ao_selecionar()

    def _adicionar(self) -> None:
        n = 2
        while any(p["nome"] == f"PC-{n}" for p in self._pcs()):
            n += 1
        self._novo_pc(f"PC-{n}", "")

    def _remover(self) -> None:
        if not self.selecionado:
            return
        if len(self._pcs()) <= 1:
            messagebox.showinfo(conf.APP, "Tem de sobrar pelo menos um PC.")
            return
        self.cfg["pcs"] = [p for p in self._pcs() if p["nome"] != self.selecionado]
        self.selecionado = None
        self._redesenhar()
        self._ao_selecionar()

    def _aplicar_edicao(self) -> None:
        pc = self._pc(self.selecionado) if self.selecionado else None
        if pc is None:
            return
        novo = self.var_nome.get().strip()
        if novo and novo != pc["nome"]:
            if any(p["nome"] == novo for p in self._pcs()):
                messagebox.showwarning(conf.APP, f"Ja' existe um PC '{novo}'.")
                self.var_nome.set(pc["nome"])
            else:
                if self.cfg.get("este_pc") == pc["nome"]:
                    self.cfg["este_pc"] = novo
                pc["nome"] = novo
                self.selecionado = novo
        # O combo mostra "192.168.1.10 (Wi-Fi)"; guardamos so' o IP.
        pc["ip"] = self.var_ip.get().split(" (")[0].strip()
        self._redesenhar()

    # -- rede: IPs desta maquina, teste e Firewall --------------------------

    def _ips_possiveis(self, pc: dict | None) -> list[str]:
        """Sugestoes para o campo IP do PC selecionado."""
        if pc is None:
            return []
        if pc["nome"] == self.cfg.get("este_pc"):
            return [p.rotulo() for p in redes.listar()]  # os IPs desta maquina
        achado = self._achados.get(pc["nome"])
        if achado:
            # o IP de onde o anuncio chegou vem primeiro: e' o que alcanca
            outros = [i for i in achado.get("ips", []) if i != achado["ip"]]
            return [achado["ip"]] + outros
        return []

    def _verificar_rede(self) -> None:
        """Avisa sobre rede Publica, que e' o que costuma barrar tudo.

        A consulta chama o PowerShell e leva ~1s, entao roda fora da thread da
        interface para nao congelar a janela.
        """
        def consultar() -> None:
            try:
                publicas = diagnostico.redes_publicas()
            except Exception:
                return
            self._na_interface(lambda: self._mostrar_aviso(publicas))

        threading.Thread(target=consultar, name="perfil-rede", daemon=True).start()

    def _na_interface(self, acao) -> None:
        """Executa `acao` na thread do tkinter, sem estourar se a janela ja' fechou."""
        try:
            self.after(0, acao)
        except (RuntimeError, tk.TclError):
            pass  # janela fechada enquanto a consulta corria

    def _mostrar_aviso(self, publicas: list[str]) -> None:
        if publicas:
            nomes = ", ".join(sorted(set(publicas)))
            self.var_aviso.set(
                f"A rede '{nomes}' esta' marcada como Publica. Nesse modo o "
                f"Windows bloqueia a busca na rede e as conexoes de entrada, "
                f"mesmo com regra de Firewall.\n"
                f"Abra Configuracoes > Rede e Internet, clique na rede e mude "
                f"para 'Rede particular' -- nos dois PCs.")
            self.rotulo_aviso.grid(row=4, column=0, columnspan=2, sticky="ew",
                                   padx=10, pady=(6, 0))
        else:
            self.rotulo_aviso.grid_remove()

    def _testar_conexao(self) -> None:
        pc = self._pc(self.selecionado) if self.selecionado else None
        if pc is None:
            self._avisar("selecione na lista o PC que quer testar")
            return
        if pc["nome"] == self.cfg.get("este_pc"):
            self._avisar("este e' o proprio PC -- selecione o outro para testar")
            return
        try:
            porta = int(self.var_porta.get())
        except ValueError:
            self._avisar("porta invalida")
            return
        ip, nome = pc.get("ip", ""), pc["nome"]
        self._avisar(f"testando {ip}:{porta}...", 30)

        def testar() -> None:  # fora da thread da interface: leva ate' 3s
            ok, mensagem = diagnostico.testar(ip, porta)
            registro = logging.getLogger("diagnostico")
            (registro.info if ok else registro.warning)(
                "teste com '%s': %s", nome, mensagem)
            self._na_interface(
                lambda: self._avisar(("OK -- " if ok else "FALHOU -- ")
                                     + mensagem, 20))

        threading.Thread(target=testar, name="teste-conexao", daemon=True).start()

    def _liberar_firewall(self) -> None:
        try:
            porta = int(self.var_porta.get())
        except ValueError:
            self._avisar("porta invalida")
            return
        if not messagebox.askyesno(
                conf.APP,
                f"Criar regras no Firewall do Windows liberando a entrada em\n"
                f"TCP {porta} e UDP {descoberta.PORTA}, para as redes particular "
                f"e de dominio?\n\nIsso altera a configuracao do Windows."):
            return
        ok, mensagem = diagnostico.liberar(porta, descoberta.PORTA)
        logging.getLogger("diagnostico").info("firewall: %s", mensagem)
        if ok:
            messagebox.showinfo(conf.APP, mensagem)
        else:
            messagebox.showerror(conf.APP, mensagem)
        self._verificar_rede()

    # -- arrastar no mapa ---------------------------------------------------

    def _pc_em(self, x: int, y: int) -> str | None:
        for item in reversed(self.mapa.find_overlapping(x, y, x, y)):
            for etiqueta in self.mapa.gettags(item):
                if etiqueta.startswith("pc:"):
                    return etiqueta[3:]
        return None

    def _celula_em(self, x: int, y: int) -> tuple[int, int]:
        coluna = int((x - MARGEM_MAPA) // CELULA_L)
        linha = int((y - MARGEM_MAPA) // CELULA_A)
        return (min(COLUNAS - 1, max(0, coluna)), min(LINHAS - 1, max(0, linha)))

    def _mapa_clique(self, evento) -> None:
        nome = self._pc_em(evento.x, evento.y)
        if nome is None:
            return
        self._arrastando = nome
        self.selecionado = nome
        self.arvore.selection_set(nome)
        self._ao_selecionar()

    def _mapa_arrasto(self, evento) -> None:
        if self._arrastando is None:
            return
        self.mapa.delete("fantasma")
        coluna, linha = self._celula_em(evento.x, evento.y)
        x = MARGEM_MAPA + coluna * CELULA_L
        y = MARGEM_MAPA + linha * CELULA_A
        self.mapa.create_rectangle(x + 6, y + 6, x + CELULA_L - 6, y + CELULA_A - 6,
                                   outline=self._cor("pc_borda"), width=2,
                                   dash=(4, 3), tags="fantasma")

    def _mapa_solta(self, evento) -> None:
        if self._arrastando is None:
            return
        nome, self._arrastando = self._arrastando, None
        self.mapa.delete("fantasma")
        coluna, linha = self._celula_em(evento.x, evento.y)
        movido = self._pc(nome)
        if movido is None:
            return
        ocupante = next((p for p in self._pcs()
                         if (p["coluna"], p["linha"]) == (coluna, linha)), None)
        if ocupante is not None and ocupante["nome"] != nome:
            # troca de lugar com quem ja' estava na celula
            ocupante["coluna"], ocupante["linha"] = movido["coluna"], movido["linha"]
        movido["coluna"], movido["linha"] = coluna, linha
        self._redesenhar()

    # -- descoberta na rede -------------------------------------------------

    def _laco_rede(self) -> None:
        self._atualizar_rede()
        self.after(2000, self._laco_rede)

    def _atualizar_rede(self) -> None:
        if self.farol is None:
            self.var_rede.set("busca na rede desligada")
            return
        # O farol separa por instancia (id), nao por nome: a janela e o agente do
        # MESMO PC se anunciam com o mesmo nome. A arvore usa o nome como iid e
        # um repetido derruba a janela ("Item ... already exists"). Fica o mais
        # recente de cada nome.
        por_nome = {}
        for d in sorted(self.farol.lista(), key=lambda d: d.get("visto_em", 0.0)):
            por_nome[d["nome"]] = d
        achados = sorted(por_nome.values(), key=lambda d: d["nome"].lower())
        self._achados = por_nome
        selecao = self.arvore_rede.selection()
        anterior = selecao[0] if selecao else None
        self.arvore_rede.delete(*self.arvore_rede.get_children())
        minha_chave = descoberta.impressao_da_chave(self.var_chave.get().strip())
        minha_porta = self._porta_da_tela()
        novos = 0
        divergentes = []
        for d in achados:
            if d["chave"] and minha_chave and d["chave"] != minha_chave:
                situacao = "outra"
            elif d["chave"] and d["chave"] == minha_chave:
                situacao = "confere"
            else:
                situacao = "?"
            porta = d.get("porta") or 0
            # A porta e' um so' numero para toda a rodada: se este PC procura
            # numa porta e o outro escuta em outra, nada conecta -- e o sintoma
            # (tempo esgotado) e' identico ao de Firewall barrando.
            if porta and minha_porta and porta != minha_porta:
                divergentes.append(d["nome"])
                texto_porta = f"{porta}  != daqui"
            else:
                texto_porta = str(porta or "?")
            ja_esta = self._pc(d["nome"]) is not None
            novos += 0 if ja_esta else 1
            self.arvore_rede.insert("", "end", iid=d["nome"],
                                    text=d["nome"] + ("  (ja' no layout)"
                                                      if ja_esta else ""),
                                    values=(d["ip"], d["papel"], texto_porta,
                                            situacao))
        if anterior and self.arvore_rede.exists(anterior):
            self.arvore_rede.selection_set(anterior)
        if not achados:
            self.var_rede.set("procurando... (abra o programa nos outros PCs)")
        elif divergentes:
            self.var_rede.set(f"{', '.join(divergentes)} esta' em outra PORTA -- "
                              f"use a mesma nos dois (aqui: {minha_porta})")
        else:
            self.var_rede.set(f"{len(achados)} encontrado(s), {novos} fora do layout")

    def _porta_da_tela(self) -> int:
        """A porta escrita no campo, ou 0 se ainda nao for um numero."""
        try:
            return int(self.var_porta.get().strip())
        except ValueError:
            return 0

    def _adicionar_encontrado(self) -> None:
        selecao = self.arvore_rede.selection()
        if not selecao:
            return
        achado = getattr(self, "_achados", {}).get(selecao[0])
        if achado is None:
            return
        existente = self._pc(achado["nome"])
        if existente is not None:
            existente["ip"] = achado["ip"]  # atualiza o IP, que pode ter mudado
            self.selecionado = existente["nome"]
            self._redesenhar()
            extra = self._adotar_porta(achado)
            self._avisar(f"IP de '{achado['nome']}' atualizado para "
                         f"{achado['ip']}{extra}")
            return
        self._novo_pc(achado["nome"], achado["ip"])
        # Se ele se anuncia como servidor e aqui ninguem e', aceita a indicacao.
        if achado["papel"] == "servidor" and not any(p.get("servidor")
                                                     for p in self._pcs()):
            self._marcar_servidor()
        extra = self._adotar_porta(achado)
        self._avisar(f"'{achado['nome']}' adicionado{extra} -- arraste-o no mapa "
                     "para a posicao do monitor dele")

    def _adotar_porta(self, achado: dict) -> str:
        """Copia a porta de um servidor encontrado. Devolve o aviso a acrescentar.

        Quem manda na porta e' o servidor: e' ele que fica escutando. Adotar a
        dele aqui evita o caso em que os dois se veem na busca mas nenhum
        conecta, com a mensagem de sempre culpando o Firewall.
        """
        porta = achado.get("porta") or 0
        if achado.get("papel") != "servidor" or not porta:
            return ""
        if porta == self._porta_da_tela():
            return ""
        self.var_porta.set(str(porta))
        return f" (porta ajustada para {porta}, a mesma do servidor)"

    # -- chave, opcoes, gravacao -------------------------------------------

    def _avaliar_chave(self) -> None:
        """Mostra (ou esconde) o aviso de chave facil de adivinhar."""
        if conf.chave_fraca(self.var_chave.get()):
            self.rotulo_chave_fraca.grid()
        else:
            self.rotulo_chave_fraca.grid_remove()

    def _gerar_chave(self) -> None:
        import secrets
        self.var_chave.set(secrets.token_urlsafe(32))
        self.cfg["chave"] = self.var_chave.get()

    def _copiar_chave(self) -> None:
        self.clipboard_clear()
        self.clipboard_append(self.var_chave.get())
        self._avisar("chave copiada -- cole a mesma chave nos outros PCs")

    def _alternar_windows(self) -> None:
        """Liga/desliga a tarefa de boot -- nao mais a entrada do registro.

        Pelo registro nao funcionava: este executavel pede elevacao, e o
        Windows descarta em silencio entrada de Run que pede UAC. E, mesmo que
        subisse, so' subiria depois do login e nunca alcancaria a tela de
        bloqueio. A tarefa sobe no boot, como SYSTEM (ver servico.py).
        """
        try:
            if not self.var_windows.get():
                servico.remover()
                conf.definir_inicio_automatico(False)
                self._avisar("inicio automatico desligado")
                return
            problemas = self._recolher()
            if problemas:
                messagebox.showwarning(
                    conf.APP, "Corrija antes de ligar o inicio automatico:"
                                "\n\n- " + "\n- ".join(problemas))
                self.var_windows.set(False)
                return
            conf.salvar(self.cfg)
            # Roda como SYSTEM: o %APPDATA% dele nao e' o do usuario,
            # e de la' o motor subiria sem layout e sem chave.
            caminho = conf.gravar_ao_lado_do_executavel(self.cfg)
            # A janela cede o lugar ANTES de ligar a tarefa. Sem isto ficam
            # dois motores nesta maquina -- e foi o que aconteceu: a janela
            # auto-inicia pelo 'Conectar ao abrir', a tarefa sobe o segundo
            # servidor por cima, os dois jogos de hooks se estorvam e o teclado
            # trava, enquanto o outro PC entra e sai numa reconexao sem fim.
            if self.motor.ativo():
                self.motor.parar()
                self._avisar("parei o motor desta janela: quem manda agora e' "
                             "o inicio automatico")
            servico.instalar()
            # A entrada velha do registro so' faria dois motores brigarem pelos
            # mesmos hooks depois do login.
            conf.definir_inicio_automatico(False)
            self._avisar(f"inicio automatico ligado; config em {caminho}")
        except Exception as exc:
            messagebox.showerror(
                conf.APP, f"Nao consegui alterar o inicio automatico:\n{exc}"
                            "\n\nLigar ou desligar o inicio automatico exige "
                            "Administrador.")
            self.var_windows.set(servico.instalado())

    def _recolher(self) -> list[str]:
        """Passa a tela para o cfg. Devolve os problemas encontrados."""
        self._aplicar_edicao()
        self.cfg["este_pc"] = self.var_eu.get().strip()
        self.cfg["chave"] = self.var_chave.get().strip()
        self.cfg["iniciar_ao_abrir"] = self.var_auto.get()
        self.cfg["usar_bandeja"] = self.var_bandeja.get()
        self.cfg["avisar_troca"] = self.var_avisar.get()
        try:
            self.cfg["porta"] = int(self.var_porta.get())
        except ValueError:
            return ["porta invalida"]

        problemas = lay.Layout.de_config(self.cfg).validar()
        if not self.cfg["chave"]:
            problemas.append("defina uma chave (a mesma em todos os PCs)")
        if self._pc(self.cfg["este_pc"]) is None:
            problemas.append("escolha em 'Este PC e'' qual da lista e' esta maquina")
        return problemas

    def _salvar_silencioso(self) -> None:
        self._recolher()
        conf.salvar(self.cfg)

    def _salvar(self) -> None:
        problemas = self._recolher()
        conf.salvar(self.cfg)
        self._redesenhar()
        if problemas:
            messagebox.showwarning(
                conf.APP, "Gravado, mas ainda falta:\n\n- "
                            + "\n- ".join(problemas))
        elif conf.chave_fraca(self.cfg["chave"]):
            messagebox.showwarning(
                conf.APP, "Gravado, mas a CHAVE e' fraca.\n\nQuem estiver na mesma "
                            "rede pode adivinha-la, controlar o teclado e o mouse "
                            "destes PCs e ler o que voce digita.\n\nClique em Gerar "
                            "e use a chave nova em todos os PCs.")
        else:
            self._avisar(f"gravado em {conf.caminho_config()}")

    # -- motor --------------------------------------------------------------

    def _iniciar(self, automatico: bool = False) -> None:
        if servico.rodando():
            # Dois motores na mesma maquina disputam a porta e os hooks, e
            # nenhum dos dois funciona direito.
            if automatico:
                # Abrir a janela para conferir o layout nao pode derrubar o
                # inicio automatico, nem perguntar nada: quem abriu talvez nem
                # queira iniciar aqui.
                self._avisar("o inicio automatico ja' esta' rodando o programa "
                             "nesta maquina; esta janela e' so' para configurar")
                return
            if not messagebox.askyesno(
                    conf.APP, "O inicio automatico ja' esta' "
                                "rodando o programa nesta maquina.\n\nIniciar "
                                "aqui tambem faria os dois brigarem pela porta "
                                "e pelos hooks. Desligar o inicio automatico e "
                                "iniciar por "
                                "esta janela?"):
                return
            try:
                servico.remover()
                self.var_windows.set(False)
            except Exception as exc:
                messagebox.showerror(conf.APP,
                                     f"Nao consegui desligar o inicio "
                                     f"automatico:\n{exc}")
                return
        problemas = self._recolher()
        if problemas:
            messagebox.showwarning(conf.APP,
                                   "Corrija antes de iniciar:\n\n- "
                                   + "\n- ".join(problemas))
            return
        conf.salvar(self.cfg)
        try:
            self.motor.iniciar(self.cfg)
        except motor.JaRodando as exc:
            # Nao e' falha: e' a trava de instancia unica fazendo o trabalho
            # dela. Mostrar caixa VERMELHA de erro para isso assusta a` toa e
            # sugere que algo quebrou, quando o programa esta' funcionando --
            # noutro processo.
            messagebox.showinfo(
                conf.APP, f"{exc}.\n\nEsta janela e' so' para configurar; "
                            f"quem esta' compartilhando teclado e mouse e' o "
                            f"inicio automatico.")
        except Exception as exc:
            messagebox.showerror(conf.APP, f"Nao consegui iniciar:\n{exc}")
            return
        self._atualizar_estado()

    def _parar(self) -> None:
        self.motor.parar()
        self._atualizar_estado()

    def _agendar_estado(self) -> None:
        self._na_interface(self._atualizar_estado)

    def _agendar_troca(self, de: str, para: str) -> None:
        """Chamado de dentro do callback do hook: so' agenda, nao desenha."""
        self._na_interface(lambda: self._mostrar_troca(de, para))

    def _mostrar_troca(self, de: str, para: str) -> None:
        if not self.var_avisar.get():
            return
        eu = self.cfg.get("este_pc", "")
        voltou = para == eu
        texto = "teclado e mouse aqui" if voltou else f"teclado e mouse -> {para}"
        self.tarja.mostrar(texto, voltou)
        threading.Thread(target=aviso.bipar, args=(not voltou,),
                         name="bip", daemon=True).start()

    def _avisar(self, texto: str, segundos: float = 6.0) -> None:
        """Mensagem transitoria que o laco de estado nao pode apagar na hora."""
        self._aviso_ate = time.monotonic() + segundos
        self.var_estado.set(texto)

    def _atualizar_estado(self) -> None:
        ativo = self.motor.ativo()
        self.botao_iniciar.configure(state="disabled" if ativo else "normal")
        self.botao_parar.configure(state="normal" if ativo else "disabled")
        if time.monotonic() >= self._aviso_ate:
            self.var_estado.set(self.motor.resumo())

    def _laco_estado(self) -> None:
        """Um unico temporizador; chamar _atualizar_estado nao cria outro."""
        self._atualizar_estado()
        # O servidor pode ter mandado o layout: redesenha a lista e o mapa.
        papel = self.motor.papel
        if papel is not None and getattr(papel, "config_mudou", False):
            papel.config_mudou = False
            self._carregar_na_tela()
            self._avisar("layout recebido do servidor", 10)
        self.after(1500, self._laco_estado)

    # -- log ----------------------------------------------------------------

    def _ligar_log(self) -> None:
        manipulador = ManipuladorDeLog(self.fila_log)
        manipulador.setFormatter(logging.Formatter(
            "%(asctime)s %(name)-10s %(message)s", datefmt="%H:%M:%S"))
        logging.getLogger().addHandler(manipulador)

    def _consumir_log(self) -> None:
        linhas = []
        while True:
            try:
                linhas.append(self.fila_log.get_nowait())
            except queue.Empty:
                break
        if linhas:
            self.texto_log.configure(state="normal")
            self.texto_log.insert("end", "\n".join(linhas) + "\n")
            if int(self.texto_log.index("end-1c").split(".")[0]) > 500:
                self.texto_log.delete("1.0", "200.0")
            self.texto_log.see("end")
            self.texto_log.configure(state="disabled")
        self.after(200, self._consumir_log)

    # -- copiar e compartilhar o registro -----------------------------------

    def _copiar_selecao(self, _evento=None) -> str:
        try:
            trecho = self.texto_log.get("sel.first", "sel.last")
        except tk.TclError:
            return "break"  # nada selecionado
        self.clipboard_clear()
        self.clipboard_append(trecho)
        self._avisar(f"{len(trecho.splitlines())} linha(s) copiada(s)")
        return "break"

    def _selecionar_tudo(self, _evento=None) -> str:
        self.texto_log.tag_add("sel", "1.0", "end-1c")
        return "break"

    def _copiar_registro(self) -> None:
        trecho = self.texto_log.get("1.0", "end-1c")
        if not trecho.strip():
            self._avisar("o registro esta' vazio")
            return
        self.clipboard_clear()
        self.clipboard_append(trecho)
        self._avisar(f"registro copiado ({len(trecho.splitlines())} linhas) -- "
                     "cole onde quiser")

    def _limpar_registro(self) -> None:
        self.texto_log.configure(state="normal")
        self.texto_log.delete("1.0", "end")
        self.texto_log.configure(state="disabled")

    def _abrir_pasta(self) -> None:
        import os
        try:
            os.startfile(conf.pasta_de_saida())
        except OSError as exc:
            self._avisar(f"nao consegui abrir a pasta: {exc}")

    def _gerar_relatorio(self) -> None:
        self._recolher()
        self._avisar("gerando relatorio (testando as conexoes)...", 60)

        def trabalhar() -> None:
            try:
                caminho = relatorio.gerar(self.cfg, self.farol)
            except Exception as exc:
                logging.getLogger("relatorio").error("falhou", exc_info=True)
                self._na_interface(lambda: self._avisar(f"nao consegui gerar o "
                                                        f"relatorio: {exc}", 20))
                return
            self._na_interface(lambda: self._relatorio_pronto(caminho))

        threading.Thread(target=trabalhar, name="relatorio", daemon=True).start()

    def _relatorio_pronto(self, caminho) -> None:
        self.clipboard_clear()
        self.clipboard_append(str(caminho))
        self._avisar(f"relatorio em {caminho} (caminho copiado)", 30)
        if messagebox.askyesno(
                conf.APP,
                f"Relatorio gerado:\n\n{caminho}\n\n"
                f"O caminho ja' foi copiado. O arquivo nao contem a chave "
                f"compartilhada.\n\nAbrir a pasta agora?"):
            self._abrir_pasta()

    # -- bandeja e fechamento ----------------------------------------------

    def _ao_fechar(self) -> None:
        # Com o inicio automatico no ar, quem fica na bandeja e' o icone DELE
        # (verde, com "Abrir configuracao"). Recolher esta janela criava um
        # SEGUNDO icone, cinza -- o motor daqui fica parado, porque quem roda e'
        # o agente --, e o usuario via dois programas abertos. Fechou o cinza,
        # o proximo "Abrir configuracao" trazia outro (06/11/2026). Aqui o X
        # fecha de verdade: o compartilhamento segue no agente.
        if not self.motor.ativo() and (motor.outro_motor_no_ar()
                                       or servico.rodando()):
            self.motor.parar()
            self.destroy()
            return
        if self.var_bandeja.get() and self._recolher_para_bandeja():
            return
        self.motor.parar()
        self.destroy()

    def _recolher_para_bandeja(self) -> bool:
        try:
            import bandeja
        except ImportError:
            return False
        if self._icone_bandeja is None:
            self._icone_bandeja = bandeja.criar(
                self._restaurar, self._sair_de_vez, self.motor,
                titulo="janela")
            if self._icone_bandeja is None:
                return False
        self.withdraw()
        return True

    def _restaurar(self) -> None:
        self.after(0, self.deiconify)

    def _sair_de_vez(self) -> None:
        self.after(0, self._encerrar)

    def _encerrar(self) -> None:
        # Fechar a JANELA nao para o inicio automatico: quem roda o KVM ali e'
        # o agente, noutro processo. Sem este aviso a janela some, o
        # compartilhamento continua, e a conclusao obvia e' "nao fecha".
        # Mas so' quando o agente NAO tem icone proprio a vista: com o motor
        # dele no ar, o icone verde dele continua na bandeja, e perguntar a
        # cada "Sair" deste icone era so' atrapalhar (16/11/2026).
        if servico.rodando() and not motor.outro_motor_no_ar():
            if not messagebox.askokcancel(
                    conf.APP, "Fechar esta janela NAO para o compartilhamento: "
                                "quem o mantem no ar e' o inicio automatico, "
                                "noutro processo.\n\nPara parar tudo, use o "
                                "'Sair' do icone 'inicio automatico' na "
                                "bandeja, ou desmarque 'Iniciar com o "
                                "Windows'.\n\nFechar a janela mesmo assim?"):
                return
        if self._icone_bandeja is not None:
            self._icone_bandeja.stop()
        self.motor.parar()
        self.destroy()


def abrir(cfg: dict, farol: descoberta.Farol | None = None) -> None:
    janela = Janela(cfg, farol)
    # Depois de a janela aparecer: a pergunta e' sobre o uso normal, nao sobre a
    # montagem da tela (e os testes que montam a Janela nao a recebem).
    janela.after(1500, janela._oferecer_inicio_automatico)
    janela.mainloop()
