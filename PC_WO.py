import os
import shutil
import subprocess
import platform
import threading
from datetime import datetime
import tkinter as tk
from tkinter import ttk, simpledialog, messagebox, filedialog
import psutil

# Estado global / sincronização

CACHE = {}                         # path -> (size_bytes, mtime)
CACHE_LOCK = threading.Lock()

SCAN_SEQ = 0                       # invalida scans antigos
SEARCH_SEQ = 0                     # invalida buscas antigas

SCAN_CANCEL = threading.Event()    # sinaliza cancelamento do scan atual
SEARCH_CANCEL = threading.Event()  # sinaliza cancelamento da busca atual

CURRENT_SCAN_THREAD = None
CURRENT_SEARCH_THREAD = None

# Estado de UI
DISCO_SELECIONADO = ""
CAMINHO_ATUAL = ""
BUSCA_ATIVA = False

# Busca ao digitar (debounce)
SEARCH_AFTER_ID = None
SEARCH_DEBOUNCE_MS = 400

# Ordenação
CURRENT_SORT_COL = ""
CURRENT_SORT_REVERSE = False

# Utilitários

def format_size(n: float | int) -> str:
    """Converte bytes para string legível."""
    try:
        n = float(n)
    except Exception:
        return "0 B"
    if n >= 1024 ** 3:
        return f"{n / 1024 ** 3:.2f} GB"
    if n >= 1024 ** 2:
        return f"{n / 1024 ** 2:.2f} MB"
    if n >= 1024:
        return f"{n / 1024:.2f} KB"
    return f"{int(n)} B"


def parse_size(s: str) -> float:
    """Converte string de tamanho ("1.2 GB", "Calculando...") para bytes.
    Retorna -1 para valores não calculados (p.ex. pastas em cálculo)."""
    try:
        if not isinstance(s, str):
            return 0.0
        if "Calculando" in s:
            return -1.0
        if " " in s:
            num, unit = s.split()
        else:
            num, unit = s, "B"
        num_f = float(num)
        mult = {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}.get(unit.upper(), 1)
        return num_f * mult
    except Exception:
        return 0.0


def format_mtime(path: str) -> str:
    try:
        t = os.path.getmtime(path)
        return datetime.fromtimestamp(t).strftime("%Y-%m-%d %H:%M")
    except Exception:
        return ""


def list_disks() -> list[str]:
    """Lista dispositivos únicos (Windows/Linux/macOS)."""
    try:
        parts = psutil.disk_partitions(all=False)
    except Exception:
        parts = []
    devs: list[str] = []
    for p in parts:
        d = p.device or p.mountpoint
        if d and d not in devs:
            devs.append(d)
    return devs


def calcular_tamanho_pasta(caminho: str, cancel_event: threading.Event | None = None) -> int:
    """Soma recursiva do tamanho da pasta. Checa cancelamento periodicamente."""
    total = 0
    try:
        for raiz, _dirs, arquivos in os.walk(caminho, topdown=True):
            if cancel_event is not None and cancel_event.is_set():
                return total
            for a in arquivos:
                if cancel_event is not None and cancel_event.is_set():
                    return total
                ap = os.path.join(raiz, a)
                try:
                    total += os.path.getsize(ap)
                except Exception:
                    pass
    except Exception:
        pass
    return total


def get_cached_size(path: str, is_dir: bool, cancel_event: threading.Event | None = None) -> int:
    """Consulta cache por (size, mtime); se faltante ou desatualizado, recalc."""
    try:
        mtime = os.path.getmtime(path)
    except Exception:
        mtime = 0.0

    with CACHE_LOCK:
        cached = CACHE.get(path)
        if cached and cached[1] == mtime:
            return cached[0]

    if is_dir:
        size = calcular_tamanho_pasta(path, cancel_event)
    else:
        try:
            size = os.path.getsize(path)
        except Exception:
            size = 0

    with CACHE_LOCK:
        CACHE[path] = (size, mtime)
    return size

# UI helpers (progresso / status / árvore)

def show_progress_bar():
    progresso_frame.pack(fill=tk.X, padx=10, pady=(4, 0))
    barra_progresso.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=(0, 8))
    label_progresso.pack(side=tk.RIGHT)


