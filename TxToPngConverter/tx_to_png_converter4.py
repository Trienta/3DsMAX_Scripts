"""
TX to PNG Converter - 3ds Max Plugin
=====================================
Scans the scene for all .tx textures, converts them to .png using oiiotool.exe,
organizes output into subfolders by texture name prefix, and optionally repathing
all scene material references from .tx → .png so FBX exports carry clean paths
that Blender (and other DCCs) can read natively.

HOW TO INSTALL (persistent toolbar button) — two steps, one time only:
  1. Copy THIS file  →  %APPDATA%\Autodesk\3dsMax\<ver>\ENU\scripts\tx_to_png_converter.py
  2. Run TxToPng_Install.ms once via MAXScript > Run Script.
     It registers the macroscript and adds the toolbar button automatically.
  3. Done — button and settings persist across restarts.

Requirements:
  - oiiotool.exe  (set DEFAULT_OIIOTOOL_PATH below, or browse at runtime)
  - 3ds Max 2022+ with Python 3
"""

import os
import re
import json
import subprocess
from collections import defaultdict

# ── Persistent settings ───────────────────────────────────────────────────────
_SETTINGS_PATH = os.path.join(
    os.environ.get("APPDATA", os.path.expanduser("~")),
    "Autodesk", "3dsMax", "tx_to_png_settings.json"
)

def _load_settings():
    try:
        with open(_SETTINGS_PATH, "r") as f:
            return json.load(f)
    except Exception:
        return {}

def _save_settings(data: dict):
    try:
        os.makedirs(os.path.dirname(_SETTINGS_PATH), exist_ok=True)
        with open(_SETTINGS_PATH, "w") as f:
            json.dump(data, f, indent=2)
    except Exception:
        pass

def _default_oiiotool_path():
    """
    Auto-resolve the bundled oiiotool.exe that the installer places in an
    'oiiotool' subfolder right next to this script, so no per-machine
    configuration is needed out of the box. Falls back to "" (user browses
    manually) if it's ever missing or this file is run from somewhere else.
    """
    try:
        here = os.path.dirname(os.path.abspath(__file__))
    except NameError:
        return ""
    candidate = os.path.join(here, "oiiotool", "oiiotool.exe")
    return candidate if os.path.isfile(candidate) else ""

DEFAULT_OIIOTOOL_PATH = _default_oiiotool_path()
_DIALOG_INSTANCE      = None

# ── 3ds Max + Qt bindings ─────────────────────────────────────────────────────
try:
    import MaxPlus
    MAXPLUS_AVAILABLE = True
except ImportError:
    MAXPLUS_AVAILABLE = False

try:
    import pymxs
    rt = pymxs.runtime
    PYMXS_AVAILABLE = True
except ImportError:
    PYMXS_AVAILABLE = False

try:
    from PySide2 import QtWidgets, QtCore, QtGui
    from PySide2.QtCore import Qt, Signal, QThread
except ImportError:
    try:
        from PySide6 import QtWidgets, QtCore, QtGui
        from PySide6.QtCore import Qt, Signal, QThread
    except ImportError:
        raise ImportError("PySide2 or PySide6 required.")


# ─────────────────────────────────────────────────────────────────────────────
# Scene Scanner
# ─────────────────────────────────────────────────────────────────────────────

def collect_tx_textures():
    """Return sorted list of unique .tx absolute paths found in the scene."""
    if not PYMXS_AVAILABLE:
        raise RuntimeError("pymxs is not available. Run this script inside 3ds Max.")

    tx_paths = set()

    def check_map(tex_map):
        if tex_map is None:
            return
        try:
            filename = str(rt.getProperty(tex_map, "filename"))
            if filename.lower().endswith(".tx") and os.path.isfile(filename):
                tx_paths.add(os.path.normpath(filename))
        except Exception:
            pass
        try:
            for i in range(1, rt.getNumSubTexmaps(tex_map) + 1):
                check_map(rt.getSubTexmap(tex_map, i))
        except Exception:
            pass

    def check_material(mat):
        if mat is None:
            return
        check_map(mat)
        try:
            for i in range(1, rt.getNumSubTexmaps(mat) + 1):
                check_map(rt.getSubTexmap(mat, i))
        except Exception:
            pass
        try:
            for i in range(1, rt.getNumSubMtls(mat) + 1):
                check_material(rt.getSubMtl(mat, i))
        except Exception:
            pass

    for node in rt.objects:
        try:
            check_material(node.material)
        except Exception:
            pass
    try:
        for mat in rt.sceneMaterials:
            check_material(mat)
    except Exception:
        pass

    return sorted(tx_paths)


