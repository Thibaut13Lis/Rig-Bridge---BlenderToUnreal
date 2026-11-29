"""Editor UI for Universal Rig Bridge.

Adds **Tools > Universal Rig Bridge** entries and drives the importer, so a
package can be imported without typing Python.  Everything here is editor-side
glue: reading, validation and asset creation stay in ``urb_importer`` and
``urb_verify``.

The Unreal editor does not expose a file picker to Python (no
``EditorDialogLibrary``, no Slate bindings), so the dialogs use the Windows
common dialog through ``comdlg32`` and ``tkinter``; both ship with the bundled
interpreter.  Asset work is not started until the user confirms.
"""

from __future__ import annotations

import os
import traceback

try:  # Guarded so the module can be imported for linting outside the editor.
    import unreal
except ImportError:  # pragma: no cover
    unreal = None

MENU_OWNER = "UniversalRigBridge"
SECTION_NAME = "URB.Main"
TITLE = "Universal Rig Bridge"
DEFAULT_DESTINATION = "/Game/UniversalRigBridge"
PACKAGE_EXTENSION = "urb"


# ----------------------------------------------------------------- dialogs


def _active_window():
    """Handle of the editor window, so dialogs are modal to it."""
    import ctypes

    try:
        return ctypes.windll.user32.GetActiveWindow()
    except Exception:  # noqa: BLE001
        return None


def pick_package_file(title=TITLE):
    """Ask for a .urb file with the Windows common dialog.

    ``tkinter`` is avoided here because its file dialog does not filter
    extensions as reliably and cannot start in the last-used folder.
    """
    import ctypes
    from ctypes import wintypes

    class OPENFILENAMEW(ctypes.Structure):
        _fields_ = [
            ("lStructSize", wintypes.DWORD),
            ("hwndOwner", wintypes.HWND),
            ("hInstance", wintypes.HINSTANCE),
            ("lpstrFilter", wintypes.LPCWSTR),
            ("lpstrCustomFilter", wintypes.LPWSTR),
            ("nMaxCustFilter", wintypes.DWORD),
            ("nFilterIndex", wintypes.DWORD),
            ("lpstrFile", wintypes.LPWSTR),
            ("nMaxFile", wintypes.DWORD),
            ("lpstrFileTitle", wintypes.LPWSTR),
            ("nMaxFileTitle", wintypes.DWORD),
            ("lpstrInitialDir", wintypes.LPCWSTR),
            ("lpstrTitle", wintypes.LPCWSTR),
            ("Flags", wintypes.DWORD),
            ("nFileOffset", wintypes.WORD),
            ("nFileExtension", wintypes.WORD),
            ("lpstrDefExt", wintypes.LPCWSTR),
            ("lCustData", wintypes.LPARAM),
            ("lpfnHook", wintypes.LPVOID),
            ("lpTemplateName", wintypes.LPCWSTR),
            ("pvReserved", wintypes.LPVOID),
            ("dwReserved", wintypes.DWORD),
            ("FlagsEx", wintypes.DWORD),
        ]

    OFN_EXPLORER = 0x00080000
    OFN_FILEMUSTEXIST = 0x00001000
    OFN_PATHMUSTEXIST = 0x00000800

    buffer = ctypes.create_unicode_buffer(4096)
    dialog = OPENFILENAMEW()
    dialog.lStructSize = ctypes.sizeof(OPENFILENAMEW)
    dialog.hwndOwner = _active_window()
    dialog.lpstrFilter = (
        f"Universal Rig Bridge (*.{PACKAGE_EXTENSION})\0*.{PACKAGE_EXTENSION}\0"
        "All files (*.*)\0*.*\0\0"
    )
    dialog.nFilterIndex = 1
    dialog.lpstrFile = ctypes.cast(buffer, wintypes.LPWSTR)
    dialog.nMaxFile = 4096
    dialog.lpstrTitle = title
    dialog.lpstrDefExt = PACKAGE_EXTENSION
    dialog.Flags = OFN_EXPLORER | OFN_FILEMUSTEXIST | OFN_PATHMUSTEXIST
    if not ctypes.windll.comdlg32.GetOpenFileNameW(ctypes.byref(dialog)):
        return ""
    return buffer.value


