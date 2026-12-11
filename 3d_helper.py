# -*- coding: utf-8 -*-
import sys
import os
import re
import json
import shutil
import zipfile
import subprocess
from pathlib import Path

import trimesh
import numpy as np

ORCA_EXE = Path(r"C:\Program Files\OrcaSlicer\orca-slicer.exe")
PROFILES = ORCA_EXE.parent / "resources" / "profiles"
WORK = Path(r"C:\temp_orca")
MACHINE_NAME = "Flashforge Adventurer 5M 0.4 Nozzle"
VENDOR_DIRS = ["Flashforge", "OrcaFilamentLibrary"]


# ====================== ПРОФИЛИ ORCASLICER ======================
def _read_json(path):
    return json.loads(Path(path).read_text(encoding="utf-8-sig"))


def profile_roots():
    roots = [ORCA_EXE.parent / "resources" / "profiles",
             ORCA_EXE.parent / "profiles"]
    for env in ("APPDATA", "LOCALAPPDATA"):
        v = os.environ.get(env)
        if v:
            roots.append(Path(v) / "OrcaSlicer" / "system")
    return [r for r in roots if r.exists()]


def _add_dir(idx, folder):
    for p in folder.rglob("*.json"):
        try:
            d = _read_json(p)
        except Exception:
            continue
        if isinstance(d, dict) and "name" in d:
            idx.setdefault(d["name"], d)


def build_index(full=False):
    """Профили OrcaSlicer: имя -> настройки. full=True читает вообще всё."""
    idx = {}
    roots = profile_roots()
    extra = []
    appdata = os.environ.get("APPDATA")
    if appdata and (Path(appdata) / "OrcaSlicer").exists():
        extra.append(Path(appdata) / "OrcaSlicer")
    if full:
        for root in roots + extra:
            _add_dir(idx, root)
    else:
        for root in roots:
            for sub in root.iterdir():
                if sub.is_dir() and sub.name.lower() in \
                        [v.lower() for v in VENDOR_DIRS]:
                    _add_dir(idx, sub)
    if not idx:
        for root in roots:
            _add_dir(idx, root)
    if not idx:
        info = []
        for root in roots:
            names = [x.name for x in root.iterdir()][:15]
            info.append(str(root) + " -> " + ", ".join(names))
        raise RuntimeError(
            "Не найдены профили OrcaSlicer. Проверенные папки: " +
            (" | ".join(info) if info else "ни одной не существует"))
    return idx


def flatten(preset, idx):
    """Склеивает цепочку inherits в один полный профиль."""
    chain, cur, seen = [], preset, set()
    while cur:
        chain.append(cur)
        parent = cur.get("inherits")
        if not parent or parent in seen:
            break
        seen.add(parent)
        cur = idx.get(parent)
    res = {}
    for c in reversed(chain):
        res.update(c)
    res.pop("inherits", None)
    return res


def describe_roots():
    out = []
    for root in profile_roots():
        try:
            names = [x.name for x in root.iterdir()]
        except Exception:
            names = []
        out.append(str(root) + " -> " + ", ".join(names[:20]))
    appdata = os.environ.get("APPDATA")
    if appdata:
        d = Path(appdata) / "OrcaSlicer"
        if d.exists():
            out.append(str(d) + " -> " + ", ".join(x.name for x in d.iterdir()))
    return "ПАПКИ: " + " | ".join(out)


def find_machine(idx):
    def norm(s):
        return re.sub(r"[^a-z0-9.]", "", s.lower())

    want = norm(MACHINE_NAME)
    for name, d in idx.items():
        if norm(name) == want and d.get("type") not in (
                "filament", "process", "machine_model"):
            return d
    # нечёткий поиск: Adventurer 5M, сопло 0.4, не Pro
    cands = []
    for name, d in idx.items():
        n = norm(name)
        if d.get("type") not in ("filament", "process", "machine_model") \
                and "5m" in n and "0.4" in n \
                and "adventurer" in n and "pro" not in n:
            cands.append((len(name), name, d))
    if cands:
        cands.sort(key=lambda x: x[0])
        return cands[0][2]
    similar = [n for n in idx if "5m" in n.lower() or "adventurer" in n.lower()]
    raise RuntimeError("Не найден профиль принтера Adventurer 5M 0.4. "
                       "Похожие профили: " + "; ".join(similar[:15]) +
                       " | всего профилей прочитано: " + str(len(idx)))


