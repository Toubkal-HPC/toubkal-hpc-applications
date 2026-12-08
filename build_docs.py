#!/usr/bin/env python3
"""
Dynamic Documentation Builder for Toubkal HPC Applications.

Automatically discovers all application directories on the root of the repo,
sorts them alphabetically, and generates the static documentation website
using MkDocs Material.
"""

import argparse
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile

try:
    import yaml
except ImportError:
    sys.exit("Error: 'pyyaml' is required. Please install it with: pip install pyyaml")

MAX_INLINE_BYTES = 16 * 1024  # 16 KB
MAX_INLINE_LINES = 200
PREVIEW_LINES = 40

EXT_TO_LANG = {
    '.sh': 'bash',
    '.bash': 'bash',
    '.zsh': 'bash',
    '.slurm': 'bash',
    '.sbatch': 'bash',
    '.pbs': 'bash',
    '.py': 'python',
    '.yml': 'yaml',
    '.yaml': 'yaml',
    '.json': 'json',
    '.toml': 'toml',
    '.xml': 'xml',
    '.c': 'c',
    '.h': 'c',
    '.cpp': 'cpp',
    '.cc': 'cpp',
    '.hpp': 'cpp',
    '.cu': 'cuda',
    '.f': 'fortran',
    '.f90': 'fortran',
    '.f95': 'fortran',
    '.for': 'fortran',
    '.jl': 'julia',
    '.r': 'r',
    '.m': 'matlab',
    '.tcl': 'tcl',
    '.awk': 'awk',
    '.sql': 'sql',
    '.ini': 'ini',
    '.cfg': 'ini',
    '.conf': 'ini',
    '.md': 'markdown',
}

SCRIPT_EXTENSIONS = {'.sh', '.bash', '.slurm', '.sbatch', '.pbs'}

SUPERFENCES_OPTIONS = {
    'title',
    'linenums',
    'hl_lines',
    'linenums_style',
    'linenostart',
    'linenos',
    'linenostep',
    'linenospecial',
}


def sanitize_markdown_fences(md_text: str) -> str:
    """
    Clean unsupported bare attributes (e.g. `id="..."` pasted from editors)
    on opening fenced code blocks so pymdownx.superfences parses them cleanly,
    and close any unclosed fence at EOF so appended sections are never corrupted.
    """
    lines = md_text.splitlines(keepends=True)
    result = []
    in_fence = False
    fence_char = ''
    fence_len = 0

    open_re = re.compile(r'^([ \t]*)(`{3,}|~{3,})([^\r\n]*)(\r?\n?)$')
    attr_re = re.compile(r'\s+([A-Za-z_][\w-]*)\s*=\s*(?:"[^"]*"|\'[^\']*\'|\S+)')

    for line in lines:
        if not in_fence:
            m = open_re.match(line)
            if m:
                indent, fence, info, newline = m.groups()
                # Backtick fences cannot contain backticks in their info string (CommonMark)
                if fence[0] == '`' and '`' in info:
                    result.append(line)
                    continue
                stripped_info = info.strip()
                if stripped_info and not stripped_info.startswith('{'):
                    def _keep_valid_attr(match):
                        key = match.group(1).lower()
                        return match.group(0) if key in SUPERFENCES_OPTIONS else ''

                    cleaned_info = attr_re.sub(_keep_valid_attr, info).rstrip()
                    line = f"{indent}{fence}{cleaned_info}{newline}"
                in_fence = True
                fence_char = fence[0]
                fence_len = len(fence)
                result.append(line)
            else:
                result.append(line)
        else:
            close_re = re.compile(
                rf'^[ \t]*{re.escape(fence_char)}{{{fence_len},}}[ \t]*\r?\n?$'
            )
            if close_re.match(line):
                in_fence = False
            result.append(line)

    if in_fence:
        if result and not result[-1].endswith('\n'):
            result.append('\n')
        result.append(f"{fence_char * fence_len}\n")

    return ''.join(result)