def _locate_tcl():
    """Point Tcl/Tk at the engine's bundled scripts before ``tkinter`` loads.

    The editor's interpreter reports a *relative* ``sys.prefix``
    (``../../../Engine/Binaries/ThirdParty/Python3/Win64``), so Tk looks for its
    script library relative to the process working directory and fails with
    "Can't find a usable init.tcl" whenever the editor was not started from that
    folder.  Resolving the real path removes that dependency.
    """
    import glob
    import os
    import sys

    candidates = []
    try:
        import _tkinter

        candidates.append(os.path.dirname(os.path.dirname(_tkinter.__file__)))
    except Exception:  # noqa: BLE001
        pass
    if sys.executable:
        candidates.append(os.path.dirname(sys.executable))
    for base in candidates:
        tcl_dirs = sorted(
            path
            for path in glob.glob(os.path.join(base, "tcl", "tcl[0-9]*"))
            if os.path.isdir(path)
        )
        tk_dirs = sorted(
            path
            for path in glob.glob(os.path.join(base, "tcl", "tk[0-9]*"))
            if os.path.isdir(path)
        )
        if tcl_dirs and tk_dirs:
            os.environ["TCL_LIBRARY"] = tcl_dirs[-1]
            os.environ["TK_LIBRARY"] = tk_dirs[-1]
            return True
    return False


def _tk_available():
    """True when a Tk window can actually be opened."""
    try:
        root = _tk_root()
        root.destroy()
        return True
    except Exception:  # noqa: BLE001
        return False


def _message_box(title, text, error=False):
    """Native message box, used when Tk is unusable."""
    import ctypes

    flags = 0x00000010 if error else 0x00000040  # MB_ICONERROR / MB_ICONINFORMATION
    flags |= 0x00040000  # MB_TOPMOST
    try:
        ctypes.windll.user32.MessageBoxW(
            _active_window() or None, str(text), str(title), flags
        )
    except Exception:  # noqa: BLE001
        if unreal is not None:
            (unreal.log_error if error else unreal.log)(f"[URB] {title}: {text}")


def _ask_yes_no(title, text):
    """Native Yes/No box; falls back to 'no' if it cannot be shown."""
    import ctypes

    flags = 0x00000004 | 0x00040000  # MB_YESNO | MB_TOPMOST
    try:
        return ctypes.windll.user32.MessageBoxW(
            _active_window() or None, str(text), str(title), flags
        ) == 6  # IDYES
    except Exception:  # noqa: BLE001
        return False


def _tk_root():
    import tkinter

    root = tkinter.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    return root


try:  # Anchor Tcl at import time, so no window can fail on a relative prefix.
    _locate_tcl()
except Exception:  # noqa: BLE001 - a missing Tk only disables the review window
    pass


# ------------------------------------------------------------ package info


def package_summary(package_path):
    """Human-readable description of a package, or an error message."""
    import urb_importer

    package = urb_importer.read_package(package_path)
    manifest = package.manifest
    skeletons = package.skeleton.get("skeletons", [])
    lines = [
        f"Package:        {package.package_name}",
        f"File:           {package_path}",
        f"Exporter:       {manifest.get('exporter', '?')} {manifest.get('exporter_version', '')}",
        f"Blender:        {manifest.get('blender_version', '?')}",
        f"Target engine:  {manifest.get('target_unreal_version', '?')}",
        f"Coordinates:    {manifest.get('coordinate_system', '?')} "
        f"(unit scale {manifest.get('unit_scale', '?')})",
        "",
        f"Skeletons ({len(skeletons)}):",
    ]
    for record in skeletons:
        lines.append(f"  {record.get('armature', '?')}: {record.get('bone_count', '?')} bones")
    lines.append("")
    lines.append(f"Meshes ({len(package.mesh_entries)}):")
    for entry in package.mesh_entries:
        lines.append(f"  {os.path.basename(entry)}")
    lines.append("")
    lines.append(f"Animations ({len(package.animations)}):")
    for animation in package.animations:
        root = animation.root_motion_bone or "-"
        lines.append(
            f"  {animation.name}: {len(animation.samples)} keys, "
            f"{animation.fps:g} fps, {animation.duration_seconds:.3f}s, root {root}"
        )
    issues = _validation_issues(package)
    if issues:
        lines.append("")
        lines.append(f"Validation ({len(issues)} issue(s)):")
        lines.extend(f"  {issue}" for issue in issues)
    else:
        lines.append("")
        lines.append("Validation: no structural problems found.")
    return "\n".join(lines)


