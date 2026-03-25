#!/usr/bin/env python3
"""
fix_apt_sources.py — Corrector de repositorios APT
====================================================
Problema que resuelve:
  1. Duplicados entre .list y .sources del mismo repositorio
  2. Archivos .bak/.save activos siendo leídos por APT
  3. Repos de terceros sin arch= / Architectures: (causan errores con i386)
  4. sources.list principal no vaciado tras modernize-sources

Flujo:
  - Lee /etc/apt/sources.list y /etc/apt/sources.list.d/*
  - Copia todo a ~/apt-sources-fix/ como área de trabajo
  - Analiza y corrige los problemas encontrados
  - Devuelve los archivos corregidos a su origen (con sudo)
  - Guarda backups en ~/apt-sources-backup/

Uso:
  sudo python3 fix_apt_sources.py [--dry-run] [--arch amd64] [--verbose]
"""

import os
import re
import sys
import shutil
import argparse
import subprocess
import hashlib
from pathlib import Path
from datetime import datetime
from collections import defaultdict

# ─────────────────────────────────────────────
# Colores ANSI
# ─────────────────────────────────────────────
R  = "\033[0;31m"
G  = "\033[0;32m"
Y  = "\033[1;33m"
C  = "\033[0;36m"
M  = "\033[0;35m"
B  = "\033[0;34m"
NC = "\033[0m"
BOLD = "\033[1m"

def info(msg):  print(f"{C}[INFO]{NC} {msg}")
def ok(msg):    print(f"{G}[OK]{NC}   {msg}")
def warn(msg):  print(f"{Y}[WARN]{NC} {msg}")
def err(msg):   print(f"{R}[ERR]{NC}  {msg}")
def step(msg):  print(f"\n{M}{'─'*60}{NC}\n{BOLD}{msg}{NC}")
def detail(msg, verbose): 
    if verbose: print(f"  {B}→{NC} {msg}")


# ─────────────────────────────────────────────
# Repositorios de terceros conocidos que NO
# soportan i386 — se añade Architectures: amd64
# ─────────────────────────────────────────────
NO_I386_PATTERNS = [
    r"packages\.mozilla\.org",
    r"brave-browser-apt",
    r"dl\.winehq\.org",
    r"packages\.sury\.org",
    r"dl\.google\.com",
    r"packages\.microsoft\.com",
    r"download\.docker\.com",
    r"apt\.postgresql\.org",
    r"apt\.releases\.hashicorp\.com",
    r"packages\.cloud\.google\.com",
    r"repo\.mongodb\.org",
    r"deb\.nodesource\.com",
    r"dl\.yarnpkg\.com",
    r"packagecloud\.io",
    r"download\.virtualbox\.org",
    r"apt\.kubernetes\.io",
    r"linux\.teamviewer\.com",
    r"packages\.ntop\.org",
    r"packages\.grafana\.com",
]

def is_no_i386_repo(uri: str) -> bool:
    return any(re.search(p, uri) for p in NO_I386_PATTERNS)


# ─────────────────────────────────────────────
# Extensiones que APT lee como fuentes activas
# ─────────────────────────────────────────────
ACTIVE_EXTENSIONS = {".list", ".sources"}
BACKUP_EXTENSIONS = {".bak", ".save", ".disabled", ".orig", ".old", ".backup"}


# ─────────────────────────────────────────────
# Parser de formato .list (una línea por repo)
# ─────────────────────────────────────────────
def parse_list_line(line: str):
    """Extrae (type, options_dict, uri, suite, components) de una línea .list."""
    line = line.strip()
    if not line or line.startswith("#"):
        return None
    m = re.match(
        r"^(deb(?:-src)?)\s+"
        r"(?:\[([^\]]*)\]\s+)?"
        r"(\S+)\s+"
        r"(\S+)"
        r"(.*)",
        line
    )
    if not m:
        return None
    pkg_type, opts_str, uri, suite, rest = m.groups()
    opts = {}
    if opts_str:
        for token in opts_str.split():
            if "=" in token:
                k, v = token.split("=", 1)
                opts[k.strip()] = v.strip()
    components = rest.strip().split() if rest.strip() else []
    return {"type": pkg_type, "opts": opts, "uri": uri,
            "suite": suite, "components": components}


def extract_uris_from_list(content: str) -> list:
    uris = []
    for line in content.splitlines():
        parsed = parse_list_line(line)
        if parsed:
            uris.append(parsed["uri"])
    return uris


