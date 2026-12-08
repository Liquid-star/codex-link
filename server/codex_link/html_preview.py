"""Render bounded, project-local HTML assets without giving the document a network origin."""
import base64
from html import escape
from html.parser import HTMLParser
import os
from pathlib import PurePosixPath
from urllib.parse import unquote, urlsplit

from .project_files import open_entry, path_parts
from .security import ApiError

HTML_PREVIEW_PATH = '/api/html-preview'
HTML_FRAME_PATHS = (HTML_PREVIEW_PATH,)
HTML_SUFFIXES = {'.htm', '.html'}
MAX_HTML_BYTES = 8 * 1024 * 1024
MAX_HTML_RESPONSE = 16 * 1024 * 1024
MAX_RELATIVE_ASSETS = 48

HTML_FRAME_POLICY = (
    "sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' data:; "
    "style-src 'unsafe-inline' data:; img-src data: blob:; font-src data:; media-src data: blob:; "
    "connect-src 'none'; worker-src 'none'; frame-src 'none'; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'self'"
)

ASSET_TYPES = {
    'script': {'.js': 'text/javascript', '.mjs': 'text/javascript'},
    'link': {'.css': 'text/css'},
    'img': {'.png': 'image/png', '.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
            '.gif': 'image/gif', '.webp': 'image/webp', '.svg': 'image/svg+xml',
            '.avif': 'image/avif'},
}


def too_large():
    return ApiError('html_too_large', 'HTML 预览超过大小上限，可下载原文件。', 413)


def read_html(stream):
    data = stream.read(MAX_HTML_BYTES + 1)
    if len(data) > MAX_HTML_BYTES:
        raise too_large()
    try:
        source = data.decode('utf-8-sig')
    except UnicodeDecodeError as error:
        raise ApiError('html_encoding', 'HTML 请保存为 UTF-8，或下载原文件。', 415) from error
    if '\0' in source:
        raise ApiError('html_encoding', 'HTML 文件含有无效字符，可下载原文件。', 415)
    return source


class Package(HTMLParser):
    def __init__(self, directory, resources, head):
        super().__init__(convert_charrefs=False)
        self.directory = directory
        self.resources = resources
        self.head = head
        self.assets = {}
        self.output = bytearray()

    def append(self, markup):
        fragment = markup.encode('utf-8')
        if len(self.output) + len(fragment) > MAX_HTML_RESPONSE:
            raise too_large()
        self.output.extend(fragment)

    def asset(self, tag, value):
        if self.resources is not None:
            return self.resources.get((tag, value))
        if not value or len(value) > 1600:
            return None
        try:
            url = urlsplit(value)
            relative = unquote(url.path, errors='strict').removeprefix('./')
            if url.scheme or url.netloc or relative.startswith('/') or not relative:
                return None
            path_parts(relative)
        except (ValueError, UnicodeError, ApiError):
            return None
        mime = ASSET_TYPES[tag].get(PurePosixPath(relative).suffix.lower())
        if not mime:
            return None
        if relative not in self.assets:
            if len(self.assets) >= MAX_RELATIVE_ASSETS:
                raise too_large()
            try:
                with open_entry(self.directory, relative) as (descriptor, _, info):
                    maximum = min(MAX_HTML_BYTES, (MAX_HTML_RESPONSE - len(self.output)) * 3 // 4)
                    if info.st_size > maximum:
                        raise too_large()
                    with os.fdopen(descriptor, 'rb', closefd=False) as stream:
                        data = stream.read(maximum + 1)
                    if len(data) > maximum:
                        raise too_large()
            except ApiError as error:
                if error.code == 'html_too_large':
                    raise
                return None
            self.assets[relative] = 'data:' + mime + ';base64,' + base64.b64encode(data).decode('ascii')
        return self.assets[relative]

    def start(self, tag, attrs, closing):
        attribute = 'href' if tag == 'link' else 'src'
        if tag in ASSET_TYPES and (tag != 'link' or 'stylesheet' in (dict(attrs).get('rel') or '').lower().split()):
            data = self.asset(tag, dict(attrs).get(attribute))
            if data:
                values = [(key, data if key == attribute else value) for key, value in attrs]
                fields = [' ' + key if value is None else ' ' + key + '="' + escape(value, quote=True) + '"'
                          for key, value in values]
                self.append('<' + tag + ''.join(fields) + closing)
                return
        self.append(self.get_starttag_text())
        if tag == 'head' and self.head:
            self.append(self.head)
            self.head = ''

    def handle_starttag(self, tag, attrs):
        self.start(tag, attrs, '>')

    def handle_startendtag(self, tag, attrs):
        self.start(tag, attrs, '/>')

    def handle_endtag(self, tag):
        self.append('</' + tag + '>')

    def handle_data(self, data):
        self.append(data)

    def handle_decl(self, decl):
        self.append('<!' + decl + '>')

    def handle_comment(self, comment):
        self.append('<!--' + comment + '-->')

    def handle_entityref(self, name):
        self.append('&' + name + ';')

    def handle_charref(self, name):
        self.append('&#' + name + ';')


def html_document(source, directory=None, *, resources=None, head=''):
    if directory is None and resources is None:
        return source.encode('utf-8')
    package = Package(directory, resources, head)
    try:
        package.feed(source)
        package.close()
    except (AssertionError, ValueError) as error:
        raise ApiError('html_invalid', 'HTML 的标记无法读取，可查看源码。', 415) from error
    return package.output