def _validation_issues(package):
    """Purely structural checks the importer relies on."""
    import urb_importer

    issues = []
    if not package.animations:
        issues.append("YELLOW no animations in the package")
    if not package.mesh_entries:
        issues.append("YELLOW no mesh payload; import needs an existing skeletal mesh")
    skeleton_bones = {}
    for record in package.skeleton.get("skeletons", []):
        bones = record.get("bones") or []
        skeleton_bones[record.get("armature", "")] = {
            bone.get("name", "") for bone in bones
        }
    for animation in package.animations:
        if not animation.samples:
            issues.append(f"RED '{animation.name}' has no samples")
            continue
        if animation.sparse_bones:
            issues.append(
                f"YELLOW '{animation.name}' samples do not cover every bone"
            )
        rig = animation.armature
        if rig and rig in skeleton_bones:
            missing = [
                bone for bone in animation.bone_order if bone not in skeleton_bones[rig]
            ]
            if missing:
                issues.append(
                    f"YELLOW '{animation.name}' animates bones absent from '{rig}': "
                    f"{', '.join(missing[:5])}"
                )
            if len(animation.bone_order) != len(set(animation.bone_order)):
                issues.append(f"RED '{animation.name}' repeats a bone name")
    if not skeleton_bones or not any(skeleton_bones.values()):
        issues.append("RED skeleton.json lists no bones")
    else:
        for rig, bones in skeleton_bones.items():
            if rig == "":
                continue
            records = next(
                (
                    record
                    for record in package.skeleton.get("skeletons", [])
                    if record.get("armature") == rig
                ),
                {},
            )
            for bone in records.get("bones", []):
                parent = bone.get("parent", "")
                if parent and parent not in bones:
                    issues.append(f"RED bone '{bone.get('name')}' has missing parent '{parent}'")
    return issues


def show_summary(package_path):
    """Read-only inspector window."""
    try:
        body = package_summary(package_path)
    except Exception as error:  # noqa: BLE001
        body = f"Could not read the package:\n\n{error}"

    if not _tk_available():
        _message_box(f"{TITLE} - Package", body)
        return

    import tkinter
    from tkinter import scrolledtext

    root = _tk_root()
    root.title(f"{TITLE} - Package")
    root.geometry("820x600")
    text = scrolledtext.ScrolledText(root, wrap="word", font=("Consolas", 9))
    text.pack(fill="both", expand=True, padx=8, pady=8)
    text.insert("1.0", body)
    text.configure(state="disabled")
    window = {}
    tkinter.Button(root, text="Close", command=lambda: window["stop"](), width=12).pack(pady=(0, 8))
    _run_window(root, window)


# ------------------------------------------------------------------ tk pump

# ``root.mainloop()`` would own the editor's main thread: Slate stops ticking and
# the whole editor appears frozen.  Instead, windows are pumped from the editor's
# own post-tick callback, so Unreal stays responsive while a dialog is open.


def _run_window(root, state=None):
    """Show ``root`` and pump it from Slate until it is destroyed.

    ``state`` receives a ``stop`` callable so buttons can close the window
    without relying on a module-level list.
    """
    state = state if state is not None else {}

    if unreal is None:  # Outside the editor: a normal blocking loop is fine.
        root.mainloop()
        return

    holder = {"handle": None, "alive": True}

    def _stop():
        if not holder["alive"]:
            return
        holder["alive"] = False
        if holder["handle"] is not None:
            try:
                unreal.unregister_slate_post_tick_callback(holder["handle"])
            except Exception:  # noqa: BLE001
                pass
        try:
            root.destroy()
        except Exception:  # noqa: BLE001 - already gone
            pass

    def _pump(delta):
        if not holder["alive"]:
            return
        try:
            root.update()
            if not root.winfo_exists():
                _stop()
        except Exception:  # noqa: BLE001 - window closed while pumping
            _stop()

    state["stop"] = _stop
    root.protocol("WM_DELETE_WINDOW", _stop)
    holder["handle"] = unreal.register_slate_post_tick_callback(_pump)