# ─────────────────────────────────────────────
# Parser de formato DEB822 (.sources)
# ─────────────────────────────────────────────
def parse_deb822_blocks(content: str) -> list:
    """Divide un .sources en bloques de pares clave:valor."""
    blocks = []
    current = {}
    current_key = None
    for line in content.splitlines():
        if not line.strip():
            if current:
                blocks.append(current)
                current = {}
                current_key = None
            continue
        if line.startswith(" ") or line.startswith("\t"):
            if current_key:
                current[current_key] += "\n" + line.rstrip()
        elif ":" in line:
            k, _, v = line.partition(":")
            current_key = k.strip()
            current[current_key] = v.strip()
        # líneas de comentario dentro de bloque
    if current:
        blocks.append(current)
    return blocks


def extract_uris_from_sources(content: str) -> list:
    uris = []
    for block in parse_deb822_blocks(content):
        uris_raw = block.get("URIs", block.get("URI", ""))
        for u in uris_raw.split():
            uris.append(u)
    return uris


def normalize_uri(uri: str) -> str:
    return uri.rstrip("/").lower()


# ─────────────────────────────────────────────
# Corrección de archivos .list
# ─────────────────────────────────────────────
def fix_list_file(content: str, native_arch: str, verbose: bool) -> tuple[str, list]:
    """Añade arch= a líneas deb de repos sin i386 que no tengan arch ya."""
    lines = content.splitlines(keepends=True)
    fixed_lines = []
    changes = []
    for line in lines:
        stripped = line.strip()
        if stripped.startswith("#") or not stripped:
            fixed_lines.append(line)
            continue
        parsed = parse_list_line(stripped)
        if not parsed:
            fixed_lines.append(line)
            continue
        uri = parsed["uri"]
        opts = parsed["opts"]
        if is_no_i386_repo(uri) and "arch" not in opts:
            opts["arch"] = native_arch
            opts_str = " ".join(f"{k}={v}" for k, v in opts.items())
            comps = " ".join(parsed["components"])
            new_line = (
                f"{parsed['type']} [{opts_str}] "
                f"{uri} {parsed['suite']} {comps}\n"
            )
            changes.append(f"arch={native_arch} añadido → {uri}")
            detail(f"arch añadido: {uri}", verbose)
            fixed_lines.append(new_line)
        else:
            fixed_lines.append(line)
    return "".join(fixed_lines), changes


# ─────────────────────────────────────────────
# Corrección de archivos .sources (DEB822)
# ─────────────────────────────────────────────
def fix_sources_file(content: str, native_arch: str, verbose: bool) -> tuple[str, list]:
    """Añade Architectures: amd64 a bloques de repos sin i386."""
    blocks_raw = re.split(r"\n\n+", content.strip())
    fixed_blocks = []
    changes = []
    for block_raw in blocks_raw:
        if not block_raw.strip():
            continue
        parsed = {}
        lines_in_block = block_raw.splitlines()
        for line in lines_in_block:
            if ":" in line and not line.startswith(" "):
                k, _, v = line.partition(":")
                parsed[k.strip()] = v.strip()
        uris_raw = parsed.get("URIs", parsed.get("URI", ""))
        uris = uris_raw.split()
        needs_fix = (
            uris
            and any(is_no_i386_repo(u) for u in uris)
            and "Architectures" not in parsed
        )
        if needs_fix:
            # Insertar Architectures justo después de Types: o al inicio
            new_lines = []
            inserted = False
            for line in lines_in_block:
                new_lines.append(line)
                if line.startswith("Types:") and not inserted:
                    new_lines.append(f"Architectures: {native_arch}")
                    inserted = True
            if not inserted:
                new_lines.insert(0, f"Architectures: {native_arch}")
            changes.append(f"Architectures: {native_arch} añadido → {uris_raw.strip()}")
            detail(f"Architectures añadido: {uris_raw.strip()}", verbose)
            fixed_blocks.append("\n".join(new_lines))
        else:
            fixed_blocks.append(block_raw)
    return "\n\n".join(fixed_blocks) + "\n", changes


