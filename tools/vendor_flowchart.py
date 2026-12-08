#!/usr/bin/env python3
"""Regenerate the offline flowchart engine on a Linux x86-64 build host."""
import base64
import hashlib
import io
import json
from pathlib import Path, PurePosixPath
import platform
import shutil
import subprocess
import tarfile
import tempfile
from urllib.request import urlopen


REGISTRY = 'https://registry.npmjs.org/'
PACKAGES = {
    'beautiful-mermaid': (
        'beautiful-mermaid/-/beautiful-mermaid-1.1.3.tgz',
        'TItrtrAyHp1vwFfFVYauWGrquouk/6SS21Aq3RsxindSYZODcN4xYrPZD6BiZRU+o5mKJzDPz9MUSMvELdylyg==',
    ),
    'elkjs': (
        'elkjs/-/elkjs-0.11.0.tgz',
        'u4J8h9mwEDaYMqo0RYJpqNMFDoMK7f+pu4GjcV+N8jIC7TRdORgzkfSjTJemhqONFfH6fBI3wpysgWbhgVWIXw==',
    ),
    'esbuild': (
        '@esbuild/linux-x64/-/linux-x64-0.28.2.tgz',
        '4xTZr1FUmSoQW4XIWmit3tzQrUTZM+N3P0XV8xROKYF50XfI7xeO90+1bZvNwxIufQ9hDQVRJH5YhgPVF8A/HQ==',
    ),
}
DESTINATION = Path(__file__).resolve().parents[1] / 'web/vendor/mermaid-flow-1.1.3'


def unpack(name, directory):
    address, integrity = PACKAGES[name]
    with urlopen(REGISTRY + address, timeout=25) as response:
        archive = response.read(20 * 1024 * 1024 + 1)
    if base64.b64encode(hashlib.sha512(archive).digest()).decode() != integrity:
        raise ValueError(f'{name} does not match the pinned archive hash')
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:gz') as package:
        for item in package.getmembers():
            relative = PurePosixPath(item.name).relative_to('package')
            if '..' in relative.parts or not item.isfile():
                continue
            file = directory / relative
            file.parent.mkdir(parents=True, exist_ok=True)
            with package.extractfile(item) as source, file.open('wb') as output:
                shutil.copyfileobj(source, output)


def adapt_parser(source):
    original = source.read_text()
    before, after = original.split('// State diagram parser', 1)
    fixes = {
        '      if (completed) {': "      if (!completed) throw new Error('Unexpected subgraph end')\n      {",
        '  return graph\n}': "  if (subgraphStack.length) throw new Error('Unclosed subgraph')\n  return graph\n}",
        "        id = rest.replace(/\\s+/g, '_').replace(/[^\\w]/g, '')":
            "        id = rest.replace(/\\s+/g, '_').replace(/[^\\w]/g, '') || 'group_' + i",
    }
    for old, new in fixes.items():
        if before.count(old) != 1:
            raise ValueError('Pinned flowchart parser changed')
        before = before.replace(old, new)
    original = before + '// State diagram parser' + after
    fixes = {
        r'const BARE_NODE_REGEX = /^([\w-]+)/':
            r'const BARE_NODE_REGEX = /^([\w-]+?)(?=$|\s|&|:::|<?(?:-->|---|-\.->|-\.-|==>|===|--(?=\s)|-\.(?=\s)|==(?=\s)))/',
        r'(?:\|([^|]*)\|)?/': r'(?:\s*\|([^|]*)\|)?/',
        '  if (!firstGroup || firstGroup.ids.length === 0) return':
            "  if (!firstGroup || firstGroup.ids.length === 0) throw new Error('Unsupported node')",
        '      if (!textMatch) break': "      if (!textMatch) throw new Error('Unsupported edge')",
        '    if (!nextGroup || nextGroup.ids.length === 0) break':
            "    if (!nextGroup || nextGroup.ids.length === 0) throw new Error('Missing edge endpoint')",
        '    if (!next) break': "    if (!next) throw new Error('Missing node in group')",
        '        graph.edges.push({\n          source: sourceId,':
            "        if (graph.edges.length >= 384) throw new Error('Too many edges')\n        graph.edges.push({\n          source: sourceId,",
        "      const label = normalizeBrTags(match[2]!)":
            r'''      const label = normalizeBrTags(match[2]!.replace(/^"([\s\S]*)"$/, '$1'))''',
        '''  const isNew = !graph.nodes.has(node.id)
  if (isNew) {
    graph.nodes.set(node.id, node)
  }
  trackInSubgraph''':
            '''  if (!graph.nodes.has(node.id) && graph.nodes.size >= 160) throw new Error('Too many nodes')
  graph.nodes.set(node.id, node)
  trackInSubgraph''',
    }
    for old, new in fixes.items():
        if original.count(old) != 1:
            raise ValueError(f'Pinned parser changed near {old!r}')
        original = original.replace(old, new)
    source.write_text(original)