def hide_progress():
    barra_progresso.pack_forget()
    label_progresso.pack_forget()


def set_progress(valor: int):
    try:
        barra_progresso["value"] = valor
        label_progresso.config(text=f"{int(valor)}%")
    except Exception:
        pass


def set_status(path: str, texto: str, progress: int | None = None):
    global CAMINHO_ATUAL
    CAMINHO_ATUAL = path
    try:
        label_status.config(text=f"{texto}")
        label_path.config(text=path or "")
        if progress is not None:
            set_progress(progress)
    except Exception:
        pass


def clear_tree():
    for iid in tree.get_children():
        tree.delete(iid)


def tree_insert(fullpath: str, nome: str, size_bytes: int | None, is_dir: bool, mtime: str) -> str:
    size_text = "Calculando..." if (is_dir and (size_bytes is None or size_bytes < 0)) else format_size(size_bytes or 0)
    tipo = "Pasta" if is_dir else "Arquivo"
    return tree.insert("", "end", values=(nome, size_text, tipo, mtime, fullpath))

# SCAN assíncrono (cancelável)

def scan_directory_async(path: str):
    global SCAN_SEQ, CURRENT_SCAN_THREAD

    # invalidar/cancelar scan anterior
    SCAN_SEQ += 1
    this_seq = SCAN_SEQ
    SCAN_CANCEL.set()  # sinaliza cancelamento do anterior
    SCAN_CANCEL.clear()  # limpa para este

    show_progress_bar()
    set_status(path, "Carregando (fase 1): listando itens...", 0)

    def worker():
        try:
            try:
                itens = os.listdir(path)
            except PermissionError:
                janela.after(0, lambda: messagebox.showerror("Permissão", f"Permissão negada: {path}"))
                janela.after(0, lambda: set_status(CAMINHO_ATUAL, "Pronto"))
                return
            except FileNotFoundError:
                janela.after(0, lambda: set_status("", "Caminho não encontrado", 0))
                return

            if this_seq != SCAN_SEQ or SCAN_CANCEL.is_set():
                return

            linhas: list[dict] = []
            for nome in itens:
                if this_seq != SCAN_SEQ or SCAN_CANCEL.is_set():
                    return
                p = os.path.join(path, nome)
                try:
                    is_dir = os.path.isdir(p)
                except Exception:
                    is_dir = False
                linhas.append({
                    "nome": nome,
                    "path": p,
                    "is_dir": is_dir,
                    "size": None,        # preenchido na fase 2
                    "iid": None,
                    "mtime": format_mtime(p),
                })

            def fase1_render():
                if this_seq != SCAN_SEQ or SCAN_CANCEL.is_set():
                    return
                clear_tree()
                for r in linhas:
                    # Arquivos já exibem tamanho imediato; pastas começam como "Calculando..."
                    initial_size = None if r["is_dir"] else get_cached_size(r["path"], False)
                    r["size"] = initial_size
                    r["iid"] = tree_insert(r["path"], r["nome"], initial_size, r["is_dir"], r["mtime"])
                set_status(path, "Carregando (fase 1) concluída", 10)
            janela.after(0, fase1_render)

            total = len(linhas)
            if total == 0:
                janela.after(0, lambda: (set_status(path, "Conteúdo vazio", 100), hide_progress()))
                return

            # Fase 2: calcular tamanhos (com cache) e atualizar UI incrementalmente
            for idx, r in enumerate(linhas):
                if this_seq != SCAN_SEQ or SCAN_CANCEL.is_set():
                    return
                size_now = get_cached_size(r["path"], r["is_dir"], SCAN_CANCEL)
                r["size"] = size_now
                prog = 10 + int(((idx + 1) / total) * 80)  # 10-90%

                def atualizar(r_local=r, prog_local=prog):
                    if this_seq != SCAN_SEQ or SCAN_CANCEL.is_set():
                        return
                    if r_local["iid"] and tree.exists(r_local["iid"]):
                        tree.item(r_local["iid"], values=(
                            r_local["nome"],
                            format_size(r_local["size"] or 0) if not (r_local["is_dir"] and r_local["size"] is None) else "Calculando...",
                            "Pasta" if r_local["is_dir"] else "Arquivo",
                            r_local["mtime"],
                            r_local["path"],
                        ))
                    set_status(path, "Calculando tamanhos...", prog_local)
                janela.after(0, atualizar)

            # Fase final: ordenar por tamanho desc e redesenhar
            def fase_final():
                if this_seq != SCAN_SEQ or SCAN_CANCEL.is_set():
                    return
                final = [(r['nome'], r['size'] or 0, r['is_dir'], r['mtime'], r['path']) for r in linhas]
                final.sort(key=lambda x: x[1], reverse=True)
                clear_tree()
                for nome, size, is_dir, mtime, fullp in final:
                    tree_insert(fullp, nome, size, is_dir, mtime)
                set_status(path, "Análise completa", 100)
            janela.after(0, fase_final)
        except Exception as e:
            janela.after(0, lambda: messagebox.showerror("Erro no scan", str(e)))
        finally:
            janela.after(400, hide_progress)

    CURRENT_SCAN_THREAD = threading.Thread(target=worker, daemon=True)
    CURRENT_SCAN_THREAD.start()