# ─────────────────────────────────────────────
# Detección de duplicados entre archivos
# ─────────────────────────────────────────────
def find_duplicates(files_content: dict) -> dict:
    """
    Devuelve un dict: uri_normalizada → [lista de archivos que la contienen]
    Solo reporta URIs presentes en más de UN archivo activo distinto.

    Importante: un archivo .sources con múltiples bloques puede tener la
    misma URI base repetida (ej: debian.sources tiene deb.debian.org en
    el bloque stable, updates y security). Se deduplicaa por archivo
    antes de cruzar entre archivos para evitar falsos positivos.
    """
    uri_to_files = defaultdict(set)  # set evita contar el mismo archivo dos veces
    for fpath, content in files_content.items():
        suffix = Path(fpath).suffix
        if suffix == ".list":
            uris = extract_uris_from_list(content)
        elif suffix == ".sources":
            uris = extract_uris_from_sources(content)
        else:
            continue
        seen_in_file = set()
        for uri in uris:
            norm = normalize_uri(uri)
            if norm not in seen_in_file:
                uri_to_files[norm].add(fpath)
                seen_in_file.add(norm)
    # Solo duplicados ENTRE archivos distintos
    return {u: list(fs) for u, fs in uri_to_files.items() if len(fs) > 1}


# ─────────────────────────────────────────────
# Resolución de duplicados
# ─────────────────────────────────────────────
def resolve_duplicates(work_dir: Path, files_content: dict,
                        duplicates: dict, verbose: bool) -> list:
    """
    Estrategia:
      - Si existe un .sources y un .list con el mismo repo → vaciar el .list
        (los .sources son el formato preferido nuevo)
      - Si ambos son .list → vaciar el de sources.list.d y dejar el principal
      - sources.list principal: vaciarlo si toda su info ya está en .sources
    """
    changes = []
    # Agrupar por uri → separar .list vs .sources
    for uri, fpaths in duplicates.items():
        list_files = [f for f in fpaths if f.endswith(".list")]
        sources_files = [f for f in fpaths if f.endswith(".sources")]

        if list_files and sources_files:
            # .sources gana → vaciar los .list duplicados
            for lf in list_files:
                content = files_content[lf]
                new_content = _comment_out_uri(content, uri, lf)
                if new_content != content:
                    files_content[lf] = new_content
                    changes.append(
                        f"Duplicado resuelto: {Path(lf).name} → "
                        f"líneas de {uri} comentadas (.sources prevalece)"
                    )
                    detail(f"Comentado en {lf}: {uri}", verbose)
        elif len(list_files) > 1:
            # Varios .list: conservar el de sources.list.d, comentar el main
            main = next((f for f in list_files if "sources.list.d" not in f), None)
            if main:
                content = files_content[main]
                new_content = _comment_out_uri(content, uri, main)
                if new_content != content:
                    files_content[main] = new_content
                    changes.append(
                        f"Duplicado resuelto: {Path(main).name} → "
                        f"líneas de {uri} comentadas"
                    )
    return changes


def _comment_out_uri(content: str, uri: str, filepath: str) -> str:
    """Comenta las líneas deb que contienen la URI dada."""
    lines = content.splitlines(keepends=True)
    new_lines = []
    uri_norm = normalize_uri(uri)
    for line in lines:
        stripped = line.strip()
        if (not stripped.startswith("#")
                and normalize_uri(uri) in normalize_uri(line)):
            new_lines.append(
                f"# [fix_apt_sources: duplicado] {line}"
                if not line.startswith("#") else line
            )
        else:
            new_lines.append(line)
    return "".join(new_lines)


# ─────────────────────────────────────────────
# Neutralizar backups activos en sources.list.d
# ─────────────────────────────────────────────
def neutralize_backup_files(work_dir: Path, verbose: bool) -> list:
    """
    Mueve archivos .bak/.save etc. que estén en el directorio de trabajo
    a una subcarpeta neutralized/ para que APT no los lea.
    """
    changes = []
    neutralized_dir = work_dir / "neutralized_backups"
    for fpath in work_dir.glob("sources.list.d/*"):
        if fpath.suffix in BACKUP_EXTENSIONS:
            dest = neutralized_dir / fpath.name
            neutralized_dir.mkdir(exist_ok=True)
            shutil.move(str(fpath), str(dest))
            changes.append(
                f"Backup neutralizado: {fpath.name} → neutralized_backups/"
            )
            detail(f"Movido: {fpath.name}", verbose)
    return changes