def run_import(package_path, destination=DEFAULT_DESTINATION, replace=True, verify=True):
    """Import one package and return ``(ok, message)``.

    ``ok`` is False only on a real failure.  Assets skipped because they already
    exist (``replace=False``) are reported as skipped, not as an error.

    Kept free of dialog code so it can be called from tests and from the
    commandlet as well as from the menu.
    """
    import urb_importer

    package = urb_importer.read_package(package_path)
    result = urb_importer.import_package(package_path, destination, replace)
    expected = [animation.name for animation in package.animations]
    imported = list(result["animations"])
    skipped = [name for name in expected if name not in imported]

    lines = [
        f"Package '{os.path.basename(package_path)}' -> {destination}",
        f"Imported: {', '.join(imported) or 'none'}",
        f"Skeletons: {', '.join(result.get('skeletons', [])) or 'none'}",
    ]
    failed = []
    if skipped and not replace:
        lines.append(
            f"Skipped (already present, 'Replace existing' off): {', '.join(skipped)}"
        )
    elif skipped:
        lines.append(f"Not imported: {', '.join(skipped)}")
        failed = skipped

    verify_errors = []
    if verify and imported:
        import urb_verify

        for name in imported:
            animation = next((item for item in package.animations if item.name == name), None)
            if animation is None:
                continue
            mesh = urb_importer._find_skeletal_mesh(package, destination, animation.armature)
            if mesh is None:
                lines.append(f"  {name}: not verified (mesh not found)")
                continue
            try:
                report = urb_verify.verify(
                    mesh.get_path_name(), f"{destination}/{name}", package_path, name
                )
            except Exception as error:  # noqa: BLE001
                verify_errors.append(name)
                lines.append(f"  {name}: verification error: {error}")
                continue
            if report["ok"]:
                lines.append(
                    f"  {name}: OK ({report['worst_position_error_cm']:.2e} cm, "
                    f"{report['keys']} keys)"
                )
            else:
                verify_errors.append(name)
                lines.append(
                    f"  {name}: FAILED (worst {report['worst_position_error_cm']:.4f} cm "
                    f"at {report['worst_at']})"
                )

    ok = not failed and not verify_errors
    return ok, "\n".join(lines)


def show_import_dialog(package_path=""):
    """Review window: package path, details, destination, replace flag, Import.

    The window opens immediately and stays responsive.  The package path can be
    typed or chosen with **Browse**; that system dialog is modal, so it is only
    opened when the user asks for it.
    """
    path = package_path

    if not _tk_available():
        if not path:
            path = pick_package_file(f"{TITLE} - Select a package")
        if not path or not os.path.isfile(path):
            _message_box(TITLE, f"File not found:\n{path}", error=True)
            return
        try:
            info = package_summary(path)
        except Exception as error:  # noqa: BLE001
            info = f"Could not read the package:\n\n{error}"
        # No Tk: confirm with native boxes and use the default destination.
        preview = "\n".join(info.splitlines()[:14])
        if not _ask_yes_no(
            f"{TITLE} - Import",
            f"{preview}\n\nImport into {DEFAULT_DESTINATION}?",
        ):
            return
        try:
            ok, message = run_import(path, DEFAULT_DESTINATION, True)
        except Exception:  # noqa: BLE001
            ok, message = False, traceback.format_exc()
        _message_box(f"{TITLE} - Import", message, error=not ok)
        return

    import tkinter
    from tkinter import scrolledtext

    root = _tk_root()
    root.title(f"{TITLE} - Import")
    root.geometry("880x700")

    source = tkinter.StringVar(value=path)
    source_row = tkinter.Frame(root)
    source_row.pack(fill="x", padx=8, pady=(8, 2))
    tkinter.Label(source_row, text="Package").pack(side="left")
    tkinter.Entry(source_row, textvariable=source, width=78).pack(
        side="left", fill="x", expand=True, padx=6
    )

    text = scrolledtext.ScrolledText(root, height=24, wrap="word", font=("Consolas", 9))
    text.pack(fill="both", expand=True, padx=8, pady=(8, 4))
    text.configure(state="disabled")

    def refresh(*_args):
        candidate = source.get().strip().strip('"')
        if not candidate:
            body = "Choose a .urb package to see its contents."
            good = False
        elif not os.path.isfile(candidate):
            body = f"File not found:\n{candidate}"
            good = False
        else:
            try:
                body = package_summary(candidate)
                good = True
            except Exception as error:  # noqa: BLE001
                body = f"Could not read the package:\n\n{error}"
                good = False
        text.configure(state="normal")
        text.delete("1.0", "end")
        text.insert("1.0", body)
        text.configure(state="disabled")
        import_button.configure(state="normal" if good else "disabled")

    form = tkinter.Frame(root)
    form.pack(fill="x", padx=8)

    tkinter.Label(form, text="Destination").grid(row=0, column=0, sticky="w")
    destination = tkinter.StringVar(value=DEFAULT_DESTINATION)
    tkinter.Entry(form, textvariable=destination, width=64).grid(row=0, column=1, sticky="we", padx=6)
    replace = tkinter.BooleanVar(value=True)
    tkinter.Checkbutton(form, text="Replace existing assets", variable=replace).grid(
        row=1, column=0, columnspan=2, sticky="w"
    )
    form.columnconfigure(1, weight=1)

    status = tkinter.StringVar(value="")
    tkinter.Label(root, textvariable=status, anchor="w", fg="#404040", justify="left").pack(
        fill="x", padx=8
    )

    buttons = tkinter.Frame(root)
    buttons.pack(fill="x", padx=8, pady=8)

    window = {}

    def browse():
        chosen = pick_package_file(f"{TITLE} - Select a package")
        if chosen:
            source.set(chosen)
            refresh()

    def do_import():
        candidate = source.get().strip().strip('"')
        if not os.path.isfile(candidate):
            status.set(f"File not found:\n{candidate}")
            return
        target = destination.get().strip().rstrip("/") or DEFAULT_DESTINATION
        import_button.configure(state="disabled")
        status.set("Importing... the editor stays responsive.")
        root.update_idletasks()
        try:
            ok, message = run_import(candidate, target, bool(replace.get()))
        except Exception:  # noqa: BLE001
            ok, message = False, traceback.format_exc()
        if unreal is not None:
            (unreal.log if ok else unreal.log_error)(f"[URB] {message}")
        # Keep the result visible in the window and in the Output Log instead of
        # opening a modal Tk box, which would freeze the editor while it waits.
        summary = "\n".join(message.splitlines()[:6])
        status.set(("Done.\n" if ok else "Failed.\n") + summary)
        import_button.configure(state="normal")
        close_button.configure(text="Close")

    import_button = tkinter.Button(buttons, text="Import", command=do_import, width=14)
    import_button.pack(side="left")
    tkinter.Button(buttons, text="Browse...", command=browse, width=12).pack(
        side="left", padx=6
    )
    close_button = tkinter.Button(
        buttons, text="Cancel", command=lambda: window["stop"](), width=12
    )
    close_button.pack(side="left", padx=6)

    refresh()
    source.trace_add("write", lambda *_: refresh())
    _run_window(root, window)


