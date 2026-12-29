/* html editor for legal documents in admin */
(function (window, document) {
    'use strict';

    var BLOCK_TAGS = {
        div: true, p: true, h1: true, h2: true, h3: true, h4: true, h5: true, h6: true,
        ul: true, ol: true, li: true, blockquote: true, hr: true,
        table: true, thead: true, tbody: true, tfoot: true, tr: true, th: true, td: true,
        section: true, article: true
    };

    var CONTAINER_TAGS = {
        ul: true, ol: true, blockquote: true, table: true, thead: true, tbody: true, tfoot: true, tr: true
    };

    var DROP_SUBTREE_TAGS = {
        script: true, style: true, iframe: true, object: true, embed: true,
        form: true, input: true, button: true, textarea: true, select: true,
        meta: true, link: true, title: true, head: true, noscript: true,
        svg: true, math: true
    };

    var PASTE_TAG_MAP = {
        b: 'strong',
        i: 'em',
        h1: 'h2',
        strike: 's'
    };

    var PASTE_ALLOWED_TAGS = {
        p: true, div: true, br: true, h2: true, h3: true, h4: true,
        strong: true, em: true, u: true, s: true, del: true,
        ul: true, ol: true, li: true, blockquote: true, hr: true,
        a: true, code: true, pre: true,
        table: true, thead: true, tbody: true, tr: true, th: true, td: true,
        sub: true, sup: true
    };

    var VISUAL_ALLOWED_TAGS = {
        div: true, p: true, h1: true, h2: true, h3: true, h4: true, h5: true, h6: true,
        br: true, hr: true, strong: true, b: true, em: true, i: true, u: true, s: true,
        del: true, ins: true, small: true, sub: true, sup: true,
        ul: true, ol: true, li: true, blockquote: true, a: true, code: true, pre: true,
        table: true, thead: true, tbody: true, tfoot: true, tr: true, th: true, td: true,
        span: true, img: true, dl: true, dt: true, dd: true
    };

    var VISUAL_ALLOWED_ATTRS = {
        class: true, title: true, dir: true, lang: true, align: true,
        alt: true, width: true, height: true, colspan: true, rowspan: true,
        href: true, src: true, target: true, rel: true
    };

    var BLOCK_SELECT_TAGS = {
        h2: true, h3: true, h4: true, blockquote: true, p: true
    };

    function trimStr(str) {
        return String(str || '').replace(/^\s+|\s+$/g, '');
    }

    function stripControlChars(str) {
        return trimStr(str).replace(/[\u0000-\u001F\u007F]/g, '');
    }

    function escapeHtml(str) {
        return String(str || '')
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;');
    }

    function toggleClass(el, className, active) {
        if (!el) return;
        var re = new RegExp('(^|\\s+)' + className + '(\\s+|$)', 'g');
        var next = trimStr((el.className || '').replace(re, ' '));
        if (active) {
            next = trimStr(next + ' ' + className);
        }
        el.className = next;
    }

    function closestTag(node, root, tagMap) {
        var cur = node;
        while (cur && cur !== root) {
            if (cur.nodeType === 1 && tagMap[cur.nodeName.toLowerCase()]) {
                return cur;
            }
            cur = cur.parentNode;
        }
        return null;
    }

    function isNodeInside(node, root) {
        var cur = node;
        while (cur) {
            if (cur === root) {
                return true;
            }
            cur = cur.parentNode;
        }
        return false;
    }

    function isSafeHref(url) {
        var cleaned = stripControlChars(url);
        if (!cleaned) {
            return false;
        }
        if (/^\/(?![\/\\])/.test(cleaned)) {
            return true;
        }
        if (/^\/\/[a-z0-9.-]+\.[a-z]{2,}(?:[\/?#].*)?$/i.test(cleaned)) {
            return true;
        }
        if (/^#/.test(cleaned)) {
            return true;
        }
        if (/^https?:\/\/[^\s\/$.?#][^\s]*$/i.test(cleaned)) {
            return true;
        }
        if (/^mailto:\S+$/i.test(cleaned)) {
            return true;
        }
        return false;
    }

    function normalizeHref(raw) {
        var cleaned = stripControlChars(raw);
        if (!cleaned) {
            return '';
        }
        if (isSafeHref(cleaned)) {
            return cleaned;
        }
        // reject unknown schemes like javascript:, data:, vbscript:
        var colonIdx = cleaned.indexOf(':');
        if (colonIdx !== -1) {
            var slashIdx = cleaned.indexOf('/');
            var queryIdx = cleaned.indexOf('?');
            var hashIdx = cleaned.indexOf('#');
            var firstSep = cleaned.length;
            if (slashIdx !== -1 && slashIdx < firstSep) firstSep = slashIdx;
            if (queryIdx !== -1 && queryIdx < firstSep) firstSep = queryIdx;
            if (hashIdx !== -1 && hashIdx < firstSep) firstSep = hashIdx;
            if (colonIdx < firstSep) {
                return null;
            }
        }
        if (/^[a-z0-9.-]+\.[a-z]{2,}(?:[/?#].*)?$/i.test(cleaned)) {
            return 'https://' + cleaned;
        }
        return null;
    }

    function repeatIndent(level) {
        var out = '';
        var i;
        for (i = 0; i < level; i++) {
            out += '  ';
        }
        return out;
    }

    function formatHtml(html) {
        var source = String(html || '');
        if (!trimStr(source)) {
            return '';
        }

        // keep <pre> blocks untouched via placeholders
        var preBlocks = [];
        source = source.replace(/<pre\b[^>]*>[\s\S]*?<\/pre>/gi, function (match) {
            var idx = preBlocks.length;
            preBlocks.push(match);
            return '\u0000LUNA_PRE_' + idx + '\u0000';
        });

        var tokens = source.match(/<!--[\s\S]*?-->|<[^>]+>|[^<]+/g) || [];
        var divHasBlockStack = [];
        var tokenMeta = [];
        var i, j, tok, m, tagName, isClose, isSelfClose;

        // mark divs that contain nested block tags so they get indented
        var divOpenIndices = [];
        for (i = 0; i < tokens.length; i++) {
            tok = tokens[i];
            if (tok.charAt(0) === '<' && tok.charAt(1) !== '!') {
                m = tok.match(/^<\s*(\/?)\s*([a-zA-Z][a-zA-Z0-9-]*)/);
                if (m) {
                    isClose = m[1] === '/';
                    tagName = m[2].toLowerCase();
                    isSelfClose = tagName === 'hr' || tagName === 'br' || /\/\s*>$/.test(tok);
                    tokenMeta.push({ isTag: true, isClose: isClose, isSelfClose: isSelfClose, tag: tagName, raw: tok, indentableDiv: false });
                    if (BLOCK_TAGS[tagName] && divOpenIndices.length > 0) {
                        if (!(isClose && tagName === 'div' && divOpenIndices[divOpenIndices.length - 1] === i)) {
                            for (j = 0; j < divOpenIndices.length; j++) {
                                tokenMeta[divOpenIndices[j]].indentableDiv = true;
                            }
                        }
                    }
                    if (!isClose && !isSelfClose && tagName === 'div') {
                        divOpenIndices.push(i);
                    } else if (isClose && tagName === 'div' && divOpenIndices.length > 0) {
                        divOpenIndices.pop();
                    }
                    continue;
                }
            }
            tokenMeta.push({ isTag: false, raw: tok });
        }

        var lines = [];
        var currentLine = '';
        var indent = 0;

        function pushBlockLine(text, level) {
            var trimmed = trimStr(text);
            if (trimmed) {
                lines.push(repeatIndent(level) + trimmed);
            }
        }

        function flushLine() {
            pushBlockLine(currentLine, indent);
            currentLine = '';
        }

        for (i = 0; i < tokenMeta.length; i++) {
            var info = tokenMeta[i];
            if (!info.isTag) {
                var text = info.raw;
                if (text.indexOf('\u0000LUNA_PRE_') !== -1) {
                    flushLine();
                    var parts = text.split(/(\u0000LUNA_PRE_\d+\u0000)/);
                    for (j = 0; j < parts.length; j++) {
                        if (/^\u0000LUNA_PRE_\d+\u0000$/.test(parts[j])) {
                            lines.push(repeatIndent(indent) + parts[j]);
                        } else if (trimStr(parts[j])) {
                            currentLine += parts[j].replace(/\s+/g, ' ');
                            flushLine();
                        }
                    }
                } else {
                    var normalized = text.replace(/\r?\n/g, ' ');
                    if (!currentLine && !trimStr(normalized)) {
                        continue;
                    }
                    currentLine += normalized;
                }
                continue;
            }

            tagName = info.tag;
            if (BLOCK_TAGS[tagName]) {
                if (tagName === 'hr') {
                    flushLine();
                    pushBlockLine(info.raw, indent);
                } else if (!info.isClose && !info.isSelfClose) {
                    var isContainer = Boolean(CONTAINER_TAGS[tagName]) || (tagName === 'div' && info.indentableDiv);
                    if (isContainer) {
                        flushLine();
                        pushBlockLine(info.raw, indent);
                        divHasBlockStack.push(tagName);
                        indent += 1;
                    } else {
                        flushLine();
                        currentLine = info.raw;
                    }
                } else if (info.isClose) {
                    var wasContainer = false;
                    if (divHasBlockStack.length > 0 && divHasBlockStack[divHasBlockStack.length - 1] === tagName) {
                        wasContainer = true;
                        divHasBlockStack.pop();
                    }
                    if (wasContainer) {
                        flushLine();
                        indent = indent > 0 ? indent - 1 : 0;
                        pushBlockLine(info.raw, indent);
                    } else {
                        currentLine = trimStr(currentLine) + info.raw;
                        flushLine();
                    }
                } else {
                    flushLine();
                    pushBlockLine(info.raw, indent);
                }
            } else {
                currentLine += info.raw;
            }
        }
        flushLine();

        var result = lines.join('\n').replace(/[ \t]+\n/g, '\n').replace(/\n{3,}/g, '\n\n');
        result = result.replace(/\u0000LUNA_PRE_(\d+)\u0000/g, function (_, idx) {
            return preBlocks[Number(idx)];
        });
        return trimStr(result);
    }

    function parseSpanStyles(styleStr) {
        var flags = { bold: false, italic: false, underline: false };
        if (!styleStr) {
            return flags;
        }
        var weightMatch = /font-weight\s*:\s*([a-z0-9]+)/i.exec(styleStr);
        if (weightMatch) {
            var w = weightMatch[1].toLowerCase();
            if (w === 'bold' || w === 'bolder' || (parseInt(w, 10) >= 600)) {
                flags.bold = true;
            }
        }
        if (/font-style\s*:\s*italic/i.test(styleStr)) {
            flags.italic = true;
        }
        if (/text-decoration(?:-line)?\s*:[^;]*underline/i.test(styleStr)) {
            flags.underline = true;
        }
        return flags;
    }

    function appendSanitizedChildren(srcNode, dstNode, targetDoc, mode) {
        var childNodes = srcNode.childNodes || [];
        var i, clean;
        for (i = 0; i < childNodes.length; i++) {
            clean = sanitizeDomNode(childNodes[i], targetDoc, mode);
            if (clean) {
                dstNode.appendChild(clean);
            }
        }
        return dstNode;
    }

    function sanitizeDomNode(node, targetDoc, mode) {
        if (!node) {
            return null;
        }
        if (node.nodeType === 3) {
            return targetDoc.createTextNode(node.nodeValue || '');
        }
        if (node.nodeType !== 1) {
            return null;
        }

        var rawTag = String(node.nodeName || '').toLowerCase();
        if (DROP_SUBTREE_TAGS[rawTag]) {
            return null;
        }

        if (mode === 'paste') {
            if (rawTag === 'span') {
                var flags = parseSpanStyles(node.getAttribute ? (node.getAttribute('style') || '') : '');
                var frag = targetDoc.createDocumentFragment();
                var container = frag;
                var wrapper;
                if (flags.bold) {
                    wrapper = targetDoc.createElement('strong');
                    container.appendChild(wrapper);
                    container = wrapper;
                }
                if (flags.italic) {
                    wrapper = targetDoc.createElement('em');
                    container.appendChild(wrapper);
                    container = wrapper;
                }
                if (flags.underline) {
                    wrapper = targetDoc.createElement('u');
                    container.appendChild(wrapper);
                    container = wrapper;
                }
                appendSanitizedChildren(node, container, targetDoc, mode);
                return frag;
            }

            var mappedTag = PASTE_TAG_MAP[rawTag] || rawTag;
            if (!PASTE_ALLOWED_TAGS[mappedTag]) {
                return appendSanitizedChildren(node, targetDoc.createDocumentFragment(), targetDoc, mode);
            }

            var pasteEl = targetDoc.createElement(mappedTag);
            if (mappedTag === 'a' && node.getAttribute) {
                var pasteHref = node.getAttribute('href');
                if (pasteHref && isSafeHref(pasteHref)) {
                    pasteEl.setAttribute('href', trimStr(pasteHref));
                }
            } else if ((mappedTag === 'td' || mappedTag === 'th') && node.getAttribute) {
                var colspan = node.getAttribute('colspan');
                var rowspan = node.getAttribute('rowspan');
                if (colspan && /^\d+$/.test(colspan)) {
                    pasteEl.setAttribute('colspan', colspan);
                }
                if (rowspan && /^\d+$/.test(rowspan)) {
                    pasteEl.setAttribute('rowspan', rowspan);
                }
            }
            return appendSanitizedChildren(node, pasteEl, targetDoc, mode);
        }

        // visual/preview mode: allowlist tags and attrs to avoid xss, css spoofing and dom clobbering
        if (!VISUAL_ALLOWED_TAGS[rawTag]) {
            return appendSanitizedChildren(node, targetDoc.createDocumentFragment(), targetDoc, mode);
        }

        var el = targetDoc.createElement(rawTag);
        var attrs = node.attributes || [];
        var i;
        for (i = 0; i < attrs.length; i++) {
            var attrName = String(attrs[i].name || '').toLowerCase();
            var attrVal = attrs[i].value || '';
            if (!VISUAL_ALLOWED_ATTRS[attrName]) {
                continue;
            }
            if (attrName === 'href' || attrName === 'src') {
                if (!isSafeHref(attrVal)) {
                    continue;
                }
                el.setAttribute(attrName, trimStr(attrVal));
                continue;
            }
            if (attrName === 'target' && attrVal !== '_blank' && attrVal !== '_self') {
                continue;
            }
            el.setAttribute(attrName, attrVal);
        }

        if (mode === 'preview' && rawTag === 'a' && el.getAttribute && el.getAttribute('href')) {
            el.setAttribute('target', '_blank');
            el.setAttribute('rel', 'noopener noreferrer');
        }

        return appendSanitizedChildren(node, el, targetDoc, mode);
    }

    function sanitizeHtmlString(rawHtml, mode) {
        var html = String(rawHtml || '');
        if (!html) {
            return '';
        }
        var inertDoc = null;
        var srcWrap = null;
        if (document.implementation && typeof document.implementation.createHTMLDocument === 'function') {
            inertDoc = document.implementation.createHTMLDocument('');
            srcWrap = inertDoc.createElement('div');
            srcWrap.innerHTML = html;
        } else if (window.DOMParser) {
            inertDoc = new window.DOMParser().parseFromString(html, 'text/html');
            srcWrap = inertDoc && inertDoc.body ? inertDoc.body : null;
        }
        // never parse untrusted html via the live document
        if (!inertDoc || !srcWrap) {
            return escapeHtml(html);
        }

        var dstWrap = inertDoc.createElement('div');
        appendSanitizedChildren(srcWrap, dstWrap, inertDoc, mode || 'visual');
        return dstWrap.innerHTML;
    }

    function countStats(html) {
        var plain = String(html || '')
            .replace(/<script\b[^>]*>[\s\S]*?<\/script>/gi, ' ')
            .replace(/<style\b[^>]*>[\s\S]*?<\/style>/gi, ' ')
            .replace(/<br\s*\/?>/gi, ' ')
            .replace(/<\/(p|div|li|h[1-6]|tr|blockquote)>/gi, ' ')
            .replace(/<[^>]+>/g, '')
            .replace(/&nbsp;/gi, ' ')
            .replace(/&amp;/gi, '&')
            .replace(/&lt;/gi, '<')
            .replace(/&gt;/gi, '>')
            .replace(/&quot;/gi, '"');
        var normalized = trimStr(plain.replace(/\s+/g, ' '));
        if (!normalized) {
            return { words: 0, chars: 0 };
        }
        return { words: normalized.split(' ').length, chars: normalized.length };
    }

    function plainTextToHtml(text) {
        var normalized = String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n');
        var paragraphs = normalized.split(/\n{2,}/);
        var parts = [];
        var i, p;
        for (i = 0; i < paragraphs.length; i++) {
            p = escapeHtml(paragraphs[i]).replace(/\n/g, '<br>');
            if (p) {
                parts.push(paragraphs.length > 1 ? '<p>' + p + '</p>' : p);
            }
        }
        return parts.join('');
    }

    function initEditor(root) {
        if (!root || root.getAttribute('data-luna-initialized') === '1') {
            return;
        }
        var textarea = root.querySelector('[data-luna-source]');
        var visualEl = root.querySelector('[data-luna-visual]');
        var previewEl = root.querySelector('[data-luna-preview]');
        var previewStage = root.querySelector('[data-luna-preview-stage]');
        var toolbar = root.querySelector('[data-luna-toolbar]');
        var sourceBar = root.querySelector('[data-luna-source-bar]');
        var statusEl = root.querySelector('[data-luna-status]');
        var blockSelect = root.querySelector('[data-luna-block]');
        var linkBar = root.querySelector('[data-luna-linkbar]');
        var linkUrlInput = root.querySelector('[data-luna-link-url]');
        var linkTextInput = root.querySelector('[data-luna-link-text]');
        var linkApplyBtn = root.querySelector('[data-luna-link-apply]');
        var linkRemoveBtn = root.querySelector('[data-luna-link-remove]');
        var linkCancelBtn = root.querySelector('[data-luna-link-cancel]');
        var linkErrorEl = root.querySelector('[data-luna-link-error]');
        var modeButtons = root.querySelectorAll('[data-luna-mode]');
        var cmdButtons = root.querySelectorAll('[data-luna-cmd]');
        var linkActionBtn = root.querySelector('[data-luna-action="link"]');
        var unlinkActionBtn = root.querySelector('[data-luna-action="unlink"]');
        var formatActionBtn = root.querySelector('[data-luna-action="format-html"]');

        if (!textarea || !visualEl || !previewEl || !previewStage) {
            return;
        }

        root.setAttribute('data-luna-initialized', '1');

        try {
            document.execCommand('defaultParagraphSeparator', false, 'p');
        } catch (e) {}

        var currentMode = 'visual';
        var savedRange = null;
        var activeLinkEl = null;

        function updateStatus(html) {
            if (!statusEl) return;
            var stats = countStats(html);
            statusEl.textContent = 'Слов: ' + stats.words + ' \u2022 Символов: ' + stats.chars;
        }

        function syncFromVisual() {
            textarea.value = visualEl.innerHTML;
            updateStatus(textarea.value);
        }

        function syncAndRefresh() {
            syncFromVisual();
            updateToolbarState();
        }

        function execCmd(cmd, value) {
            try {
                return document.execCommand(cmd, false, value === undefined ? null : value);
            } catch (e) {
                return false;
            }
        }

        function saveSelection() {
            if (!window.getSelection) {
                return null;
            }
            var sel = window.getSelection();
            if (sel && sel.rangeCount > 0) {
                var range = sel.getRangeAt(0);
                if (isNodeInside(range.commonAncestorContainer, visualEl)) {
                    return range.cloneRange();
                }
            }
            return null;
        }

        function restoreSelection(range) {
            if (!range || !window.getSelection) {
                return;
            }
            var sel = window.getSelection();
            if (sel) {
                sel.removeAllRanges();
                sel.addRange(range);
            }
        }

        function getCurrentAnchor() {
            if (!window.getSelection) {
                return null;
            }
            var sel = window.getSelection();
            if (!sel || sel.rangeCount === 0) {
                return null;
            }
            var node = sel.anchorNode;
            if (!node || !isNodeInside(node, visualEl)) {
                return null;
            }
            return closestTag(node, visualEl, { a: true });
        }

        function updateToolbarState() {
            if (currentMode !== 'visual') {
                return;
            }
            var i, btn, cmd, active;
            for (i = 0; i < cmdButtons.length; i++) {
                btn = cmdButtons[i];
                cmd = btn.getAttribute('data-luna-cmd');
                if (cmd === 'insertHorizontalRule' || cmd === 'removeFormat' || cmd === 'undo' || cmd === 'redo') {
                    continue;
                }
                active = false;
                try {
                    active = Boolean(document.queryCommandState(cmd));
                } catch (e) {
                    active = false;
                }
                toggleClass(btn, 'is-active', active);
            }
            if (linkActionBtn) {
                toggleClass(linkActionBtn, 'is-active', Boolean(getCurrentAnchor()));
            }
            if (blockSelect && window.getSelection) {
                var sel = window.getSelection();
                if (sel && sel.anchorNode && isNodeInside(sel.anchorNode, visualEl)) {
                    var blockEl = closestTag(sel.anchorNode, visualEl, BLOCK_SELECT_TAGS);
                    blockSelect.value = blockEl ? blockEl.nodeName.toLowerCase() : 'p';
                }
            }
        }

        function showLinkError(message) {
            if (!linkErrorEl) return;
            linkErrorEl.textContent = message || '';
            linkErrorEl.style.display = message ? 'block' : 'none';
        }

        function closeLinkBar(restoreFocus) {
            if (linkBar) {
                linkBar.style.display = 'none';
            }
            showLinkError('');
            if (restoreFocus) {
                visualEl.focus();
                restoreSelection(savedRange);
            }
            savedRange = null;
            activeLinkEl = null;
        }

        function openLinkBar() {
            if (currentMode !== 'visual' || !linkBar || !linkUrlInput || !linkTextInput) {
                return;
            }
            savedRange = saveSelection();
            activeLinkEl = getCurrentAnchor();
            showLinkError('');
            if (activeLinkEl) {
                linkUrlInput.value = activeLinkEl.getAttribute('href') || '';
                linkTextInput.value = activeLinkEl.textContent || '';
                if (linkRemoveBtn) linkRemoveBtn.style.display = '';
            } else {
                linkUrlInput.value = '';
                linkTextInput.value = savedRange ? savedRange.toString() : '';
                if (linkRemoveBtn) linkRemoveBtn.style.display = 'none';
            }
            linkBar.style.display = 'block';
            linkUrlInput.focus();
            linkUrlInput.select();
        }

        function insertHtmlAtSelection(html) {
            if (execCmd('insertHTML', html) || !window.getSelection) {
                return;
            }
            var sel = window.getSelection();
            if (sel && sel.rangeCount > 0) {
                var range = sel.getRangeAt(0);
                range.deleteContents();
                var tmp = document.createElement('div');
                tmp.innerHTML = html;
                var frag = document.createDocumentFragment();
                var lastNode = null;
                while (tmp.firstChild) {
                    lastNode = frag.appendChild(tmp.firstChild);
                }
                range.insertNode(frag);
                if (lastNode) {
                    range.setStartAfter(lastNode);
                    range.collapse(true);
                    sel.removeAllRanges();
                    sel.addRange(range);
                }
            }
        }

        function unwrapAnchor(anchor) {
            if (!anchor || !anchor.parentNode) {
                return;
            }
            var parent = anchor.parentNode;
            while (anchor.firstChild) {
                parent.insertBefore(anchor.firstChild, anchor);
            }
            parent.removeChild(anchor);
        }

        function applyLink() {
            if (!linkUrlInput || !linkTextInput) {
                return;
            }
            var normalized = normalizeHref(linkUrlInput.value);
            if (!normalized) {
                showLinkError('Укажите корректный URL (http://, https://, mailto: или /путь)');
                linkUrlInput.focus();
                return;
            }
            var textVal = trimStr(linkTextInput.value);
            visualEl.focus();
            restoreSelection(savedRange);

            if (activeLinkEl && isNodeInside(activeLinkEl, visualEl)) {
                activeLinkEl.setAttribute('href', normalized);
                if (textVal && textVal !== activeLinkEl.textContent) {
                    activeLinkEl.textContent = textVal;
                }
            } else {
                var label = textVal || normalized;
                insertHtmlAtSelection('<a href="' + escapeHtml(normalized) + '">' + escapeHtml(label) + '</a>');
            }
            closeLinkBar(false);
            syncAndRefresh();
        }

        function removeLink() {
            if (activeLinkEl && isNodeInside(activeLinkEl, visualEl)) {
                unwrapAnchor(activeLinkEl);
                syncFromVisual();
            }
            closeLinkBar(false);
            visualEl.focus();
            updateToolbarState();
        }

        function setMode(mode) {
            if (mode !== 'visual' && mode !== 'source' && mode !== 'preview') {
                return;
            }
            if (currentMode === 'visual' && mode !== 'visual') {
                textarea.value = mode === 'source' ? formatHtml(visualEl.innerHTML) : visualEl.innerHTML;
            }
            closeLinkBar(false);
            currentMode = mode;

            var i, btn, active;
            for (i = 0; i < modeButtons.length; i++) {
                btn = modeButtons[i];
                active = btn.getAttribute('data-luna-mode') === mode;
                toggleClass(btn, 'is-active', active);
                btn.setAttribute('aria-selected', active ? 'true' : 'false');
            }

            if (toolbar) toolbar.style.display = mode === 'visual' ? 'flex' : 'none';
            if (sourceBar) sourceBar.style.display = mode === 'source' ? 'flex' : 'none';
            visualEl.style.display = mode === 'visual' ? 'block' : 'none';
            textarea.style.display = mode === 'source' ? 'block' : 'none';
            previewEl.style.display = mode === 'preview' ? 'block' : 'none';

            if (mode === 'visual') {
                visualEl.innerHTML = sanitizeHtmlString(textarea.value, 'visual');
                updateToolbarState();
            } else if (mode === 'preview') {
                previewStage.innerHTML = sanitizeHtmlString(textarea.value, 'preview');
            }
            updateStatus(textarea.value);
        }

        // keep text selection when clicking toolbar buttons
        function preventFocusLoss(btn) {
            if (!btn) return;
            btn.addEventListener('mousedown', function (e) {
                e.preventDefault();
            });
        }

        var i;
        for (i = 0; i < modeButtons.length; i++) {
            (function (btn) {
                btn.addEventListener('click', function () {
                    setMode(btn.getAttribute('data-luna-mode'));
                });
            }(modeButtons[i]));
        }

        for (i = 0; i < cmdButtons.length; i++) {
            (function (btn) {
                preventFocusLoss(btn);
                btn.addEventListener('click', function () {
                    if (currentMode !== 'visual') return;
                    visualEl.focus();
                    execCmd(btn.getAttribute('data-luna-cmd'));
                    syncAndRefresh();
                });
            }(cmdButtons[i]));
        }

        if (blockSelect) {
            blockSelect.addEventListener('change', function () {
                if (currentMode !== 'visual') return;
                var tag = blockSelect.value || 'p';
                visualEl.focus();
                if (!execCmd('formatBlock', '<' + tag + '>')) {
                    execCmd('formatBlock', tag);
                }
                syncAndRefresh();
            });
        }

        if (linkActionBtn) {
            preventFocusLoss(linkActionBtn);
            linkActionBtn.addEventListener('click', openLinkBar);
        }

        if (unlinkActionBtn) {
            preventFocusLoss(unlinkActionBtn);
            unlinkActionBtn.addEventListener('click', function () {
                if (currentMode !== 'visual') return;
                var anchor = getCurrentAnchor();
                visualEl.focus();
                if (anchor) {
                    unwrapAnchor(anchor);
                } else {
                    execCmd('unlink');
                }
                syncAndRefresh();
            });
        }

        if (formatActionBtn) {
            formatActionBtn.addEventListener('click', function () {
                textarea.value = formatHtml(textarea.value);
                updateStatus(textarea.value);
            });
        }

        if (linkApplyBtn) linkApplyBtn.addEventListener('click', applyLink);
        if (linkRemoveBtn) linkRemoveBtn.addEventListener('click', removeLink);
        if (linkCancelBtn) {
            linkCancelBtn.addEventListener('click', function () {
                closeLinkBar(true);
            });
        }

        function handleLinkInputKey(e) {
            var key = e.key || '';
            if (key === 'Enter' || e.keyCode === 13) {
                e.preventDefault();
                applyLink();
            } else if (key === 'Escape' || e.keyCode === 27) {
                e.preventDefault();
                closeLinkBar(true);
            }
        }

        if (linkUrlInput) linkUrlInput.addEventListener('keydown', handleLinkInputKey);
        if (linkTextInput) linkTextInput.addEventListener('keydown', handleLinkInputKey);

        visualEl.addEventListener('input', syncFromVisual);
        visualEl.addEventListener('blur', syncFromVisual);
        visualEl.addEventListener('keyup', updateToolbarState);
        visualEl.addEventListener('mouseup', updateToolbarState);
        visualEl.addEventListener('focus', updateToolbarState);
        visualEl.addEventListener('keydown', function (e) {
            var key = (e.key || '').toLowerCase();
            if ((e.ctrlKey || e.metaKey) && (key === 'k' || e.keyCode === 75)) {
                e.preventDefault();
                openLinkBar();
            }
        });

        visualEl.addEventListener('paste', function (e) {
            var clipboard = e.clipboardData || window.clipboardData;
            if (!clipboard || !clipboard.getData) {
                return;
            }
            var html = clipboard.getData('text/html');
            var text = clipboard.getData('text/plain');
            if (!html && !text) {
                return;
            }
            e.preventDefault();
            insertHtmlAtSelection(html ? sanitizeHtmlString(html, 'paste') : plainTextToHtml(text));
            syncAndRefresh();
        });

        textarea.addEventListener('input', function () {
            updateStatus(textarea.value);
        });

        document.addEventListener('selectionchange', function () {
            if (currentMode !== 'visual' || !window.getSelection) return;
            var sel = window.getSelection();
            if (sel && sel.anchorNode && isNodeInside(sel.anchorNode, visualEl)) {
                updateToolbarState();
            }
        });

        // flush visual html before form submit
        if (textarea.form) {
            textarea.form.addEventListener('submit', function () {
                if (currentMode === 'visual') {
                    textarea.value = visualEl.innerHTML;
                }
            });
        }

        setMode('visual');
    }

    function initAll() {
        var nodes = document.querySelectorAll('[data-luna-html-editor]');
        var i;
        for (i = 0; i < nodes.length; i++) {
            initEditor(nodes[i]);
        }
    }

    window.LunaHtmlEditor = {
        isSafeHref: isSafeHref,
        normalizeHref: normalizeHref,
        formatHtml: formatHtml,
        sanitizeDomNode: sanitizeDomNode,
        sanitizeHtmlString: sanitizeHtmlString,
        countStats: countStats,
        initEditor: initEditor,
        initAll: initAll
    };

    if (document.addEventListener) {
        if (document.readyState === 'loading') {
            document.addEventListener('DOMContentLoaded', initAll, false);
        } else {
            initAll();
        }
    }
}(window, document));