# ─────────────────────────────────────────────
# Verificar si sources.list principal está vacío
# o si solo tiene comentarios tras modernize
# ─────────────────────────────────────────────
def check_main_sources_list(work_dir: Path, files_content: dict,
                             verbose: bool) -> list:
    """
    Si sources.list tiene repos activos Y existen .sources equivalentes,
    comentar los activos en sources.list para evitar duplicación.
    """
    changes = []
    main_path = str(work_dir / "sources.list")
    if main_path not in files_content:
        return changes
    main_content = files_content[main_path]
    active_lines = [
        l for l in main_content.splitlines()
        if l.strip() and not l.strip().startswith("#")
    ]
    if not active_lines:
        detail("sources.list ya está vacío/solo comentarios", verbose)
        return changes

    # Recoger todas las URIs en .sources del directorio
    sources_uris = set()
    for fpath, content in files_content.items():
        if fpath.endswith(".sources"):
            for u in extract_uris_from_sources(content):
                sources_uris.add(normalize_uri(u))

    # Si hay .sources que cubren los repos de sources.list → comentar duplicados
    main_uris = extract_uris_from_list(main_content)
    overlap = [u for u in main_uris if normalize_uri(u) in sources_uris]
    if overlap:
        new_content = main_content
        for uri in overlap:
            new_content = _comment_out_uri(new_content, uri, main_path)
        if new_content != main_content:
            files_content[main_path] = new_content
            changes.append(
                f"sources.list: {len(overlap)} repo(s) comentados "
                f"(ya cubiertos por .sources)"
            )
    return changes


# ─────────────────────────────────────────────
# Operaciones de copia con sudo
# ─────────────────────────────────────────────
def sudo_copy(src: Path, dst: Path) -> bool:
    result = subprocess.run(
        ["sudo", "cp", "--preserve=mode,ownership", str(src), str(dst)],
        capture_output=True
    )
    return result.returncode == 0


def sudo_mkdir(path: Path) -> bool:
    result = subprocess.run(
        ["sudo", "mkdir", "-p", str(path)],
        capture_output=True
    )
    return result.returncode == 0


def sudo_chmod(path: Path, mode: str) -> bool:
    result = subprocess.run(
        ["sudo", "chmod", mode, str(path)],
        capture_output=True
    )
    return result.returncode == 0


def get_native_arch() -> str:
    try:
        result = subprocess.run(
            ["dpkg", "--print-architecture"],
            capture_output=True, text=True
        )
        return result.stdout.strip() or "amd64"
    except Exception:
        return "amd64"


# ─────────────────────────────────────────────
# Backup de seguridad antes de tocar el sistema
# ─────────────────────────────────────────────
def create_system_backup(backup_dir: Path, verbose: bool):
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / ts
    dest.mkdir(parents=True, exist_ok=True)
    sources_list = Path("/etc/apt/sources.list")
    sources_d = Path("/etc/apt/sources.list.d")
    if sources_list.exists():
        shutil.copy2(sources_list, dest / "sources.list")
    if sources_d.is_dir():
        shutil.copytree(sources_d, dest / "sources.list.d")
    ok(f"Backup del sistema guardado en {dest}")
    return dest