# ─────────────────────────────────────────────────────────────────────────────
# Filename cleaning helpers
# ─────────────────────────────────────────────────────────────────────────────

# Tokens at the END of a stem that are colorspace / encoding / technical tags
# and should be stripped from the output filename.
# Add more here if your pipeline uses other suffixes.
_STRIP_SUFFIX_TOKENS = {
    # colorspaces
    "srgb", "srgb2", "acescg", "aces", "rec709", "rec2020",
    "linear", "lin", "raw", "data",
    # encoding / format tags used by common asset pipelines
    "3dh",          # Megascans 3D Highlight
    "8bit", "16bit",
    "hdr", "exr",
    "norm", "nrm",  # sometimes appended by bakers
}

# A leading hex prefix looks like:  8 hex chars followed by underscore
_HEX_PREFIX_RE = re.compile(r'^[0-9a-fA-F]{8}_')


def clean_basename(filename):
    """
    Derive a clean output stem from a raw texture filename.

    Examples
    --------
    b3809e83_Wall_Board_Diff_3dh_srgb.tx  ->  Wall_Board_Diff
    af01cc22_Metal_Sheet_normal_lin.tx    ->  Metal_Sheet_normal
    concrete_diffuse_srgb.tx             ->  concrete_diffuse
    plain_name.tx                        ->  plain_name
    """
    stem = os.path.splitext(os.path.basename(filename))[0]

    # 1. Strip leading hex-UUID prefix  (e.g.  "b3809e83_")
    stem = _HEX_PREFIX_RE.sub("", stem)

    # 2. Split into tokens on underscore (preserve casing)
    tokens = stem.split("_")

    # 3. Drop trailing tokens that are known technical/colorspace tags
    while tokens and tokens[-1].lower() in _STRIP_SUFFIX_TOKENS:
        tokens.pop()

    return "_".join(tokens) if tokens else stem


def get_prefix(filename):
    """
    Subfolder name = first meaningful token of the cleaned stem.
    e.g.  b3809e83_Wall_Board_Diff_3dh_srgb.tx  ->  'Wall'
    """
    clean = clean_basename(filename)
    parts = re.split(r'[_\-\s\.]+', clean)
    return parts[0] if parts else clean


def group_by_prefix(tx_paths):
    groups = defaultdict(list)
    for p in tx_paths:
        groups[get_prefix(p)].append(p)
    return dict(groups)


def build_tx_to_png_map(tx_paths, root_folder):
    """
    Returns {tx_norm_path: png_output_path}.

    Output filename uses the cleaned stem (hex stripped, suffix tags stripped)
    so  b3809e83_Wall_Board_Diff_3dh_srgb.tx  ->  Wall/Wall_Board_Diff.png
    """
    mapping = {}
    for tx_path in tx_paths:
        prefix   = get_prefix(tx_path)
        out_name = clean_basename(tx_path) + ".png"
        png_path = os.path.join(root_folder, prefix, out_name)
        mapping[os.path.normpath(tx_path)] = png_path
    return mapping


# ─────────────────────────────────────────────────────────────────────────────
# Conversion Worker
# ─────────────────────────────────────────────────────────────────────────────