def open_import():
    """Menu action: pick a package, then import it."""
    try:
        show_import_dialog()
    except Exception:  # noqa: BLE001
        detail = traceback.format_exc()
        if unreal is not None:
            unreal.log_error(f"[URB] import dialog failed:\n{detail}")
        _message_box(
            TITLE,
            "The package dialog could not open. The full error was written to the "
            f"Output Log.\n\n{detail.splitlines()[-1]}",
            error=True,
        )


def open_inspector():
    """Menu action: inspect a package without importing anything."""
    try:
        path = pick_package_file(f"{TITLE} - Inspect a package")
        if path:
            show_summary(path)
    except Exception:  # noqa: BLE001
        detail = traceback.format_exc()
        if unreal is not None:
            unreal.log_error(f"[URB] inspector failed:\n{detail}")
        _message_box(
            TITLE,
            f"The package inspector could not open.\n\n{detail.splitlines()[-1]}",
            error=True,
        )


# -------------------------------------------------------------------- menu


def _menu_script(function_name):
    return (
        "import unreal\n"
        "try:\n"
        "    import urb_tool\n"
        f"    urb_tool.{function_name}()\n"
        "except Exception:\n"
        "    import traceback\n"
        "    unreal.log_error(traceback.format_exc())\n"
    )


def _add_entry(menu, section, name, label, tool_tip, function_name):
    entry = unreal.ToolMenuEntry(
        name=name,
        type=unreal.MultiBlockType.MENU_ENTRY,
        insert_position=unreal.ToolMenuInsert("", unreal.ToolMenuInsertType.DEFAULT),
    )
    entry.set_label(label)
    entry.set_tool_tip(tool_tip)
    entry.set_string_command(
        unreal.ToolMenuStringCommandType.PYTHON, "", string=_menu_script(function_name)
    )
    menu.add_menu_entry(section, entry)


def register_menus():
    """Add Tools > Universal Rig Bridge. Safe to call twice."""
    if unreal is None:
        return False
    try:
        menus = unreal.ToolMenus.get()
        menu = menus.find_menu("LevelEditor.MainMenu.Tools")
        if menu is None:
            return False
        menus.unregister_owner_by_name(MENU_OWNER)
        menu = menus.find_menu("LevelEditor.MainMenu.Tools")
        menu.add_section(
            SECTION_NAME,
            unreal.Text(TITLE),
            "",
            unreal.ToolMenuInsertType.DEFAULT,
        )
        _add_entry(
            menu,
            SECTION_NAME,
            "URB.Import",
            "Import .urb Package...",
            "Choose a Universal Rig Bridge package and import its meshes and animations",
            "open_import",
        )
        _add_entry(
            menu,
            SECTION_NAME,
            "URB.Inspect",
            "Inspect .urb Package...",
            "Show the contents and validation report of a package without importing it",
            "open_inspector",
        )
        menus.refresh_all_widgets()
        return True
    except Exception:  # noqa: BLE001 - a missing menu must not break editor startup
        if unreal is not None:
            unreal.log_warning(f"[URB] menu registration failed:\n{traceback.format_exc()}")
        return False