# Busca recursiva (cancelável)

def start_recursive_search_async(base_path: str, termo: str, limite_profundidade: int = 0):
    global SEARCH_SEQ, CURRENT_SEARCH_THREAD, BUSCA_ATIVA
    if not termo or not termo.strip():
        return

    # invalida/cancela busca anterior
    SEARCH_SEQ += 1
    this_seq = SEARCH_SEQ
    SEARCH_CANCEL.set()
    SEARCH_CANCEL.clear()

    BUSCA_ATIVA = True
    show_progress_bar()
    set_progress(0)
    set_status(base_path, f"Buscando por '{termo}'...", 0)

    def worker():
        try:
            # 1) Estimação de progresso (leve)
            total_est = 0
            for raiz, dirs, files in os.walk(base_path):
                if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                    return
                if limite_profundidade:
                    rel = os.path.relpath(raiz, base_path)
                    depth = 0 if rel == "." else rel.count(os.sep) + 1
                    if depth > limite_profundidade:
                        continue
                total_est += len(dirs) + len(files)
            if total_est <= 0:
                total_est = 1

            # 2) Varredura – coleta de matches
            seen = 0
            matches: list[tuple[str, bool]] = []  # (path, is_dir)

            for root, dirs, files in os.walk(base_path):
                if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                    return
                rel = os.path.relpath(root, base_path)
                depth = 0 if rel == "." else rel.count(os.sep) + 1
                if limite_profundidade and depth > limite_profundidade:
                    continue

                for d in dirs:
                    if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                        return
                    seen += 1
                    try:
                        if termo.lower() in d.lower():
                            matches.append((os.path.join(root, d), True))
                    except Exception:
                        pass
                    prog = int(seen / total_est * 60)
                    janela.after(0, lambda p=prog: set_progress(p))

                for f in files:
                    if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                        return
                    seen += 1
                    try:
                        if termo.lower() in f.lower():
                            matches.append((os.path.join(root, f), False))
                    except Exception:
                        pass
                    prog = int(seen / total_est * 60)
                    janela.after(0, lambda p=prog: set_progress(p))

            # 3) Render inicial
            results = []
            for path, is_dir in matches:
                if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                    return
                if is_dir:
                    results.append({"path": path, "is_dir": True, "size": None})
                else:
                    try:
                        size = os.path.getsize(path)
                    except Exception:
                        size = 0
                    results.append({"path": path, "is_dir": False, "size": size})

            def show_initial():
                if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                    return
                clear_tree()
                for r in results:
                    rel = os.path.relpath(r["path"], base_path)
                    tree_insert(r["path"], rel, r["size"] if r["size"] is not None else -1, r["is_dir"], format_mtime(r["path"]))
                set_status(base_path, f"{len(results)} resultado(s) para '{termo}'", 60)
            janela.after(0, show_initial)

            # 4) Calcular tamanhos de pastas encontradas (incremental)
            dirs_total = sum(1 for r in results if r['is_dir'])
            done_dirs = 0
            for r in results:
                if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                    return
                if r['is_dir']:
                    s = get_cached_size(r['path'], True, SEARCH_CANCEL)
                    r['size'] = s
                    done_dirs += 1

                    def update_row(pth=r['path'], sval=s):
                        if this_seq != SEARCH_SEQ or SEARCH_CANCEL.is_set():
                            return
                        rel = os.path.relpath(pth, base_path)
                        for iid in tree.get_children():
                            vals = tree.item(iid, 'values')
                            # Nome está como caminho relativo no modo busca
                            if vals and vals[0] == rel:
                                tipo = "Pasta"
                                tree.item(iid, values=(rel, format_size(sval), tipo, format_mtime(pth), pth))
                                break
                    janela.after(0, update_row)

                    if dirs_total:
                        prog = 60 + int(done_dirs / max(dirs_total, 1) * 35)
                        janela.after(0, lambda p=prog: set_progress(p))

            janela.after(0, lambda: set_progress(100))
            janela.after(0, lambda: set_status(base_path, f"Busca completa: {len(results)} resultado(s)", 100))
        except Exception as e:
            janela.after(0, lambda: messagebox.showerror("Erro na busca", str(e)))
        finally:
            janela.after(300, lambda: hide_progress())
            janela.after(0, lambda: set_busca_ativa(False))

    CURRENT_SEARCH_THREAD = threading.Thread(target=worker, daemon=True)
    CURRENT_SEARCH_THREAD.start()