class ConversionWorker(QThread):
    progress     = Signal(int, int, str)
    log_line     = Signal(str)
    # Emits (success, summary, tx_to_png_map) so the dialog can pass the map
    # straight into the repath step without recomputing it.
    finished_sig = Signal(bool, str, object)

    def __init__(self, tx_paths, root_folder, oiiotool_path):
        super().__init__()
        self.tx_paths     = tx_paths
        self.root_folder  = root_folder
        self.oiiotool_exe = oiiotool_path
        self._cancelled   = False

    def cancel(self):
        self._cancelled = True

    def run(self):
        total     = len(self.tx_paths)
        succeeded = failed = skipped = 0
        groups    = group_by_prefix(self.tx_paths)
        idx       = 0
        # Build the full tx→png map upfront (used by repath after conversion)
        tx_to_png = build_tx_to_png_map(self.tx_paths, self.root_folder)

        for prefix, paths in groups.items():
            subfolder = os.path.join(self.root_folder, prefix)
            os.makedirs(subfolder, exist_ok=True)

            for tx_path in paths:
                if self._cancelled:
                    self.finished_sig.emit(False, "Cancelled by user.", {})
                    return

                idx        += 1
                output_png  = tx_to_png[os.path.normpath(tx_path)]
                self.progress.emit(idx, total, f"Converting: {os.path.basename(tx_path)}")

                if os.path.exists(output_png):
                    if os.path.getmtime(output_png) >= os.path.getmtime(tx_path):
                        self.log_line.emit(
                            f"[SKIP]  {os.path.basename(tx_path)}  (up to date)"
                        )
                        skipped += 1
                        continue

                cmd = [self.oiiotool_exe, tx_path, "-o", output_png]
                try:
                    result = subprocess.run(
                        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=120
                    )
                    if result.returncode == 0:
                        self.log_line.emit(
                            f"[OK]    {os.path.basename(tx_path)}  →  "
                            f"{os.path.relpath(output_png, self.root_folder)}"
                        )
                        succeeded += 1
                    else:
                        err = result.stdout.decode(errors="replace").strip()
                        self.log_line.emit(f"[FAIL]  {os.path.basename(tx_path)}: {err}")
                        failed += 1
                except subprocess.TimeoutExpired:
                    self.log_line.emit(f"[FAIL]  {os.path.basename(tx_path)}: Timed out")
                    failed += 1
                except Exception as exc:
                    self.log_line.emit(f"[FAIL]  {os.path.basename(tx_path)}: {exc}")
                    failed += 1

        summary = (
            f"Done — {succeeded} converted, {skipped} skipped (up-to-date), "
            f"{failed} failed  out of {total} textures."
        )
        self.finished_sig.emit(failed == 0, summary, tx_to_png)


# ─────────────────────────────────────────────────────────────────────────────
# Scene Repath  (runs on the main thread via pymxs — must NOT be in a QThread)
# ─────────────────────────────────────────────────────────────────────────────

def repath_scene_materials(tx_to_png_map, log_fn=None):
    """
    Walk every bitmap-like node in the scene and swap .tx filename → .png path.

    tx_to_png_map : {normalized_tx_path: absolute_png_path}
    log_fn        : callable(str) for progress messages, or None

    Returns (repathed_count, not_found_count, error_count)
    """
    if not PYMXS_AVAILABLE:
        raise RuntimeError("pymxs not available.")

    def _log(msg):
        if log_fn:
            log_fn(msg)

    repathed = not_found = errors = 0

    # Renderer-agnostic property names that hold texture file paths
    FILENAME_PROPS = ("filename", "HDRIMapName", "tex_map", "map")

    def try_repath_node(node):
        nonlocal repathed, not_found, errors
        for prop in FILENAME_PROPS:
            try:
                current = str(rt.getProperty(node, prop))
            except Exception:
                continue

            norm = os.path.normpath(current)
            if norm not in tx_to_png_map:
                # Case-insensitive fallback
                norm_lower = norm.lower()
                match = next(
                    (k for k in tx_to_png_map if k.lower() == norm_lower), None
                )
                if match:
                    norm = match
                else:
                    continue  # this property doesn't hold a .tx we know about

            new_path = tx_to_png_map[norm]
            if not os.path.exists(new_path):
                _log(
                    f"[REPATH-SKIP]  {os.path.basename(norm)}  "
                    f"→ PNG not on disk yet, skipping"
                )
                not_found += 1
                continue

            try:
                rt.setProperty(node, prop, new_path)
                _log(
                    f"[REPATH-OK]  {os.path.basename(norm)}"
                    f"  →  {os.path.basename(new_path)}"
                )
                repathed += 1
                break   # found and set — stop trying other prop names
            except Exception as exc:
                _log(f"[REPATH-ERR]  {os.path.basename(norm)}: {exc}")
                errors += 1
                break

    def walk_map(tex_map):
        if tex_map is None:
            return
        try_repath_node(tex_map)
        try:
            for i in range(1, rt.getNumSubTexmaps(tex_map) + 1):
                walk_map(rt.getSubTexmap(tex_map, i))
        except Exception:
            pass

    def walk_material(mat):
        if mat is None:
            return
        walk_map(mat)
        try:
            for i in range(1, rt.getNumSubTexmaps(mat) + 1):
                walk_map(rt.getSubTexmap(mat, i))
        except Exception:
            pass
        try:
            for i in range(1, rt.getNumSubMtls(mat) + 1):
                walk_material(rt.getSubMtl(mat, i))
        except Exception:
            pass

    # Wrap the entire repath in a single undo step so Ctrl+Z restores all paths
    with pymxs.undo(True, "TX→PNG Repath"):
        for node in rt.objects:
            try:
                walk_material(node.material)
            except Exception:
                pass
        try:
            for mat in rt.sceneMaterials:
                walk_material(mat)
        except Exception:
            pass

    return repathed, not_found, errors