def adapt_layout(source):
    # The ELK bundle uses its in-process worker adapter. The browser Worker
    # global stays intact while the adapter runs.
    original = source.read_text()
    start = original.index('  // Bun defines ' )
    end = original.index('  // Flush captured callbacks', start)
    source.write_text(original[:start] + '''  try {
    elk = new ELKBundled()
  } finally {
    globalThis.setTimeout = origSetTimeout
  }

''' + original[end:])


def main():
    if platform.system() != 'Linux' or platform.machine() != 'x86_64':
        raise SystemExit('This regeneration command uses the pinned Linux x86-64 esbuild binary.')
    with tempfile.TemporaryDirectory(prefix='codex-link-flowchart-') as temporary:
        root = Path(temporary)
        modules = root / 'node_modules'
        for name in PACKAGES:
            unpack(name, modules / name)
        mermaid = modules / 'beautiful-mermaid'
        elk = modules / 'elkjs'
        adapt_parser(mermaid / 'src/parser.ts')
        adapt_layout(mermaid / 'src/elk-instance.ts')
        entry = root / 'flowchart-entry.ts'
        entry.write_text('''export { parseMermaid } from './node_modules/beautiful-mermaid/src/parser.ts';
export { layoutGraphSync } from './node_modules/beautiful-mermaid/src/layout.ts';
export { renderSvg } from './node_modules/beautiful-mermaid/src/renderer.ts';
''')
        binary = modules / 'esbuild/bin/esbuild'
        binary.chmod(0o700)
        bundle = root / 'flowchart.min.js'
        subprocess.run([str(binary), entry.name, '--bundle', '--platform=browser', '--target=es2020',
                        '--format=iife', '--global-name=CodexFlowEngine', '--minify', '--legal-comments=none',
                        '--define:global=globalThis', '--define:self=undefined',
                        '--outfile=' + bundle.name], cwd=root, check=True)
        if bundle.stat().st_size > 2 * 1024 * 1024:
            raise ValueError('Flowchart asset exceeds the installer limit')
        DESTINATION.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(bundle, DESTINATION / bundle.name)
        licenses = (
            ('beautiful-mermaid', mermaid / 'LICENSE'),
            ('elkjs', next(iter(sorted(elk.glob('LICENSE*'))))),
        )
        for name, license_path in licenses:
            shutil.copyfile(license_path, DESTINATION / f'LICENSE.{name}')
        notice = {
            'sources': {name: {'archive': REGISTRY + address, 'integrity': 'sha512-' + digest}
                        for name, (address, digest) in PACKAGES.items()},
            'elkSource': 'https://github.com/kieler/elkjs/tree/37e798513db6e88b2e205b8239ed4e387d5f24d0',
            'elkLicense': 'EPL-2.0',
            'changes': 'Flowchart parser accepts compact edges and rejects unparsed statements. See tools/vendor_flowchart.py.',
            'sha256': hashlib.sha256(bundle.read_bytes()).hexdigest(),
        }
        (DESTINATION / 'NOTICE.json').write_text(json.dumps(notice, indent=2) + '\n')


if __name__ == '__main__':
    main()
