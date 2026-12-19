(function () {
    var PFN_REGEX = /^[A-Za-z0-9][A-Za-z0-9.-]{1,48}[A-Za-z0-9]_[0-9a-hj-km-np-tv-zA-HJ-KM-NP-TV-Z]{13}$/;
    var XAP_GUID_REGEX = /^(?:\{[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\}|[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})$/;
    var RESERVED_DOS = {
        CON: true, PRN: true, AUX: true, NUL: true,
        COM1: true, COM2: true, COM3: true, COM4: true, COM5: true, COM6: true, COM7: true, COM8: true, COM9: true,
        LPT1: true, LPT2: true, LPT3: true, LPT4: true, LPT5: true, LPT6: true, LPT7: true, LPT8: true, LPT9: true
    };
    var CROCKFORD_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz";
    var MAX_CD_READ_BYTES = 4 * 1024 * 1024;
    var MAX_MANIFEST_COMPRESSED_BYTES = 262144;
    var MAX_MANIFEST_UNCOMPRESSED_BYTES = 1048576;

    function addEvent(el, eventName, handler) {
        if (!el) {
            return;
        }
        if (el.addEventListener) {
            el.addEventListener(eventName, handler, false);
        } else if (el.attachEvent) {
            el.attachEvent("on" + eventName, handler);
        }
    }

    function trimStr(str) {
        return String(str || "").replace(/^\s+|\s+$/g, "");
    }

    function escapeHtml(str) {
        return String(str || "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#39;");
    }

    function isSafeUrl(url) {
        var cleaned = trimStr(url);
        return /^(\/|https?:\/\/)/i.test(cleaned);
    }

    function parseJsonSafe(raw, fallback) {
        try {
            if (window.JSON && window.JSON.parse) {
                return window.JSON.parse(raw);
            }
        } catch (e) {
            return fallback;
        }
        return fallback;
    }

    function createXhr() {
        if (window.XMLHttpRequest) {
            return new window.XMLHttpRequest();
        }
        try {
            return new window.ActiveXObject("Microsoft.XMLHTTP");
        } catch (e) {
            return null;
        }
    }

    function isValidPfn(value) {
        var cleaned = trimStr(value);
        if (!cleaned) {
            return false;
        }
        if (XAP_GUID_REGEX.test(cleaned)) {
            return true;
        }
        if (!PFN_REGEX.test(cleaned)) {
            return false;
        }
        var parts = cleaned.split("_");
        var namePart = parts[0];
        if (namePart.indexOf("..") !== -1) {
            return false;
        }
        var segments = namePart.split(".");
        for (var i = 0; i < segments.length; i++) {
            if (RESERVED_DOS[segments[i].toUpperCase()]) {
                return false;
            }
        }
        return true;
    }

    // local sha-256 over byte array so pfn hashing works on http without crypto.subtle
    function sha256Bytes(bytes) {
        var K = [
            0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
            0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
            0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
            0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
            0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
            0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
            0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
            0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
        ];
        var H = [
            0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a,
            0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19
        ];

        var len = bytes.length;
        var bitLen = len * 8;
        var totalLen = ((len + 9 + 63) >> 6) << 6;
        var padded = new Array(totalLen);
        var i;
        for (i = 0; i < totalLen; i++) {
            padded[i] = i < len ? (bytes[i] & 0xff) : 0;
        }
        padded[len] = 0x80;
        var highBits = Math.floor(bitLen / 4294967296);
        var lowBits = bitLen >>> 0;
        padded[totalLen - 8] = (highBits >>> 24) & 0xff;
        padded[totalLen - 7] = (highBits >>> 16) & 0xff;
        padded[totalLen - 6] = (highBits >>> 8) & 0xff;
        padded[totalLen - 5] = highBits & 0xff;
        padded[totalLen - 4] = (lowBits >>> 24) & 0xff;
        padded[totalLen - 3] = (lowBits >>> 16) & 0xff;
        padded[totalLen - 2] = (lowBits >>> 8) & 0xff;
        padded[totalLen - 1] = lowBits & 0xff;

        var w = new Array(64);
        for (var offset = 0; offset < totalLen; offset += 64) {
            for (i = 0; i < 16; i++) {
                var j = offset + i * 4;
                w[i] = ((padded[j] << 24) | (padded[j + 1] << 16) | (padded[j + 2] << 8) | padded[j + 3]) >>> 0;
            }
            for (i = 16; i < 64; i++) {
                var s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
                var s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
                w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
            }
            var a = H[0], b = H[1], c = H[2], d = H[3], e = H[4], f = H[5], g = H[6], h = H[7];
            for (i = 0; i < 64; i++) {
                var S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
                var ch = (e & f) ^ ((~e) & g);
                var temp1 = (h + S1 + ch + K[i] + w[i]) >>> 0;
                var S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
                var maj = (a & b) ^ (a & c) ^ (b & c);
                var temp2 = (S0 + maj) >>> 0;
                h = g;
                g = f;
                f = e;
                e = (d + temp1) >>> 0;
                d = c;
                c = b;
                b = a;
                a = (temp1 + temp2) >>> 0;
            }
            H[0] = (H[0] + a) >>> 0;
            H[1] = (H[1] + b) >>> 0;
            H[2] = (H[2] + c) >>> 0;
            H[3] = (H[3] + d) >>> 0;
            H[4] = (H[4] + e) >>> 0;
            H[5] = (H[5] + f) >>> 0;
            H[6] = (H[6] + g) >>> 0;
            H[7] = (H[7] + h) >>> 0;
        }

        var out = [];
        for (i = 0; i < 8; i++) {
            out.push((H[i] >>> 24) & 0xff);
            out.push((H[i] >>> 16) & 0xff);
            out.push((H[i] >>> 8) & 0xff);
            out.push(H[i] & 0xff);
        }
        return out;
    }

    function computePublisherId(publisher) {
        var utf16 = [];
        for (var i = 0; i < publisher.length; i++) {
            var code = publisher.charCodeAt(i);
            utf16.push(code & 0xff);
            utf16.push((code >>> 8) & 0xff);
        }
        var digest = sha256Bytes(utf16);
        var result = "";
        var bitBuffer = 0;
        var bitCount = 0;
        for (var b = 0; b < 8; b++) {
            bitBuffer = (bitBuffer << 8) | (digest[b] & 0xff);
            bitCount += 8;
            while (bitCount >= 5) {
                bitCount -= 5;
                result += CROCKFORD_ALPHABET.charAt((bitBuffer >>> bitCount) & 0x1f);
            }
        }
        if (bitCount > 0) {
            result += CROCKFORD_ALPHABET.charAt((bitBuffer << (5 - bitCount)) & 0x1f);
        }
        return result;
    }

    function decodeUtf8(uint8Array) {
        if (window.TextDecoder) {
            return new window.TextDecoder("utf-8").decode(uint8Array);
        }
        var str = "";
        for (var i = 0; i < uint8Array.length; i++) {
            str += String.fromCharCode(uint8Array[i]);
        }
        try {
            return decodeURIComponent(escape(str));
        } catch (e) {
            return str;
        }
    }

    function decodeUtf16Bytes(bytes, littleEndian) {
        var encoding = littleEndian ? "utf-16le" : "utf-16be";
        if (window.TextDecoder) {
            try {
                return new window.TextDecoder(encoding).decode(bytes.subarray(2));
            } catch (e) {
                // fallback to manual byte assembly if utf-16 decoder is missing
            }
        }
        var out = "";
        for (var i = 2; i + 1 < bytes.length; i += 2) {
            var codeUnit = littleEndian
                ? (bytes[i] | (bytes[i + 1] << 8))
                : ((bytes[i] << 8) | bytes[i + 1]);
            out += String.fromCharCode(codeUnit);
        }
        return out;
    }

    function decodeXmlBytes(uint8Array) {
        if (uint8Array.length >= 2) {
            if (uint8Array[0] === 0xff && uint8Array[1] === 0xfe) {
                return decodeUtf16Bytes(uint8Array, true).replace(/^\s*<\?xml[^?]*\?>\s*/i, "");
            }
            if (uint8Array[0] === 0xfe && uint8Array[1] === 0xff) {
                return decodeUtf16Bytes(uint8Array, false).replace(/^\s*<\?xml[^?]*\?>\s*/i, "");
            }
        }
        return decodeUtf8(uint8Array).replace(/^\uFEFF/, "");
    }

    function readUint64LE(view, offset) {
        var low = view.getUint32(offset, true);
        var high = view.getUint32(offset + 4, true);
        if (high > 0x1fffff) {
            return -1;
        }
        return high * 4294967296 + low;
    }

    function findEocdOffset(view, len) {
        var minOffset = len - 22;
        for (var pos = minOffset; pos >= 0; pos--) {
            if (view.getUint32(pos, true) === 0x06054b50) {
                var commentLen = view.getUint16(pos + 20, true);
                if (pos + 22 + commentLen === len) {
                    return pos;
                }
            }
        }
        return -1;
    }

    function inflateRawWithCap(blob, maxBytes, onDone, onError) {
        if (typeof window.DecompressionStream === "undefined") {
            onError("UNSUPPORTED_BROWSER");
            return;
        }
        var stream = blob.stream().pipeThrough(new window.DecompressionStream("deflate-raw"));
        var reader = stream.getReader();
        var chunks = [];
        var totalBytes = 0;

        function pump() {
            reader.read().then(function (step) {
                if (step.done) {
                    var combined = new Uint8Array(totalBytes);
                    var offset = 0;
                    for (var i = 0; i < chunks.length; i++) {
                        combined.set(chunks[i], offset);
                        offset += chunks[i].byteLength;
                    }
                    onDone(combined);
                    return;
                }
                var chunk = step.value;
                totalBytes += chunk.byteLength;
                if (totalBytes > maxBytes) {
                    try {
                        reader.cancel();
                    } catch (e) {
                        // ignore cancel error
                    }
                    onError("BOMB_LIMIT");
                    return;
                }
                chunks.push(chunk);
                pump();
            }, function () {
                onError("DECOMPRESS_ERROR");
            });
        }
        pump();
    }

    // resolve zip64 sizes and offset from extra field 0x0001 when marker 0xffffffff is set
    function resolveZip64ExtraField(cdView, entry, extraStart, extraLen) {
        if (
            entry.compressedSize !== 0xffffffff &&
            entry.uncompressedSize !== 0xffffffff &&
            entry.localOffset !== 0xffffffff
        ) {
            return;
        }
        var exPos = extraStart;
        var exEnd = extraStart + extraLen;
        while (exPos + 4 <= exEnd) {
            var headerId = cdView.getUint16(exPos, true);
            var dataSize = cdView.getUint16(exPos + 2, true);
            if (exPos + 4 + dataSize > exEnd) {
                break;
            }
            if (headerId === 0x0001) {
                var fieldPos = exPos + 4;
                var fieldEnd = fieldPos + dataSize;
                if (entry.uncompressedSize === 0xffffffff && fieldPos + 8 <= fieldEnd) {
                    entry.uncompressedSize = readUint64LE(cdView, fieldPos);
                    fieldPos += 8;
                }
                if (entry.compressedSize === 0xffffffff && fieldPos + 8 <= fieldEnd) {
                    entry.compressedSize = readUint64LE(cdView, fieldPos);
                    fieldPos += 8;
                }
                if (entry.localOffset === 0xffffffff && fieldPos + 8 <= fieldEnd) {
                    entry.localOffset = readUint64LE(cdView, fieldPos);
                    fieldPos += 8;
                }
                break;
            }
            exPos += 4 + dataSize;
        }
    }

    function parseSafeXmlDoc(xmlText) {
        if (/<!DOCTYPE|<!ENTITY/i.test(xmlText)) {
            return { error: "UNSAFE_XML" };
        }
        var doc = new window.DOMParser().parseFromString(xmlText, "application/xml");
        if (!doc || doc.getElementsByTagName("parsererror").length > 0) {
            return { error: "INVALID_XML" };
        }
        return { doc: doc };
    }

    function parseManifestXml(xmlText) {
        var safe = parseSafeXmlDoc(xmlText);
        if (safe.error) {
            return safe;
        }
        var doc = safe.doc;
        var identities = doc.getElementsByTagName("Identity");
        if (!identities.length && doc.getElementsByTagNameNS) {
            identities = doc.getElementsByTagNameNS("*", "Identity");
        }
        if (!identities.length) {
            return { error: "NO_IDENTITY" };
        }
        var identity = identities[0];
        var pkgName = trimStr(identity.getAttribute("Name"));
        var publisher = identity.getAttribute("Publisher") || "";
        if (!pkgName || !publisher) {
            return { error: "NO_IDENTITY" };
        }
        var pfn = pkgName + "_" + computePublisherId(publisher);
        var architecture = trimStr(identity.getAttribute("ProcessorArchitecture") || "").toLowerCase();

        var depNodes = doc.getElementsByTagName("PackageDependency");
        if (!depNodes.length && doc.getElementsByTagNameNS) {
            depNodes = doc.getElementsByTagNameNS("*", "PackageDependency");
        }
        var depNames = [];
        var depSpecs = [];
        var seenDeps = {};
        for (var k = 0; k < depNodes.length; k++) {
            var depName = trimStr(depNodes[k].getAttribute("Name"));
            if (!depName) {
                continue;
            }
            var depPublisher = depNodes[k].getAttribute("Publisher") || "";
            var depPfn = depPublisher ? (depName + "_" + computePublisherId(depPublisher)) : "";
            if (depPfn && !isValidPfn(depPfn)) {
                depPfn = "";
            }
            var dedupKey = (depPfn || depName).toLowerCase();
            if (!seenDeps[dedupKey] && depSpecs.length < 20) {
                seenDeps[dedupKey] = true;
                depNames.push(depName);
                depSpecs.push({ name: depName, pfn: depPfn });
            }
        }
        return {
            result: {
                pfn: pfn,
                architecture: architecture,
                packageDependencies: depNames,
                packageDependencySpecs: depSpecs
            }
        };
    }

    function parseWmAppManifestXml(xmlText) {
        var safe = parseSafeXmlDoc(xmlText);
        if (safe.error) {
            return safe;
        }
        var doc = safe.doc;
        var appNodes = doc.getElementsByTagName("App");
        if (!appNodes.length && doc.getElementsByTagNameNS) {
            appNodes = doc.getElementsByTagNameNS("*", "App");
        }
        if (!appNodes.length) {
            return { error: "NO_IDENTITY" };
        }
        var rawProductId = "";
        var attrs = appNodes[0].attributes || [];
        for (var i = 0; i < attrs.length; i++) {
            if ((attrs[i].name || "").toLowerCase() === "productid") {
                rawProductId = trimStr(attrs[i].value);
                break;
            }
        }
        if (!rawProductId || !XAP_GUID_REGEX.test(rawProductId)) {
            return { error: "NO_IDENTITY" };
        }
        return {
            result: {
                pfn: rawProductId.replace(/^\{|\}$/g, "").toLowerCase(),
                packageDependencies: []
            }
        };
    }

    function getManifestPriority(normName) {
        if (normName === "appxmetadata/appxbundlemanifest.xml") {
            return 3;
        }
        if (normName === "appxmanifest.xml") {
            return 2;
        }
        if (normName === "wmappmanifest.xml") {
            return 1;
        }
        return 0;
    }

    function extractManifestFromPackageFile(file, onSuccess, onError) {
        if (!file || !file.slice || typeof window.DataView === "undefined" || typeof window.DOMParser === "undefined") {
            onError("UNSUPPORTED_BROWSER");
            return;
        }

        var tailSize = Math.min(file.size, 65557);
        var tailStart = file.size - tailSize;
        file.slice(tailStart, file.size).arrayBuffer().then(function (tailBuffer) {
            var tailView = new window.DataView(tailBuffer);
            var eocdPos = findEocdOffset(tailView, tailBuffer.byteLength);
            if (eocdPos < 0) {
                onError("INVALID_ZIP");
                return;
            }
            var cdSize = tailView.getUint32(eocdPos + 12, true);
            var cdOffset = tailView.getUint32(eocdPos + 16, true);
            var hasZip64Locator = eocdPos >= 20 && tailView.getUint32(eocdPos - 20, true) === 0x07064b50;

            function readCentralDirectory(resolvedCdOffset, resolvedCdSize) {
                if (
                    resolvedCdSize < 0 ||
                    resolvedCdOffset < 0 ||
                    resolvedCdSize === 0xffffffff ||
                    resolvedCdOffset === 0xffffffff ||
                    resolvedCdSize > MAX_CD_READ_BYTES ||
                    resolvedCdOffset + resolvedCdSize > file.size
                ) {
                    onError("INVALID_ZIP");
                    return;
                }

                file.slice(resolvedCdOffset, resolvedCdOffset + resolvedCdSize).arrayBuffer().then(function (cdBuffer) {
                    var cdBytes = new Uint8Array(cdBuffer);
                    var cdView = new window.DataView(cdBuffer);
                    var offset = 0;
                    var targetEntry = null;

                    while (offset + 46 <= cdBytes.length) {
                        if (cdView.getUint32(offset, true) !== 0x02014b50) {
                            break;
                        }
                        var method = cdView.getUint16(offset + 10, true);
                        var compressedSize = cdView.getUint32(offset + 20, true);
                        var uncompressedSize = cdView.getUint32(offset + 24, true);
                        var nameLen = cdView.getUint16(offset + 28, true);
                        var extraLen = cdView.getUint16(offset + 30, true);
                        var commentLen = cdView.getUint16(offset + 32, true);
                        var localOffset = cdView.getUint32(offset + 42, true);

                        if (offset + 46 + nameLen + extraLen > cdBytes.length) {
                            break;
                        }
                        var rawName = decodeUtf8(cdBytes.subarray(offset + 46, offset + 46 + nameLen));
                        var normName = rawName.replace(/\\/g, "/").replace(/^\.\//, "").toLowerCase();
                        var priority = getManifestPriority(normName);

                        if (priority > 0 && (!targetEntry || priority > targetEntry.priority)) {
                            var candidate = {
                                name: normName,
                                priority: priority,
                                method: method,
                                compressedSize: compressedSize,
                                uncompressedSize: uncompressedSize,
                                localOffset: localOffset
                            };
                            resolveZip64ExtraField(cdView, candidate, offset + 46 + nameLen, extraLen);
                            targetEntry = candidate;
                        }

                        offset += 46 + nameLen + extraLen + commentLen;
                    }

                    if (!targetEntry) {
                        onError("MANIFEST_NOT_FOUND");
                        return;
                    }

                    if (
                        targetEntry.compressedSize < 0 ||
                        targetEntry.uncompressedSize < 0 ||
                        targetEntry.localOffset < 0 ||
                        targetEntry.compressedSize === 0xffffffff ||
                        targetEntry.uncompressedSize === 0xffffffff ||
                        targetEntry.localOffset === 0xffffffff
                    ) {
                        onError("INVALID_ZIP");
                        return;
                    }

                    // reject oversized manifest entries before slicing or inflating (256 kb compressed, 1 mb raw)
                    if (
                        (targetEntry.method !== 0 && targetEntry.method !== 8) ||
                        targetEntry.compressedSize > MAX_MANIFEST_COMPRESSED_BYTES ||
                        targetEntry.uncompressedSize > MAX_MANIFEST_UNCOMPRESSED_BYTES
                    ) {
                        onError("BOMB_LIMIT");
                        return;
                    }

                    var lhStart = targetEntry.localOffset;
                    if (lhStart + 30 > file.size) {
                        onError("INVALID_ZIP");
                        return;
                    }

                    file.slice(lhStart, lhStart + 30).arrayBuffer().then(function (lhBuffer) {
                        var lhView = new window.DataView(lhBuffer);
                        if (lhView.getUint32(0, true) !== 0x04034b50) {
                            onError("INVALID_ZIP");
                            return;
                        }
                        var lhNameLen = lhView.getUint16(26, true);
                        var lhExtraLen = lhView.getUint16(28, true);
                        var dataStart = lhStart + 30 + lhNameLen + lhExtraLen;
                        var readLen = targetEntry.method === 0 ? targetEntry.uncompressedSize : targetEntry.compressedSize;
                        if (dataStart + readLen > file.size || readLen <= 0) {
                            onError("INVALID_ZIP");
                            return;
                        }

                        var payloadBlob = file.slice(dataStart, dataStart + readLen);

                        function handleManifestBytes(bytes) {
                            var xmlText = decodeXmlBytes(bytes);
                            var parsed = targetEntry.name === "wmappmanifest.xml"
                                ? parseWmAppManifestXml(xmlText)
                                : parseManifestXml(xmlText);
                            if (parsed.error) {
                                onError(parsed.error);
                                return;
                            }
                            onSuccess(parsed.result);
                        }

                        if (targetEntry.method === 0) {
                            payloadBlob.arrayBuffer().then(function (rawBuf) {
                                handleManifestBytes(new Uint8Array(rawBuf));
                            }, function () {
                                onError("READ_ERROR");
                            });
                        } else {
                            inflateRawWithCap(payloadBlob, MAX_MANIFEST_UNCOMPRESSED_BYTES, handleManifestBytes, onError);
                        }
                    }, function () {
                        onError("READ_ERROR");
                    });
                }, function () {
                    onError("READ_ERROR");
                });
            }

            if (cdSize === 0xffffffff || cdOffset === 0xffffffff || hasZip64Locator) {
                if (!hasZip64Locator) {
                    onError("INVALID_ZIP");
                    return;
                }
                var zip64EocdOffset = readUint64LE(tailView, eocdPos - 12);
                if (zip64EocdOffset < 0 || zip64EocdOffset + 56 > file.size) {
                    onError("INVALID_ZIP");
                    return;
                }
                file.slice(zip64EocdOffset, zip64EocdOffset + 56).arrayBuffer().then(function (z64Buf) {
                    var z64View = new window.DataView(z64Buf);
                    if (z64View.getUint32(0, true) !== 0x06064b50) {
                        onError("INVALID_ZIP");
                        return;
                    }
                    var z64CdSize = readUint64LE(z64View, 40);
                    var z64CdOffset = readUint64LE(z64View, 48);
                    readCentralDirectory(z64CdOffset, z64CdSize);
                }, function () {
                    onError("READ_ERROR");
                });
                return;
            }

            readCentralDirectory(cdOffset, cdSize);
        }, function () {
            onError("READ_ERROR");
        });
    }

    addEvent(document, "DOMContentLoaded", function () {
        var config = window.DIST_WP_CONFIG || {};
        var i18n = config.i18n || {};
        var platformsSelect = document.getElementById("id_platforms");
        var wpSection = document.getElementById("wp-fields-section");
        var pfnInput = document.getElementById("id_package_family_name");
        var pfnStatus = document.getElementById("pfn-validation-status");
        var distFileInput = document.getElementById("id_file");
        var manifestFileInput = document.getElementById("wp-manifest-file-input");
        var manifestStatus = document.getElementById("wp-manifest-status");
        var manifestDepsHint = document.getElementById("wp-manifest-deps-hint");

        var depInput = document.getElementById("dep-link-input");
        var depAddBtn = document.getElementById("dep-add-btn");
        var depStatus = document.getElementById("dep-status");
        var depAppPicker = document.getElementById("dep-app-picker");
        var depList = document.getElementById("dep-list");
        var depHiddenInputs = document.getElementById("dep-hidden-inputs");

        var maxDeps = config.maxDependencies || 20;
        var wpPlatformIds = {};
        if (platformsSelect) {
            var rawWpIds = platformsSelect.getAttribute("data-wp-platform-ids");
            var parsedWpIds = parseJsonSafe(rawWpIds, []);
            for (var idx = 0; idx < parsedWpIds.length; idx++) {
                wpPlatformIds[String(parsedWpIds[idx])] = true;
            }
        }

        function isWpSelected() {
            if (!platformsSelect) {
                return false;
            }
            var options = platformsSelect.options || [];
            for (var i = 0; i < options.length; i++) {
                if (options[i].selected && wpPlatformIds[String(options[i].value)]) {
                    return true;
                }
            }
            return false;
        }

        function toggleWpSection() {
            var visible = isWpSelected();
            if (wpSection) {
                wpSection.style.display = visible ? "" : "none";
            }
            if (pfnInput) {
                pfnInput.required = visible;
            }
        }

        function updatePfnValidationStatus() {
            if (!pfnInput || !pfnStatus) {
                return;
            }
            var val = trimStr(pfnInput.value);
            if (!val) {
                pfnStatus.innerHTML = "";
                return;
            }
            if (isValidPfn(val)) {
                pfnStatus.innerHTML = '<span style="color: #1f7a1f;">' + escapeHtml(i18n.pfnValid || "OK") + "</span>";
            } else {
                pfnStatus.innerHTML = '<span style="color: #b00020;">' + escapeHtml(i18n.pfnInvalid || "Invalid format") + "</span>";
            }
        }

        var manifestSuggestions = [];
        var suggestReqSeq = 0;

        function renderPlainManifestDeps(names) {
            if (!manifestDepsHint || !names || !names.length) {
                return;
            }
            var prefix = escapeHtml(i18n.manifestDepsFound || "Manifest dependencies:");
            manifestDepsHint.innerHTML = "<strong>" + prefix + "</strong> " + escapeHtml(names.join(", "));
            manifestDepsHint.style.display = "";
        }

        function renderManifestSuggestions(loadingNames) {
            if (!manifestDepsHint) {
                return;
            }
            var prefix = escapeHtml(i18n.manifestDepsFound || "Manifest dependencies:");
            if (loadingNames && loadingNames.length > 0) {
                var searching = escapeHtml(i18n.manifestDepsSearching || "Searching matching builds...");
                manifestDepsHint.innerHTML = "<strong>" + prefix + "</strong> " +
                    escapeHtml(loadingNames.join(", ")) +
                    '<div class="dep-suggest-not-found">' + searching + "</div>";
                manifestDepsHint.style.display = "";
                return;
            }
            if (!manifestSuggestions || !manifestSuggestions.length) {
                manifestDepsHint.style.display = "none";
                manifestDepsHint.innerHTML = "";
                return;
            }

            var matchedGroups = [];
            var unmatchedNames = [];
            var lookupById = {};
            var unaddedTopMatches = [];

            for (var i = 0; i < manifestSuggestions.length; i++) {
                var item = manifestSuggestions[i];
                var matches = item.matches || [];
                if (matches.length > 0) {
                    matchedGroups.push(item);
                    if (!hasDep(matches[0].id)) {
                        unaddedTopMatches.push(matches[0]);
                    }
                    for (var m = 0; m < matches.length; m++) {
                        lookupById[String(matches[m].id)] = matches[m];
                    }
                } else if (item.name) {
                    unmatchedNames.push(item.name);
                }
            }

            var html = "<div><strong>" + prefix + "</strong></div>";
            if (matchedGroups.length >= 2 && unaddedTopMatches.length > 0 && selectedDeps.length < maxDeps) {
                html += '<div class="dep-suggest-actions">' +
                    '<button type="button" id="dep-suggest-add-all-btn" class="action_button dep-suggest-btn dep-suggest-add-all-btn">' +
                    escapeHtml(i18n.manifestDepsAddAll || "Add recommended") + "</button></div>";
            }

            var addLabel = escapeHtml(i18n.manifestDepsAdd || "+ Add");
            var addedLabel = escapeHtml(i18n.manifestDepsAdded || "Added");

            for (var g = 0; g < matchedGroups.length; g++) {
                var group = matchedGroups[g];
                html += '<div class="dep-suggest-group"><div><code>' + escapeHtml(group.name) + "</code></div>";
                for (var j = 0; j < group.matches.length; j++) {
                    var dep = group.matches[j];
                    var already = hasDep(dep.id);
                    var platformsText = (dep.platforms || []).join(", ");
                    var safeUrl = isSafeUrl(dep.url) ? dep.url : "#";
                    html += '<div class="dep-suggest-row">';
                    if (already) {
                        html += '<button type="button" class="action_button action_button_secondary dep-suggest-btn" disabled="disabled">' +
                            addedLabel + "</button>";
                    } else {
                        html += '<button type="button" class="action_button dep-suggest-btn dep-suggest-add-btn" data-dep-id="' +
                            escapeHtml(dep.id) + '">' + addLabel + "</button>";
                    }
                    html += '<a href="' + escapeHtml(safeUrl) + '" target="_blank" rel="noopener noreferrer"><strong>' +
                        escapeHtml(dep.app_title) + "</strong></a> — " + escapeHtml(dep.version) +
                        " (#" + escapeHtml(dep.id) + ")" +
                        (platformsText ? " — " + escapeHtml(platformsText) : "") +
                        "</div>";
                }
                html += "</div>";
            }

            if (unmatchedNames.length > 0) {
                html += '<div class="dep-suggest-not-found">' +
                    escapeHtml(i18n.manifestDepsNotFound || "Not found in catalog:") + " " +
                    escapeHtml(unmatchedNames.join(", ")) + "</div>";
            }

            manifestDepsHint.innerHTML = html;
            manifestDepsHint.style.display = "";

            var addAllBtn = document.getElementById("dep-suggest-add-all-btn");
            if (addAllBtn) {
                addEvent(addAllBtn, "click", function () {
                    var addedCount = 0;
                    for (var u = 0; u < unaddedTopMatches.length; u++) {
                        if (selectedDeps.length >= maxDeps) {
                            setDepStatus(i18n.depTooMany || "Too many dependencies.", true);
                            break;
                        }
                        if (!hasDep(unaddedTopMatches[u].id)) {
                            selectedDeps.push(unaddedTopMatches[u]);
                            addedCount += 1;
                        }
                    }
                    if (addedCount > 0) {
                        renderDependencies();
                        setDepStatus(i18n.depAdded || "Added.", false);
                    }
                });
            }

            var btns = manifestDepsHint.getElementsByTagName("button");
            for (var b = 0; b < btns.length; b++) {
                (function (btn) {
                    var depId = btn.getAttribute("data-dep-id");
                    if (!depId) {
                        return;
                    }
                    addEvent(btn, "click", function () {
                        var candidate = lookupById[String(depId)];
                        if (candidate) {
                            addDependencyObject(candidate);
                        }
                    });
                })(btns[b]);
            }
        }

        function fetchManifestDependencySuggestions(depSpecs, architecture, fallbackNames) {
            if (!manifestDepsHint) {
                return;
            }
            if (!config.suggestDepsUrl) {
                renderPlainManifestDeps(fallbackNames);
                return;
            }
            var xhr = createXhr();
            if (!xhr) {
                renderPlainManifestDeps(fallbackNames);
                return;
            }
            var reqSeq = ++suggestReqSeq;
            renderManifestSuggestions(fallbackNames);

            var queryParts = [];
            for (var i = 0; i < depSpecs.length; i++) {
                queryParts.push("dep=" + encodeURIComponent(depSpecs[i].pfn || depSpecs[i].name));
            }
            if (architecture) {
                queryParts.push("arch=" + encodeURIComponent(architecture));
            }
            if (config.excludeDistId) {
                queryParts.push("exclude_dist_id=" + encodeURIComponent(config.excludeDistId));
            }

            xhr.open("GET", config.suggestDepsUrl + "?" + queryParts.join("&"), true);
            xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
            xhr.onreadystatechange = function () {
                if (xhr.readyState !== 4 || reqSeq !== suggestReqSeq) {
                    return;
                }
                if (xhr.status >= 200 && xhr.status < 300) {
                    var resp = parseJsonSafe(xhr.responseText, null);
                    if (resp && resp.valid && resp.suggestions && resp.suggestions.length > 0) {
                        manifestSuggestions = resp.suggestions;
                        renderManifestSuggestions();
                        return;
                    }
                }
                renderPlainManifestDeps(fallbackNames);
            };
            xhr.send(null);
        }

        function runManifestExtraction(file) {
            if (!file) {
                return;
            }
            var lowerName = (file.name || "").toLowerCase();
            if (!/\.(appx|appxbundle|msix|msixbundle|xap)$/.test(lowerName)) {
                return;
            }
            suggestReqSeq += 1;
            manifestSuggestions = [];
            if (manifestStatus) {
                manifestStatus.innerHTML = escapeHtml(i18n.manifestReading || "...");
            }
            if (manifestDepsHint) {
                manifestDepsHint.style.display = "none";
                manifestDepsHint.innerHTML = "";
            }

            extractManifestFromPackageFile(file, function (result) {
                if (pfnInput && result.pfn) {
                    pfnInput.value = result.pfn;
                    updatePfnValidationStatus();
                }
                if (manifestStatus) {
                    manifestStatus.innerHTML = '<span style="color: #1f7a1f;">' +
                        escapeHtml((i18n.manifestExtracted || "Extracted:") + " " + result.pfn) + "</span>";
                }
                if (manifestDepsHint && result.packageDependencySpecs && result.packageDependencySpecs.length > 0) {
                    fetchManifestDependencySuggestions(
                        result.packageDependencySpecs,
                        result.architecture || "",
                        result.packageDependencies || []
                    );
                } else if (manifestDepsHint && result.packageDependencies && result.packageDependencies.length > 0) {
                    renderPlainManifestDeps(result.packageDependencies);
                }
            }, function (errCode) {
                if (!manifestStatus) {
                    return;
                }
                var msg = i18n.manifestError || "Could not extract PackageFamilyName automatically.";
                if (errCode === "BOMB_LIMIT") {
                    msg = i18n.manifestTooLarge || msg;
                }
                manifestStatus.innerHTML = '<span style="color: #9a5b00;">' + escapeHtml(msg) + "</span>";
            });
        }

        var selectedDeps = [];
        function hasDep(distId) {
            for (var i = 0; i < selectedDeps.length; i++) {
                if (String(selectedDeps[i].id) === String(distId)) {
                    return true;
                }
            }
            return false;
        }

        function setDepStatus(message, isError) {
            if (!depStatus) {
                return;
            }
            if (!message) {
                depStatus.innerHTML = "";
                return;
            }
            var color = isError ? "#b00020" : "#1f7a1f";
            depStatus.innerHTML = '<span style="color: ' + color + ';">' + escapeHtml(message) + "</span>";
        }

        function hideAppPicker() {
            if (depAppPicker) {
                depAppPicker.style.display = "none";
                depAppPicker.innerHTML = "";
            }
        }

        function renderDependencies() {
            if (!depList || !depHiddenInputs) {
                return;
            }
            var listHtml = "";
            var hiddenHtml = "";
            for (var i = 0; i < selectedDeps.length; i++) {
                var dep = selectedDeps[i];
                var platformsText = (dep.platforms || []).join(", ");
                var pfnHtml = dep.package_family_name
                    ? '<div style="font-size: 11px; color: #555;">PFN: <code>' + escapeHtml(dep.package_family_name) + "</code></div>"
                    : "";
                var safeIconUrl = isSafeUrl(dep.app_icon_url) ? dep.app_icon_url : "/staticfiles/img/noavatar_64.jpg";
                var safeDepUrl = isSafeUrl(dep.url) ? dep.url : "#";
                listHtml += '<div class="dep-card" style="border: 1px solid #b5c7e3; background: #fff; padding: 6px 8px; margin-bottom: 6px;">' +
                    '<table cellpadding="0" cellspacing="0" border="0" style="width: 100%;"><tr>' +
                    '<td style="width: 36px; vertical-align: middle; padding-right: 8px;">' +
                    '<img src="' + escapeHtml(safeIconUrl) + '" width="32" height="32" style="border-radius: 3px; display: block;">' +
                    "</td>" +
                    '<td class="dep-card-body" style="vertical-align: middle;">' +
                    '<div><a href="' + escapeHtml(safeDepUrl) + '" target="_blank" rel="noopener noreferrer"><strong>' +
                    escapeHtml(dep.app_title) + "</strong></a> — " + escapeHtml(dep.version) +
                    ' <span style="color: #666;">(#' + escapeHtml(dep.id) + ")</span></div>" +
                    '<div style="font-size: 11px; color: #666;">' + escapeHtml(platformsText) + "</div>" +
                    pfnHtml +
                    "</td>" +
                    '<td style="width: 34px; text-align: right; vertical-align: middle;">' +
                    '<button type="button" class="action_button action_button_secondary dep-remove-btn" data-dep-id="' +
                    escapeHtml(dep.id) + '" style="padding: 2px 7px;">×</button>' +
                    "</td>" +
                    "</tr></table></div>";

                hiddenHtml += '<input type="hidden" name="dependencies" value="' + escapeHtml(dep.id) + '">';
            }
            depList.innerHTML = listHtml;
            depHiddenInputs.innerHTML = hiddenHtml;

            var removeBtns = depList.getElementsByTagName("button");
            for (var b = 0; b < removeBtns.length; b++) {
                (function (btn) {
                    addEvent(btn, "click", function () {
                        var idToRemove = btn.getAttribute("data-dep-id");
                        var next = [];
                        for (var j = 0; j < selectedDeps.length; j++) {
                            if (String(selectedDeps[j].id) !== String(idToRemove)) {
                                next.push(selectedDeps[j]);
                            }
                        }
                        selectedDeps = next;
                        renderDependencies();
                        setDepStatus("", false);
                    });
                })(removeBtns[b]);
            }

            if (manifestSuggestions.length > 0) {
                renderManifestSuggestions();
            }
        }

        function addDependencyObject(dep) {
            if (!dep || !dep.id) {
                return;
            }
            if (hasDep(dep.id)) {
                setDepStatus(i18n.depDuplicate || "Already added.", true);
                return;
            }
            if (selectedDeps.length >= maxDeps) {
                setDepStatus(i18n.depTooMany || "Too many dependencies.", true);
                return;
            }
            selectedDeps.push(dep);
            renderDependencies();
            hideAppPicker();
            if (depInput) {
                depInput.value = "";
            }
            setDepStatus(i18n.depAdded || "Added.", false);
        }

        function renderAppPicker(appInfo, dists) {
            if (!depAppPicker) {
                return;
            }
            var html = '<div style="margin-bottom: 6px;"><strong>' +
                escapeHtml((i18n.depPickVersion || "Select distribution:") + " " + (appInfo ? appInfo.title : "")) +
                "</strong></div>";
            for (var i = 0; i < dists.length; i++) {
                var d = dists[i];
                var platformsText = (d.platforms || []).join(", ");
                html += '<div style="padding: 4px 0; border-top: 1px solid #e6edf7;">' +
                    '<button type="button" class="action_button dep-pick-btn" data-dist-idx="' + i + '" style="padding: 2px 8px; margin-right: 8px;">+</button>' +
                    "<strong>" + escapeHtml(d.version) + "</strong> (#" + escapeHtml(d.id) + ")" +
                    (platformsText ? " — " + escapeHtml(platformsText) : "") +
                    "</div>";
            }
            depAppPicker.innerHTML = html;
            depAppPicker.style.display = "";

            var pickBtns = depAppPicker.getElementsByTagName("button");
            for (var b = 0; b < pickBtns.length; b++) {
                (function (btn) {
                    addEvent(btn, "click", function () {
                        var index = parseInt(btn.getAttribute("data-dist-idx"), 10);
                        if (!isNaN(index) && dists[index]) {
                            addDependencyObject(dists[index]);
                        }
                    });
                })(pickBtns[b]);
            }
        }

        var isResolving = false;

        function resolveDependencyInput() {
            if (isResolving || !depInput || !config.resolveUrl) {
                return;
            }
            var rawVal = trimStr(depInput.value);
            if (!rawVal) {
                setDepStatus(i18n.depEmpty || "Enter a distribution URL or ID.", true);
                return;
            }
            if (selectedDeps.length >= maxDeps) {
                setDepStatus(i18n.depTooMany || "Too many dependencies.", true);
                return;
            }

            var xhr = createXhr();
            if (!xhr) {
                return;
            }
            isResolving = true;
            hideAppPicker();
            setDepStatus(i18n.depChecking || "Checking...", false);
            if (depAddBtn) {
                depAddBtn.disabled = true;
            }

            var url = config.resolveUrl + "?q=" + encodeURIComponent(rawVal);
            if (config.excludeDistId) {
                url += "&exclude_dist_id=" + encodeURIComponent(config.excludeDistId);
            }

            xhr.open("GET", url, true);
            xhr.setRequestHeader("X-Requested-With", "XMLHttpRequest");
            xhr.onreadystatechange = function () {
                if (xhr.readyState !== 4) {
                    return;
                }
                isResolving = false;
                if (depAddBtn) {
                    depAddBtn.disabled = false;
                }
                if (xhr.status >= 200 && xhr.status < 300) {
                    var resp = parseJsonSafe(xhr.responseText, null);
                    if (!resp || !resp.valid) {
                        setDepStatus((resp && resp.error) || i18n.depInvalid || "Invalid link.", true);
                        return;
                    }
                    if (resp.kind === "distribution" && resp.distribution) {
                        addDependencyObject(resp.distribution);
                    } else if (resp.kind === "app" && resp.distributions) {
                        setDepStatus("", false);
                        renderAppPicker(resp.app, resp.distributions);
                    } else {
                        setDepStatus(i18n.depInvalid || "Invalid link.", true);
                    }
                } else {
                    var errResp = parseJsonSafe(xhr.responseText, null);
                    setDepStatus((errResp && errResp.error) || i18n.depNetworkErr || "Validation failed.", true);
                }
            };
            xhr.send(null);
        }

        if (platformsSelect) {
            addEvent(platformsSelect, "change", toggleWpSection);
        }
        if (pfnInput) {
            addEvent(pfnInput, "input", updatePfnValidationStatus);
            addEvent(pfnInput, "change", updatePfnValidationStatus);
            addEvent(pfnInput, "blur", updatePfnValidationStatus);
        }
        if (distFileInput) {
            addEvent(distFileInput, "change", function () {
                if (isWpSelected() && distFileInput.files && distFileInput.files[0]) {
                    runManifestExtraction(distFileInput.files[0]);
                }
            });
        }
        if (manifestFileInput) {
            addEvent(manifestFileInput, "change", function () {
                if (manifestFileInput.files && manifestFileInput.files[0]) {
                    runManifestExtraction(manifestFileInput.files[0]);
                    manifestFileInput.value = "";
                }
            });
        }
        if (depAddBtn) {
            addEvent(depAddBtn, "click", resolveDependencyInput);
        }
        if (depInput) {
            addEvent(depInput, "keydown", function (evt) {
                var keyCode = evt.keyCode || evt.which;
                if (keyCode === 13) {
                    if (evt.preventDefault) {
                        evt.preventDefault();
                    } else {
                        evt.returnValue = false;
                    }
                    resolveDependencyInput();
                }
            });
        }

        if (config.initialDependencies && config.initialDependencies.length) {
            selectedDeps = config.initialDependencies.slice(0, maxDeps);
        }
        renderDependencies();
        toggleWpSection();
        updatePfnValidationStatus();
    });
})();
