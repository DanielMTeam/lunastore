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

  var SCROLL_THRESHOLD = 350;
  var SCROLL_THROTTLE_MS = 250;
  var MIN_AUTO_INTERVAL_MS = 1000;
  var MAX_INITIAL_AUTO_LOADS = 1;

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
    var status = document.getElementById("catalog-autoload-status");
    var labelLoadMore = bar.getAttribute("data-label-load-more") || "Load more";
    var labelLoading = bar.getAttribute("data-label-loading") || "Loading...";
    var labelError = bar.getAttribute("data-label-error") || "Error";
    var labelRateLimit = bar.getAttribute("data-label-ratelimit") || labelError;

    var hasNext = bar.getAttribute("data-has-next") === "1";
    var nextPage = parseInt(bar.getAttribute("data-next-page") || "0", 10);
    var loading = false;
    var autoPaused = false;
    var lastAutoLoadAt = 0;
    var cooldownTimer = null;
    var initialAutoLoads = 0;
    var userScrolled = false;
    var scrollTimer = null;

    var autoEnabled = bar.getAttribute("data-autoload-enabled") !== "0";
    if (btn) {
      btn.style.display = hasNext ? "" : "none";
      addEvent(btn, "click", function () {
        loadNextPage(false);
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

    function pauseAutoLoad(message) {
      autoPaused = true;
      setStatus(message);
      if (btn) {
        setText(btn, labelLoadMore);
        btn.style.display = "";
      }
    }

    function loadNextPage(isAuto) {
      if (loading || !hasNext || !nextPage) {
        return;
      }
      var xhr = createXHR();
      if (!xhr) {
        return;
      }
      if (isAuto) {
        lastAutoLoadAt = new Date().getTime();
        if (!userScrolled) {
          initialAutoLoads += 1;
        }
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
        if (xhr.status === 429) {
          pauseAutoLoad(labelRateLimit);
          return;
        }
        if (xhr.status !== 200) {
          pauseAutoLoad(labelError);
          return;
        }
        var data;
        try {
          data = parseJson(xhr.responseText);
        } catch (e) {
          pauseAutoLoad(labelError);
          return;
        }
        autoPaused = false;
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
        if (hasNext && autoEnabled && !userScrolled && initialAutoLoads < MAX_INITIAL_AUTO_LOADS) {
          setTimeout(checkScroll, MIN_AUTO_INTERVAL_MS);
        }
      };
      xhr.send(null);
    }

    function checkScroll() {
      if (!autoEnabled || autoPaused || loading || !hasNext) {
        return;
      }
      if (!userScrolled && initialAutoLoads >= MAX_INITIAL_AUTO_LOADS) {
        return;
      }
      var viewportBottom = getScrollTop() + getViewportHeight();
      var barNear = getElementTop(bar) <= viewportBottom + SCROLL_THRESHOLD;
      var pageBottomNear = getDocumentHeight() - viewportBottom <= SCROLL_THRESHOLD;
      if (barNear || pageBottomNear) {
        var now = new Date().getTime();
        var elapsed = now - lastAutoLoadAt;
        if (lastAutoLoadAt && elapsed < MIN_AUTO_INTERVAL_MS) {
          if (!cooldownTimer) {
            cooldownTimer = setTimeout(function () {
              cooldownTimer = null;
              checkScroll();
            }, MIN_AUTO_INTERVAL_MS - elapsed);
          }
          return;
        }
        loadNextPage(true);
      }
    }

    function onScroll() {
      userScrolled = true;
      if (scrollTimer) {
        return;
      }
      scrollTimer = setTimeout(function () {
        scrollTimer = null;
        checkScroll();
      }, SCROLL_THROTTLE_MS);
    }

    function onResize() {
      if (scrollTimer) {
        return;
      }
      scrollTimer = setTimeout(function () {
        scrollTimer = null;
        checkScroll();
      }, SCROLL_THROTTLE_MS);
    }

    if (autoEnabled) {
      addEvent(window, "scroll", onScroll);
      addEvent(window, "resize", onResize);
      if (hasNext) {
        setTimeout(checkScroll, 50);
      }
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
