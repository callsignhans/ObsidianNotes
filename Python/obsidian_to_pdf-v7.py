import argparse
import base64
from collections import defaultdict, deque
import hashlib
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import markdown
from weasyprint import CSS, HTML


HAS_LATEX = bool(shutil.which("latex") and shutil.which("dvisvgm"))

LATEX_TEMPLATE = r"""
\documentclass[11pt]{article}
\usepackage[utf8]{inputenc}
\usepackage[T2A]{fontenc}
\usepackage[russian]{babel}
\usepackage{amsmath, amssymb, amsfonts, mathtools}
\usepackage[active,tightpage]{preview}
\PreviewBorder=0pt
\begin{document}
\begin{preview}
%s
\end{preview}
\end{document}
"""


def find_vault_root(target_dir: Path) -> Path:
    """Поднимается вверх по дереву каталогов в поисках папки .obsidian."""
    for parent in [target_dir, *target_dir.parents]:
        if (parent / ".obsidian").is_dir():
            return parent
    return target_dir


def parse_dvisvgm_depth(output_text: str) -> float:
    """Извлекает глубину (depth) формулы в пунктах (pt) из вывода dvisvgm."""
    match = re.search(r"depth=([+-]?\d+(?:\.\d+)?)pt", output_text)
    if match:
        return float(match.group(1))
    return 0.0