# ─────────────────────────────────────────────
# MAIN
# ─────────────────────────────────────────────
def main():
    parser = argparse.ArgumentParser(
        description="Corrige duplicados y arch= en /etc/apt/sources*"
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Muestra cambios sin escribir nada al sistema"
    )
    parser.add_argument(
        "--arch", default=None,
        help="Arquitectura nativa (por defecto: auto-detectada con dpkg)"
    )
    parser.add_argument(
        "--verbose", "-v", action="store_true",
        help="Muestra detalles de cada cambio"
    )
    parser.add_argument(
        "--no-backup", action="store_true",
        help="No crear backup del sistema antes de aplicar cambios"
    )
    args = parser.parse_args()

    # ── Verificar root ──────────────────────────────────
    if os.geteuid() != 0 and not args.dry_run:
        err("Este script necesita ejecutarse con sudo (o usa --dry-run para previsualizar).")
        sys.exit(1)

    native_arch = args.arch or get_native_arch()

    # Usar el home del usuario real que invocó sudo, no /root
    real_user = os.environ.get("SUDO_USER") or os.environ.get("USER") or "root"
    try:
        import pwd
        real_home = Path(pwd.getpwnam(real_user).pw_dir)
    except Exception:
        real_home = Path(os.path.expanduser("~"))
    home       = real_home
    work_dir   = home / "apt-sources-fix"
    backup_dir = home / "apt-sources-backup"

    print(f"""
{M}{'═'*62}{NC}
{BOLD}  fix_apt_sources.py — Corrector de repositorios APT{NC}
{M}{'═'*62}{NC}
  Arquitectura nativa : {G}{native_arch}{NC}
  Directorio de trabajo: {work_dir}
  Modo dry-run         : {Y}{args.dry_run}{NC}
{M}{'═'*62}{NC}
""")

    # ── 1. Preparar directorio de trabajo ───────────────
    step("1. Copiando /etc/apt/sources* al área de trabajo")
    if work_dir.exists():
        shutil.rmtree(work_dir)
    work_dir.mkdir(parents=True)
    (work_dir / "sources.list.d").mkdir()

    src_main = Path("/etc/apt/sources.list")
    if src_main.exists():
        shutil.copy2(src_main, work_dir / "sources.list")
        detail(f"Copiado: sources.list", args.verbose)

    src_d = Path("/etc/apt/sources.list.d")
    count_copied = 0
    if src_d.is_dir():
        for f in src_d.iterdir():
            if f.is_file():
                shutil.copy2(f, work_dir / "sources.list.d" / f.name)
                count_copied += 1
                detail(f"Copiado: sources.list.d/{f.name}", args.verbose)
    ok(f"Copiados: sources.list + {count_copied} archivos en sources.list.d/")

    # ── 2. Leer todos los archivos activos ──────────────
    step("2. Leyendo y analizando archivos de repositorios")
    files_content = {}

    main_work = work_dir / "sources.list"
    if main_work.exists():
        files_content[str(main_work)] = main_work.read_text(encoding="utf-8", errors="replace")

    for f in (work_dir / "sources.list.d").iterdir():
        if f.is_file() and f.suffix in ACTIVE_EXTENSIONS:
            files_content[str(f)] = f.read_text(encoding="utf-8", errors="replace")

    info(f"Archivos activos leídos: {len(files_content)}")

    # ── 3. Neutralizar backups ──────────────────────────
    step("3. Neutralizando archivos de backup en sources.list.d/")
    bk_changes = neutralize_backup_files(work_dir, args.verbose)
    if bk_changes:
        for c in bk_changes:
            warn(c)
    else:
        ok("No se encontraron archivos .bak/.save activos")

    # ── 4. Detectar duplicados ──────────────────────────
    step("4. Detectando repositorios duplicados")
    duplicates = find_duplicates(files_content)
    if duplicates:
        warn(f"Encontrados {len(duplicates)} repositorio(s) duplicado(s):")
        for uri, fpaths in duplicates.items():
            print(f"  {Y}•{NC} {uri}")
            for fp in fpaths:
                print(f"      {B}↳{NC} {Path(fp).name}")
    else:
        ok("No se encontraron duplicados entre archivos activos")

    # ── 5. Verificar sources.list principal ─────────────
    step("5. Verificando sources.list principal vs .sources")
    main_changes = check_main_sources_list(work_dir, files_content, args.verbose)
    for c in main_changes:
        warn(c)

    # ── 6. Resolver duplicados ──────────────────────────
    step("6. Resolviendo duplicados")
    dup_changes = resolve_duplicates(
        work_dir, files_content, duplicates, args.verbose
    )
    for c in dup_changes:
        ok(c)
    if not dup_changes:
        ok("Nada que resolver")

    # ── 7. Corregir arch= / Architectures: ─────────────
    step(f"7. Añadiendo arch={native_arch} a repos de terceros sin i386")
    arch_changes = []
    for fpath, content in list(files_content.items()):
        suffix = Path(fpath).suffix
        if suffix == ".list":
            new_content, changes = fix_list_file(content, native_arch, args.verbose)
        elif suffix == ".sources":
            new_content, changes = fix_sources_file(content, native_arch, args.verbose)
        else:
            continue
        if changes:
            files_content[fpath] = new_content
            arch_changes.extend(changes)
    if arch_changes:
        for c in arch_changes:
            ok(c)
    else:
        ok("Todos los repos de terceros ya tienen arch especificado")

    # ── 8. Resumen total ────────────────────────────────
    all_changes = bk_changes + main_changes + dup_changes + arch_changes
    step("8. Resumen de cambios")
    if not all_changes:
        ok("No se encontraron problemas. El sistema está limpio.")
        print()
        return

    print(f"  Total de correcciones: {BOLD}{len(all_changes)}{NC}")
    for i, c in enumerate(all_changes, 1):
        print(f"  {G}{i:2}.{NC} {c}")

    if args.dry_run:
        print(f"\n{Y}[DRY-RUN]{NC} No se escribió nada. "
              f"Ejecuta sin --dry-run para aplicar.")
        print()
        return

    # ── 9. Backup del sistema ───────────────────────────
    if not args.no_backup:
        step("9. Creando backup del sistema antes de aplicar")
        create_system_backup(backup_dir, args.verbose)

    # ── 10. Escribir archivos corregidos al area de trabajo ──
    step("10. Guardando archivos corregidos en área de trabajo")
    for fpath, content in files_content.items():
        Path(fpath).write_text(content, encoding="utf-8")
        detail(f"Guardado: {Path(fpath).name}", args.verbose)
    ok("Archivos corregidos guardados en área de trabajo")

    # ── 11. Devolver al sistema con sudo ────────────────
    step("11. Devolviendo archivos corregidos a /etc/apt/")

    main_work = work_dir / "sources.list"
    if main_work.exists():
        if sudo_copy(main_work, Path("/etc/apt/sources.list")):
            ok("sources.list → /etc/apt/sources.list")
        else:
            err("No se pudo copiar sources.list al sistema")

    dest_d = Path("/etc/apt/sources.list.d")
    for f in (work_dir / "sources.list.d").iterdir():
        if f.is_file() and f.suffix in ACTIVE_EXTENSIONS:
            dst = dest_d / f.name
            if sudo_copy(f, dst):
                sudo_chmod(dst, "644")
                detail(f"Restaurado: {f.name}", args.verbose)
            else:
                err(f"No se pudo restaurar: {f.name}")

    # Mover backups neutralizados fuera del directorio de apt
    neutralized = work_dir / "neutralized_backups"
    if neutralized.exists():
        neutralized_dest = backup_dir / "neutralized_backups"
        neutralized_dest.mkdir(parents=True, exist_ok=True)
        for f in neutralized.iterdir():
            shutil.copy2(f, neutralized_dest / f.name)
            # Eliminar del sistema con sudo
            subprocess.run(
                ["sudo", "rm", "-f", str(dest_d / f.name)],
                capture_output=True
            )
        warn(f"Backups neutralizados movidos a {neutralized_dest}")
        warn("  (eliminados de /etc/apt/sources.list.d/ para que APT no los lea)")

    ok("Archivos devueltos al sistema correctamente")

    # ── 12. Verificación final ──────────────────────────
    step("12. Verificación final con apt-get update")
    print(f"  {C}Ejecutando apt-get update (salida completa)...{NC}\n")
    result = subprocess.run(
        ["apt-get", "update"],
        capture_output=True,
        text=True
    )
    # Mostrar salida completa
    if result.stdout:
        print(result.stdout)
    if result.stderr:
        print(result.stderr)

    # Clasificar resultado
    output_combined = (result.stdout + result.stderr).lower()
    has_error   = result.returncode != 0 or ": error" in output_combined
    has_warning = (
        "warning" in output_combined
        or "notice:" in output_combined
        or "w:" in output_combined
        or "ignoring" in output_combined
        or "skipping" in output_combined
    )
    has_arch_issue = (
        "binary-i386" in output_combined
        or "binary-i686" in output_combined
        or "doesn't support architecture" in output_combined
    )

    print()
    if has_error:
        print(f"{R}{'═'*62}{NC}")
        print(f"{BOLD}{R}  ❌ apt-get update terminó con errores. Revisar arriba.{NC}")
        print(f"{R}{'═'*62}{NC}\n")
    elif has_arch_issue:
        print(f"{Y}{'═'*62}{NC}")
        print(f"{BOLD}{Y}  ⚠️  Aún hay repos sin Architectures: definido.{NC}")
        print(f"  {Y}Agrega el URI manualmente a NO_I386_PATTERNS en el script{NC}")
        print(f"  {Y}y vuelve a ejecutar fix_apt_sources.py{NC}")
        print(f"{Y}{'═'*62}{NC}\n")
    elif has_warning:
        print(f"{Y}{'═'*62}{NC}")
        print(f"{BOLD}{Y}  ⚠️  apt update completó con advertencias menores.{NC}")
        print(f"  {Y}(Pueden ser avisos de formato no críticos){NC}")
        print(f"{Y}{'═'*62}{NC}\n")
    else:
        print(f"{G}{'═'*62}{NC}")
        print(f"{BOLD}{G}  ✅ apt-get update limpio. Sistema listo.{NC}")
        print(f"{G}{'═'*62}{NC}\n")


if __name__ == "__main__":
    main()