def format_size(num_bytes: int) -> str:
    """Format byte size into a human-readable string."""
    for unit in ('B', 'KB', 'MB', 'GB'):
        if num_bytes < 1024 or unit == 'GB':
            if unit == 'B':
                return f"{num_bytes} B"
            return f"{num_bytes:.1f} {unit}"
        num_bytes /= 1024.0
    return f"{num_bytes:.1f} GB"


def detect_language(rel_path: str, first_line: str = '') -> str:
    """Infer syntax highlighting language from filename, extension, or shebang."""
    basename = os.path.basename(rel_path)
    lower_name = basename.lower()
    if lower_name == 'makefile':
        return 'makefile'
    if lower_name == 'dockerfile':
        return 'dockerfile'

    _, ext = os.path.splitext(lower_name)
    if ext in EXT_TO_LANG:
        return EXT_TO_LANG[ext]

    if first_line.startswith('#!'):
        if 'python' in first_line:
            return 'python'
        if 'sh' in first_line:
            return 'bash'
        if 'perl' in first_line:
            return 'perl'

    return 'text'


def make_fence(content: str) -> str:
    """Return a backtick fence longer than any backtick run in content."""
    runs = re.findall(r'`+', content)
    longest = max((len(r) for r in runs), default=2)
    return '`' * max(4, longest + 1)


def indent_block(text: str, spaces: int = 4) -> str:
    """Indent all non-empty lines by the given number of spaces."""
    prefix = ' ' * spaces
    return '\n'.join(f"{prefix}{line}" if line else '' for line in text.splitlines())


def is_binary_bytes(sample: bytes) -> bool:
    """Heuristic check for binary files."""
    return b'\x00' in sample


def collect_app_files(folder_path: str, exclude_names: set = None):
    """
    Walk an application folder and return relative POSIX paths for all files
    other than the top-level README.md, ordered with submission scripts first,
    then top-level files, then nested files (alphabetically within each group).
    """
    exclude_names = exclude_names or set()
    collected = []

    for dirpath, dirnames, filenames in os.walk(folder_path):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith('.'))
        for filename in sorted(filenames):
            if filename.startswith('.'):
                continue
            full_path = os.path.join(dirpath, filename)
            rel_path = os.path.relpath(full_path, folder_path).replace(os.sep, '/')
            if rel_path.lower() == 'readme.md' or rel_path in exclude_names:
                continue
            collected.append((rel_path, full_path))

    def sort_key(item):
        rel_path = item[0]
        is_nested = '/' in rel_path
        basename = os.path.basename(rel_path).lower()
        _, ext = os.path.splitext(basename)
        is_script = (
            ext in SCRIPT_EXTENSIONS
            or basename.startswith(('sbatch', 'submit', 'run'))
        )
        # Priority: 0 = top-level scripts, 1 = other top-level files, 2 = nested files
        if not is_nested and is_script:
            group = 0
        elif not is_nested:
            group = 1
        else:
            group = 2
        return (group, rel_path.lower())

    return sorted(collected, key=sort_key)


def create_app_archive(folder_name: str, folder_path: str, files) -> str:
    """Create a .tar.gz bundle of all application files inside the staged folder."""
    archive_name = f"{folder_name}.tar.gz"
    archive_path = os.path.join(folder_path, archive_name)
    with tarfile.open(archive_path, 'w:gz') as tar:
        readme_path = os.path.join(folder_path, 'README.md')
        if os.path.exists(readme_path):
            tar.add(readme_path, arcname=f"{folder_name}/README.md")
        for rel_path, full_path in files:
            tar.add(full_path, arcname=f"{folder_name}/{rel_path}")
    return archive_name


