import codecs, os, queue, threading, tkinter as tk
from core import Core

FG, BG = "#55FF55", "#000000"
COLORS = ["#000000", "#CC3333", "#33CC33", "#CCCC33", "#3366CC", "#CC33CC", "#33CCCC", "#CCCCCC"]
BRIGHT = ["#666666", "#FF5555", "#55FF55", "#FFFF55", "#5588FF", "#FF55FF", "#55FFFF", "#FFFFFF"]

KEYS = {
    "BackSpace": b"\x08", "Delete": b"\x1b[3~", "Return": b"\r", "Tab": b"\t",
    "Escape": b"\x1b", "Up": b"\x1b[A", "Down": b"\x1b[B", "Right": b"\x1b[C",
    "Left": b"\x1b[D", "Home": b"\x1b[H", "End": b"\x1b[F",
}


class RISCVTerminal:
    def __init__(self, root):
        self.root = root
        self.root.title("RISC-V Console (0x110000)")
        self.text = tk.Text(
            root, bg=BG, fg=FG, insertbackground=FG, selectbackground="#264F78",
            font=("consolas", 12), wrap="char", blockcursor=True, undo=False,
        )
        self.text.pack(expand=True, fill="both")

        self.input_queue, self.output_queue = queue.Queue(), queue.Queue()
        self.decoder = codecs.getincrementaldecoder("utf-8")("replace")
        self.row, self.col, self.top_row = 1, 0, 1
        self.state, self.csi, self.fg_tag = "normal", "", ()

        for i, c in enumerate(COLORS):
            self.text.tag_configure(f"fg{i}", foreground=c)
        for i, c in enumerate(BRIGHT):
            self.text.tag_configure(f"bfg{i}", foreground=c)

        self.text.bind("<Key>", self.on_key)
        self.text.bind("<<Paste>>", self.paste)
        self.text.focus_set()
        self.update_ui()

    def _send(self, data):
        for b in data:
            self.input_queue.put(b)

    def paste(self, _e=None):
        try:
            s = self.root.clipboard_get().replace("\r\n", "\r").replace("\n", "\r")
            self._send(s.encode("utf-8"))
        except tk.TclError:
            pass
        return "break"

    def on_key(self, e):
        ctrl, shift = bool(e.state & 0x4), bool(e.state & 0x1)
        if ctrl and shift and e.keysym.upper() == "C":
            if self.text.tag_ranges("sel"):
                self.root.clipboard_clear()
                self.root.clipboard_append(self.text.get("sel.first", "sel.last"))
        elif ctrl and shift and e.keysym.upper() == "V":
            self.paste()
        elif e.keysym in KEYS:
            self._send(KEYS[e.keysym])
        elif ctrl and len(e.keysym) == 1 and e.keysym.isalpha():
            self.input_queue.put(ord(e.keysym.lower()) - 96)
        elif e.char:
            self._send(e.char.encode("utf-8"))
        return "break"

    def _ensure(self, r, c=0):
        lines = int(self.text.index("end-1c").split(".")[0])
        if r > lines:
            self.text.insert("end-1c", "\n" * (r - lines))
        length = int(self.text.index(f"{r}.end").split(".")[1])
        if c > length:
            self.text.insert(f"{r}.end", " " * (c - length))
        return length

    def _csi(self, raw, cmd):
        if raw.startswith("?"):
            return
        ps = [int(x) if x else 0 for x in raw.split(";")] if raw else []
        p = lambda i, d=1: ps[i] if i < len(ps) and ps[i] else d
        if cmd == "A": self.row = max(self.top_row, self.row - p(0))
        elif cmd == "B": self.row += p(0)
        elif cmd == "C": self.col += p(0)
        elif cmd == "D": self.col = max(0, self.col - p(0))
        elif cmd == "G": self.col = max(0, p(0) - 1)
        elif cmd in ("H", "f"): self.row, self.col = self.top_row + p(0) - 1, max(0, p(1) - 1)
        elif cmd == "K":
            m = ps[0] if ps else 0
            self._ensure(self.row)
            if m == 0: self.text.delete(f"{self.row}.{self.col}", f"{self.row}.end")
            elif m == 2: self.text.delete(f"{self.row}.0", f"{self.row}.end")
        elif cmd == "J":
            m = ps[0] if ps else 0
            if m == 0: self.text.delete(f"{self.row}.{self.col}", "end-1c")
            elif m in (2, 3):
                self.text.delete("1.0", "end")
                self.row, self.col, self.top_row = 1, 0, 1
        elif cmd == "m":
            for code in (ps or [0]):
                if code in (0, 39): self.fg_tag = ()
                elif 30 <= code <= 37: self.fg_tag = (f"fg{code - 30}",)
                elif 90 <= code <= 97: self.fg_tag = (f"bfg{code - 90}",)

    def feed(self, s):
        for ch in s:
            if self.state == "esc":
                self.state, self.csi = ("csi", "") if ch == "[" else ("normal", "")
            elif self.state == "csi":
                if "@" <= ch <= "~":
                    self._csi(self.csi, ch)
                    self.state = "normal"
                else:
                    self.csi += ch
            elif ch == "\x1b": self.state = "esc"
            elif ch == "\r": self.col = 0
            elif ch == "\n": self.row, self.col = self.row + 1, 0
            elif ch == "\x08": self.col = max(0, self.col - 1)
            elif ch == "\t": self.col = ((self.col // 8) + 1) * 8
            elif ch >= " " and ch != "\x7f":
                length = self._ensure(self.row, self.col)
                if self.col < length:
                    self.text.delete(f"{self.row}.{self.col}", f"{self.row}.{self.col + 1}")
                self.text.insert(f"{self.row}.{self.col}", ch, self.fg_tag)
                self.col += 1
        self._ensure(self.row, self.col)
        idx = f"{self.row}.{self.col}"
        self.text.mark_set("insert", idx)
        self.text.see(idx)

    def update_ui(self):
        buf = bytearray()
        while len(buf) < 4096 and not self.output_queue.empty():
            buf.append(self.output_queue.get_nowait())
        if buf:
            self.feed(self.decoder.decode(bytes(buf)))
        self.root.after(10, self.update_ui)


def simulation_task(gui):
    import circt
    with circt.ir.Context() as ctx, circt.ir.Location.unknown():
        circt.register_dialects(ctx)
        core = Core()
        core.compile()
        with core.simulate() as sim:
            fw = os.path.join(os.path.dirname(os.path.abspath(__file__)), "micropython.bin")
            raw = open(fw, "rb").read()
            raw += b"\x00" * ((-len(raw)) % 4)
            sim.memories["RAM"][:len(raw) // 4] = [
                int.from_bytes(raw[i:i+4], "little") for i in range(0, len(raw), 4)
            ]
            io = sim.io
            io.rst = 0; sim.tick(); io.rst = 1
            while True:
                if io.write:
                    gui.output_queue.put(io.rs2 & 0xFF)
                if io.read:
                    io.data = gui.input_queue.get()
                sim.tick()


if __name__ == "__main__":
    root = tk.Tk()
    root.geometry("800x400")
    term = RISCVTerminal(root)
    threading.Thread(target=simulation_task, args=(term,), daemon=True).start()
    root.mainloop()