BAD_WORDS = ("cf", "carbon", "silk", "matte", "metal", "wood", "glow",
             "tough", "aero", "support", "+", "high speed", "hs", "marble")


def find_filament(idx, kind):
    best, best_score = None, -999
    for name, d in idx.items():
        if d.get("type") != "filament":
            continue
        if not re.search(r"\b" + kind + r"\b", name, re.I):
            continue
        low = name.lower()
        score = 0
        if "adventurer 5m" in low or "ad5m" in low:
            score += 4
        if "flashforge" in low:
            score += 2
        if "0.4" in low:
            score += 1
        if d.get("instantiation") == "false":
            score -= 5
        score -= 3 * sum(1 for w in BAD_WORDS if w in low)
        score -= len(name) / 1000.0
        if score > best_score:
            best, best_score = d, score
    if best is None:
        raise RuntimeError("Не найден системный профиль филамента " + kind)
    return best


def _norm(value, base_value):
    if isinstance(value, (list, tuple)):
        return [str(x) for x in value]
    if isinstance(value, bool):
        value = "1" if value else "0"
    value = str(value)
    if isinstance(base_value, list):
        return [value]
    return value


def overlay(base, overrides):
    res = dict(base)
    for k, v in (overrides or {}).items():
        if k in ("name", "type", "from", "inherits"):
            continue
        res[k] = _norm(v, base.get(k))
    return res


def prepare_presets(kind, process_over, filament_over):
    idx = build_index()
    try:
        machine = flatten(find_machine(idx), idx)
    except RuntimeError:
        idx = build_index(full=True)
        try:
            machine = flatten(find_machine(idx), idx)
        except RuntimeError as e:
            raise RuntimeError(str(e) + " | " + describe_roots())

    # Переносим настройки подключения к принтеру (кнопка "Печать"):
    # если в найденном профиле их нет, берём из любого профиля 5M, где есть
    if not machine.get("print_host"):
        try:
            full = build_index(full=True)
            for n, d in full.items():
                if d.get("type") in ("filament", "process", "machine_model"):
                    continue
                low = n.lower()
                if ("5m" in low or "adventurer" in low) \
                        and d.get("print_host"):
                    for k, v in d.items():
                        if k.startswith(("printhost", "print_host")) or k in (
                                "host_type", "flashforge_serial_number",
                                "bbl_use_printhost"):
                            machine[k] = v
                    break
        except Exception:
            pass

    process = None
    proc_name = machine.get("default_print_profile")
    if proc_name in idx:
        process = flatten(idx[proc_name], idx)
    else:
        best, best_score = None, 0
        for n, d in idx.items():
            low = n.lower()
            if d.get("type") != "process":
                continue
            if not ("5m" in low or "ad5m" in low):
                continue
            score = 1
            if "0.20mm" in low:
                score += 3
            if "standard" in low:
                score += 2
            if "0.4" in low:
                score += 1
            if re.search(r"5m\s*pro", low):
                score -= 4
            score -= len(n) / 1000.0
            if score > best_score:
                best, best_score = d, score
        if best is not None:
            process = flatten(best, idx)
    if process is None:
        # нет базового профиля - Orca сама подставит значения по умолчанию
        process = {"type": "process"}

    try:
        filament = flatten(find_filament(idx, kind), idx)
    except RuntimeError:
        filament = {"type": "filament", "filament_type": [kind]}
    process = overlay(process, process_over)
    filament = overlay(filament, filament_over)

    process["compatible_printers"] = []
    process["compatible_printers_condition"] = ""
    filament["compatible_printers"] = []
    filament["compatible_printers_condition"] = ""
    filament["compatible_prints"] = []
    filament["compatible_prints_condition"] = ""

    process["name"] = "auto_process"
    process["from"] = "User"
    filament["name"] = "auto_filament"
    filament["from"] = "User"
    filament.pop("filament_settings_id", None)
    machine["name"] = "auto_machine"
    machine["from"] = "User"
    # Orca определяет тип пресета по полю "type" - задаём явно
    machine["type"] = "machine"
    machine["instantiation"] = "true"
    machine.setdefault("printer_technology", "FFF")
    process["type"] = "process"
    process["instantiation"] = "true"
    filament["type"] = "filament"
    filament["instantiation"] = "true"
    return machine, process, filament