def render_formula_via_latex(latex_str: str, is_block: bool, tmp_dir: Path, cache: dict) -> str:
    """Компилирует формулу через LaTeX + dvisvgm и выравнивает её по базовой линии."""
    cache_key = (latex_str.strip(), is_block)
    if cache_key in cache:
        return cache[cache_key]

    clean_latex = re.sub(
        r"\\(tiny|scriptsize|footnotesize|small|normalsize|large|Large|LARGE|huge|Huge)\b",
        "",
        latex_str,
    ).strip()

    if not clean_latex:
        return ""

    clean_latex = re.sub(r"([а-яА-ЯёЁ]+(?:\s+[а-яА-ЯёЁ]+)*)", r"\\text{\1}", clean_latex)

    math_env = f"$\displaystyle {clean_latex}$" if is_block else f"${clean_latex}$"
    tex_source = LATEX_TEMPLATE % math_env

    h = hashlib.md5(f"{is_block}:{clean_latex}".encode("utf-8")).hexdigest()[:16]
    tex_file = tmp_dir / f"{h}.tex"
    dvi_file = tmp_dir / f"{h}.dvi"
    svg_file = tmp_dir / f"{h}.svg"

    try:
        tex_file.write_text(tex_source, encoding="utf-8")
        subprocess.run(
            ["latex", "-interaction=nonstopmode", "-halt-on-error", f"-output-directory={tmp_dir}", str(tex_file)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=True,
        )
        res = subprocess.run(
            ["dvisvgm", "--no-fonts", "--exact", "-o", str(svg_file), str(dvi_file)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        depth_pt = parse_dvisvgm_depth(res.stderr + "\n" + res.stdout)
        svg_bytes = svg_file.read_bytes()
        svg_b64 = base64.b64encode(svg_bytes).decode("ascii")

        if is_block:
            result = f'<img src="data:image/svg+xml;base64,{svg_b64}" class="math-block" alt="formula"/>'
        else:
            style_attr = f'style="vertical-align: {-depth_pt:.2f}pt;"'
            result = f'<img src="data:image/svg+xml;base64,{svg_b64}" class="math-inline" {style_attr} alt="formula"/>'
    except Exception:
        escaped = latex_str.replace("<", "&lt;").replace(">", "&gt;")
        result = f'<code class="math-error">${escaped}$</code>'

    cache[cache_key] = result
    return result


def render_math_expressions(text: str, tmp_dir: Path, cache: dict) -> str:
    """Находит $$...$$ и $...$ и заменяет их на SVG до парсинга Markdown."""
    text = re.sub(
        r"\$\$(.*?)\$\$",
        lambda m: f'<div class="math-block-wrapper">{render_formula_via_latex(m.group(1), True, tmp_dir, cache)}</div>',
        text,
        flags=re.DOTALL,
    )

    def replace_single_dollar(match):
        expr = match.group(1)
        is_multiline_or_env = ("\\begin{" in expr) or ("\\\\" in expr)
        tag = render_formula_via_latex(expr, is_block=is_multiline_or_env, tmp_dir=tmp_dir, cache=cache)
        if is_multiline_or_env:
            return f'<div class="math-block-wrapper">{tag}</div>'
        return tag

    text = re.sub(
        r"(?<!\\)\$(?!\$)(.+?)(?<!\\)\$",
        replace_single_dollar,
        text,
        flags=re.DOTALL,
    )
    return text


def get_anchor_id(file_path: Path, base_dir: Path) -> str:
    try:
        rel_path = file_path.relative_to(base_dir).as_posix()
    except ValueError:
        rel_path = file_path.as_posix()
    return "note_" + hashlib.md5(rel_path.encode("utf-8")).hexdigest()[:12]


def build_file_index(files: list[Path], base_dir: Path) -> tuple[dict, dict, dict]:
    """Индексирует заданный список .md файлов для поиска якорей."""
    by_rel_path = {}
    by_name = {}
    anchor_to_file = {}

    for f in sorted(files):
        anchor = get_anchor_id(f, base_dir)
        anchor_to_file[anchor] = f
        try:
            rel_posix = f.relative_to(base_dir).as_posix()
            by_rel_path[rel_posix] = anchor
            by_rel_path[rel_posix[:-3]] = anchor
        except ValueError:
            pass

        stem_lower = f.stem.lower()
        if stem_lower not in by_name:
            by_name[stem_lower] = anchor

    return by_rel_path, by_name, anchor_to_file


def extract_raw_link_targets(content: str, current_file: Path) -> tuple[list[str], list[Path]]:
    """Извлекает сырые цели вики-ссылок и разрешенные пути обычных Markdown-ссылок."""
    wiki_targets = []
    md_paths = []

    for match in re.finditer(r"(?<!!)\[\[(.*?)\]\]", content):
        inner = match.group(1)
        target = inner.split("|", 1)[0] if "|" in inner else inner
        note_target = target.split("#")[0].strip()
        if note_target:
            if note_target.endswith(".md"):
                note_target = note_target[:-3]
            wiki_targets.append(note_target)

    for match in re.finditer(r"(?<!!)\[(.*?)\]\((.*?)\)", content):
        href = match.group(2).split("#")[0].strip()
        if href.startswith(("http://", "https://", "mailto:")) or not href:
            continue
        target_path = (current_file.parent / href).resolve()
        if target_path.suffix.lower() == ".md" and target_path.is_file():
            md_paths.append(target_path)

    return wiki_targets, md_paths


def collect_notes_with_external_links(
    target_dir: Path, vault_root: Path
) -> list[Path]:
    """
    Рекурсивно собирает все .md файлы из target_dir, а также все внешние .md файлы
    внутри vault_root, на которые ведут ссылки (и ссылки с них — рекурсивно).
    """
    initial_files = sorted(f.resolve() for f in target_dir.rglob("*.md"))
    included_files: set[Path] = set(initial_files)

    # Индексируем весь vault_root для быстрого разрешения вики-ссылок на внешние файлы
    all_vault_files = sorted(f.resolve() for f in vault_root.rglob("*.md"))
    vault_by_rel = {}
    vault_by_name = {}
    for f in all_vault_files:
        rel_posix = f.relative_to(vault_root).as_posix()
        vault_by_rel[rel_posix] = f
        vault_by_rel[rel_posix[:-3]] = f
        stem_lower = f.stem.lower()
        if stem_lower not in vault_by_name:
            vault_by_name[stem_lower] = f

    queue = deque(initial_files)
    processed: set[Path] = set()

    while queue:
        curr = queue.popleft()
        if curr in processed:
            continue
        processed.add(curr)

        try:
            raw_text = curr.read_text(encoding="utf-8")
        except Exception:
            continue

        clean_text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", raw_text, count=1, flags=re.DOTALL)
        wiki_targets, md_paths = extract_raw_link_targets(clean_text, curr)

        # Разрешаем вики-ссылки по всему хранилищу
        for wt in wiki_targets:
            found = vault_by_rel.get(wt) or vault_by_name.get(Path(wt).name.lower())
            if found and found not in included_files:
                included_files.add(found)
                queue.append(found)

        # Разрешаем относительные Markdown-ссылки
        for mp in md_paths:
            if mp not in included_files:
                included_files.add(mp)
                queue.append(mp)

    return sorted(included_files)


def extract_outgoing_anchors(
    content: str,
    current_file: Path,
    base_dir: Path,
    by_rel_path: dict,
    by_name: dict,
) -> set[str]:
    """Извлекает множество якорей заметок, на которые ссылается текущий файл."""
    targets = set()

    for match in re.finditer(r"(?<!!)\[\[(.*?)\]\]", content):
        inner = match.group(1)
        target = inner.split("|", 1)[0] if "|" in inner else inner
        note_target = target.split("#")[0].strip()
        if not note_target:
            continue
        if note_target.endswith(".md"):
            note_target = note_target[:-3]

        anchor = by_rel_path.get(note_target) or by_name.get(
            Path(note_target).name.lower()
        )
        if anchor:
            targets.add(anchor)

    for match in re.finditer(r"(?<!!)\[(.*?)\]\((.*?)\)", content):
        href = match.group(2).split("#")[0].strip()
        if href.startswith(("http://", "https://", "mailto:")):
            continue
        target_path = (current_file.parent / href).resolve()
        try:
            rel_to_base = target_path.relative_to(base_dir).as_posix()
            anchor = by_rel_path.get(rel_to_base)
            if anchor:
                targets.add(anchor)
        except ValueError:
            pass

    return targets


def sort_files_by_link_tree(
    md_files: list[Path],
    base_dir: Path,
    by_rel_path: dict,
    by_name: dict,
    anchor_to_file: dict,
) -> list[Path]:
    """
    Сортирует файлы по уровням дерева ссылок (BFS от корневых заметок без входящих ссылок):
    - Уровень 0: заметки без входящих ссылок (in-degree == 0).
    - Уровень 1+: заметки по мере удаления от корней.
    При равном приоритете группирует по папкам и сортирует по алфавиту.
    """
    adj: dict[str, set[str]] = defaultdict(set)
    in_degree: dict[str, int] = {get_anchor_id(f, base_dir): 0 for f in md_files}

    for f in md_files:
        u = get_anchor_id(f, base_dir)
        raw_text = f.read_text(encoding="utf-8")
        clean_text = re.sub(r"^---\s*\n.*?\n---\s*\n", "", raw_text, count=1, flags=re.DOTALL)
        out_anchors = extract_outgoing_anchors(clean_text, f, base_dir, by_rel_path, by_name)

        for v in out_anchors:
            if v != u and v not in adj[u]:
                adj[u].add(v)
                in_degree[v] += 1

    def folder_sort_key(anchor: str) -> tuple[str, str]:
        f = anchor_to_file[anchor]
        try:
            rel_parent = f.relative_to(base_dir).parent.as_posix().lower()
        except ValueError:
            rel_parent = f.parent.as_posix().lower()
        folder_key = "" if rel_parent == "." else rel_parent
        return (folder_key, f.name.lower())

    visited: set[str] = set()
    ordered_anchors: list[str] = []
    all_anchors = [get_anchor_id(f, base_dir) for f in md_files]

    while len(visited) < len(all_anchors):
        current_level = [
            a for a in all_anchors if a not in visited and in_degree[a] == 0
        ]

        if not current_level:
            remaining = [a for a in all_anchors if a not in visited]
            min_deg = min(in_degree[a] for a in remaining)
            current_level = [a for a in remaining if in_degree[a] == min_deg]

        current_level.sort(key=folder_sort_key)

        while current_level:
            next_level_set: set[str] = set()
            for u in current_level:
                if u in visited:
                    continue
                visited.add(u)
                ordered_anchors.append(u)

                for v in adj[u]:
                    in_degree[v] = max(0, in_degree[v] - 1)
                    if v not in visited:
                        next_level_set.add(v)

            current_level = sorted(next_level_set, key=folder_sort_key)

    return [anchor_to_file[a] for a in ordered_anchors]


def resolve_links(
    content: str,
    current_file: Path,
    base_dir: Path,
    by_rel_path: dict,
    by_name: dict,
) -> str:
    def replace_wikilink(match):
        inner = match.group(1)
        if "|" in inner:
            target, alias = inner.split("|", 1)
        else:
            target, alias = inner, inner

        note_target = target.split("#")[0].strip()
        if not note_target:
            return alias

        if note_target.endswith(".md"):
            note_target = note_target[:-3]

        anchor = by_rel_path.get(note_target) or by_name.get(
            Path(note_target).name.lower()
        )
        if anchor:
            return f'<a href="#{anchor}" class="internal-link">{alias}</a>'
        return f'<span class="broken-link">{alias}</span>'

    content = re.sub(r"(?<!!)\[\[(.*?)\]\]", replace_wikilink, content)

    def replace_mdlink(match):
        alias = match.group(1)
        href = match.group(2).split("#")[0].strip()

        if href.startswith(("http://", "https://", "mailto:")):
            return match.group(0)

        target_path = (current_file.parent / href).resolve()
        try:
            rel_to_base = target_path.relative_to(base_dir).as_posix()
            anchor = by_rel_path.get(rel_to_base)
            if anchor:
                return f'<a href="#{anchor}" class="internal-link">{alias}</a>'
        except ValueError:
            pass

        return match.group(0)

    content = re.sub(r"(?<!!)\[(.*?)\]\((.*?)\)", replace_mdlink, content)
    return content


def preprocess_obsidian_syntax(content: str) -> str:
    """Убирает YAML frontmatter и превращает #теги Obsidian в бейджи."""
    content = re.sub(r"^---\s*\n.*?\n---\s*\n", "", content, count=1, flags=re.DOTALL)
    content = re.sub(
        r"(?m)(^|[ \t])#([\wа-яА-ЯёЁ/_-]+)",
        r'\1<span class="obsidian-tag">#\2</span>',
        content,
    )
    return content


def compile_vault_to_pdf(
    target_path: str,
    output_pdf: str,
    include_external: bool = False,
    vault_root_override: str | None = None,
):
    if not HAS_LATEX:
        raise RuntimeError(
            "Не найдены утилиты 'latex' и 'dvisvgm'. Установите TeX Live (например: sudo pacman -S texlive-basic texlive-latexrecommended texlive-latexextra texlive-langcyrillic dvisvgm)"
        )

    target_dir = Path(target_path).resolve()
    if not target_dir.is_dir():
        raise FileNotFoundError(f"Директория не найдена: {target_dir}")

    if include_external:
        vault_root = (
            Path(vault_root_override).resolve()
            if vault_root_override
            else find_vault_root(target_dir)
        )
        md_files = collect_notes_with_external_links(target_dir, vault_root)
        base_dir = vault_root
        initial_count = len(list(target_dir.rglob("*.md")))
        extra_count = len(md_files) - initial_count
        print(
            f"Корень хранилища: {vault_root} \n"
            f"Найдено заметок в папке: {initial_count}, подтянуто по ссылкам: {extra_count} (всего: {len(md_files)})."
        )
    else:
        md_files = sorted(f.resolve() for f in target_dir.rglob("*.md"))
        base_dir = target_dir
        print(f"Найдено заметок: {len(md_files)}.")

    print("Построение дерева ссылок...")
    by_rel_path, by_name, anchor_to_file = build_file_index(md_files, base_dir)

    ordered_files = sort_files_by_link_tree(
        md_files, base_dir, by_rel_path, by_name, anchor_to_file
    )

    html_sections = []
    formula_cache = {}
    md_converter = markdown.Markdown(
        extensions=["fenced_code", "tables", "sane_lists"]
    )

    with tempfile.TemporaryDirectory() as tmp_str:
        tmp_dir = Path(tmp_str)

        for idx, file_path in enumerate(ordered_files, 1):
            print(
                f"[{idx}/{len(ordered_files)}] Обработка: {file_path.name}...", end="\r"
            )
            anchor = get_anchor_id(file_path, base_dir)
            try:
                rel_title = file_path.relative_to(base_dir).as_posix()
            except ValueError:
                rel_title = file_path.name

            raw_text = file_path.read_text(encoding="utf-8")
            clean_text = preprocess_obsidian_syntax(raw_text)
            math_rendered_text = render_math_expressions(
                clean_text, tmp_dir, formula_cache
            )
            linked_text = resolve_links(
                math_rendered_text, file_path, base_dir, by_rel_path, by_name
            )

            md_converter.reset()
            body_html = md_converter.convert(linked_text)

            section = f"""
            <article id="{anchor}" class="note-section">
                <div class="note-path">{rel_title}</div>
                <h1 class="note-title">{file_path.stem}</h1>
                <div class="note-content">
                    {body_html}
                </div>
            </article>
            """
            html_sections.append(section)

    print("\nСборка финального PDF...")
    full_html = f"""
    <!DOCTYPE html>
    <html lang="ru">
    <head>
        <meta charset="utf-8">
        <title>Obsidian Export</title>
    </head>
    <body>
        {''.join(html_sections)}
    </body>
    </html>
    """

    css = CSS(string="""
        @page {
            size: A4;
            margin: 2cm;
            @bottom-right {
                content: counter(page);
                font-size: 9pt;
                color: #666;
            }
        }
        body {
            font-family: sans-serif;
            font-size: 11pt;
            line-height: 1.6;
            color: #222;
        }
        .note-section {
            page-break-before: always;
        }
        .note-section:first-child {
            page-break-before: avoid;
        }
        .note-path {
            font-size: 8pt;
            color: #888;
            border-bottom: 1px solid #eee;
            padding-bottom: 4px;
            margin-bottom: 8px;
        }
        .note-title {
            font-size: 18pt;
            margin-top: 0;
            margin-bottom: 12px;
            color: #111;
        }
        .obsidian-tag {
            display: inline-block;
            background-color: #f0edff;
            color: #5b46e8;
            font-size: 8.5pt;
            padding: 2px 8px;
            border-radius: 12px;
            margin-right: 4px;
            margin-bottom: 4px;
        }
        a.internal-link {
            color: #5b46e8;
            text-decoration: none;
            border-bottom: 1px dashed #5b46e8;
        }
        .broken-link {
            color: #999;
        }
        img.math-inline {
            margin: 0 1px;
            display: inline-block;
        }
        .math-block-wrapper {
            text-align: center;
            margin: 14px 0;
        }
        img.math-block {
            max-width: 100%;
        }
        pre, code {
            background-color: #f4f4f4;
            font-family: monospace;
            font-size: 9.5pt;
            border-radius: 3px;
        }
        pre {
            padding: 10px;
            overflow-x: auto;
        }
        code {
            padding: 2px 4px;
        }
        table {
            border-collapse: collapse;
            width: 100%;
            margin: 1em 0;
        }
        th, td {
            border: 1px solid #ddd;
            padding: 6px 10px;
            text-align: left;
        }
        th {
            background-color: #f8f8f8;
        }
    """)

    HTML(string=full_html, base_url=str(base_dir)).write_pdf(
        output_pdf, stylesheets=[css]
    )
    print(f"Готово! Файл сохранен: {output_pdf}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(
        description="Сборка заметок Obsidian в PDF с сортировкой по дереву ссылок и рендерингом формул."
    )
    parser.add_argument("target_dir", help="Путь к папке с заметками Obsidian")
    parser.add_argument(
        "-o", "--output", default="obsidian_vault.pdf", help="Имя выходного PDF"
    )
    parser.add_argument(
        "-a",
        "--all-linked",
        action="store_true",
        help="Рекурсивно подтягивать .md файлы за пределами целевой папки, на которые есть ссылки",
    )
    parser.add_argument(
        "--vault-root",
        default=None,
        help="Явный путь к корню хранилища Obsidian (если не задан, ищется автоматически по папке .obsidian)",
    )
    args = parser.parse_args()

    compile_vault_to_pdf(
        args.target_dir,
        args.output,
        include_external=args.all_linked,
        vault_root_override=args.vault_root,
    )
