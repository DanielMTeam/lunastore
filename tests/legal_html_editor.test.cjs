const { test } = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('staticfiles/js/legal_html_editor.js', 'utf8');

function createMockNode(nodeType, nodeName, attrs, children, nodeValue) {
    const attrList = attrs
        ? Object.keys(attrs).map((k) => ({ name: k, value: attrs[k] }))
        : [];
    const node = {
        nodeType,
        nodeName,
        nodeValue: nodeValue || '',
        attributes: attrList,
        childNodes: children || [],
        getAttribute(name) {
            const lower = String(name).toLowerCase();
            const found = this.attributes.find((a) => a.name.toLowerCase() === lower);
            return found ? found.value : null;
        },
        setAttribute(name, value) {
            const lower = String(name).toLowerCase();
            const found = this.attributes.find((a) => a.name.toLowerCase() === lower);
            if (found) {
                found.value = String(value);
            } else {
                this.attributes.push({ name: lower, value: String(value) });
            }
        },
        appendChild(child) {
            if (!child) return child;
            if (child.nodeType === 11) {
                for (const c of child.childNodes) {
                    this.childNodes.push(c);
                }
                child.childNodes = [];
            } else {
                this.childNodes.push(child);
            }
            return child;
        },
    };
    return node;
}

function el(tag, attrs, ...children) {
    const normalized = children.map((c) => (typeof c === 'string' ? txt(c) : c));
    return createMockNode(1, tag.toUpperCase(), attrs || {}, normalized);
}

function txt(value) {
    return createMockNode(3, '#text', null, [], value);
}

function createMockDocument() {
    return {
        createElement(tag) {
            return createMockNode(1, tag.toUpperCase(), {}, []);
        },
        createTextNode(value) {
            return txt(value);
        },
        createDocumentFragment() {
            return createMockNode(11, '#document-fragment', null, []);
        },
        querySelectorAll() {
            return [];
        },
    };
}

function serializeNode(node) {
    if (!node) return '';
    if (node.nodeType === 3) return node.nodeValue;
    if (node.nodeType === 11) return node.childNodes.map(serializeNode).join('');
    const tag = node.nodeName.toLowerCase();
    const attrs = node.attributes.map((a) => ` ${a.name}="${a.value}"`).join('');
    if (tag === 'br' || tag === 'hr') {
        return `<${tag}${attrs}>`;
    }
    return `<${tag}${attrs}>${node.childNodes.map(serializeNode).join('')}</${tag}>`;
}

function loadEditor() {
    const document = createMockDocument();
    const window = {};
    vm.runInNewContext(source, { window, document });
    return { editor: window.LunaHtmlEditor, document };
}

test('isSafeHref allows safe URLs and blocks dangerous schemes', () => {
    const { editor } = loadEditor();
    const allowed = [
        'https://lunastore.app/help_center.php?page=rules',
        'http://example.com',
        'mailto:admin@lunastore.app',
        '/help_center.php?page=privacy',
        '#section-1',
        '//spire.lunastore.app/file.png',
    ];
    for (const url of allowed) {
        assert.equal(editor.isSafeHref(url), true, `Expected safe: ${url}`);
    }

    const blocked = [
        '',
        '   ',
        '/\\evil.com',
        '//',
        'https://',
        'mailto:',
        'javascript:alert(1)',
        'JAVASCRIPT:void(0)',
        'java\tscript:alert(1)',
        'java\nscript:alert(1)',
        'data:text/html,<script>alert(1)</script>',
        'vbscript:msgbox(1)',
        'ftp://example.com/file',
    ];
    for (const url of blocked) {
        assert.equal(editor.isSafeHref(url), false, `Expected blocked: ${url}`);
    }
});

test('normalizeHref prepends https to bare domains and rejects unsafe schemes', () => {
    const { editor } = loadEditor();
    assert.equal(editor.normalizeHref(''), '');
    assert.equal(editor.normalizeHref('boosty.to/lunastore'), 'https://boosty.to/lunastore');
    assert.equal(editor.normalizeHref('https://example.com/a'), 'https://example.com/a');
    assert.equal(editor.normalizeHref('/help_center.php?page=rules'), '/help_center.php?page=rules');
    assert.equal(editor.normalizeHref('javascript:alert(1)'), null);
    assert.equal(editor.normalizeHref('data:text/html,hi'), null);
    assert.equal(editor.normalizeHref('not a valid url'), null);
});