# ====================== ЗАПУСК ORCASLICER ======================
def _decode(b):
    for enc in ("utf-8", "cp866", "cp1251"):
        try:
            return b.decode(enc)
        except Exception:
            pass
    return b.decode("utf-8", errors="replace")


def _run(cmd, log):
    r = subprocess.run(cmd, cwd=str(WORK), capture_output=True, timeout=900,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    text = ("CMD: " + " ".join('"%s"' % c for c in cmd) +
            "\nCODE: %s\nSTDOUT:\n%s\nSTDERR:\n%s\n\n" %
            (r.returncode, _decode(r.stdout), _decode(r.stderr)))
    with open(log, "a", encoding="utf-8") as f:
        f.write(text)
    return r.returncode


def _find_gcode(out_dir):
    gcodes = sorted(out_dir.rglob("*.gcode"))
    if gcodes:
        return gcodes[0]
    for z in sorted(out_dir.rglob("*.3mf")):
        try:
            with zipfile.ZipFile(z) as zf:
                for n in zf.namelist():
                    if n.lower().endswith(".gcode"):
                        target = out_dir / "from_3mf.gcode"
                        target.write_bytes(zf.read(n))
                        return target
        except zipfile.BadZipFile:
            pass
    return None


def slice_with_orca(stl_src, kind, process_over, filament_over):
    """Возвращает путь к готовому G-code (во временной папке)."""
    if not ORCA_EXE.exists():
        raise RuntimeError("Нет файла " + str(ORCA_EXE))

    WORK.mkdir(parents=True, exist_ok=True)
    # OrcaSlicer ищет папку "system" рядом - создаём пустые, чтобы не падал
    for d in (WORK / "system", WORK / "user",
              WORK / "data" / "system", WORK / "data" / "user"):
        d.mkdir(parents=True, exist_ok=True)
    out_dir = WORK / "out"
    log = WORK / "orca_log.txt"
    if log.exists():
        log.unlink()

    stl = WORK / "model.stl"
    shutil.copyfile(stl_src, stl)

    machine, process, filament = prepare_presets(kind, process_over,
                                                 filament_over)
    mj = WORK / "machine.json"
    pj = WORK / "process.json"
    fj = WORK / "filament.json"
    for path, data in ((mj, machine), (pj, process), (fj, filament)):
        path.write_text(json.dumps(data, ensure_ascii=True, indent=2),
                        encoding="utf-8")

    base = [str(ORCA_EXE), str(stl),
            "--load-settings", "%s;%s" % (mj, pj),
            "--load-filaments", str(fj)]

    data = str(WORK / "data")
    attempts = [
        ["--arrange=1", "--slice=1", "--outputdir", str(out_dir)],
        ["--datadir", data, "--arrange=1", "--slice=1",
         "--outputdir", str(out_dir)],
        ["--arrange=1", "--slice=0", "--outputdir", str(out_dir)],
        ["--arrange=1", "--slice=1", "--export-3mf",
         "result.gcode.3mf", "--outputdir", str(out_dir)],
        ["--slice=1", "--outputdir", str(out_dir)],
    ]
    for extra in attempts:
        if out_dir.exists():
            shutil.rmtree(out_dir, ignore_errors=True)
        out_dir.mkdir(parents=True, exist_ok=True)
        _run(base + extra, log)
        gcode = _find_gcode(out_dir)
        if gcode:
            # дополнительно: проект .3mf, чтобы открыть в OrcaSlicer и
            # нажать "Печать" (не критично, если не получится)
            try:
                proj = WORK / "project"
                if proj.exists():
                    shutil.rmtree(proj, ignore_errors=True)
                proj.mkdir(parents=True, exist_ok=True)
                if "--export-3mf" in extra:
                    ex2 = [str(proj) if x == str(out_dir) else x
                           for x in extra]
                else:
                    ex2 = [str(proj) if x == str(out_dir) else x
                           for x in extra] + \
                          ["--export-3mf", "project.3mf"]
                _run(base + ex2, log)
            except Exception:
                pass
            return gcode

    _run(base + attempts[0] + ["--debug", "4"], log)
    raise RuntimeError("OrcaSlicer не выдал G-code. Лог: " + str(log))


_TR = {"а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e",
       "ё": "e", "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k",
       "л": "l", "м": "m", "н": "n", "о": "o", "п": "p", "р": "r",
       "с": "s", "т": "t", "у": "u", "ф": "f", "х": "h", "ц": "ts",
       "ч": "ch", "ш": "sh", "щ": "sch", "ъ": "", "ы": "y", "ь": "",
       "э": "e", "ю": "yu", "я": "ya"}


def latin_name(filepath):
    """Имя модели латиницей: ангел.stl -> angel (без русских букв)."""
    stem = os.path.splitext(os.path.basename(filepath))[0].lower()
    out = "".join(_TR.get(ch, ch) for ch in stem)
    out = re.sub(r"[^a-z0-9]+", "_", out).strip("_")
    return out or "model"


def repair_mesh(mesh, filepath):
    """Пробует починить дыры и перевёрнутые грани.
    Возвращает (путь_к_STL_для_нарезки, починено_ли)."""
    try:
        if mesh.is_watertight:
            return filepath, False
        m = mesh.copy()
        trimesh.repair.fix_winding(m)
        trimesh.repair.fix_inversion(m)
        trimesh.repair.fix_normals(m)
        m.merge_vertices()
        m.fill_holes()
        if m.is_watertight:
            WORK.mkdir(parents=True, exist_ok=True)
            out = WORK / "repaired.stl"
            m.export(str(out))
            return str(out), True
    except Exception:
        pass
    return filepath, False


def safe_copy(src, dst):
    """Копирует файл; если старый файл занят (открыт в слайсере) -
    сохраняет под новым именем с номером. Возвращает итоговый путь."""
    base, ext = os.path.splitext(dst)
    candidate = dst
    for i in range(2, 50):
        try:
            shutil.copyfile(src, candidate)
            return candidate
        except PermissionError:
            candidate = "%s_%d%s" % (base, i, ext)
    raise PermissionError("Не удалось сохранить файл: " + dst)


def show_log_tail(n=25):
    log = WORK / "orca_log.txt"
    if log.exists():
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
        print("\n--- конец лога (" + str(log) + ") ---")
        print("\n".join(lines[-n:]))


# ====================== ОСНОВНАЯ ПРОГРАММА ======================
def full_auto_slice(filepath):
    print("=" * 60)
    print("ПОЛНЫЙ АВТОМАТ: НАРЕЗКА БЕЗ РУЧНОГО ВВОДА")
    print("=" * 60)

    filename = os.path.basename(filepath)
    print("\nЗагрузка: " + filename)

    try:
        mesh = trimesh.load(filepath, force='mesh')
    except Exception as e:
        print("\nОШИБКА загрузки модели: " + str(e))
        input("\nНажми Enter для выхода...")
        return

    dims = mesh.extents
    normals = mesh.face_normals
    overhang_faces = np.sum((normals[:, 2] < 0) & (normals[:, 2] > -0.707))
    overhang_percent = (overhang_faces / len(normals)) * 100

    is_articulated = False
    try:
        components = mesh.split(only_watertight=False)
        if len(components) > 5:
            is_articulated = True
    except Exception:
        pass

    print("\nРазмеры: %.1f x %.1f x %.1f мм" % (dims[0], dims[1], dims[2]))
    print("Нависания: %.1f%%" % overhang_percent)

    # --- проверки, чтобы скрипт был безопасен для любой детали ---
    if max(dims[0], dims[1]) > 220 or dims[2] > 220:
        print("\nВНИМАНИЕ: модель больше стола принтера (220x220x220 мм).")
        print("   Она может не поместиться - уменьши её в слайсере.")
    slice_path = filepath
    try:
        if not mesh.is_watertight:
            print("\nВ модели есть дыры или ошибки сетки - пробую починить...")
            slice_path, fixed = repair_mesh(mesh, filepath)
            if fixed:
                print("   Починено автоматически.")
            else:
                print("   Полностью починить не вышло. Нарезка пройдёт,")
                print("   OrcaSlicer исправит что сможет, но поверхность")
                print("   может быть неровной.")
    except Exception:
        pass

    print("\n" + "-" * 40)
    print("ВЫБЕРИ МАТЕРИАЛ ДЛЯ ПЕЧАТИ:")
    print("   1 - PETG (прочный)")
    print("   2 - PLA (простой)")
    print("-" * 40)

    choice = input("Введи цифру (1 или 2) и нажми Enter: ").strip()

    if choice == "2":
        material_name = "PLA"
        nozzle_temp = 210
        bed_temp = 60
    else:
        material_name = "PETG"
        nozzle_temp = 235 if not is_articulated else 225
        bed_temp = 80 if not is_articulated else 75

    layer_height = 0.16 if is_articulated else 0.20
    perimeters = 2 if is_articulated else 3
    infill = 15 if is_articulated else 20
    need_supports = overhang_percent > 15

    # --- подстройка под размер и назначение детали ---
    notes = []
    small = max(dims) <= 30
    base = max(min(dims[0], dims[1]), 0.1)
    tall_narrow = dims[2] > 40 and dims[2] > 3 * base
    strong = (material_name == "PETG") and not is_articulated
    if strong:
        perimeters = 4
        infill = 25
        notes.append("PETG: прочная деталь - 4 стенки, заполнение 25%")
    if small:
        layer_height = min(layer_height, 0.12)
        notes.append("мелкая деталь (до 30 мм): слой 0.12 мм")
    if tall_narrow:
        notes.append("высокая и узкая деталь: добавлена кайма (brim)")
    if need_supports:
        notes.append("есть нависания: включены поддержки")

    process_over = {
        "layer_height": layer_height,
        "initial_layer_print_height": 0.24,
        "wall_loops": perimeters,
        "sparse_infill_density": "%d%%" % infill,
        "enable_support": 1 if need_supports else 0,
        "support_type": "tree(auto)" if need_supports else "normal(auto)",
    }
    if tall_narrow:
        process_over["brim_type"] = "outer_only"
        process_over["brim_width"] = 5
    if is_articulated:
        process_over["support_top_z_distance"] = 0.4
        process_over["xy_hole_compensation"] = 0.15

    filament_over = {
        "nozzle_temperature": [nozzle_temp],
        "nozzle_temperature_initial_layer": [nozzle_temp],
        "hot_plate_temp": [bed_temp],
        "hot_plate_temp_initial_layer": [bed_temp],
        "textured_plate_temp": [bed_temp],
        "textured_plate_temp_initial_layer": [bed_temp],
        "cool_plate_temp": [bed_temp],
        "cool_plate_temp_initial_layer": [bed_temp],
        "eng_plate_temp": [bed_temp],
        "eng_plate_temp_initial_layer": [bed_temp],
    }

    if notes:
        print("\nНастройки под модель:")
        for n in notes:
            print("   - " + n)
    print("\nЗапускаю нарезку (подожди 10-60 секунд)...")

    try:
        try:
            temp_gcode = slice_with_orca(slice_path, material_name,
                                         process_over, filament_over)
        except RuntimeError:
            if not need_supports:
                raise
            print("\nДеревья-поддержки не получились, "
                  "пробую обычные поддержки...")
            process_over["support_type"] = "normal(auto)"
            temp_gcode = slice_with_orca(slice_path, material_name,
                                         process_over, filament_over)
        out_base = os.path.join(os.path.dirname(os.path.abspath(filepath)),
                                latin_name(filepath) + "_READY")
        final_gcode_path = out_base + ".gcode"
        final_gcode_path = safe_copy(temp_gcode, final_gcode_path)
        print("\nУСПЕХ! Файл для печати создан:\n   " + final_gcode_path)
        proj_src = WORK / "project" / "project.3mf"
        if not proj_src.exists():
            found = sorted((WORK / "project").rglob("*.3mf")) \
                if (WORK / "project").exists() else []
            proj_src = found[0] if found else None
        if proj_src:
            final_3mf = out_base + ".3mf"
            final_3mf = safe_copy(proj_src, final_3mf)
            print("\nДля отправки на принтер из OrcaSlicer открой этот файл\n"
                  "и нажми кнопку Печать:\n   " + final_3mf)
    except Exception as e:
        show_log_tail()
        print("\nОШИБКА: " + repr(e))

    print("\n" + "=" * 60)
    input("Нажми Enter для выхода...")


if __name__ == "__main__":
    if len(sys.argv) > 1:
        full_auto_slice(sys.argv[1])
    else:
        print("Перетащи STL файл на analyze.bat")
        input("Нажми Enter...")