# ─────────────────────────────────────────────────────────────────────────────
# Main Dialog
# ─────────────────────────────────────────────────────────────────────────────

class TxConverterDialog(QtWidgets.QDialog):

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowFlags(
            Qt.Window |
            Qt.WindowCloseButtonHint |
            Qt.WindowMinimizeButtonHint |
            Qt.WindowMaximizeButtonHint
        )
        self.setAttribute(Qt.WA_DeleteOnClose, True)
        self.setWindowTitle("TX → PNG Converter")
        self.setMinimumWidth(720)
        self.setMinimumHeight(640)
        self.worker    = None
        self.tx_paths  = []
        self._last_map = {}   # tx→png map from last successful conversion

        self._build_ui()
        self._apply_style()
        self._restore_settings()

    # ── Persistence ───────────────────────────────────────────────────────────

    def _restore_settings(self):
        s = _load_settings()
        if s.get("oiiotool_path", DEFAULT_OIIOTOOL_PATH):
            self.oiio_edit.setText(s.get("oiiotool_path", DEFAULT_OIIOTOOL_PATH))
        if s.get("output_folder"):
            self.out_edit.setText(s["output_folder"])
        self.repath_chk.setChecked(s.get("repath_after_convert", True))
        geom = s.get("geometry")
        if geom:
            try:
                self.restoreGeometry(QtCore.QByteArray.fromBase64(geom.encode()))
            except Exception:
                pass

    def _save_current_settings(self):
        s = _load_settings()
        s["oiiotool_path"]        = self.oiio_edit.text().strip()
        s["output_folder"]        = self.out_edit.text().strip()
        s["repath_after_convert"] = self.repath_chk.isChecked()
        s["geometry"]             = bytes(self.saveGeometry().toBase64()).decode()
        _save_settings(s)

    def closeEvent(self, event):
        self._save_current_settings()
        global _DIALOG_INSTANCE
        _DIALOG_INSTANCE = None
        super().closeEvent(event)

    # ── UI ────────────────────────────────────────────────────────────────────

    def _build_ui(self):
        layout = QtWidgets.QVBoxLayout(self)
        layout.setSpacing(10)
        layout.setContentsMargins(14, 14, 14, 14)

        # ── oiiotool path ──
        oiio_group  = QtWidgets.QGroupBox("oiiotool.exe Path")
        oiio_layout = QtWidgets.QHBoxLayout(oiio_group)
        self.oiio_edit = QtWidgets.QLineEdit()
        self.oiio_edit.setPlaceholderText("Path to oiiotool.exe …")
        oiio_browse = QtWidgets.QPushButton("Browse…")
        oiio_browse.clicked.connect(self._browse_oiiotool)
        oiio_layout.addWidget(self.oiio_edit)
        oiio_layout.addWidget(oiio_browse)
        layout.addWidget(oiio_group)

        # ── Scan ──
        scan_row = QtWidgets.QHBoxLayout()
        self.scan_btn = QtWidgets.QPushButton("🔍  Scan Scene for .tx Textures")
        self.scan_btn.clicked.connect(self._scan_scene)
        self.tex_count_lbl = QtWidgets.QLabel("No textures scanned yet.")
        self.tex_count_lbl.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        scan_row.addWidget(self.scan_btn)
        scan_row.addWidget(self.tex_count_lbl)
        layout.addLayout(scan_row)

        # Texture table
        self.tex_table = QtWidgets.QTableWidget(0, 3)
        self.tex_table.setHorizontalHeaderLabels(["Subfolder", "Output Name (.png)", "Source (.tx) Full Path"])
        hh = self.tex_table.horizontalHeader()
        hh.setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeToContents)
        hh.setSectionResizeMode(2, QtWidgets.QHeaderView.Stretch)
        self.tex_table.setEditTriggers(QtWidgets.QAbstractItemView.NoEditTriggers)
        self.tex_table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectRows)
        self.tex_table.setAlternatingRowColors(True)
        self.tex_table.setMaximumHeight(170)
        layout.addWidget(self.tex_table)

        # ── Output folder ──
        out_group  = QtWidgets.QGroupBox("Output Root Folder")
        out_layout = QtWidgets.QHBoxLayout(out_group)
        self.out_edit = QtWidgets.QLineEdit()
        self.out_edit.setPlaceholderText("Choose where to save converted PNGs …")
        out_browse = QtWidgets.QPushButton("Browse…")
        out_browse.clicked.connect(self._browse_output)
        out_layout.addWidget(self.out_edit)
        out_layout.addWidget(out_browse)
        layout.addWidget(out_group)

        self.folder_preview_lbl = QtWidgets.QLabel("")
        self.folder_preview_lbl.setWordWrap(True)
        layout.addWidget(self.folder_preview_lbl)

        # ── Repath group ──────────────────────────────────────────────────────
        repath_group  = QtWidgets.QGroupBox("Scene Material Re-pathing")
        repath_vlayout = QtWidgets.QVBoxLayout(repath_group)

        # Checkbox + tooltip
        self.repath_chk = QtWidgets.QCheckBox(
            "Repath scene materials .tx → .png after conversion"
        )
        self.repath_chk.setChecked(True)
        self.repath_chk.setToolTip(
            "After converting, walks every bitmap node in the scene and updates\n"
            "the filename from the original .tx path to the newly created .png path.\n"
            "This ensures FBX/OBJ exports carry clean paths that Blender can read.\n"
            "The operation is wrapped in a single Undo step (Ctrl+Z to revert)."
        )
        repath_vlayout.addWidget(self.repath_chk)

        # Repath-only button row
        repath_btn_row = QtWidgets.QHBoxLayout()
        self.repath_only_btn = QtWidgets.QPushButton("↺  Repath Scene Now  (no conversion)")
        self.repath_only_btn.setObjectName("repath_only_btn")
        self.repath_only_btn.setEnabled(False)
        self.repath_only_btn.setToolTip(
            "Repath the scene using the PNG map from the last conversion,\n"
            "without re-running oiiotool. Useful if you already converted\n"
            "but closed and reopened the plugin."
        )
        self.repath_only_btn.clicked.connect(self._repath_only)

        self.undo_repath_btn = QtWidgets.QPushButton("⟲  Undo Last Repath")
        self.undo_repath_btn.setObjectName("undo_repath_btn")
        self.undo_repath_btn.setEnabled(False)
        self.undo_repath_btn.setToolTip(
            "Calls 3ds Max Undo to revert the last repath operation.\n"
            "Equivalent to pressing Ctrl+Z once in the viewport."
        )
        self.undo_repath_btn.clicked.connect(self._undo_repath)

        repath_btn_row.addWidget(self.repath_only_btn)
        repath_btn_row.addWidget(self.undo_repath_btn)
        repath_btn_row.addStretch()
        repath_vlayout.addLayout(repath_btn_row)

        # Repath status label
        self.repath_status_lbl = QtWidgets.QLabel("")
        self.repath_status_lbl.setWordWrap(True)
        self.repath_status_lbl.setObjectName("repath_status")
        repath_vlayout.addWidget(self.repath_status_lbl)

        layout.addWidget(repath_group)
        # ─────────────────────────────────────────────────────────────────────

        # ── Progress ──
        self.progress_bar = QtWidgets.QProgressBar()
        self.progress_bar.setValue(0)
        self.progress_bar.setTextVisible(True)
        self.progress_bar.setFormat("%v / %m  (%p%)")
        layout.addWidget(self.progress_bar)

        # ── Log ──
        self.log_box = QtWidgets.QPlainTextEdit()
        self.log_box.setReadOnly(True)
        self.log_box.setMaximumBlockCount(3000)
        self.log_box.setPlaceholderText("Conversion + repath log will appear here …")
        layout.addWidget(self.log_box)

        # ── Bottom buttons ──
        btn_row = QtWidgets.QHBoxLayout()
        self.convert_btn = QtWidgets.QPushButton("▶  Convert All")
        self.convert_btn.setObjectName("convert_btn")
        self.convert_btn.setEnabled(False)
        self.convert_btn.clicked.connect(self._start_conversion)
        self.cancel_btn = QtWidgets.QPushButton("✖  Cancel")
        self.cancel_btn.setEnabled(False)
        self.cancel_btn.clicked.connect(self._cancel_conversion)
        self.close_btn = QtWidgets.QPushButton("Close")
        self.close_btn.clicked.connect(self.close)
        btn_row.addWidget(self.convert_btn)
        btn_row.addWidget(self.cancel_btn)
        btn_row.addStretch()
        btn_row.addWidget(self.close_btn)
        layout.addLayout(btn_row)

    # ── Stylesheet ────────────────────────────────────────────────────────────

    def _apply_style(self):
        self.setStyleSheet("""
            QDialog {
                background: #1e1e2e; color: #cdd6f4;
                font-family: 'Segoe UI', sans-serif; font-size: 13px;
            }
            QGroupBox {
                border: 1px solid #45475a; border-radius: 6px;
                margin-top: 8px; padding: 10px 6px 6px 6px;
                color: #89b4fa; font-weight: bold;
            }
            QGroupBox::title { subcontrol-origin: margin; left: 10px; padding: 0 4px; }
            QCheckBox { color: #cdd6f4; spacing: 6px; }
            QCheckBox::indicator {
                width: 15px; height: 15px;
                border: 1px solid #45475a; border-radius: 3px; background: #313244;
            }
            QCheckBox::indicator:checked {
                background: #89b4fa; border-color: #89b4fa;
                image: url(none);
            }
            QLineEdit {
                background: #313244; border: 1px solid #45475a;
                border-radius: 4px; padding: 5px 8px; color: #cdd6f4;
            }
            QLineEdit:focus { border-color: #89b4fa; }
            QPushButton {
                background: #313244; border: 1px solid #45475a;
                border-radius: 4px; padding: 6px 14px; color: #cdd6f4;
            }
            QPushButton:hover { background: #45475a; border-color: #89b4fa; }
            QPushButton:disabled { color: #6c7086; border-color: #313244; }
            QPushButton#convert_btn {
                background: #89b4fa; color: #1e1e2e; font-weight: bold; border: none;
            }
            QPushButton#convert_btn:hover   { background: #b4befe; }
            QPushButton#convert_btn:disabled { background: #313244; color: #6c7086; }
            QPushButton#repath_only_btn {
                background: #a6e3a1; color: #1e1e2e; font-weight: bold; border: none;
            }
            QPushButton#repath_only_btn:hover    { background: #cbf0c8; }
            QPushButton#repath_only_btn:disabled { background: #313244; color: #6c7086; }
            QPushButton#undo_repath_btn {
                background: #fab387; color: #1e1e2e; font-weight: bold; border: none;
            }
            QPushButton#undo_repath_btn:hover    { background: #fcd5b3; }
            QPushButton#undo_repath_btn:disabled { background: #313244; color: #6c7086; }
            QTableWidget {
                background: #181825; border: 1px solid #45475a;
                border-radius: 4px; gridline-color: #313244; color: #cdd6f4;
            }
            QTableWidget::item:alternate { background: #1e1e2e; }
            QHeaderView::section {
                background: #313244; border: none;
                border-right: 1px solid #45475a;
                padding: 4px 8px; color: #89b4fa; font-weight: bold;
            }
            QProgressBar {
                background: #313244; border: 1px solid #45475a;
                border-radius: 4px; height: 18px;
                text-align: center; color: #1e1e2e;
            }
            QProgressBar::chunk { background: #89b4fa; border-radius: 3px; }
            QPlainTextEdit {
                background: #181825; border: 1px solid #45475a;
                border-radius: 4px; color: #a6e3a1;
                font-family: Consolas, monospace; font-size: 12px;
            }
            QLabel#repath_status { color: #cba6f7; font-style: italic; }
            QScrollBar:vertical { background: #313244; width: 10px; }
            QScrollBar::handle:vertical { background: #45475a; border-radius: 4px; }
        """)

    # ── Browse helpers ────────────────────────────────────────────────────────

    def _browse_oiiotool(self):
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Select oiiotool.exe", "", "Executable (*.exe)"
        )
        if path:
            self.oiio_edit.setText(path)
            self._save_current_settings()

    def _browse_output(self):
        folder = QtWidgets.QFileDialog.getExistingDirectory(
            self, "Select Output Root Folder", self.out_edit.text()
        )
        if folder:
            self.out_edit.setText(folder)
            self._update_folder_preview()
            self._save_current_settings()

    # ── Scene scan ────────────────────────────────────────────────────────────

    def _scan_scene(self):
        self.log_box.clear()
        self._log("Scanning scene for .tx textures …")
        try:
            self.tx_paths = collect_tx_textures()
        except RuntimeError as e:
            QtWidgets.QMessageBox.critical(self, "Error", str(e))
            return

        if not self.tx_paths:
            self._log("No .tx textures found in the scene.")
            self.tex_count_lbl.setText("0 textures found.")
            self.convert_btn.setEnabled(False)
            return

        self._log(f"Found {len(self.tx_paths)} unique .tx texture(s).")
        self.tex_count_lbl.setText(f"{len(self.tx_paths)} texture(s) found.")

        self.tex_table.setRowCount(0)
        for path in self.tx_paths:
            row = self.tex_table.rowCount()
            self.tex_table.insertRow(row)
            self.tex_table.setItem(row, 0, QtWidgets.QTableWidgetItem(get_prefix(path)))
            self.tex_table.setItem(row, 1, QtWidgets.QTableWidgetItem(clean_basename(path) + ".png"))
            self.tex_table.setItem(row, 2, QtWidgets.QTableWidgetItem(path))

        self._update_folder_preview()
        self.convert_btn.setEnabled(True)

    def _update_folder_preview(self):
        if not self.tx_paths or not self.out_edit.text():
            self.folder_preview_lbl.setText("")
            return
        groups   = group_by_prefix(self.tx_paths)
        root     = self.out_edit.text()
        previews = []
        for prefix, paths in list(groups.items())[:6]:
            previews.append(
                f"  📁 {root}\\{prefix}\\"
                f"  ({len(paths)} texture{'s' if len(paths) > 1 else ''})"
            )
        if len(groups) > 6:
            previews.append(f"  … and {len(groups) - 6} more subfolders")
        self.folder_preview_lbl.setText(
            "Folder structure preview:\n" + "\n".join(previews)
        )

    # ── Conversion ────────────────────────────────────────────────────────────

    def _start_conversion(self):
        oiiotool = self.oiio_edit.text().strip()
        if not oiiotool or not os.path.isfile(oiiotool):
            QtWidgets.QMessageBox.warning(
                self, "Missing oiiotool", "Please specify a valid path to oiiotool.exe."
            )
            return
        root = self.out_edit.text().strip()
        if not root:
            QtWidgets.QMessageBox.warning(
                self, "No Output Folder", "Please choose an output root folder."
            )
            return
        if not self.tx_paths:
            QtWidgets.QMessageBox.information(self, "Nothing to Convert", "Scan the scene first.")
            return

        self._save_current_settings()
        self.log_box.clear()
        self.progress_bar.setMaximum(len(self.tx_paths))
        self.progress_bar.setValue(0)
        self.convert_btn.setEnabled(False)
        self.cancel_btn.setEnabled(True)
        self.scan_btn.setEnabled(False)
        self.repath_only_btn.setEnabled(False)
        self.repath_status_lbl.setText("")

        self.worker = ConversionWorker(self.tx_paths, root, oiiotool)
        self.worker.progress.connect(self._on_progress)
        self.worker.log_line.connect(self._log)
        self.worker.finished_sig.connect(self._on_conversion_finished)
        self.worker.start()

    def _cancel_conversion(self):
        if self.worker:
            self.worker.cancel()
        self._log("Cancelling …")

    def _on_progress(self, current, total, msg):
        self.progress_bar.setValue(current)
        self._log(f"[{current}/{total}] {msg}")

    def _on_conversion_finished(self, success, summary, tx_to_png_map):
        self._log("\n" + summary)
        self.convert_btn.setEnabled(True)
        self.cancel_btn.setEnabled(False)
        self.scan_btn.setEnabled(True)

        if tx_to_png_map:
            self._last_map = tx_to_png_map
            self.repath_only_btn.setEnabled(True)

        if success and self.repath_chk.isChecked() and tx_to_png_map:
            self._log("\n── Auto-repathing scene materials …")
            self._do_repath(tx_to_png_map)
        else:
            QtWidgets.QMessageBox.information(self, "Conversion Complete", summary)

    # ── Repath ───────────────────────────────────────────────────────────────

    def _do_repath(self, tx_to_png_map):
        """Execute the repath on the main thread and report results."""
        try:
            repathed, not_found, errors = repath_scene_materials(
                tx_to_png_map, log_fn=self._log
            )
        except Exception as exc:
            self._log(f"[REPATH-FATAL]  {exc}")
            self.repath_status_lbl.setText(f"⚠ Repath failed: {exc}")
            return

        status = (
            f"✔ Repath complete — {repathed} node(s) updated"
            + (f", {not_found} PNG(s) not yet on disk" if not_found else "")
            + (f", {errors} error(s)" if errors else "")
            + "  |  Ctrl+Z to undo"
        )
        self._log("\n" + status)
        self.repath_status_lbl.setText(status)
        self.undo_repath_btn.setEnabled(True)

        QtWidgets.QMessageBox.information(
            self, "Done",
            f"Conversion + repath complete.\n\n{status}"
        )

    def _repath_only(self):
        """Repath using the map from the last conversion run."""
        if not self._last_map:
            QtWidgets.QMessageBox.information(
                self, "No Map Available",
                "Run a conversion first so the plugin knows where the PNGs are."
            )
            return
        self._log("\n── Manual repath (no conversion) …")
        self.repath_status_lbl.setText("Re-pathing …")
        self._do_repath(self._last_map)

    def _undo_repath(self):
        """Fire a single 3ds Max Undo to reverse the repath."""
        if not PYMXS_AVAILABLE:
            QtWidgets.QMessageBox.warning(self, "Error", "pymxs not available.")
            return
        try:
            rt.execute("max undo")
            self._log("[UNDO]  Repath undone via 3ds Max Undo.")
            self.repath_status_lbl.setText("Repath undone.")
            self.undo_repath_btn.setEnabled(False)
        except Exception as exc:
            self._log(f"[UNDO-ERR]  {exc}")

    # ── Log helper ────────────────────────────────────────────────────────────

    def _log(self, text):
        self.log_box.appendPlainText(text)
        self.log_box.verticalScrollBar().setValue(
            self.log_box.verticalScrollBar().maximum()
        )


# ─────────────────────────────────────────────────────────────────────────────
# Entry point  (called by the MAXScript macroscript on each toolbar click)
# ─────────────────────────────────────────────────────────────────────────────

def run():
    """Open the dialog, or bring it to front if already open."""
    global _DIALOG_INSTANCE

    if _DIALOG_INSTANCE is not None:
        try:
            _DIALOG_INSTANCE.show()
            _DIALOG_INSTANCE.raise_()
            _DIALOG_INSTANCE.activateWindow()
            return _DIALOG_INSTANCE
        except RuntimeError:
            _DIALOG_INSTANCE = None

    parent = None
    try:
        import MaxPlus as _MP
        parent = _MP.GetQMaxMainWindow()
    except Exception:
        pass

    _DIALOG_INSTANCE = TxConverterDialog(parent)
    _DIALOG_INSTANCE.show()
    _DIALOG_INSTANCE.raise_()
    _DIALOG_INSTANCE.activateWindow()
    return _DIALOG_INSTANCE


if __name__ == "__main__":
    run()