test('formatHtml formats minified legal document HTML and is idempotent', () => {
    const { editor } = loadEditor();
    const minified =
        "<div>LunaStore является проектом. <br><br>Поддержать: <strong><em>(пометка 'LunaStore')</em></strong>: </div>" +
        '<h2><strong>DonatePay</strong>: </h2><ul><li>RU/BY: https://new.donatepay.ru/@myslivets</li>' +
        '<li>EN: https://new.donatepay.ru/en/@myslivets</li></ul>';

    const formatted = editor.formatHtml(minified);
    assert.ok(formatted.includes('\n<h2><strong>DonatePay</strong>:</h2>\n'));
    assert.ok(formatted.includes('<ul>\n  <li>RU/BY: https://new.donatepay.ru/@myslivets</li>\n  <li>EN: https://new.donatepay.ru/en/@myslivets</li>\n</ul>'));
    assert.equal(editor.formatHtml(formatted), formatted);
});

test('formatHtml preserves inline spacing and preformatted blocks', () => {
    const { editor } = loadEditor();
    const html = '<p>Hello <strong>world</strong>!</p><pre>line 1\n  line 2</pre>';
    const formatted = editor.formatHtml(html);
    assert.equal(formatted, '<p>Hello <strong>world</strong>!</p>\n<pre>line 1\n  line 2</pre>');
    assert.equal(editor.formatHtml(formatted), formatted);
});

test('sanitizeDomNode paste mode strips dangerous tags, attributes, and normalizes markup', () => {
    const { editor, document } = loadEditor();
    const input = el(
        'div',
        { class: 'WordSection1', style: 'color: red', onclick: 'alert(1)' },
        el('script', {}, 'alert(1)'),
        el('style', {}, 'body { display: none; }'),
        el('iframe', { src: 'https://evil.test' }),
        el('h1', { class: 'title' }, 'Heading'),
        el(
            'p',
            {},
            el('b', {}, 'Bold'),
            ' ',
            el('i', {}, 'Italic'),
            ' ',
            el('span', { style: 'font-weight:700;font-style:italic;' }, 'Docs'),
            ' ',
            el('a', { href: 'javascript:alert(1)', onclick: 'evil()' }, 'Bad'),
            ' ',
            el('a', { href: 'https://lunastore.app', class: 'ext' }, 'Good')
        )
    );

    const clean = editor.sanitizeDomNode(input, document, 'paste');
    assert.equal(
        serializeNode(clean),
        '<div><h2>Heading</h2><p><strong>Bold</strong> <em>Italic</em> <strong><em>Docs</em></strong> <a>Bad</a> <a href="https://lunastore.app">Good</a></p></div>'
    );
});

test('sanitizeDomNode preview and visual modes allowlist attrs and neutralize XSS', () => {
    const { editor, document } = loadEditor();
    const input = el(
        'div',
        { class: 'custom-box', style: 'position:fixed', id: 'content', name: 'content', contenteditable: 'false', onclick: 'alert(1)' },
        el('script', {}, 'evil()'),
        el('a', { href: 'https://lunastore.app', title: 'LunaStore' }, 'Site'),
        el('a', { href: 'javascript:alert(1)', target: 'evilframe' }, 'Unsafe'),
        el('img', { src: 'https://example.com/a.png', alt: 'Logo', srcset: 'javascript:alert(1)', onerror: 'alert(1)' })
    );

    const previewClean = editor.sanitizeDomNode(input, document, 'preview');
    assert.equal(
        serializeNode(previewClean),
        '<div class="custom-box"><a href="https://lunastore.app" title="LunaStore" target="_blank" rel="noopener noreferrer">Site</a><a>Unsafe</a><img src="https://example.com/a.png" alt="Logo"></img></div>'
    );

    const visualClean = editor.sanitizeDomNode(input, document, 'visual');
    assert.equal(
        serializeNode(visualClean),
        '<div class="custom-box"><a href="https://lunastore.app" title="LunaStore">Site</a><a>Unsafe</a><img src="https://example.com/a.png" alt="Logo"></img></div>'
    );
});

test('countStats returns word and character counts ignoring HTML markup', () => {
    const { editor } = loadEditor();
    const empty = editor.countStats('<p></p>');
    assert.equal(empty.words, 0);
    assert.equal(empty.chars, 0);
    const sample = editor.countStats('<h2>Rules</h2><p>Be <strong>kind</strong>!</p>');
    assert.equal(sample.words, 3);
    assert.equal(sample.chars, 14);
});
