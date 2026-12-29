#!/usr/bin/env python3
"""Pack the locked Test tab sources and dependencies for offline customer builds."""

import argparse
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
import tempfile
import tomllib


ARCHIVE = 'xenia-seed.tar.gz'
PACKAGE_TOKEN = '@@XENIA_PACKAGE_NAME@@'
TAB_TOKEN = '@@XENIA_TAB_ID@@'
SMOKE_PACKAGE = 'cartridge-offline-smoke'
VENDOR_DEST = Path('/usr/share/homeserver/xenia-seed/vendor')
NAME_LINE = r'(?m)^([ \t]*name[ \t]*=[ \t]*).+$'


def replace_once(pattern, replacement, text, label):
    updated, count = re.subn(pattern, replacement, text)
    if count != 1:
        raise ValueError(f'{label}: expected one match, found {count}')
    return updated


def tokenize_package(block, label):
    return replace_once(NAME_LINE, r'\g<1>"' + PACKAGE_TOKEN + '"', block, label)


def check_package_template(text, expected, label):
    if text.count(PACKAGE_TOKEN) != 1:
        raise ValueError(f'{label}: expected exactly one package token')
    if tomllib.loads(text.replace(PACKAGE_TOKEN, SMOKE_PACKAGE)) != expected:
        raise ValueError(f'{label}: materializing changed more than the root package name')


def manifest_template(text):
    original = tomllib.loads(text)
    package_name = original['package']['name']
    template = replace_once(
        r'(?ms)^\[package\][ \t]*\n.*?(?=^\[|\Z)',
        lambda match: tokenize_package(match[0], 'Cargo.toml [package]'),
        text, 'Cargo.toml [package]',
    )
    original['package']['name'] = SMOKE_PACKAGE
    check_package_template(template, original, 'Cargo.toml')
    return template, package_name


def lock_template(text, package_name):
    original = tomllib.loads(text)
    blocks = re.split(r'(?m)(?=^\[\[package\]\][ \t]*$)', text)
    roots = [i for i, block in enumerate(blocks[1:], 1)
             if 'source' not in tomllib.loads(block)['package'][0]]
    if len(roots) != 1:
        raise ValueError(f'Cargo.lock: expected one source-less package, found {len(roots)}')
    (root,) = (package for package in original['package'] if 'source' not in package)
    if root['name'] != package_name:
        raise ValueError('Cargo.lock: source-less package does not match Cargo.toml')
    index = roots[0]
    blocks[index] = tokenize_package(blocks[index], 'Cargo.lock root package')
    template = ''.join(blocks)
    root['name'] = SMOKE_PACKAGE
    check_package_template(template, original, 'Cargo.lock')
    return template, len(original['package']) - 1


def vendor_config(repo, vendor, vendor_dest, kit):
    config = subprocess.run(['cargo', 'vendor', '--locked', str(vendor)], cwd=repo,
                            check=True, stdout=subprocess.PIPE, text=True).stdout
    expected = tomllib.loads(config)
    sources = expected['source']
    git_source = sources[f'git+{kit["git"]}?rev={kit["rev"]}']
    vendor_source = sources[sources['crates-io']['replace-with']]
    if (sources[git_source['replace-with']] is not vendor_source or
            Path(vendor_source['directory']) != vendor):
        raise ValueError('cargo vendor did not point both locked sources at the staged vendor tree')
    vendor_source['directory'] = str(vendor_dest)
    config = replace_once(r'(?m)^([ \t]*directory[ \t]*=[ \t]*).+$',
                          lambda match: match[1] + json.dumps(str(vendor_dest), ensure_ascii=False),
                          config, 'cargo vendor directory')
    if tomllib.loads(config) != expected:
        raise ValueError('rewriting cargo vendor config changed more than its directory')
    return config


def restore_kit_workspace_files(vendor):
    # Cargo splits the Git workspace into sibling crates. The macro crate's
    # relative paths still expect these two files at the original workspace root.
    macros = vendor / 'xenia-kit-explain-macros/src/lib.rs'
    if '#[path = "../../src/explain.rs"]' not in macros.read_text(encoding='utf-8'):
        return
    for relative in ('src/explain.rs', 'style/explain-words.json'):
        target = vendor / relative
        target.parent.mkdir(exist_ok=True)
        if target.exists():
            raise ValueError(f'cannot restore xenia-kit workspace file over {target}')
        shutil.copyfile(vendor / 'xenia-kit' / relative, target)


