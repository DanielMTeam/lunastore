document.addEventListener("DOMContentLoaded", function () {
    var form = document.getElementById("customtheme_form");
    if (!form) {
        return;
    }

    var config = window.cdn_config || window.CDN_CONFIG;
    if (!config) {
        return;
    }

    var i18n = window.luna_i18n || window.LUNA_I18N || {
        uploading: "Загрузка...",
        error: "Ошибка: ",
        tokenError: "Ошибка токена",
        fileError: "Ошибка файла"
    };

    var submitButtons = Array.prototype.slice.call(
        form.querySelectorAll('input[type="submit"], button[type="submit"]')
    );
    var activeSubmit = null;
    submitButtons.forEach(function (btn) {
        btn.addEventListener("click", function () {
            activeSubmit = btn;
        });
    });

    function setSubmitButtonsDisabled(disabled) {
        submitButtons.forEach(function (btn) {
            btn.disabled = disabled;
        });
    }

    function appendActiveSubmitInput() {
        var targetBtn = activeSubmit || form.querySelector('[name="_save"]');
        if (!targetBtn || !targetBtn.name) {
            return;
        }
        var existing = form.querySelector('input[type="hidden"][data-theme-submit="1"]');
        if (existing) {
            existing.parentNode.removeChild(existing);
        }
        var hidden = document.createElement("input");
        hidden.type = "hidden";
        hidden.name = targetBtn.name;
        hidden.value = targetBtn.value || "1";
        hidden.setAttribute("data-theme-submit", "1");
        form.appendChild(hidden);
    }

    function uploadToSpire(file, targetContext) {
        var baseUrl = config.tokenBaseUrl || config.tokenUrl;
        var tokenUrl = baseUrl + "?target=" + encodeURIComponent(targetContext);
        return fetch(tokenUrl, { credentials: "include" })
            .then(function (tokenRes) {
                if (!tokenRes.ok) {
                    throw new Error(i18n.tokenError + " (" + targetContext + ")");
                }
                return tokenRes.json();
            })
            .then(function (tokenData) {
                var fd = new FormData();
                var uploadUrl = new URL(config.uploadUrl, window.location.href);
                uploadUrl.searchParams.append("token", tokenData.upload_token);
                fd.append("file", file);
                fd.append("mime_type", file.type);
                return fetch(uploadUrl.toString(), {
                    method: "POST",
                    body: fd
                });
            })
            .then(function (res) {
                if (res.status !== 202 && !res.ok) {
                    var errMsg = i18n.fileError;
                    if (res.status === 415) {
                        errMsg = "Invalid file format (415).";
                    } else if (res.status === 409) {
                        errMsg = "Token already used (409).";
                    }
                    throw new Error(errMsg);
                }
                return res.json();
            });
    }

    form.addEventListener("submit", function (e) {
        var previewInput = form.querySelector('input[type="file"][name="preview_file"]');
        var assetInputs = Array.prototype.slice.call(
            form.querySelectorAll('input[type="file"][name$="-asset_file"]')
        );

        var hasPreview = previewInput && previewInput.files && previewInput.files[0];
        var pendingAssets = assetInputs.filter(function (inp) {
            return inp.files && inp.files[0];
        });

        if (!hasPreview && pendingAssets.length === 0) {
            return;
        }

        e.preventDefault();
        setSubmitButtonsDisabled(true);

        var tasks = [];
        var previewIdx = -1;
        if (hasPreview) {
            previewIdx = tasks.length;
            tasks.push(uploadToSpire(previewInput.files[0], "theme_preview"));
        }

        var assetTasks = [];
        pendingAssets.forEach(function (input) {
            assetTasks.push({ input: input, idx: tasks.length });
            tasks.push(uploadToSpire(input.files[0], "theme_asset"));
        });

        Promise.all(tasks)
            .then(function (results) {
                if (previewIdx !== -1) {
                    var previewRes = results[previewIdx] || {};
                    var pathField = form.querySelector('input[name="preview_image_path"]');
                    var tokenField = form.querySelector('input[name="preview_confirm_token"]');
                    if (pathField) {
                        pathField.value = previewRes.filepath || previewRes.path || "";
                    }
                    if (tokenField) {
                        tokenField.value = previewRes.confirm_token || "";
                    }
                    try {
                        previewInput.value = "";
                    } catch (err) {}
                }

                assetTasks.forEach(function (item) {
                    var prefix = item.input.name.replace(/-asset_file$/, "");
                    var res = results[item.idx] || {};
                    var cdnPathField = form.querySelector('input[name="' + prefix + '-cdn_path"]');
                    var confirmField = form.querySelector('input[name="' + prefix + '-cdn_confirm_token"]');
                    if (cdnPathField) {
                        cdnPathField.value = res.filepath || res.path || "";
                    }
                    if (confirmField) {
                        confirmField.value = res.confirm_token || "";
                    }
                    try {
                        item.input.value = "";
                    } catch (err) {}
                });

                appendActiveSubmitInput();
                HTMLFormElement.prototype.submit.call(form);
            })
            .catch(function (err) {
                var msg = err && err.message ? err.message : String(err);
                if (msg === "Failed to fetch") {
                    msg = "Failed to fetch (проверьте доступность LunaSpire и CORS_ALLOWED_ORIGINS в lunaspire/.env)";
                }
                alert(i18n.error + msg);
                setSubmitButtonsDisabled(false);
            });
    });
});