def set_busca_ativa(val: bool):
    global BUSCA_ATIVA
    BUSCA_ATIVA = val


def schedule_live_search(event=None):
    global SEARCH_AFTER_ID
    if SEARCH_AFTER_ID:
        try:
            janela.after_cancel(SEARCH_AFTER_ID)
        except Exception:
            pass
    SEARCH_AFTER_ID = janela.after(SEARCH_DEBOUNCE_MS, perform_live_search)


def perform_live_search():
    global SEARCH_SEQ
    termo = entry_search.get().strip()
    base = CAMINHO_ATUAL or DISCO_SELECIONADO or os.path.expanduser("~")
    if termo == "":
        # invalida buscas ativas e recarrega pasta atual
        SEARCH_SEQ += 1
        SEARCH_CANCEL.set()
        if base:
            scan_directory_async(base)
        return
    start_recursive_search_async(base, termo, limite_profundidade=0)

# Ações de item (abrir/excluir/renomear)

def get_selected_path() -> str | None:
    iid = tree.focus()
    if not iid:
        return None
    path = tree.set(iid, "fullpath")
    if not path:
        vals = tree.item(iid, "values")
        if vals:
            path = os.path.join(CAMINHO_ATUAL, vals[0])
    return path


def open_selected(event=None):
    path = get_selected_path()
    if not path:
        return
    try:
        if os.path.isdir(path):
            scan_directory_async(path)
        else:
            system = platform.system()
            if system == "Windows":
                os.startfile(path)  # type: ignore[attr-defined]
            elif system == "Darwin":
                subprocess.call(["open", path])
            else:
                # Linux / outros
                if shutil.which("xdg-open"):
                    subprocess.call(["xdg-open", path])
                else:
                    messagebox.showinfo("Abrir", f"Não foi possível abrir automaticamente. Caminho:\n{path}")
    except Exception as e:
        messagebox.showerror("Erro", str(e))


def delete_selected(event=None):
    iid = tree.focus()
    if not iid:
        return
    vals = tree.item(iid, "values")
    path = tree.set(iid, "fullpath") or os.path.join(CAMINHO_ATUAL, vals[0] if vals else "")
    name = os.path.basename(path)
    if not path:
        return

    if not messagebox.askyesno("Confirmar", f"Excluir '{name}'?"):
        return

    # Remove da UI imediatamente para sensação de resposta
    try:
        backup_vals = tuple(vals) if vals else None
        tree.delete(iid)
    except Exception:
        backup_vals = None

    def worker_delete(p: str, backup):
        try:
            if os.path.isdir(p):
                shutil.rmtree(p)
            else:
                os.remove(p)
            janela.after(0, lambda: set_status(CAMINHO_ATUAL, f"'{name}' excluído"))
            janela.after(0, lambda: scan_directory_async(CAMINHO_ATUAL or DISCO_SELECIONADO or os.path.expanduser("~")))
        except FileNotFoundError:
            janela.after(0, lambda: set_status(CAMINHO_ATUAL, f"'{name}' não existe"))
            janela.after(0, lambda: scan_directory_async(CAMINHO_ATUAL or DISCO_SELECIONADO or os.path.expanduser("~")))
        except PermissionError as e:
            janela.after(0, lambda: messagebox.showwarning("Permissão", str(e)))
            if backup is not None:
                janela.after(0, lambda: tree.insert("", "end", values=backup))
        except Exception as e:
            janela.after(0, lambda: messagebox.showerror("Erro", str(e)))
            if backup is not None:
                janela.after(0, lambda: tree.insert("", "end", values=backup))

    threading.Thread(target=worker_delete, args=(path, backup_vals), daemon=True).start()