def render_files_section(folder_name: str, folder_path: str) -> str:
    """
    Generate a Markdown section displaying the folder's scripts and input files
    using MkDocs Material content tabs (for scripts & small files) and
    collapsible previews (for large or binary files), plus direct downloads.
    """
    files = collect_app_files(folder_path)
    if not files:
        return ''

    archive_name = create_app_archive(folder_name, folder_path, files)

    inline_blocks = []
    large_or_binary_blocks = []

    for rel_path, full_path in files:
        size_bytes = os.path.getsize(full_path)
        size_label = format_size(size_bytes)
        dl_name = os.path.basename(rel_path)

        with open(full_path, 'rb') as fp:
            raw = fp.read()

        binary = is_binary_bytes(raw[:8192])
        text = None
        if not binary:
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError:
                binary = True

        if binary:
            large_or_binary_blocks.append(
                f'??? abstract "`{rel_path}` ({size_label} — binary file)"\n\n'
                f'    Binary file — preview not available.\n\n'
                f'    [Download `{dl_name}`]({rel_path}){{ .md-button download="{dl_name}" }}\n'
            )
            continue

        lines = text.splitlines()
        line_count = len(lines)
        first_line = lines[0] if lines else ''
        lang = detect_language(rel_path, first_line)

        if size_bytes <= MAX_INLINE_BYTES and line_count <= MAX_INLINE_LINES:
            fence = make_fence(text)
            body = (
                f'{fence}{lang} title="{rel_path}" linenums="1"\n'
                f'{text.rstrip()}\n'
                f'{fence}\n\n'
                f'[Download `{dl_name}` ({size_label})]({rel_path}){{ download="{dl_name}" }}'
            )
            inline_blocks.append(f'=== "{rel_path}"\n\n{indent_block(body)}\n')
        else:
            preview_text = '\n'.join(lines[:PREVIEW_LINES])
            fence = make_fence(preview_text)
            body = (
                f'Showing first {PREVIEW_LINES} of {line_count:,} lines ({size_label}).\n\n'
                f'[Download full `{dl_name}`]({rel_path}){{ .md-button download="{dl_name}" }}\n\n'
                f'{fence}{lang} title="{rel_path} (preview)" linenums="1"\n'
                f'{preview_text}\n'
                f'{fence}'
            )
            large_or_binary_blocks.append(
                f'??? note "`{rel_path}` ({size_label} — {line_count:,} lines)"\n\n'
                f'{indent_block(body)}\n'
            )

    parts = [
        '\n\n---\n\n',
        '## Scripts & Input Files\n\n',
        f'[Download all files (`{archive_name}`)]({archive_name})'
        f'{{ .md-button download="{archive_name}" }}\n\n',
    ]

    if inline_blocks:
        parts.append('\n'.join(inline_blocks))

    if large_or_binary_blocks:
        if inline_blocks:
            parts.append('\n### Additional / Large Files\n\n')
        parts.append('\n'.join(large_or_binary_blocks))

    return ''.join(parts)


def find_application_folders(root_dir: str, extra_ignored: set = None):
    """
    Finds all non-hidden directories containing a README.md,
    ignoring build artifacts, git internals, and cache directories.
    Returns them sorted alphabetically.
    """
    ignored = {
        'public',
        'site',
        '_site',
        'docs',
        'dist',
        'build',
        'node_modules',
        'vendor',
        '__pycache__',
        '.git',
        '.github',
        '.cache',
        '.vscode',
        '.idea',
        'venv',
        '.venv',
        'env',
        '.env',
    }
    if extra_ignored:
        ignored.update(extra_ignored)

    folders = []
    for entry in os.listdir(root_dir):
        full_path = os.path.join(root_dir, entry)
        if (
            os.path.isdir(full_path)
            and not entry.startswith('.')
            and not entry.startswith('_')
            and entry not in ignored
        ):
            readme_path = os.path.join(full_path, 'README.md')
            if os.path.exists(readme_path):
                folders.append(entry)

    # Sort alphabetically (case-insensitive)
    return sorted(folders, key=lambda s: s.lower())


