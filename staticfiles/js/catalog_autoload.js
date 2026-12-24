(function () {
  var JSON_VALID_RE = /^[\],:{}\s]*$/;
  var JSON_ESCAPE_RE = /\\(?:["\\\/bfnrt]|u[0-9a-fA-F]{4})/g;
  var JSON_TOKENS_RE = /"[^"\\\n\r]*"|true|false|null|-?\d+(?:\.\d*)?(?:[eE][+\-]?\d+)?/g;
  var JSON_BRACKETS_RE = /(?:^|:|,)(?:\s*\[)+/g;

  function parseJson(text) {
    if (window.JSON && typeof window.JSON.parse === "function") {
      return window.JSON.parse(text);
    }
    var s = String(text || "");
    var stripped = s
      .replace(JSON_ESCAPE_RE, "@")
      .replace(JSON_TOKENS_RE, "]")
      .replace(JSON_BRACKETS_RE, "");
    if (JSON_VALID_RE.test(stripped)) {
      return new Function("return (" + s + ")")();
    }
    throw new Error("Invalid JSON");
  }

  function setText(el, text) {
    if (!el) {
      return;
    }
    var value = text || "";
    if (typeof el.textContent !== "undefined") {
      el.textContent = value;
    } else {
      el.innerText = value;
    }
  }

  var COOKIE_NAME = "catalog_autoload";
  var SCROLL_THRESHOLD = 350;
  var SCROLL_THROTTLE_MS = 180;

  function createXHR() {
    if (window.XMLHttpRequest) {
      return new XMLHttpRequest();
    }
    try {
      return new ActiveXObject("Microsoft.XMLHTTP");
    } catch (e) {
      return null;
    }
  }

  function readCookie(name) {
    var parts = (document.cookie || "").split(";");
    var prefix = name + "=";
    var i;
    for (i = 0; i < parts.length; i++) {
      var item = parts[i].replace(/^\s+|\s+$/g, "");
      if (item.indexOf(prefix) === 0) {
        return decodeURIComponent(item.substring(prefix.length));
      }
    }
    return null;
  }

  function writeCookie(name, value) {
    var expires = new Date();
    expires.setTime(expires.getTime() + 365 * 24 * 60 * 60 * 1000);
    document.cookie =
      name +
      "=" +
      encodeURIComponent(value) +
      "; expires=" +
      expires.toGMTString() +
      "; path=/";
  }

  function addEvent(target, type, handler) {
    if (target.addEventListener) {
      target.addEventListener(type, handler, false);
    } else if (target.attachEvent) {
      target.attachEvent("on" + type, handler);
    }
  }

  function getScrollTop() {
    return (
      window.pageYOffset ||
      (document.documentElement && document.documentElement.scrollTop) ||
      (document.body && document.body.scrollTop) ||
      0
    );
  }

  function getViewportHeight() {
    return (
      window.innerHeight ||
      (document.documentElement && document.documentElement.clientHeight) ||
      (document.body && document.body.clientHeight) ||
      0
    );
  }

  function getDocumentHeight() {
    var body = document.body;
    var doc = document.documentElement;
    return Math.max(
      body ? body.scrollHeight : 0,
      doc ? doc.scrollHeight : 0,
      body ? body.offsetHeight : 0,
      doc ? doc.offsetHeight : 0
    );
  }

  function getElementTop(el) {
    var top = 0;
    var node = el;
    while (node) {
      top += node.offsetTop || 0;
      node = node.offsetParent;
    }
    return top;
  }

  function resolveBaseUrl(rawUrl) {
    if (!rawUrl) {
      return "";
    }
    if (rawUrl.charAt(0) === "?") {
      return (window.location.pathname || "/") + rawUrl;
    }
    if (rawUrl.charAt(0) === "/" && rawUrl.charAt(1) !== "/") {
      return rawUrl;
    }
    return "";
  }

  function initCatalogAutoload() {
    var bar = document.getElementById("catalog-autoload-bar");
    if (!bar || bar._autoloadInit) {
      return;
    }
    bar._autoloadInit = true;

    var baseUrl = resolveBaseUrl(bar.getAttribute("data-base-url") || "");
    var containerId = bar.getAttribute("data-container-id") || "catalog-items-container";
    var sentinelId = bar.getAttribute("data-sentinel-id") || "catalog-items-end";
    var container = document.getElementById(containerId);
    var sentinel = document.getElementById(sentinelId);
    if (!container || !sentinel || !baseUrl) {
      return;
    }

    var btn = document.getElementById("catalog-load-more-btn");
    var toggleWrap = document.getElementById("catalog-autoload-toggle-wrap");
    var toggle = document.getElementById("catalog-autoload-toggle");
    var status = document.getElementById("catalog-autoload-status");
    var labelLoadMore = bar.getAttribute("data-label-load-more") || "Load more";
    var labelLoading = bar.getAttribute("data-label-loading") || "Loading...";
    var labelError = bar.getAttribute("data-label-error") || "Error";

    var hasNext = bar.getAttribute("data-has-next") === "1";
    var nextPage = parseInt(bar.getAttribute("data-next-page") || "0", 10);
    var loading = false;
    var scrollTimer = null;

    var pref = readCookie(COOKIE_NAME);
    var autoEnabled = pref !== "0";
    if (toggle) {
      toggle.checked = autoEnabled;
      addEvent(toggle, "click", function () {
        autoEnabled = !!toggle.checked;
        writeCookie(COOKIE_NAME, autoEnabled ? "1" : "0");
        if (autoEnabled) {
          checkScroll();
        }
      });
    }
    if (toggleWrap) {
      toggleWrap.style.display = "inline";
    }
    if (btn) {
      btn.style.display = hasNext ? "inline" : "none";
      addEvent(btn, "click", function () {
        loadNextPage();
      });
    }

    function setStatus(text) {
      setText(status, text);
    }

    function appendHtml(html) {
      var temp = document.createElement("div");
      temp.innerHTML = html;
      while (temp.firstChild) {
        container.insertBefore(temp.firstChild, sentinel);
      }
      if (window.fixIe6PngImages) {
        try {
          window.fixIe6PngImages(container);
        } catch (ignore1) {}
      }
      if (window.DD_belatedPNG && window.DD_belatedPNG.fix) {
        try {
          window.DD_belatedPNG.fix(".rating");
        } catch (ignore2) {}
      }
    }

    function loadNextPage() {
      if (loading || !hasNext || !nextPage) {
        return;
      }
      var xhr = createXHR();
      if (!xhr) {
        return;
      }
      loading = true;
      setStatus(labelLoading);
      if (btn) {
        btn.disabled = true;
      }

      var sep = baseUrl.indexOf("?") === -1 ? "?" : "&";
      var url = baseUrl + sep + "page=" + encodeURIComponent(String(nextPage));

      xhr.open("GET", url, true);
      xhr.onreadystatechange = function () {
        if (xhr.readyState !== 4) {
          return;
        }
        loading = false;
        if (btn) {
          btn.disabled = false;
        }
        if (xhr.status !== 200) {
          setStatus(labelError);
          if (btn) {
            setText(btn, labelLoadMore);
            btn.style.display = "inline";
          }
          return;
        }
        var data;
        try {
          data = parseJson(xhr.responseText);
        } catch (e) {
          setStatus(labelError);
          return;
        }
        if (data && data.html) {
          appendHtml(data.html);
        }
        hasNext = !!(data && data.has_next);
        nextPage = data && data.next_page ? parseInt(data.next_page, 10) : 0;
        bar.setAttribute("data-has-next", hasNext ? "1" : "0");
        bar.setAttribute("data-next-page", hasNext ? String(nextPage) : "");
        setStatus("");
        if (!hasNext && btn) {
          btn.style.display = "none";
        }
        if (hasNext && autoEnabled && data && data.html) {
          setTimeout(checkScroll, 80);
        }
      };
      xhr.send(null);
    }

    function checkScroll() {
      if (!autoEnabled || loading || !hasNext) {
        return;
      }
      var viewportBottom = getScrollTop() + getViewportHeight();
      var barNear = getElementTop(bar) <= viewportBottom + SCROLL_THRESHOLD;
      var pageBottomNear = getDocumentHeight() - viewportBottom <= SCROLL_THRESHOLD;
      if (barNear || pageBottomNear) {
        loadNextPage();
      }
    }

    function onScroll() {
      if (scrollTimer) {
        return;
      }
      scrollTimer = setTimeout(function () {
        scrollTimer = null;
        checkScroll();
      }, SCROLL_THROTTLE_MS);
    }

    addEvent(window, "scroll", onScroll);
    addEvent(window, "resize", onScroll);
    if (autoEnabled && hasNext) {
      setTimeout(checkScroll, 50);
    }
  }

  if (document.readyState === "complete" || document.readyState === "interactive") {
    initCatalogAutoload();
  } else if (document.addEventListener) {
    document.addEventListener("DOMContentLoaded", initCatalogAutoload, false);
  } else if (document.attachEvent) {
    document.attachEvent("onreadystatechange", function () {
      if (document.readyState === "complete") {
        initCatalogAutoload();
      }
    });
  } else {
    window.onload = initCatalogAutoload;
  }
})();