def rename_selected(event=None):
    iid = tree.focus()
    if not iid:
        return
    vals = tree.item(iid, "values")
    path = tree.set(iid, "fullpath") or os.path.join(CAMINHO_ATUAL, vals[0] if vals else "")
    base = os.path.dirname(path)
    novo = simpledialog.askstring("Renomear", "Novo nome:")
    if not novo:
        return
    newpath = os.path.join(base, novo)
    if os.path.exists(newpath):
        messagebox.showwarning("Aviso", "Já existe um item com esse nome.")
        return
    try:
        os.rename(path, newpath)
        scan_directory_async(CAMINHO_ATUAL or base)
        set_status(CAMINHO_ATUAL or base, "Item renomeado")
    except Exception as e:
        messagebox.showerror("Erro", str(e))


def back_folder(event=None):
    global CAMINHO_ATUAL
    if not CAMINHO_ATUAL:
        return
    if DISCO_SELECIONADO and CAMINHO_ATUAL == DISCO_SELECIONADO:
        scan_directory_async(DISCO_SELECIONADO)
        return
    parent = os.path.dirname(CAMINHO_ATUAL) or DISCO_SELECIONADO or os.path.expanduser("~")
    scan_directory_async(parent)


def on_right_click(event):
    iid = tree.identify_row(event.y)
    if not iid:
        return
    tree.selection_set(iid)
    menu = tk.Menu(janela, tearoff=0)
    menu.add_command(label="Abrir", command=open_selected)
    menu.add_command(label="Excluir", command=delete_selected)
    menu.add_command(label="Renomear", command=rename_selected)
    try:
        menu.tk_popup(event.x_root, event.y_root)
    finally:
        menu.grab_release()

# Construção da UI

janela = tk.Tk()
janela.title("Analisador (TreeSize-like) — Busca em tempo real")
janela.geometry("1000x720")
janela.minsize(900, 600)

# Topo (discos + navegação + busca)

top = tk.Frame(janela)
top.pack(fill=tk.X, pady=6)

lbl = tk.Label(top, text="Discos:", font=("Arial", 11))
lbl.pack(side=tk.LEFT, padx=(10, 6))

discos_frame = tk.Frame(top)
discos_frame.pack(side=tk.LEFT)


def select_disk(d: str):
    global DISCO_SELECIONADO
    DISCO_SELECIONADO = d
    scan_directory_async(d)


def create_disk_buttons():
    for w in discos_frame.winfo_children():
        w.destroy()
    for d in list_disks():
        btn = tk.Button(discos_frame, text=d, width=9, command=lambda dd=d: select_disk(dd))
        btn.pack(side=tk.LEFT, padx=3)


create_disk_buttons()

btn_back = tk.Button(top, text="⬅️ Voltar", command=back_folder)
btn_back.pack(side=tk.LEFT, padx=10)

# Campo de caminho atual (somente leitura)
path_frame = tk.Frame(janela)
path_frame.pack(fill=tk.X, padx=10)

label_path_title = tk.Label(path_frame, text="Caminho:", font=("Arial", 10, "bold"))
label_path_title.pack(side=tk.LEFT)
label_path = tk.Label(path_frame, text="", font=("Arial", 10))
label_path.pack(side=tk.LEFT, padx=(6, 0))

# Search widgets (live)
search_frame = tk.Frame(top)
search_frame.pack(side=tk.RIGHT, padx=8)

entry_search = tk.Entry(search_frame, width=40)
entry_search.pack(side=tk.LEFT)
entry_search.bind("<KeyRelease>", schedule_live_search)