def write_archive(stage, output):
    files = [stage / 'manifest.json']
    for name in ('template', 'vendor'):
        tree = stage / name
        files.extend([tree, *tree.rglob('*')])
    with output.open('wb') as raw, gzip.GzipFile(filename='', mode='wb', fileobj=raw, mtime=0) as compressed:
        with tarfile.open(fileobj=compressed, mode='w|') as archive:
            for path in sorted(files, key=lambda p: p.relative_to(stage).as_posix()):
                info = archive.gettarinfo(str(path), arcname=path.relative_to(stage).as_posix())
                info.uid = info.gid = info.mtime = 0
                info.uname = info.gname = ''
                if info.isdir():
                    info.mode = 0o755
                    archive.addfile(info)
                elif info.isreg():
                    info.mode = 0o755 if info.mode & 0o111 else 0o644
                    with path.open('rb') as content:
                        archive.addfile(info, content)
                else:
                    raise ValueError(f'cannot pack unexpected file type: {info.name}')


def build(repo, out_dir, source_sha, vendor_dest):
    cargo_text = (repo / 'Cargo.toml').read_text(encoding='utf-8')
    cargo = tomllib.loads(cargo_text)
    kit = cargo['dependencies']['xenia-kit']
    cargo_in, package_name = manifest_template(cargo_text)
    lock_bytes = (repo / 'Cargo.lock').read_bytes()
    lock_in, external_count = lock_template(lock_bytes.decode('utf-8'), package_name)
    css = replace_once(r'data-pane-panel="test"', f'data-pane-panel="{TAB_TOKEN}"',
                       (repo / 'static/pack.css').read_text(encoding='utf-8'), 'static/pack.css')
    if css.count(TAB_TOKEN) != 1:
        raise ValueError('static/pack.css: expected exactly one tab token')

    out_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.xenia-seed-', dir=out_dir) as tmp:
        stage = Path(tmp)
        template = stage / 'template'
        vendor = stage / 'vendor'
        (template / '.cargo').mkdir(parents=True)
        (template / 'static').mkdir()
        for name, content in (('Cargo.toml.in', cargo_in), ('Cargo.lock.in', lock_in),
                              ('static/pack.css', css), ('.gitignore', '/target/\n/.release/\n')):
            (template / name).write_text(content, encoding='utf-8')
        for name in ('build.rs', 'cartridge.json'):
            shutil.copyfile(repo / name, template / name)
        shutil.copytree(repo / 'src', template / 'src')
        shutil.copyfile(repo / 'seed/customer-woodpecker.yml', template / '.woodpecker.yml')
        config = vendor_config(repo, vendor, vendor_dest, kit)
        restore_kit_workspace_files(vendor)
        (template / '.cargo/config.toml').write_text(config, encoding='utf-8')
        vendored_count = sum(1 for _ in vendor.glob('*/.cargo-checksum.json'))
        if vendored_count != external_count:
            raise ValueError(f'Cargo.lock has {external_count} external packages; vendored {vendored_count}')

        manifest = {
            'schema': 'homeserver.xenia.seed.v1',
            'source_sha': source_sha,
            'rust_version': cargo['package']['rust-version'],
            'xenia_kit_rev': kit['rev'],
            'cargo_lock_sha256': hashlib.sha256(lock_bytes).hexdigest(),
            'vendor_package_count': vendored_count,
            'vendor_dest': str(vendor_dest),
            'template_files': sorted(p.relative_to(template).as_posix()
                                     for p in template.rglob('*') if p.is_file()),
        }
        (stage / 'manifest.json').write_text(json.dumps(manifest, indent=2) + '\n', encoding='utf-8')
        output = stage / ARCHIVE
        write_archive(stage, output)
        with output.open('rb') as content:
            checksum = hashlib.file_digest(content, 'sha256').hexdigest()
        checksum_file = stage / (ARCHIVE + '.sha256')
        checksum_file.write_text(f'{checksum}  {ARCHIVE}\n', encoding='ascii')
        output.replace(out_dir / output.name)
        checksum_file.replace(out_dir / checksum_file.name)
        print(f'Wrote {out_dir / ARCHIVE} ({vendored_count} vendored packages)')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--repo-root', type=Path, default=Path('.'))
    parser.add_argument('--out-dir', type=Path, required=True)
    parser.add_argument('--source-sha', help='Defaults to CI_COMMIT_SHA, then git rev-parse HEAD')
    parser.add_argument('--vendor-dest', type=Path, default=VENDOR_DEST)
    args = parser.parse_args()
    repo = args.repo_root.resolve()
    if not args.vendor_dest.is_absolute():
        parser.error('--vendor-dest must be an absolute installed path')
    try:
        source_sha = args.source_sha if args.source_sha is not None else os.environ.get('CI_COMMIT_SHA')
        if source_sha is None:
            source_sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
        if re.fullmatch(r'[0-9a-fA-F]{40}', source_sha) is None:
            raise ValueError('source SHA must be exactly 40 hexadecimal characters')
        build(repo, args.out_dir.resolve(), source_sha.lower(), args.vendor_dest)
    except (OSError, subprocess.CalledProcessError, KeyError, ValueError) as exc:
        parser.exit(1, f'build-xenia-seed: {exc}\n')


if __name__ == '__main__':
    main()