def build_docs(output_dir: str = 'public', serve: bool = False, port: int = 8000):
    # Resolve repository root based on the script location
    root_dir = os.path.dirname(os.path.abspath(__file__))

    # Exclude output_dir from application discovery
    out_dirname = os.path.basename(os.path.abspath(output_dir))
    folders = find_application_folders(root_dir, extra_ignored={out_dirname})

    print(f"Discovered {len(folders)} application folders (sorted alphabetically):")
    for f in folders:
        print(f"  - {f}")

    with tempfile.TemporaryDirectory() as temp_dir:
        staging_docs = os.path.join(temp_dir, 'docs')
        os.makedirs(staging_docs, exist_ok=True)

        # 1. Root README as index.md (Home)
        root_readme = os.path.join(root_dir, 'README.md')
        if os.path.exists(root_readme):
            with open(root_readme, 'r', encoding='utf-8') as fp:
                root_content = sanitize_markdown_fences(fp.read())
            with open(os.path.join(staging_docs, 'index.md'), 'w', encoding='utf-8') as fp:
                fp.write(root_content)

        # 2. Add each folder sorted alphabetically
        nav = [{'Home': 'index.md'}]
        for folder in folders:
            src_folder = os.path.join(root_dir, folder)
            dest_folder = os.path.join(staging_docs, folder)
            # Copy folder while ignoring hidden/temporary files
            shutil.copytree(
                src_folder,
                dest_folder,
                ignore=shutil.ignore_patterns('.*', '*.swp', '*~', '__pycache__'),
            )
            # Create archive from untouched staged files and render files section
            files_md = render_files_section(folder, dest_folder)
            staged_readme = os.path.join(dest_folder, 'README.md')
            with open(staged_readme, 'r', encoding='utf-8') as fp:
                readme_content = sanitize_markdown_fences(fp.read())
            with open(staged_readme, 'w', encoding='utf-8') as fp:
                fp.write(readme_content + files_md)

            nav.append({folder: f'{folder}/README.md'})

        target_site_dir = os.path.abspath(output_dir)

        cfg = {
            'site_name': 'Toubkal HPC Applications',
            'site_description': (
                'Application run examples and benchmarks on Toubkal supercomputer'
            ),
            'theme': {
                'name': 'material',
                'palette': [
                    {
                        'scheme': 'slate',
                        'primary': 'indigo',
                        'accent': 'indigo',
                        'toggle': {
                            'icon': 'material/weather-sunny',
                            'name': 'Switch to light mode',
                        },
                    },
                    {
                        'scheme': 'default',
                        'primary': 'indigo',
                        'accent': 'indigo',
                        'toggle': {
                            'icon': 'material/weather-night',
                            'name': 'Switch to dark mode',
                        },
                    },
                ],
                'features': [
                    'navigation.instant',
                    'navigation.tracking',
                    'navigation.top',
                    'search.suggest',
                    'search.highlight',
                    'content.code.copy',
                ],
            },
            'markdown_extensions': [
                'admonition',
                'attr_list',
                'pymdownx.details',
                'pymdownx.superfences',
                {'pymdownx.highlight': {'anchor_linenums': True}},
                'pymdownx.inlinehilite',
                {'pymdownx.tabbed': {'alternate_style': True}},
                'tables',
            ],
            'docs_dir': staging_docs,
            'site_dir': target_site_dir,
            'nav': nav,
        }

        # Set site_url if provided by GitLab CI environment
        pages_url = os.environ.get('CI_PAGES_URL')
        if pages_url:
            cfg['site_url'] = pages_url

        config_path = os.path.join(temp_dir, 'mkdocs.yml')
        with open(config_path, 'w', encoding='utf-8') as fp:
            yaml.dump(cfg, fp, sort_keys=False)

        if serve:
            print(f"Launching mkdocs development server on http://127.0.0.1:{port} ...")
            subprocess.run(
                [
                    sys.executable,
                    '-m',
                    'mkdocs',
                    'serve',
                    '-f',
                    config_path,
                    '-a',
                    f'127.0.0.1:{port}',
                ]
            )
        else:
            print(f"Building documentation into '{output_dir}'...")
            subprocess.run(
                [sys.executable, '-m', 'mkdocs', 'build', '-f', config_path],
                check=True,
            )
            print(f"Documentation successfully built into '{output_dir}'.")


if __name__ == '__main__':
    parser = argparse.ArgumentParser(
        description="Build Toubkal HPC documentation dynamically."
    )
    parser.add_argument(
        '--output',
        default='public',
        help="Output directory for static site (default: public)",
    )
    parser.add_argument(
        '--serve',
        action='store_true',
        help="Start local development server instead of building",
    )
    parser.add_argument(
        '--port',
        type=int,
        default=8000,
        help="Port for local development server (default: 8000)",
    )
    args = parser.parse_args()

    build_docs(output_dir=args.output, serve=args.serve, port=args.port)