btn_search = tk.Button(search_frame, text="Buscar (recursiva)", command=lambda: perform_live_search())
btn_search.pack(side=tk.LEFT, padx=4)

btn_clear = tk.Button(search_frame, text="Limpar busca", command=lambda: scan_directory_async(CAMINHO_ATUAL or DISCO_SELECIONADO or os.path.expanduser("~")))
btn_clear.pack(side=tk.LEFT)

# Progresso + status
progresso_frame = tk.Frame(janela)
barra_progresso = ttk.Progressbar(progresso_frame, length=700, mode="determinate")
label_progresso = tk.Label(progresso_frame, text="0%", font=("Arial", 10))

status_frame = tk.Frame(janela)
status_frame.pack(fill=tk.X, padx=10, pady=(4, 0))
label_status = tk.Label(status_frame, text="Pronto", font=("Arial", 10))
label_status.pack(side=tk.LEFT)

# Exibe a barra inicialmente recolhida
# (ela aparece quando um scan/busca inicia)

# Treeview com coluna oculta 'fullpath'
columns = ("Nome", "Tamanho", "Tipo", "Modificado", "fullpath")

style = ttk.Style()
try:
    style.configure("Treeview.Heading", font=("Arial", 10, "bold"))
except Exception:
    pass


tree = ttk.Treeview(
    janela,
    columns=columns,
    show="headings",
    displaycolumns=("Nome", "Tamanho", "Tipo", "Modificado"),
)

for col, text in zip(columns, ("Nome", "Tamanho", "Tipo", "Modificado", "")):
    tree.heading(col, text=text)

# Larguras
tree.column("Nome", width=720)
tree.column("Tamanho", width=140, anchor=tk.E)
tree.column("Tipo", width=100)
tree.column("Modificado", width=160, anchor=tk.E)
tree.column("fullpath", width=0, stretch=False)

# Render
tree.pack(fill=tk.BOTH, expand=True, padx=10, pady=8)

# Binds

tree.bind("<Double-1>", lambda e: open_selected())
tree.bind("<Button-3>", on_right_click)

janela.bind("<Return>", open_selected)
janela.bind("<BackSpace>", back_folder)
janela.bind("<Delete>", delete_selected)
janela.bind("<F2>", rename_selected)
janela.bind("<F5>", lambda e: scan_directory_async(CAMINHO_ATUAL or DISCO_SELECIONADO or os.path.expanduser("~")))

# Ordenação por cabeçalho

def sort_by(col: str):
    global CURRENT_SORT_COL, CURRENT_SORT_REVERSE
    if col not in ("Nome", "Tamanho", "Tipo", "Modificado"):
        return
    if CURRENT_SORT_COL == col:
        CURRENT_SORT_REVERSE = not CURRENT_SORT_REVERSE
    else:
        CURRENT_SORT_COL = col
        CURRENT_SORT_REVERSE = False

    rows = []
    for iid in tree.get_children(""):
        vals = tree.item(iid, "values")
        if not vals:
            continue
        nome, tamanho_str, tipo, mod, fullp = vals
        size_val = parse_size(tamanho_str)
        rows.append((iid, nome, size_val, tipo, mod, fullp))

    key_map = {
        "Nome": lambda r: r[1].lower(),
        "Tamanho": lambda r: r[2],
        "Tipo": lambda r: r[3].lower(),
        "Modificado": lambda r: r[4],
    }
    rows.sort(key=key_map[col], reverse=CURRENT_SORT_REVERSE)

    for index, (iid, *_rest) in enumerate(rows):
        tree.move(iid, "", index)


for col in ("Nome", "Tamanho", "Tipo", "Modificado"):
    tree.heading(col, command=lambda c=col: sort_by(c))

menubar = tk.Menu(janela)
filemenu = tk.Menu(menubar, tearoff=0)


def choose_folder_and_scan():
    p = filedialog.askdirectory()
    if p:
        scan_directory_async(p)


filemenu.add_command(label="Abrir Pasta...", command=choose_folder_and_scan)
filemenu.add_separator()
filemenu.add_command(label="Sair", command=janela.quit)
menubar.add_cascade(label="Arquivo", menu=filemenu)
janela.config(menu=menubar)

set_status("", "Pronto", 0)

janela.mainloop()
